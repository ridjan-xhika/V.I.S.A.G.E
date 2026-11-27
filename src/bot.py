import os
import io
import sys
import time
import asyncio
import tempfile
from functools import wraps

import cv2
from dotenv import load_dotenv
from telegram import Update, BotCommand, InputMediaPhoto
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters
from telegram.constants import ChatAction

# Add parent directory to path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from src.camera import detect_faces
except ImportError:
    from camera import detect_faces

# main.py registers itself as "main" before importing this module, so this
# gives us the live module (shared state), not a fresh copy.
try:
    import main
except ImportError:
    print("⚠️  Warning: main module not available")
    main = None

load_dotenv()
TOKEN = os.getenv("TOKEN") or os.getenv("BOT_TOKEN")
ADMIN_IDS = {
    int(x) for x in os.getenv("ADMIN_CHAT_ID", "").replace(" ", "").split(",") if x.lstrip("-").isdigit()
}
ALERT_COOLDOWN = float(os.getenv("ALERT_COOLDOWN", "30"))   # seconds between alerts, per camera
START_TIME = time.time()

alerts_enabled = os.getenv("MOTION_ALERTS", "1") == "1"


# ---------------------------------------------------------------- helpers

def restricted(func):
    """Only allow chats listed in ADMIN_CHAT_ID. This bot exposes cameras, so it must not be public."""
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.effective_chat.id if update.effective_chat else None
        if chat_id in ADMIN_IDS:
            return await func(update, context)
        if update.message:
            if not ADMIN_IDS:
                await update.message.reply_text(
                    "🔒 This bot is locked.\n"
                    f"Your chat ID is: `{chat_id}`\n\n"
                    "Put it in the .env file as `ADMIN_CHAT_ID=...` and restart V.I.S.A.G.E.",
                    parse_mode="Markdown")
            else:
                await update.message.reply_text("⛔ Not authorized.")
        print(f"🔒 Rejected command from chat {chat_id}")
    return wrapper


def all_cams():
    return main.camera_list() if main else []


def live_cams():
    return [c for c in all_cams() if c.is_opened()]


def split_args(args):
    """Return (number or None, camera or None, error message or None) from command args."""
    number, cam, err = None, None, None
    for a in args or []:
        if a.isdigit():
            number = int(a)
        else:
            cam = main.get_camera(a)
            if cam is None:
                names = ", ".join(c.name for c in all_cams()) or "none"
                err = f"❓ No camera called '{a}'. Cameras: {names}"
    return number, cam, err


def targets(cam):
    """The named camera, or every camera."""
    return [cam] if cam else all_cams()


def fmt_duration(seconds):
    seconds = int(seconds)
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    return (f"{d}d " if d else "") + f"{h:02d}:{m:02d}:{s:02d}"


def fmt_clock(t):
    return time.strftime('%H:%M:%S', time.localtime(t)) if t else "never"


def encode_jpeg(frame, quality=88):
    ok, buffer = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
    return buffer.tobytes() if ok else None


def cam_line(c):
    s = c.get_stats()
    state = f"🟢 {s['actual_fps']:.0f} fps" if s['camera_open'] else ("⚪ waiting" if c.is_push else "🔴 no signal")
    flags = ("🚨" if s['motion_detection_enabled'] else "") + ("👤" if s['face_detection_enabled'] else "")
    return f"• {c.name} ({s['kind']}) – {state} {flags}  events: {s['motion_event_count']}"


NO_CAMS = "📷 No cameras yet. Open the phone page on a phone (/live shows the link)."


# ---------------------------------------------------------------- commands

@restricted
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "🤖 Welcome to V.I.S.A.G.E!\n"
        "Visual Intelligent Surveillance And Guardian Engine\n\n"
        f"📷 Cameras: {len(all_cams())} ({len(live_cams())} live) – /cams\n"
        f"🚨 Motion alerts: {'ON' if alerts_enabled else 'OFF'} (/alerts to toggle)\n"
        "Use /help to see all commands."
    )


@restricted
async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "🎮 Commands  ([cam] = camera name, optional – default is all cameras)\n\n"
        "📷 Cameras\n"
        "/phone – link to add a phone as a camera\n"
        "/cams – list cameras and their status\n"
        "/snapshot [cam] – photo (all live cameras if no name)\n"
        "/snapshot_raw [cam] – photo without overlay\n"
        "/video [sec] [cam] – record a clip (default 5s, max 30)\n\n"
        "🚨 Detection\n"
        "/alerts – toggle motion alerts to this chat\n"
        "/motion [cam] – toggle motion detection\n"
        "/toggle_faces [cam] – toggle face detection\n"
        "/face_stats – face detection stats\n\n"
        "🎥 Stream\n"
        "/live – dashboard and phone links\n"
        "/start_stream · /stop_stream\n\n"
        "⚙️ System\n"
        "/status – system status\n"
        "/performance – FPS per camera\n"
        "/toggle_processing [cam] – overlay on/off\n"
        "/help – this message"
    )


@restricted
async def cams(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cs = all_cams()
    if not cs:
        await update.message.reply_text(NO_CAMS)
        return
    await update.message.reply_text("📷 Cameras\n\n" + "\n".join(cam_line(c) for c in cs))


@restricted
async def live(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    lan = main.lan_url()
    lines = [
        f"🎥 Stream: {'✅ active' if main.streaming_active else '⏸ paused (/start_stream)'}",
        f"📷 Cameras live: {len(live_cams())}/{len(all_cams())}", "",
        f"🖥 Dashboard (same Wi-Fi): {main.with_key(lan)}",
        f"🌍 Public: {main.with_key(main.public_url)}" if main.public_url
        else "🌍 Public: off (set NGROK_AUTHTOKEN to enable)",
    ]
    if main.has_phone_cameras():
        lines.append(f"📱 Add a phone camera: {main.with_key(lan, '/phone')}")
    await update.message.reply_text("\n".join(lines), disable_web_page_preview=True)


@restricted
async def phone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    url = main.with_key(main.lan_url(), "/phone")
    await update.message.reply_text(
        "📱 Add this phone as a camera\n\n"
        f"1. Tap: {url}\n"
        "   (phone must be on the same Wi-Fi as the PC)\n"
        "2. If it says 'connection not private': Advanced → Proceed\n"
        "3. Type a camera name, tap ▶ Start, allow the camera\n"
        "4. Keep the page open with the screen on\n\n"
        "If the page doesn't open, open it in Chrome/Safari directly instead of Telegram's built-in browser.",
        disable_web_page_preview=True)


async def unknown(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if chat_id in ADMIN_IDS and update.message:
        await update.message.reply_text("❓ Unknown command. Send /help for the list.")


@restricted
async def start_stream(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if main.streaming_active:
        await update.message.reply_text("✅ Stream is already active. /live for links.")
        return
    main.start_streaming()
    await update.message.reply_text("✅ Stream started. /live for links.")


@restricted
async def stop_stream(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not main.streaming_active:
        await update.message.reply_text("📴 Stream is not active.")
        return
    main.stop_streaming()
    await update.message.reply_text("⏸ Stream paused (detection and alerts keep running). /start_stream to resume.")


async def _toggle(update, context, label, getter, setter):
    _, cam, err = split_args(context.args)
    if err:
        await update.message.reply_text(err)
        return
    cs = targets(cam)
    if not cs:
        await update.message.reply_text(NO_CAMS)
        return
    new = not all(getter(c) for c in cs)       # if any is off, turn all on; else turn all off
    for c in cs:
        setter(c, new)
    scope = cam.name if cam else f"all {len(cs)} cameras"
    await update.message.reply_text(f"{label}: {'✅ Enabled' if new else '❌ Disabled'} ({scope})")


@restricted
async def toggle_motion(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _toggle(update, context, "🚨 Motion detection",
                  lambda c: c.motion_detection_enabled, lambda c, v: c.set_motion_detection(v))


@restricted
async def toggle_faces(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _toggle(update, context, "👤 Face detection",
                  lambda c: c.face_detection_enabled, lambda c, v: c.set_face_detection(v))


@restricted
async def toggle_processing(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _toggle(update, context, "🎨 Overlay",
                  lambda c: c.processing_enabled, lambda c, v: setattr(c, "processing_enabled", v))


@restricted
async def toggle_alerts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global alerts_enabled
    alerts_enabled = not alerts_enabled
    await update.message.reply_text(f"🔔 Motion alerts: {'✅ ON' if alerts_enabled else '🔕 OFF'}")


@restricted
async def face_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cs = all_cams()
    if not cs:
        await update.message.reply_text(NO_CAMS)
        return
    lines = ["👤 Face Detection", ""]
    for c in cs:
        state = "✅" if c.face_detection_enabled else "❌"
        lines.append(f"• {c.name} {state} – now: {c.face_count}, appeared: {c.face_event_count}x, "
                     f"last: {fmt_clock(c.last_face_time)}")
    await update.message.reply_text("\n".join(lines))


@restricted
async def performance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cs = all_cams()
    if not cs:
        await update.message.reply_text(NO_CAMS)
        return
    lines = ["📊 Performance", ""]
    for c in cs:
        s = c.get_stats()
        lines.append(f"• {c.name}: {s['actual_fps']:.1f} fps, {s['resolution'] or '–'}, "
                     f"{s['frame_count']:,} frames, {s['error_count']} errors")
    await update.message.reply_text("\n".join(lines))


@restricted
async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cs = all_cams()
    last = max((c.last_motion_time for c in cs), default=0)
    lines = [
        "🤖 V.I.S.A.G.E Status", "",
        f"🎥 Stream: {'✅ Active' if main.streaming_active else '⏸ Paused'}",
        f"🔔 Alerts: {'ON' if alerts_enabled else 'OFF'}  (last motion: {fmt_clock(last)})",
        f"⏰ Uptime: {fmt_duration(time.time() - START_TIME)}", "",
        f"📷 Cameras ({len(live_cams())}/{len(cs)} live):",
    ]
    lines += [cam_line(c) for c in cs] or ["  none yet – open the phone page on a phone"]
    await update.message.reply_text("\n".join(lines))


async def _send_snapshots(update: Update, context, raw: bool) -> None:
    _, cam, err = split_args(context.args)
    if err:
        await update.message.reply_text(err)
        return
    cs = [cam] if cam else live_cams()
    if not cs:
        await update.message.reply_text("❌ No live cameras right now." if all_cams() else NO_CAMS)
        return
    await update.message.reply_chat_action(ChatAction.UPLOAD_PHOTO)
    photos = []
    for c in cs:
        ok, frame = c.read_raw_frame() if raw else c.read_processed_frame()
        if not ok:
            continue
        caption = f"📸 {c.name}"
        if not raw:
            faces = await asyncio.to_thread(detect_faces, frame)
            for (x, y, w, h) in faces:
                cv2.rectangle(frame, (x, y), (x + w, y + h), (255, 200, 60), 2)
            if faces:
                caption += f" – {len(faces)} face(s)"
        data = encode_jpeg(frame)
        if data:
            photos.append((data, caption))
    if not photos:
        await update.message.reply_text("❌ No frame yet – is the camera streaming?")
    elif len(photos) == 1:
        await update.message.reply_photo(photo=photos[0][0], caption=photos[0][1])
    else:
        for i in range(0, len(photos), 10):          # Telegram albums hold up to 10 photos
            await update.message.reply_media_group(
                [InputMediaPhoto(media=d, caption=c) for d, c in photos[i:i + 10]])


@restricted
async def snapshot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_snapshots(update, context, raw=False)


@restricted
async def snapshot_raw(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_snapshots(update, context, raw=True)


@restricted
async def record_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    duration, cam, err = split_args(context.args)
    if err:
        await update.message.reply_text(err)
        return
    duration = min(max(duration or 5, 1), 30)
    if cam is None:
        lc = live_cams()
        if not lc:
            await update.message.reply_text("❌ No live cameras right now." if all_cams() else NO_CAMS)
            return
        cam = lc[0]
    status_msg = await update.message.reply_text(f"🎥 Recording {duration}s from {cam.name}…")
    await update.message.reply_chat_action(ChatAction.RECORD_VIDEO)
    path = await asyncio.to_thread(cam.record_clip, duration, None, tempfile.gettempdir())
    if not path:
        await status_msg.edit_text(f"❌ Recording failed – no frames from {cam.name}.")
        return
    try:
        await update.message.reply_chat_action(ChatAction.UPLOAD_VIDEO)
        with open(path, "rb") as f:
            await update.message.reply_video(video=f, caption=f"🎥 {cam.name} – {duration}s", supports_streaming=True)
        await status_msg.delete()
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


# ---------------------------------------------------------------- motion alerts

async def motion_watcher(app: Application) -> None:
    """Background task: one photo alert per new motion event, per camera (with a cooldown)."""
    seen = {}         # camera name -> motion_event_count already handled
    last_alert = {}   # camera name -> time of last alert
    while True:
        await asyncio.sleep(0.5)
        for c in all_cams():
            try:
                count = c.motion_event_count
                if c.name not in seen:
                    seen[c.name] = count
                    continue
                new_event = count > seen[c.name]
                seen[c.name] = count
                if not (new_event and alerts_enabled and ADMIN_IDS and c.motion_detection_enabled):
                    continue
                if time.time() - last_alert.get(c.name, 0) < ALERT_COOLDOWN:
                    continue
                ok, frame = c.read_processed_frame()
                payload = encode_jpeg(frame) if ok else None
                if payload is None:
                    continue
                last_alert[c.name] = time.time()
                for chat_id in ADMIN_IDS:
                    await app.bot.send_photo(
                        chat_id=chat_id, photo=payload,
                        caption=f"🚨 Motion on {c.name} – {time.strftime('%H:%M:%S')}\n"
                                f"/video 10 {c.name} · /alerts to mute")
                print(f"🚨 Motion alert sent for {c.name}")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"⚠️ Motion alert error ({c.name}): {e}")


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands([
        BotCommand("phone", "Link to add a phone camera"),
        BotCommand("cams", "List cameras"),
        BotCommand("snapshot", "Photo from all / one camera"),
        BotCommand("video", "Record a clip: /video 10 [cam]"),
        BotCommand("live", "Dashboard links"),
        BotCommand("status", "System status"),
        BotCommand("alerts", "Toggle motion alerts"),
        BotCommand("motion", "Toggle motion detection"),
        BotCommand("toggle_faces", "Toggle face detection"),
        BotCommand("help", "All commands"),
    ])
    app.bot_data["motion_task"] = asyncio.get_running_loop().create_task(motion_watcher(app))
    for chat_id in ADMIN_IDS:
        try:
            await app.bot.send_message(
                chat_id, f"🟢 V.I.S.A.G.E is online – {len(all_cams())} camera(s) configured. /cams")
        except Exception as e:
            print(f"⚠️ Could not message admin {chat_id}: {e}")


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    print(f"Exception while handling an update: {context.error}")
    if isinstance(update, Update) and update.message:
        await update.message.reply_text("⚠️ Something went wrong. Try again or use /help.")


def run_bot():
    """Main function to run the Telegram bot"""
    if not TOKEN:
        raise ValueError("TOKEN is not set in the .env file (get one from @BotFather)")
    print("🤖 Starting V.I.S.A.G.E Telegram Bot...")
    if not ADMIN_IDS:
        print("⚠️ ADMIN_CHAT_ID not set – bot is locked. Message it and it will reply with your chat ID.")

    application = Application.builder().token(TOKEN).post_init(post_init).build()
    handlers = {
        "start": start, "help": help_command, "cams": cams, "cameras": cams, "live": live, "phone": phone,
        "start_stream": start_stream, "stop_stream": stop_stream,
        "toggle_faces": toggle_faces, "toggle_processing": toggle_processing,
        "motion": toggle_motion, "alerts": toggle_alerts,
        "face_stats": face_stats, "performance": performance, "status": status,
        "snapshot": snapshot, "snapshot_raw": snapshot_raw,
        "video": record_video, "video_raw": record_video,
    }
    for name, fn in handlers.items():
        application.add_handler(CommandHandler(name, fn))
    application.add_handler(MessageHandler(filters.COMMAND, unknown))
    application.add_error_handler(error_handler)

    print("✅ Bot running – send /start to it on Telegram")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    print("Run `python main.py` instead – the bot needs the cameras from main.py.")
