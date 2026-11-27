import os
import time
import logging
import threading
from collections import deque
from datetime import datetime

import cv2
import numpy as np

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

_FACE_CASCADE = cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_frontalface_default.xml')


def detect_faces(frame, max_width=480):
    """Return face boxes [(x, y, w, h), ...] in full-frame coordinates.
    Runs on a downscaled grayscale copy, which is several times faster than full resolution."""
    if frame is None:
        return []
    h, w = frame.shape[:2]
    scale = min(1.0, max_width / float(w))
    small = cv2.resize(frame, (int(w * scale), int(h * scale))) if scale < 1.0 else frame
    gray = cv2.equalizeHist(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY))
    faces = _FACE_CASCADE.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=6, minSize=(24, 24))
    return [(int(x / scale), int(y / scale), int(fw / scale), int(fh / scale)) for (x, y, fw, fh) in faces]


class LiveCamera:
    """
    Frame source + motion/face detection.

    camera_index may be:
      an int / numeric string  -> local webcam index
      "phone" / "push"         -> frames pushed from the /phone browser page (push_frame)
      a URL (http://, rtsp://) -> IP camera stream (IP Webcam / DroidCam app, ...)
    """

    # Motion detection tuning
    MOTION_WIDTH = 320          # analysis width (keeps aspect ratio)
    GLOBAL_CHANGE_RATIO = 0.55  # >55% of the image changed at once -> lighting/camera moved, not motion
    WARMUP_CHECKS = 25          # let the background model learn before reporting anything
    CONFIRM_CHECKS = 2          # consecutive positive checks needed to start a motion event
    MOTION_HOLD = 2.0           # seconds the "motion" state is kept after the last positive check

    def __init__(self, camera_index=0, width=1280, height=720, fps=30,
                 enable_logging=True, motion_check_interval=2, name=None, dynamic=False):
        if isinstance(camera_index, str) and camera_index.strip().isdigit():
            camera_index = int(camera_index.strip())
        self.camera_index = camera_index
        self.name = name
        self.dynamic = dynamic          # created on the fly by a phone joining
        self.created_at = time.time()
        self.is_push = isinstance(camera_index, str) and camera_index.lower() in ("phone", "push")
        self.is_url = isinstance(camera_index, str) and not self.is_push
        self.width, self.height, self.fps = width, height, fps
        self.enable_logging = enable_logging
        self.motion_check_interval = max(1, motion_check_interval)

        self.cap = None
        self.frame_lock = threading.Lock()
        self.raw_frame = None
        self.frame_id = 0               # increments on every new frame
        self.last_frame_time = 0.0
        self.is_running = False
        self.processing_enabled = True  # overlay on/off

        # Motion state
        self.motion_detection_enabled = True
        self.motion_sensitivity = 50    # 1..100, higher = smaller movements trigger
        self.motion_detected = False
        self.motion_areas = []          # [(x, y, w, h, area_px)]
        self.motion_level = 0.0         # % of image changing in the last check
        self.last_motion_time = 0.0
        self.motion_event_count = 0
        self.motion_events = deque(maxlen=50)   # {'time', 'level'}
        self._bg = None
        self._checks = 0
        self._positive_streak = 0
        self._kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))

        # Face state
        self.face_detection_enabled = False
        self.faces = []                 # last detected boxes
        self.face_count = 0
        self.face_event_count = 0       # number of times faces appeared
        self.last_face_time = 0.0
        self._last_face_check = 0.0

        # Stats
        self.frame_count = 0
        self.error_count = 0
        self.max_errors = 5
        self.fps_counter = deque(maxlen=30)
        self.start_time = time.time()

        self.capture_thread = None
        self.detection_thread = None
        self.detection_running = False

        self._log(f"🔧 Initializing camera source={camera_index!r}")
        self.reset_motion_model()

        if not self.initialize_camera():
            if not self.is_url:
                self._log("❌ Camera initialization failed", logging.ERROR)
                raise Exception(f"Failed to open camera {camera_index!r}")
            # IP cameras may come online later (phone app not started yet): keep retrying.
            self._log(f"⚠️ {self.source_label()} not reachable yet – will keep retrying", logging.WARNING)

        self.is_running = True
        if not self.is_push:
            self.capture_thread = threading.Thread(target=self._capture_loop, daemon=True)
            self.capture_thread.start()
        self.detection_running = True
        self.detection_thread = threading.Thread(target=self._detection_loop, daemon=True)
        self.detection_thread.start()
        self._log("✅ Camera ready")

    # ------------------------------------------------------------ utils

    def _log(self, msg, level=logging.INFO):
        if self.enable_logging:
            logger.log(level, msg)

    def source_label(self):
        if self.name:
            return self.name.upper()
        if self.is_push:
            return "CAM-PHONE"
        if self.is_url:
            return "CAM-IP"
        return f"CAM-{self.camera_index:02d}"

    def is_opened(self):
        """Camera is 'live' if a frame arrived recently."""
        if self.is_push or self.is_url:
            return (time.time() - self.last_frame_time) < 5
        return bool(self.cap is not None and self.cap.isOpened())

    def get_actual_fps(self):
        if len(self.fps_counter) < 2:
            return 0.0
        if time.time() - self.fps_counter[-1] > 3:   # stream stalled
            return 0.0
        span = self.fps_counter[-1] - self.fps_counter[0]
        return (len(self.fps_counter) - 1) / span if span > 0 else 0.0

    # ------------------------------------------------------------ capture

    def initialize_camera(self):
        if self.is_push:
            self._log("📱 Phone mode – waiting for frames from the /phone page")
            return True
        try:
            if self.cap is not None:
                self.cap.release()
                time.sleep(0.1)
            if self.is_url:
                self.cap = cv2.VideoCapture(self.camera_index)
            else:
                self.cap = None
                for backend in (cv2.CAP_DSHOW, cv2.CAP_MSMF, cv2.CAP_V4L2, cv2.CAP_ANY):
                    cap = cv2.VideoCapture(self.camera_index, backend)
                    if cap.isOpened():
                        self.cap = cap
                        break
                    cap.release()
            if self.cap is None or not self.cap.isOpened():
                return False
            if not self.is_url:
                self.cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
                self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
                self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
                self.cap.set(cv2.CAP_PROP_FPS, self.fps)
            self.cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            for _ in range(10):
                ret, frame = self.cap.read()
                if ret and frame is not None:
                    self._store_frame(frame)
                    self._log(f"✅ Camera connected – {frame.shape[1]}x{frame.shape[0]}")
                    return True
                time.sleep(0.1)
            return False
        except Exception as e:
            self._log(f"❌ Camera initialization error: {e}", logging.ERROR)
            return False

    def reconnect_camera(self):
        if self.is_push:
            return True
        self._log("🔄 Reconnecting camera...")
        return self.initialize_camera()

    def _store_frame(self, frame):
        now = time.time()
        with self.frame_lock:
            self.raw_frame = frame
            self.frame_id += 1
        self.last_frame_time = now
        self.frame_count += 1
        self.fps_counter.append(now)

    def push_frame(self, frame):
        """Feed a frame from an external source (phone browser page)."""
        if frame is not None:
            self._store_frame(frame)

    def _capture_loop(self):
        interval = 1.0 / max(1, self.fps)
        while self.is_running:
            try:
                start = time.time()
                if self.cap is None or not self.cap.isOpened():
                    if not self.reconnect_camera():
                        time.sleep(1)
                    continue
                ret, frame = self.cap.read()
                if not ret or frame is None:
                    self.error_count += 1
                    if self.error_count >= self.max_errors:
                        self.reconnect_camera()
                        self.error_count = 0
                    time.sleep(0.05)
                    continue
                self.error_count = 0
                self._store_frame(frame)
                elapsed = time.time() - start
                if elapsed < interval:
                    time.sleep(interval - elapsed)
            except Exception as e:
                self.error_count += 1
                self._log(f"❌ Capture error: {e}", logging.ERROR)
                time.sleep(0.1)

    # ------------------------------------------------------------ detection

    def reset_motion_model(self):
        self._bg = cv2.createBackgroundSubtractorMOG2(history=300, varThreshold=32, detectShadows=True)
        self._checks = 0
        self._positive_streak = 0
        self.motion_detected = False
        self.motion_areas = []

    def _min_area_ratio(self):
        # sensitivity 100 -> 0.15% of the image, 50 -> ~0.9%, 1 -> ~1.7%
        return 0.0015 + (100 - self.motion_sensitivity) / 100.0 * 0.016

    def _detection_loop(self):
        last_id = 0
        while self.detection_running:
            with self.frame_lock:
                frame, fid = self.raw_frame, self.frame_id
            if frame is None or fid == last_id or fid - last_id < self.motion_check_interval and not self.is_push:
                time.sleep(0.01)
                continue
            last_id = fid
            try:
                if self.motion_detection_enabled:
                    self._check_motion(frame)
                now = time.time()
                if self.face_detection_enabled and now - self._last_face_check > 0.3:
                    self._last_face_check = now
                    self._check_faces(frame)
            except Exception as e:
                self._log(f"⚠️ Detection error: {e}", logging.WARNING)
            time.sleep(0.005)

    def _check_motion(self, frame):
        h, w = frame.shape[:2]
        sw = self.MOTION_WIDTH
        sh = max(1, int(h * sw / w))
        # Colour input matters: on grayscale, MOG2 labels anything darker than the
        # background as "shadow", so a dark-clothed person would be ignored.
        small = cv2.GaussianBlur(cv2.resize(frame, (sw, sh), interpolation=cv2.INTER_AREA), (5, 5), 0)

        if self._bg is None or getattr(self, "_bg_shape", None) != small.shape:
            self.reset_motion_model()       # resolution/orientation changed
            self._bg_shape = small.shape

        mask = self._bg.apply(small)
        self._checks += 1
        # MOG2 marks shadows as 127 – keep only real foreground (255)
        _, mask = cv2.threshold(mask, 200, 255, cv2.THRESH_BINARY)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, self._kernel)
        mask = cv2.dilate(mask, self._kernel, iterations=2)

        frame_area = float(sw * sh)
        changed = cv2.countNonZero(mask) / frame_area
        self.motion_level = round(changed * 100, 2)

        if self._checks < self.WARMUP_CHECKS:
            return
        if changed > self.GLOBAL_CHANGE_RATIO:
            # Whole image changed (lights, auto-exposure, camera moved) – not an intruder.
            self._positive_streak = 0
            return

        min_area = self._min_area_ratio() * frame_area
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        sx, sy = w / float(sw), h / float(sh)
        areas = []
        for c in contours:
            a = cv2.contourArea(c)
            if a >= min_area:
                x, y, bw, bh = cv2.boundingRect(c)
                areas.append((int(x * sx), int(y * sy), int(bw * sx), int(bh * sy), int(a * sx * sy)))

        now = time.time()
        if areas:
            self._positive_streak += 1
            if self._positive_streak >= self.CONFIRM_CHECKS:
                if not self.motion_detected:
                    self.motion_event_count += 1
                    self.motion_events.appendleft({'time': now, 'level': self.motion_level})
                    self._log(f"🚨 Motion event #{self.motion_event_count} ({self.motion_level:.1f}% of image)")
                self.motion_detected = True
                self.motion_areas = areas
                self.last_motion_time = now
        else:
            self._positive_streak = 0
            if self.motion_detected and now - self.last_motion_time > self.MOTION_HOLD:
                self.motion_detected = False
                self.motion_areas = []

    def _check_faces(self, frame):
        faces = detect_faces(frame)
        if faces and self.face_count == 0:
            self.face_event_count += 1
            self.last_face_time = time.time()
        elif faces:
            self.last_face_time = time.time()
        self.faces = faces
        self.face_count = len(faces)

    # ------------------------------------------------------------ controls

    def toggle_motion_detection(self):
        self.motion_detection_enabled = not self.motion_detection_enabled
        self.reset_motion_model()
        return self.motion_detection_enabled

    def set_motion_detection(self, enabled):
        if bool(enabled) != self.motion_detection_enabled:
            self.toggle_motion_detection()
        return self.motion_detection_enabled

    def set_face_detection(self, enabled):
        self.face_detection_enabled = bool(enabled)
        if not enabled:
            self.faces, self.face_count = [], 0
        return self.face_detection_enabled

    def toggle_face_detection(self):
        return self.set_face_detection(not self.face_detection_enabled)

    def toggle_processing(self):
        self.processing_enabled = not self.processing_enabled
        return self.processing_enabled

    def set_motion_sensitivity(self, sensitivity):
        self.motion_sensitivity = max(1, min(100, int(sensitivity)))
        return self.motion_sensitivity

    def is_motion_detected(self):
        return self.motion_detected

    def get_motion_areas(self):
        return list(self.motion_areas)

    # ------------------------------------------------------------ frames

    def get_frame(self):
        """(frame_id, raw frame copy) or (id, None)."""
        with self.frame_lock:
            if self.raw_frame is None:
                return self.frame_id, None
            return self.frame_id, self.raw_frame.copy()

    def get_current_frame(self, security_overlay=True):
        _, frame = self.get_frame()
        if frame is None:
            return None
        if security_overlay and self.processing_enabled:
            return self.add_security_overlay(frame)
        return frame

    def read_raw_frame(self):
        frame = self.get_current_frame(security_overlay=False)
        return frame is not None, frame

    def read_processed_frame(self):
        frame = self.get_current_frame(security_overlay=True)
        return frame is not None, frame

    def read_frame(self, security_overlay=True):
        frame = self.get_current_frame(security_overlay)
        return frame is not None, frame

    def read(self):
        return self.read_frame()

    def get_stats(self):
        return {
            'id': self.name,
            'kind': 'phone' if self.is_push else ('ip' if self.is_url else 'webcam'),
            'dynamic': self.dynamic,
            'source': self.source_label(),
            'camera_open': self.is_opened(),
            'frame_count': self.frame_count,
            'error_count': self.error_count,
            'actual_fps': round(self.get_actual_fps(), 1),
            'target_fps': self.fps,
            'is_running': self.is_running,
            'resolution': (f"{self.raw_frame.shape[1]}x{self.raw_frame.shape[0]}"
                           if self.raw_frame is not None else None),
            'processing_enabled': self.processing_enabled,
            'motion_detection_enabled': self.motion_detection_enabled,
            'motion_detected': self.motion_detected,
            'motion_level': self.motion_level,
            'motion_sensitivity': self.motion_sensitivity,
            'motion_event_count': self.motion_event_count,
            'motion_areas_count': len(self.motion_areas),
            'last_motion_time': self.last_motion_time,
            'calibrating': (self.motion_detection_enabled and self.is_opened()
                            and self._checks < self.WARMUP_CHECKS),
            'face_detection_enabled': self.face_detection_enabled,
            'face_count': self.face_count,
            'face_event_count': self.face_event_count,
            'last_face_time': self.last_face_time,
            'uptime': time.time() - self.start_time,
        }

    def record_clip(self, duration=5.0, record_fps=None, out_dir="."):
        """Record an MP4 clip of the overlaid stream. Returns the file path or None."""
        if record_fps is None:
            actual = self.get_actual_fps()
            record_fps = max(5, min(int(actual) if actual else self.fps, 30))
        first = self.get_current_frame()
        if first is None:
            return None
        h, w = first.shape[:2]
        path = os.path.join(out_dir, f'visage_clip_{int(time.time())}.mp4')
        out = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*'mp4v'), record_fps, (w, h))
        try:
            interval = 1.0 / record_fps
            end = time.time() + duration
            written = 0
            while time.time() < end:
                t = time.time()
                frame = self.get_current_frame()
                if frame is not None:
                    if frame.shape[:2] != (h, w):      # phone rotated mid-clip
                        frame = cv2.resize(frame, (w, h))
                    out.write(frame)
                    written += 1
                time.sleep(max(0.0, interval - (time.time() - t)))
        finally:
            out.release()
        if written == 0:
            os.remove(path)
            return None
        self._log(f"✅ Clip recorded: {path} ({written} frames)")
        return path

    # ------------------------------------------------------------ overlay

    def add_security_overlay(self, frame):
        h, w = frame.shape[:2]
        s = max(0.5, w / 1280.0)            # scale text with resolution
        font = cv2.FONT_HERSHEY_DUPLEX
        th = int(34 * s)

        bar = frame.copy()
        cv2.rectangle(bar, (0, 0), (w, th), (0, 0, 0), -1)
        cv2.rectangle(bar, (0, h - th), (w, h), (0, 0, 0), -1)
        frame = cv2.addWeighted(bar, 0.45, frame, 0.55, 0)

        alert = self.motion_detected
        green, red, white = (90, 220, 120), (60, 60, 255), (235, 235, 235)
        y_top, y_bot = int(23 * s), h - int(11 * s)

        cv2.putText(frame, self.source_label(), (int(10 * s), y_top), font, 0.6 * s, green, 1, cv2.LINE_AA)
        if int(time.time() * 2) % 2 == 0:
            cv2.circle(frame, (int(140 * s), int(17 * s)), int(6 * s), red, -1, cv2.LINE_AA)
        cv2.putText(frame, "REC", (int(152 * s), y_top), font, 0.55 * s, red, 1, cv2.LINE_AA)

        if self.motion_detection_enabled:
            text = "MOTION" if alert else "ARMED"
            color = red if alert else green
            (tw, _), _ = cv2.getTextSize(text, font, 0.6 * s, 1)
            cv2.putText(frame, text, ((w - tw) // 2, y_top), font, 0.6 * s, color, 1, cv2.LINE_AA)

        res = f"{w}x{h}"
        (tw, _), _ = cv2.getTextSize(res, font, 0.5 * s, 1)
        cv2.putText(frame, res, (w - tw - int(10 * s), y_top), font, 0.5 * s, white, 1, cv2.LINE_AA)

        fresh = alert and time.time() - self.last_motion_time < 0.6   # don't draw stale boxes
        for (x, y, bw, bh, _) in self.motion_areas if fresh else []:
            cv2.rectangle(frame, (x, y), (x + bw, y + bh), red, max(1, int(2 * s)))

        for (x, y, fw, fh) in self.faces if self.face_detection_enabled else []:
            cv2.rectangle(frame, (x, y), (x + fw, y + fh), (255, 200, 60), max(1, int(2 * s)))
            cv2.putText(frame, "FACE", (x, max(th + 12, y - 6)), font, 0.5 * s, (255, 200, 60), 1, cv2.LINE_AA)

        cv2.putText(frame, datetime.now().strftime("%d/%m/%Y %H:%M:%S"), (int(10 * s), y_bot),
                    font, 0.6 * s, green, 1, cv2.LINE_AA)
        fps_txt = f"{self.get_actual_fps():4.1f} FPS"
        (tw, _), _ = cv2.getTextSize(fps_txt, font, 0.45 * s, 1)
        cv2.putText(frame, fps_txt, (w - tw - int(10 * s), y_bot), font, 0.45 * s, white, 1, cv2.LINE_AA)

        c = red if alert else green
        b, t, m = int(22 * s), max(1, int(2 * s)), th + int(6 * s)
        for (px, py, dx, dy) in ((6, m, 1, 1), (w - 6, m, -1, 1), (6, h - m, 1, -1), (w - 6, h - m, -1, -1)):
            cv2.line(frame, (px, py), (px + dx * b, py), c, t)
            cv2.line(frame, (px, py), (px, py + dy * b), c, t)
        return frame

    # ------------------------------------------------------------ lifecycle

    def stop(self):
        self.is_running = False
        self.detection_running = False
        for t in (self.capture_thread, self.detection_thread):
            if t and t.is_alive():
                t.join(timeout=1.0)
        if self.cap is not None and self.cap.isOpened():
            self.cap.release()
        self._log("✅ Camera stopped")

    def __del__(self):
        try:
            self.stop()
        except Exception:
            pass


Camera = LiveCamera
