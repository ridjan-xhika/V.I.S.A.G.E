import os
import re
import sys
import hmac
import time
import socket
import threading

import cv2
import numpy as np
from dotenv import load_dotenv
from flask import Flask, Response, render_template, jsonify, request, abort
from pyngrok import ngrok

load_dotenv()

# The logs use emoji; don't crash on Windows consoles/log files that aren't UTF-8.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# When run as a script this module is "__main__"; register it as "main" too so
# that `import main` inside src/bot.py shares this module's state instead of
# loading a second, independent copy.
sys.modules.setdefault('main', sys.modules[__name__])

from src import bot, camera  # noqa: E402

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------- configuration (.env)
# CAMERA_SOURCES: comma-separated list of  name=source  (name optional). Sources:
#   0, 1, ...            local webcam index
#   phone                a phone that opens the /phone page with this camera name
#   http://... rtsp://.. an IP camera stream (IP Webcam, DroidCam, NVR...)
CAMERA_SOURCES = os.getenv("CAMERA_SOURCES") or os.getenv("CAMERA_SOURCE", "phone")
# Let any phone that opens /phone join as a new camera (protected by ACCESS_KEY)
ALLOW_PHONES = os.getenv("ALLOW_PHONES", "1") == "1"
MAX_CAMERAS = int(os.getenv("MAX_CAMERAS", "8"))
PORT = int(os.getenv("PORT", "5000"))
ACCESS_KEY = os.getenv("ACCESS_KEY", "").strip()   # if set, required to view/push (?key=...)
# Phone browsers only allow camera access on HTTPS pages -> HTTPS with a self-signed cert.
USE_HTTPS = os.getenv("USE_HTTPS", "1") == "1"
SCHEME = "https" if USE_HTTPS else "http"
STREAM_QUALITY = int(os.getenv("STREAM_QUALITY", "80"))
STREAM_MAX_FPS = float(os.getenv("STREAM_MAX_FPS", "30"))
CAM_SETTINGS = dict(width=int(os.getenv("VIDEO_WIDTH", "1280")), height=int(os.getenv("VIDEO_HEIGHT", "720")),
                    fps=int(os.getenv("TARGET_FPS", "30")))
DEFAULT_SENSITIVITY = int(os.getenv("MOTION_SENSITIVITY", "50"))
NAME_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,23}$')

flask_app = Flask(__name__, template_folder=os.path.join(BASE_DIR, "templates"))
flask_app.config['MAX_CONTENT_LENGTH'] = 4 * 1024 * 1024  # max upload per phone frame

streaming_active = False
public_url = None
cameras = {}                      # name -> LiveCamera, in display order
cameras_lock = threading.Lock()
_push_state = {}                  # name -> (session, last_seq, last_time)
_session_alias = {}               # phone session -> (requested name, assigned name)
_push_lock = threading.Lock()


# ---------------------------------------------------------------- cameras

def parse_sources(raw):
    """'door=http://..,desk=0,phone' -> [('door','http://..'), ('desk','0'), ('phone','phone')]"""
    out, counts = [], {}
    for part in (p.strip() for p in raw.split(",")):
        if not part:
            continue
        name, src = None, part
        left, sep, right = part.partition("=")
        if sep and NAME_RE.match(left.strip().lower()):
            name, src = left.strip().lower(), right.strip()
        if not name:
            kind = "phone" if src.lower() in ("phone", "push") else ("cam" if src.isdigit() else "ipcam")
            counts[kind] = counts.get(kind, 0) + 1
            name = kind if counts[kind] == 1 and kind == "phone" else f"{kind}{counts[kind]}"
        out.append((name, src))
    return out


def add_camera(name, source, dynamic=False):
    cam = camera.LiveCamera(camera_index=source, name=name, dynamic=dynamic, **CAM_SETTINGS)
    cam.set_motion_sensitivity(DEFAULT_SENSITIVITY)
    with cameras_lock:
        cameras[name] = cam
    print(f"📷 Camera '{name}' added ({source})")
    return cam


def remove_camera(name):
    with cameras_lock:
        cam = cameras.pop(name, None)
    if cam:
        cam.stop()
        print(f"🗑️ Camera '{name}' removed")
    return cam is not None


def get_camera(name):
    return cameras.get((name or "").lower())


def camera_list():
    with cameras_lock:
        return list(cameras.values())


def has_phone_cameras():
    return ALLOW_PHONES or any(c.is_push for c in camera_list())


# ---------------------------------------------------------------- access control

def _key_ok(supplied):
    return bool(supplied) and hmac.compare_digest(supplied.encode(), ACCESS_KEY.encode())


@flask_app.before_request
def check_access_key():
    """Shared-secret gate. The key comes from ?key=, a cookie set on first visit, or a header."""
    if not ACCESS_KEY:
        return None
    supplied = request.args.get("key") or request.cookies.get("visage_key") or request.headers.get("X-Visage-Key")
    if not _key_ok(supplied):
        abort(401)
    return None


@flask_app.after_request
def remember_access_key(response):
    if ACCESS_KEY and _key_ok(request.args.get("key")):
        response.set_cookie("visage_key", ACCESS_KEY, httponly=True, samesite="Lax",
                            secure=USE_HTTPS, max_age=60 * 60 * 24 * 365)
    return response


def with_key(url, path="/"):
    return f"{url}{path}?key={ACCESS_KEY}" if ACCESS_KEY else f"{url}{path}"


def get_local_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def lan_url():
    return f"{SCHEME}://{get_local_ip()}:{PORT}"


# ---------------------------------------------------------------- streaming

def _placeholder(text, sub=None, size=(854, 480)):
    w, h = size
    img = np.zeros((h, w, 3), dtype=np.uint8)
    img[:] = (24, 20, 18)
    (tw, _), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_DUPLEX, 0.9, 1)
    cv2.putText(img, text, ((w - tw) // 2, h // 2 - 10), cv2.FONT_HERSHEY_DUPLEX, 0.9, (220, 220, 220), 1, cv2.LINE_AA)
    if sub:
        (tw, _), _ = cv2.getTextSize(sub, cv2.FONT_HERSHEY_SIMPLEX, 0.6, 1)
        cv2.putText(img, sub, ((w - tw) // 2, h // 2 + 30), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (150, 150, 150), 1, cv2.LINE_AA)
    return img


def _encode(frame, quality=STREAM_QUALITY):
    ok, buf = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
    return buf.tobytes() if ok else None


def _mjpeg_part(jpg):
    return b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: ' + str(len(jpg)).encode() + b'\r\n\r\n' + jpg + b'\r\n'


def _offline_frame(cam):
    if cam is None:
        return _placeholder("Camera removed")
    if cam.is_push:
        return _placeholder(f"Waiting for {cam.source_label()}...", "Open /phone on the phone and tap Start")
    return _placeholder(f"{cam.source_label()} – no signal", "Reconnecting...")


def _render(cam, frame):
    return cam.add_security_overlay(frame) if cam.processing_enabled else frame


def generate_frames(name):
    """Push each new frame of one camera as soon as it arrives, up to STREAM_MAX_FPS."""
    last_id, last_sent, idle_sent = -1, 0.0, 0.0
    min_gap = 1.0 / STREAM_MAX_FPS
    while True:
        cam = get_camera(name)
        now = time.time()
        if not streaming_active or cam is None or not cam.is_opened():
            if now - idle_sent > 1:
                idle_sent = now
                img = _placeholder("Stream paused", "Use /start_stream in Telegram") if not streaming_active \
                    else _offline_frame(cam)
                yield _mjpeg_part(_encode(img))
            time.sleep(0.05)
            continue
        fid, frame = cam.get_frame()
        if frame is None or fid == last_id or now - last_sent < min_gap:
            time.sleep(0.004)
            continue
        last_id, last_sent = fid, now
        jpg = _encode(_render(cam, frame))
        if jpg:
            yield _mjpeg_part(jpg)


@flask_app.route('/')
def index():
    return render_template('index.html', phone_url=with_key(lan_url(), "/phone"))


@flask_app.route('/phone')
def phone_page():
    phones = [c for c in camera_list() if c.is_push]
    return render_template('phone.html', allow_phones=ALLOW_PHONES,
                           phone_names=[c.name for c in phones],
                           free_names=[c.name for c in phones if not c.is_opened()],
                           busy_names=[c.name for c in phones if c.is_opened()])


@flask_app.route('/video_feed/<name>')
def video_feed(name):
    if get_camera(name) is None:
        abort(404)
    return Response(generate_frames(name.lower()), mimetype='multipart/x-mixed-replace; boundary=frame',
                    headers={'Cache-Control': 'no-cache, no-store, must-revalidate', 'X-Accel-Buffering': 'no'})


@flask_app.route('/frame/<name>.jpg')
def frame_jpg(name):
    """Single (optionally downscaled) frame – used by the dashboard grid so many cameras
    don't each hold an open stream connection."""
    cam = get_camera(name)
    if cam is None:
        abort(404)
    _, frame = cam.get_frame()
    if frame is None or not cam.is_opened():
        frame = _offline_frame(cam)
    else:
        frame = _render(cam, frame)
    w = request.args.get('w', type=int)
    if w and 80 <= w < frame.shape[1]:
        frame = cv2.resize(frame, (w, int(frame.shape[0] * w / frame.shape[1])), interpolation=cv2.INTER_AREA)
    return Response(_encode(frame, 70), mimetype='image/jpeg', headers={'Cache-Control': 'no-store'})


@flask_app.route('/snapshot/<name>.jpg')
def snapshot_jpg(name):
    cam = get_camera(name)
    frame = cam.get_current_frame() if cam else None
    if frame is None:
        abort(503)
    return Response(_encode(frame, 92), mimetype='image/jpeg', headers={
        'Content-Disposition': f'attachment; filename="visage_{cam.name}_{time.strftime("%Y%m%d_%H%M%S")}.jpg"'})


def _resolve_phone_name(name, session):
    """If another phone is already streaming under `name`, give this phone (session) its own
    name instead of refusing it: phone -> phone-2, phone-3, ... The choice sticks to the session."""
    if not session or not ALLOW_PHONES:
        return name
    now = time.time()
    with _push_lock:
        alias = _session_alias.get(session)
        if alias and alias[0] == name:
            return alias[1]
        owner, _, last = _push_state.get(name, (None, 0, 0.0))
        if owner in (None, session) or now - last >= 3:
            return name
        n = 2
        while True:
            cand = f"{name[:20]}-{n}"
            o, _, t = _push_state.get(cand, (None, 0, 0.0))
            existing = get_camera(cand)
            if (existing is None or existing.is_push) and (o is None or now - t >= 3):
                break
            n += 1
        _session_alias[session] = (name, cand)
        print(f"📱 Name '{name}' is in use – this phone joins as '{cand}'")
        return cand


@flask_app.route('/api/push_frame', methods=['POST'])
def api_push_frame():
    """Receive a JPEG frame from a phone. X-Cam names the camera; unknown names create
    a new phone camera (if ALLOW_PHONES). Several uploads can be in flight, so a
    per-camera sequence number drops frames that arrive out of order."""
    name = (request.headers.get('X-Cam') or request.args.get('cam') or 'phone').strip().lower()
    if not NAME_RE.match(name):
        return jsonify({'error': 'invalid camera name (a-z, 0-9, - and _, max 24)'}), 400
    session = request.headers.get('X-Session', '')
    name = _resolve_phone_name(name, session)
    cam = get_camera(name)
    if cam is None:
        if not ALLOW_PHONES:
            return jsonify({'error': f'unknown camera "{name}"'}), 404
        if len(cameras) >= MAX_CAMERAS:
            return jsonify({'error': 'too many cameras'}), 429
        with _push_lock:
            cam = get_camera(name) or add_camera(name, "phone", dynamic=True)
    if not cam.is_push:
        return jsonify({'error': f'"{name}" is not a phone camera'}), 409
    try:
        seq = int(request.headers.get('X-Seq', '0'))
    except ValueError:
        seq = 0
    now = time.time()
    with _push_lock:
        last_session, last_seq, last_time = _push_state.get(name, (None, 0, 0.0))
        if session != last_session:
            if now - last_time < 3:          # another phone is actively using this name
                return jsonify({'error': f'camera name "{name}" is in use by another phone'}), 409
            last_seq = 0                     # phone page reloaded -> sequence restarts
        if seq and seq <= last_seq:
            return jsonify({'ok': True, 'dropped': True, 'motion': cam.motion_detected})
        _push_state[name] = (session, seq, now)
    data = np.frombuffer(request.get_data(), dtype=np.uint8)
    frame = cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None
    if frame is None:
        return jsonify({'error': 'invalid image'}), 400
    cam.push_frame(frame)
    return jsonify({'ok': True, 'cam': name, 'motion': cam.motion_detected})


@flask_app.route('/api/stats')
def api_stats():
    cams = camera_list()
    events = []
    for c in cams:
        events += [dict(e, cam=c.name) for e in list(c.motion_events)[:15]]
    events.sort(key=lambda e: e['time'], reverse=True)
    return jsonify({
        'streaming': streaming_active,
        'cameras': [c.get_stats() for c in cams],
        'events': events[:20],
        'allow_phones': ALLOW_PHONES,
        'server_time': time.time(),
    })


@flask_app.route('/api/control', methods=['POST'])
def api_control():
    body = request.get_json(silent=True) or {}
    if 'streaming' in body:
        start_streaming() if body['streaming'] else stop_streaming()
    targets = camera_list() if body.get('cam') == '*' else [get_camera(body.get('cam'))]
    targets = [c for c in targets if c]
    if body.get('remove'):
        for c in targets:
            if c.dynamic:
                remove_camera(c.name)
        return api_stats()
    for cam in targets:
        if 'motion' in body:
            cam.set_motion_detection(bool(body['motion']))
        if 'faces' in body:
            cam.set_face_detection(bool(body['faces']))
        if 'overlay' in body:
            cam.processing_enabled = bool(body['overlay'])
        if 'sensitivity' in body:
            cam.set_motion_sensitivity(body['sensitivity'])
        if body.get('recalibrate'):
            cam.reset_motion_model()
    return api_stats()


# ---------------------------------------------------------------- server

def _ssl_context():
    """Reuse one self-signed certificate so phones only have to accept it once."""
    if not USE_HTTPS:
        return None
    from werkzeug.serving import make_ssl_devcert
    base = os.path.join(BASE_DIR, "certs", "visage")
    crt, key = base + ".crt", base + ".key"
    if not (os.path.exists(crt) and os.path.exists(key)):
        os.makedirs(os.path.dirname(base), exist_ok=True)
        crt, key = make_ssl_devcert(base, host=get_local_ip())
    return (crt, key)


def start_flask_server():
    global public_url
    ngrok_token = os.getenv("NGROK_AUTHTOKEN")
    if ngrok_token:
        try:
            ngrok.set_auth_token(ngrok_token)
            public_url = ngrok.connect(f"{SCHEME}://localhost:{PORT}").public_url
            print(f"🌍 Public URL: {with_key(public_url)}")
            if not ACCESS_KEY:
                print("⚠️ ACCESS_KEY is not set – anyone with the public URL can watch your cameras!")
        except Exception as e:
            print(f"⚠️ ngrok tunnel failed, continuing on LAN only: {e}")
    try:
        flask_app.run(host='0.0.0.0', port=PORT, debug=False, use_reloader=False, threaded=True,
                      ssl_context=_ssl_context())
    except Exception as e:
        print(f"❌ Flask error: {e}")


def start_streaming():
    global streaming_active
    streaming_active = True


def stop_streaming():
    global streaming_active
    streaming_active = False


def main():
    print("🚀 Starting V.I.S.A.G.E")
    print("=" * 56)
    for name, src in parse_sources(CAMERA_SOURCES):
        try:
            add_camera(name, src)
        except Exception as e:
            print(f"⚠️ Camera '{name}' ({src}) skipped: {e}")
    if not cameras and not ALLOW_PHONES:
        print("⚠️ No cameras available – set CAMERA_SOURCES or ALLOW_PHONES=1")
    start_streaming()

    threading.Thread(target=start_flask_server, daemon=True).start()
    time.sleep(2)

    print("=" * 56)
    print("🎯 SYSTEM READY")
    print(f"📷 Cameras: {', '.join(cameras) or 'none yet'}"
          + (" (+ any phone that opens /phone)" if ALLOW_PHONES else ""))
    print(f"🖥️  Dashboard (this PC): {with_key(f'{SCHEME}://localhost:{PORT}')}")
    print(f"🌐 Dashboard (Wi-Fi):   {with_key(lan_url())}")
    if has_phone_cameras():
        print(f"📱 Phone camera page:   {with_key(lan_url(), '/phone')}")
        print("   Accept the certificate warning once, allow camera, pick a name, tap Start.")
    print("💬 Telegram: send /help to your bot")
    print("=" * 56)

    try:
        bot.run_bot()
    except KeyboardInterrupt:
        pass
    except Exception as e:
        print(f"❌ Bot error: {e}")
    print("🛑 Shutting down V.I.S.A.G.E...")
    stop_streaming()
    for c in camera_list():
        c.stop()


if __name__ == "__main__":
    main()
