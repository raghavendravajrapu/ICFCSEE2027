"""IC-FCSEE 2027 – Digital Photo Experience Booth (Flask Backend)."""

import atexit
import base64
import binascii
import hmac
import io
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from functools import wraps
from urllib.parse import urlparse

from flask import (
    Flask,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from PIL import Image, ImageOps
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash
from werkzeug.utils import secure_filename

import database

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", "").strip() or BASE_DIR
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
FRAMES_DIR = os.path.join(BASE_DIR, "static", "frames")
IMAGES_DIR = os.path.join(BASE_DIR, "static", "images")
UPLOADS_DIR = os.path.join(DATA_DIR, "uploads")
INCOMING_DIR = os.path.join(UPLOADS_DIR, "incoming")

ALLOWED_FRAME_EXTENSIONS = {".png"}
ALLOWED_INCOMING_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_GENERATED_PHOTO_BYTES = 16 * 1024 * 1024  # 16 MB per PNG
MAX_BATCH_FRAMES = 12

for folder in (FRAMES_DIR, IMAGES_DIR, UPLOADS_DIR, INCOMING_DIR, database.DB_DIR):
    os.makedirs(folder, exist_ok=True)


def get_incoming_dir():
    """Return configured camera_watch_folder if valid, else default uploads/incoming."""
    custom = (load_config().get("camera_watch_folder") or "").strip()
    if custom and os.path.isdir(custom):
        return custom
    os.makedirs(INCOMING_DIR, exist_ok=True)
    return INCOMING_DIR


def load_config():
    """Load configuration from config.json."""
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(config):
    """Persist configuration back to config.json cleanly."""
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
        f.write("\n")


def ensure_secret_key():
    """Resolve Flask secret key from env var or persist one in config.json."""
    env_key = os.environ.get("FLASK_SECRET_KEY", "").strip()
    if env_key:
        return env_key
    config = load_config()
    if not config.get("secret_key"):
        config["secret_key"] = secrets.token_hex(32)
        save_config(config)
    return config["secret_key"]


app = Flask(__name__)
# Trust X-Forwarded-Proto and X-Forwarded-Host behind cloud proxies (Render, Railway, etc.)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024  # 64 MB ceiling for multi-frame batches
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.secret_key = ensure_secret_key()

# Initialize SQLite schema and apply safe migrations automatically
database.init_db()


def get_lan_ip():
    """
    Detect this machine's best offline-reachable local Wi-Fi / Hotspot IPv4 address.
    Works even with NO internet connection and skips VirtualBox (192.168.56.x) adapters.
    """
    candidates = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if (
                ip
                and not ip.startswith(("127.", "169.254.", "192.168.56."))
                and ip not in candidates
            ):
                candidates.append(ip)
    except OSError:
        pass

    # Prefer Windows Mobile Hotspot IP when active (works completely offline!)
    if "192.168.137.1" in candidates:
        return "192.168.137.1"

    # Try routing table primary IP (sends zero packets)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith(("127.", "169.254.", "192.168.56.")):
            return ip
    except OSError:
        pass
    finally:
        sock.close()

    return candidates[0] if candidates else None


def is_localhost_url(url_str):
    """Check whether a URL points to localhost / loopback."""
    try:
        host = (urlparse(url_str).hostname or "").lower()
    except ValueError:
        return True
    return host in ("localhost", "127.0.0.1", "0.0.0.0", "::1")


# Auto-managed public HTTPS tunnel state (used when no permanent public_url is configured)
AUTO_TUNNEL_URL = ""
_TUNNEL_PROC = None
_TUNNEL_STOP = threading.Event()
_TUNNEL_LOCK = threading.Lock()


def find_cloudflared():
    """Locate cloudflared binary on PATH or standard Windows install directories."""
    found = shutil.which("cloudflared")
    if found:
        return found
    for candidate in (
        r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
        r"C:\Program Files\cloudflared\cloudflared.exe",
    ):
        if os.path.isfile(candidate):
            return candidate
    return None


def _set_auto_tunnel_url(url):
    global AUTO_TUNNEL_URL
    with _TUNNEL_LOCK:
        AUTO_TUNNEL_URL = url.rstrip("/")


def _terminate_tunnel_proc():
    global _TUNNEL_PROC
    with _TUNNEL_LOCK:
        proc = _TUNNEL_PROC
        _TUNNEL_PROC = None
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def _shutdown_tunnel():
    _TUNNEL_STOP.set()
    _terminate_tunnel_proc()


atexit.register(_shutdown_tunnel)


def _run_tunnel_cmd(cmd, url_pattern, label, startup_timeout=18):
    """
    Launch a tunnel subprocess and read stdout/stderr until url_pattern matches.
    Returns (True) if it connected and ran until exit, or (False) if it failed to obtain a URL.
    """
    global _TUNNEL_PROC
    pattern = re.compile(url_pattern, re.IGNORECASE)
    matched_url = None
    deadline = time.time() + startup_timeout
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )
    except OSError:
        return False

    with _TUNNEL_LOCK:
        _TUNNEL_PROC = proc

    def reader():
        nonlocal matched_url
        if not proc.stdout:
            return
        for line in proc.stdout:
            if not matched_url:
                m = pattern.search(line)
                if m:
                    matched_url = m.group(0).rstrip("/")
                    _set_auto_tunnel_url(matched_url)
                    print(f"[Auto-QR Tunnel] {label} LIVE: {matched_url}")
            if _TUNNEL_STOP.is_set():
                break

    t = threading.Thread(target=reader, daemon=True)
    t.start()

    while not matched_url and not _TUNNEL_STOP.is_set():
        if proc.poll() is not None:
            break
        if time.time() > deadline:
            break
        time.sleep(0.25)

    if not matched_url:
        _terminate_tunnel_proc()
        return False

    # Stay alive while the tunnel stays connected
    while proc.poll() is None and not _TUNNEL_STOP.is_set():
        time.sleep(1.0)

    _set_auto_tunnel_url("")
    _terminate_tunnel_proc()
    return True


def _auto_tunnel_worker(port):
    """Try Cloudflare first; automatically fall back to Serveo SSH if Cloudflare is blocked."""
    cf_bin = find_cloudflared()
    ssh_bin = shutil.which("ssh") or (
        r"C:\Windows\System32\OpenSSH\ssh.exe"
        if os.path.isfile(r"C:\Windows\System32\OpenSSH\ssh.exe")
        else None
    )

    while not _TUNNEL_STOP.is_set():
        connected = False

        # 1. Try Cloudflare quick tunnel first
        if cf_bin and not _TUNNEL_STOP.is_set():
            connected = _run_tunnel_cmd(
                [cf_bin, "tunnel", "--url", f"http://127.0.0.1:{port}"],
                r"https://(?!api\.|www\.)[a-z0-9-]+\.trycloudflare\.com",
                "Cloudflare",
                startup_timeout=15,
            )

        # 2. Automatic fallback to localhost.run SSH tunnel (no warning page on mobile browsers!)
        if not connected and ssh_bin and not _TUNNEL_STOP.is_set():
            connected = _run_tunnel_cmd(
                [
                    ssh_bin,
                    "-T",
                    "-o", "StrictHostKeyChecking=accept-new",
                    "-o", "ServerAliveInterval=30",
                    "-o", "ExitOnForwardFailure=yes",
                    "-R", f"80:127.0.0.1:{port}",
                    "nokey@localhost.run",
                ],
                r"https://(?!admin\.|www\.)[a-z0-9.-]+\.lhr\.life",
                "localhost.run",
                startup_timeout=20,
            )

        if not _TUNNEL_STOP.is_set():
            time.sleep(5)


def start_auto_tunnel_if_needed(port):
    """Offline-first by default: only start an external tunnel if AUTO_TUNNEL=true is explicitly set."""
    if os.environ.get("AUTO_TUNNEL", "false").lower() not in ("true", "1", "yes"):
        return
    if os.environ.get("PUBLIC_URL", "").strip():
        return
    if (load_config().get("public_url") or "").strip():
        return
    thread = threading.Thread(target=_auto_tunnel_worker, args=(port,), daemon=True)
    thread.start()


def get_public_base_url():
    """
    Determine the base URL embedded inside QR codes so mobile phones can open them.
    Priority:
      1. PUBLIC_URL environment variable (deployed HTTPS domain)
      2. config.json -> "public_url" (only if explicitly set to a permanent domain)
      3. AUTO_TUNNEL_URL (automatically managed HTTPS tunnel started by app.py!)
      4. If request came from localhost / 127.0.0.1, substitute this PC's Wi-Fi LAN IP
      5. Current request URL root
    """
    env_url = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")
    if env_url:
        return env_url, "env"

    config_url = (load_config().get("public_url") or "").strip().rstrip("/")
    if config_url:
        return config_url, "config"

    with _TUNNEL_LOCK:
        tunnel_url = AUTO_TUNNEL_URL
    if tunnel_url:
        return tunnel_url, "auto_tunnel"

    req_root = request.url_root.rstrip("/")
    if is_localhost_url(req_root):
        lan_ip = get_lan_ip()
        if lan_ip:
            parsed = urlparse(req_root)
            port = parsed.port or 5000
            scheme = parsed.scheme or "http"
            return f"{scheme}://{lan_ip}:{port}", "lan_auto"
    return req_root, "request"


def normalize_whatsapp_number(raw, default_country_code="91"):
    """
    Normalize a phone number to international E.164 digits (no '+' or spaces).
    Returns normalized digits string, or raises ValueError if invalid.
    """
    text = str(raw or "").strip()
    if not text:
        raise ValueError("Please enter a WhatsApp number.")
    has_plus = text.startswith("+")
    digits = re.sub(r"\D+", "", text)
    if digits.startswith("00"):
        digits = digits[2:]
        has_plus = True
    cc = re.sub(r"\D+", "", str(default_country_code or "91")) or "91"

    # Strip leading single trunk zero on 11-digit local numbers like 09876543210
    if not has_plus and len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]

    if not has_plus and len(digits) == 10:
        digits = cc + digits

    if len(digits) < 10 or len(digits) > 15:
        raise ValueError("Please enter a valid WhatsApp number (e.g., 9876543210 or +91 9876543210).")
    return digits


def format_whatsapp_display(digits):
    """Format digits nicely for UI display (e.g., +91 98765 43210)."""
    d = re.sub(r"\D+", "", str(digits or ""))
    if not d:
        return ""
    if d.startswith("91") and len(d) == 12:
        return f"+91 {d[2:7]} {d[7:]}"
    return f"+{d}"


def get_whatsapp_config():
    """Load WhatsApp Cloud API settings (env vars take priority over config.json)."""
    cfg = load_config().get("whatsapp") or {}
    env_phone_id = (os.environ.get("WHATSAPP_PHONE_NUMBER_ID") or "").strip()
    env_token = (os.environ.get("WHATSAPP_ACCESS_TOKEN") or "").strip()
    env_cc = (os.environ.get("WHATSAPP_DEFAULT_COUNTRY_CODE") or "").strip()
    env_ver = (os.environ.get("WHATSAPP_API_VERSION") or "").strip()
    env_tpl = (os.environ.get("WHATSAPP_TEMPLATE_NAME") or "").strip()
    env_tpl_lang = (os.environ.get("WHATSAPP_TEMPLATE_LANGUAGE") or "").strip()

    phone_number_id = env_phone_id or str(cfg.get("phone_number_id") or "").strip()
    access_token = env_token or str(cfg.get("access_token") or "").strip()
    country_code = re.sub(r"\D+", "", env_cc or str(cfg.get("default_country_code") or "91")) or "91"
    api_version = env_ver or str(cfg.get("api_version") or "v21.0").strip() or "v21.0"
    template_name = env_tpl or str(cfg.get("template_name") or "").strip()
    template_language = env_tpl_lang or str(cfg.get("template_language") or "en_US").strip() or "en_US"
    send_mode = str(cfg.get("default_send_mode") or "image").strip().lower()
    if send_mode not in ("image", "document"):
        send_mode = "image"

    return {
        "phone_number_id": phone_number_id,
        "access_token": access_token,
        "default_country_code": country_code,
        "api_version": api_version,
        "template_name": template_name,
        "template_language": template_language,
        "default_send_mode": send_mode,
        "api_configured": bool(phone_number_id and access_token),
        "env_locked": bool(env_phone_id or env_token),
    }


def build_whatsapp_share_url(to_digits, participant_name, download_url, count=1, conference=None):
    """Build a wa.me link with a clean, encoding-safe pre-filled message and download link."""
    conf = conference or load_config()["conference"]
    if count > 1:
        msg = (
            f"Hello {participant_name}!\n\n"
            f"Thank you for participating in *{conf['event']}* organised by *{conf['college']}*.\n"
            f"Download your *{count} high-clarity framed photos* here:\n{download_url}\n\n"
            f"_{conf['caption']}_"
        )
    else:
        msg = (
            f"Hello {participant_name}!\n\n"
            f"Thank you for participating in *{conf['event']}* organised by *{conf['college']}*.\n"
            f"Download your *high-clarity framed photo* here:\n{download_url}\n\n"
            f"_{conf['caption']}_"
        )
    encoded = urllib.parse.quote(msg, safe="")
    return f"https://wa.me/{to_digits}?text={encoded}"


def prepare_whatsapp_media(file_path, mode="image"):
    """
    Prepare high-clarity image bytes for WhatsApp Cloud API.
    - For 'document': sends the exact lossless original PNG bytes (up to 100 MB supported).
    - For 'image': WhatsApp enforces a 5 MB limit; sends exact PNG if <= 4.8 MB,
      otherwise converts cleanly to high-clarity JPEG (quality=95, subsampling=0).
    Returns (raw_bytes, mime_type, ext).
    """
    with open(file_path, "rb") as f:
        png_bytes = f.read()

    max_image_bytes = int(4.8 * 1024 * 1024)
    if mode == "document" or len(png_bytes) <= max_image_bytes:
        return png_bytes, "image/png", ".png"

    with Image.open(io.BytesIO(png_bytes)) as img:
        rgb = img.convert("RGB")
        for quality, max_side in ((95, 2400), (92, 2048), (88, 1600)):
            work = rgb.copy()
            if max(work.size) > max_side:
                work.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            work.save(buf, format="JPEG", quality=quality, subsampling=0, optimize=True)
            data = buf.getvalue()
            if len(data) <= max_image_bytes:
                return data, "image/jpeg", ".jpg"
    return data, "image/jpeg", ".jpg"


def _encode_multipart_form(fields, file_field_name, filename, file_bytes, mime_type):
    boundary = f"----ICFCSEEBooth{uuid.uuid4().hex}"
    body = bytearray()
    for name, value in fields.items():
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        body.extend(f"{value}\r\n".encode("utf-8"))

    body.extend(f"--{boundary}\r\n".encode("utf-8"))
    body.extend(
        f'Content-Disposition: form-data; name="{file_field_name}"; filename="{filename}"\r\n'.encode("utf-8")
    )
    body.extend(f"Content-Type: {mime_type}\r\n\r\n".encode("utf-8"))
    body.extend(file_bytes)
    body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode("utf-8"))
    return bytes(body), f"multipart/form-data; boundary={boundary}"


def send_whatsapp_media_cloud_api(
    to_digits,
    file_path,
    friendly_name,
    caption,
    mode="image",
    wa_cfg=None,
    participant_name="",
    frame_name="",
):
    """
    Upload a photo to Meta WhatsApp Cloud API and deliver it directly to to_digits.
    If template_name is configured, sends a WhatsApp Template message with the uploaded
    IMAGE (or DOCUMENT) in the header so FIRST-TIME recipients receive the photo immediately
    even outside Meta's 24-hour customer service window.
    """
    cfg = wa_cfg or get_whatsapp_config()
    if not cfg["api_configured"]:
        return False, {"error": "WhatsApp Cloud API credentials are not configured yet."}

    raw_bytes, mime_type, ext = prepare_whatsapp_media(file_path, mode=mode)
    if not friendly_name.lower().endswith(ext):
        base_name = os.path.splitext(friendly_name)[0]
        friendly_name = base_name + ext

    base_graph = f"https://graph.facebook.com/{cfg['api_version']}/{cfg['phone_number_id']}"
    auth_header = f"Bearer {cfg['access_token']}"

    # 1. Upload media to Meta
    try:
        mp_body, mp_ct = _encode_multipart_form(
            {"messaging_product": "whatsapp", "type": mime_type},
            "file",
            friendly_name,
            raw_bytes,
            mime_type,
        )
        media_req = urllib.request.Request(
            f"{base_graph}/media",
            data=mp_body,
            headers={"Authorization": auth_header, "Content-Type": mp_ct},
            method="POST",
        )
        with urllib.request.urlopen(media_req, timeout=45) as resp:
            media_data = json.loads(resp.read().decode("utf-8"))
        media_id = media_data.get("id")
        if not media_id:
            return False, {"error": "WhatsApp did not return a media ID."}
    except urllib.error.HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace")
        try:
            err_msg = json.loads(err_text).get("error", {}).get("message", err_text)
        except ValueError:
            err_msg = err_text
        return False, {"error": f"Media upload failed: {err_msg}"}
    except Exception as exc:
        return False, {"error": f"Media upload error: {exc}"}

    # 2. Send template (for first-time outbound chats) OR direct image/document message
    template_name = (cfg.get("template_name") or "").strip()
    if template_name:
        header_param = (
            {"type": "document", "document": {"id": media_id, "filename": friendly_name}}
            if mode == "document"
            else {"type": "image", "image": {"id": media_id}}
        )
        components = [{"type": "header", "parameters": [header_param]}]
        if participant_name or frame_name:
            components.append(
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": participant_name or "Participant"},
                        {"type": "text", "text": frame_name or "IC-FCSEE 2027"},
                    ],
                }
            )
        msg_payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_digits,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": cfg.get("template_language") or "en_US"},
                "components": components,
            },
        }
    elif mode == "document":
        msg_payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_digits,
            "type": "document",
            "document": {
                "id": media_id,
                "caption": caption,
                "filename": friendly_name,
            },
        }
    else:
        msg_payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_digits,
            "type": "image",
            "image": {
                "id": media_id,
                "caption": caption,
            },
        }

    try:
        send_req = urllib.request.Request(
            f"{base_graph}/messages",
            data=json.dumps(msg_payload).encode("utf-8"),
            headers={"Authorization": auth_header, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(send_req, timeout=30) as resp:
            send_data = json.loads(resp.read().decode("utf-8"))
        message_id = ((send_data.get("messages") or [{}])[0]).get("id", "")
        return True, {"message_id": message_id, "media_id": media_id, "mime_type": mime_type}
    except urllib.error.HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace")
        try:
            err_msg = json.loads(err_text).get("error", {}).get("message", err_text)
        except ValueError:
            err_msg = err_text
        return False, {"error": f"WhatsApp send failed: {err_msg}"}
    except Exception as exc:
        return False, {"error": f"WhatsApp send error: {exc}"}


def deliver_photos_via_whatsapp(photo_rows, to_digits, mode="image"):
    """Attempt to deliver one or more saved photo records via WhatsApp Cloud API."""
    cfg = load_config()
    conf = cfg["conference"]
    wa_cfg = get_whatsapp_config()

    if not wa_cfg["api_configured"]:
        return {
            "status": "manual_required",
            "sent_count": 0,
            "total_count": len(photo_rows),
            "results": [],
            "error": "",
        }

    results = []
    sent_count = 0
    for row in photo_rows:
        file_path = os.path.join(UPLOADS_DIR, row["filename"])
        friendly = safe_download_filename(row["participant_name"], row.get("frame_name", ""))
        caption = (
            f"🎉 {row['participant_name']} — {row.get('frame_name', conf['event'])}\n"
            f"{conf['caption']} | {conf['college']}"
        )
        ok, info = send_whatsapp_media_cloud_api(
            to_digits=to_digits,
            file_path=file_path,
            friendly_name=friendly,
            caption=caption,
            mode=mode,
            wa_cfg=wa_cfg,
            participant_name=row["participant_name"],
            frame_name=row.get("frame_name", conf["event"]),
        )
        if ok:
            sent_count += 1
        results.append(
            {
                "photo_id": row["id"],
                "frame_name": row.get("frame_name", ""),
                "ok": ok,
                **info,
            }
        )

    if sent_count == len(photo_rows):
        status = "sent"
        err = ""
    elif sent_count > 0:
        status = "partial"
        err = next((r.get("error", "") for r in results if not r["ok"]), "")
    else:
        status = "failed"
        err = results[0].get("error", "Could not send via WhatsApp Cloud API.") if results else "No photos to send."

    return {
        "status": status,
        "sent_count": sent_count,
        "total_count": len(photo_rows),
        "results": results,
        "error": err,
    }


def verify_admin_password(candidate):
    """Verify admin password against ADMIN_PASSWORD env var or config.json."""
    if not candidate:
        return False
    env_pw = (os.environ.get("ADMIN_PASSWORD") or "").strip()
    stored = env_pw if env_pw else str(load_config().get("admin_password", "")).strip()
    if not stored:
        return False
    if stored.startswith(("pbkdf2:", "scrypt:")):
        return check_password_hash(stored, candidate)
    return hmac.compare_digest(stored.encode("utf-8"), candidate.encode("utf-8"))


def admin_required(view_func):
    """Decorator protecting admin API endpoints."""
    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if not session.get("is_admin"):
            return jsonify({"error": "Authentication required."}), 401
        return view_func(*args, **kwargs)
    return wrapped


def find_frame(config, frame_id):
    """Find a frame dict by ID in config."""
    for frame in config.get("frames", []):
        if frame.get("id") == frame_id:
            return frame
    return None


def safe_download_filename(participant_name, frame_name=""):
    """Build a friendly ASCII PNG filename for download."""
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", participant_name.strip()).strip("-") or "Participant"
    if frame_name:
        f_clean = re.sub(r"[^A-Za-z0-9]+", "-", frame_name.strip()).strip("-")
        if f_clean:
            return f"IC-FCSEE-2027-{cleaned[:28]}-{f_clean[:20]}.png"
    return f"IC-FCSEE-2027-{cleaned[:40]}.png"


def make_frame_id(name):
    """Generate a URL-safe unique frame ID from a display name."""
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:32] or "frame"
    return f"{slug}_{secrets.token_hex(3)}"


def parse_int(value, default, minimum=0, maximum=10000):
    try:
        parsed = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def parse_color(value, default="#FFD166"):
    val = (value or "").strip()
    if re.fullmatch(r"#[0-9A-Fa-f]{6}", val):
        return val.upper()
    return default


def decode_and_validate_png(image_data):
    """Decode a base64 PNG data URL and validate magic bytes and size."""
    if not image_data.startswith("data:image/png;base64,"):
        raise ValueError("Invalid image format. Expected a PNG image.")
    encoded = image_data.split(",", 1)[1]
    try:
        raw_bytes = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Corrupted image data received.") from exc
    if len(raw_bytes) > MAX_GENERATED_PHOTO_BYTES:
        raise ValueError("Generated image exceeds the 16 MB size limit.")
    if not raw_bytes.startswith(PNG_SIGNATURE):
        raise ValueError("Uploaded bytes are not a valid PNG file.")
    return raw_bytes


def validate_and_save_frame_png(file_storage, filename):
    """Validate an uploaded file is a genuine PNG, save it, and return (width, height)."""
    if not file_storage or not file_storage.filename:
        raise ValueError("Please choose a PNG frame image file.")
    ext = os.path.splitext(file_storage.filename)[1].lower()
    if ext not in ALLOWED_FRAME_EXTENSIONS:
        raise ValueError("Only PNG files (.png) are supported for frames.")

    raw = file_storage.read()
    if not raw.startswith(PNG_SIGNATURE):
        raise ValueError("The uploaded file is not a valid PNG image.")

    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.load()
            width, height = img.size
            if width < 200 or height < 200:
                raise ValueError("Frame dimensions must be at least 200 x 200 pixels.")
            if width > 5000 or height > 5000:
                raise ValueError("Frame dimensions must not exceed 5000 x 5000 pixels.")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Could not read PNG image: {exc}") from exc

    out_path = os.path.join(FRAMES_DIR, filename)
    with open(out_path, "wb") as f:
        f.write(raw)
    return width, height


def remove_file_if_exists(directory, filename):
    """Delete a file safely inside the specified directory."""
    if not filename:
        return
    safe = secure_filename(os.path.basename(filename))
    target = os.path.abspath(os.path.join(directory, safe))
    base = os.path.abspath(directory)
    if target.startswith(base + os.sep) and os.path.isfile(target):
        os.remove(target)


def frame_public_dict(frame):
    """Return frame config enriched with cache-busted static URL."""
    data = dict(frame)
    frame_path = os.path.join(FRAMES_DIR, frame["filename"])
    ver = int(os.path.getmtime(frame_path)) if os.path.isfile(frame_path) else 1
    data["url"] = url_for("static", filename=f"frames/{frame['filename']}", v=ver)
    return data


def asset_version(rel_path):
    full = os.path.join(BASE_DIR, "static", rel_path)
    return int(os.path.getmtime(full)) if os.path.isfile(full) else 1


def enrich_photo_dict(photo, base_url):
    data = dict(photo)
    data["image_url"] = url_for("serve_upload", filename=photo["filename"])
    data["download_file_url"] = url_for("download_photo_file", photo_id=photo["id"])
    data["download_url"] = f"{base_url}{url_for('download_page', photo_id=photo['id'])}"
    data["download_page_url"] = url_for("download_page", photo_id=photo["id"])
    return data


# ---------------------------------------------------------------------------
# Template Context Globals
# ---------------------------------------------------------------------------

@app.context_processor
def inject_brand_assets():
    return {
        "logo_v": asset_version("images/college_logo.png"),
        "emblem_v": asset_version("images/college_emblem.png"),
        "css_v": asset_version("style.css"),
        "js_v": asset_version("script.js"),
    }


# ---------------------------------------------------------------------------
# Public Pages
# ---------------------------------------------------------------------------

@app.route("/healthz")
def healthz():
    """Lightweight health check endpoint for cloud hosts (Render/Railway)."""
    return jsonify({"status": "ok"}), 200


@app.route("/")
def index():
    config = load_config()
    stats = database.get_stats()
    return render_template("index.html", conference=config["conference"], total_photos=stats["total_generated"])


@app.route("/booth")
def booth():
    config = load_config()
    active_frames = [frame_public_dict(f) for f in config.get("frames", []) if f.get("active", True)]
    base_url, url_source = get_public_base_url()
    wa_cfg = get_whatsapp_config()
    return render_template(
        "booth.html",
        conference=config["conference"],
        frames=active_frames,
        public_url=base_url,
        url_source=url_source,
        is_localhost=is_localhost_url(base_url),
        incoming_folder=get_incoming_dir(),
        whatsapp_api_configured=wa_cfg["api_configured"],
        whatsapp_default_cc=wa_cfg["default_country_code"],
        whatsapp_default_mode=wa_cfg["default_send_mode"],
    )


@app.route("/incoming/<filename>")
def serve_incoming(filename):
    safe = secure_filename(filename)
    ext = os.path.splitext(safe)[1].lower()
    if safe != filename or ext not in ALLOWED_INCOMING_EXTENSIONS:
        abort(404)
    return send_from_directory(get_incoming_dir(), safe)


@app.route("/api/incoming")
def api_list_incoming():
    """List newest-first photos from the phone upload / camera watch folder."""
    folder = get_incoming_dir()
    items = []
    try:
        entries = list(os.scandir(folder))
    except OSError:
        entries = []

    for entry in entries:
        if not entry.is_file():
            continue
        ext = os.path.splitext(entry.name)[1].lower()
        if ext not in ALLOWED_INCOMING_EXTENSIONS:
            continue
        # Only expose files that satisfy secure_filename so serving URL is always valid
        safe = secure_filename(entry.name)
        if safe != entry.name:
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        items.append(
            {
                "filename": entry.name,
                "url": url_for("serve_incoming", filename=entry.name, t=int(st.st_mtime)),
                "mtime": st.st_mtime,
                "size_kb": max(1, round(st.st_size / 1024)),
            }
        )

    items.sort(key=lambda x: x["mtime"], reverse=True)
    return jsonify({"photos": items[:60], "folder": folder})


@app.route("/api/incoming/upload", methods=["POST"])
def api_upload_incoming():
    """Receive 1 or more photos captured on a phone or external camera."""
    files = request.files.getlist("photos")
    if not files:
        single = request.files.get("photo")
        if single:
            files = [single]
    if not files:
        return jsonify({"error": "Please select or capture at least one photo."}), 400

    folder = get_incoming_dir()
    os.makedirs(folder, exist_ok=True)
    saved = []

    for f in files[:20]:
        if not f or not f.filename:
            continue
        try:
            with Image.open(f.stream) as img:
                # Fix EXIF orientation so vertical phone photos display upright
                img = ImageOps.exif_transpose(img)
                fmt = (img.format or "JPEG").upper()
                # Convert to RGB JPEG for compact, fast transfer while keeping high quality
                if fmt == "PNG" and img.mode in ("RGBA", "LA", "P"):
                    out_ext = ".png"
                    out_name = f"cam_{uuid.uuid4().hex[:12]}{out_ext}"
                    out_path = os.path.join(folder, out_name)
                    img.save(out_path, format="PNG")
                else:
                    if img.mode != "RGB":
                        img = img.convert("RGB")
                    # Limit gigantic 50MP shots gently to max 2400px on long side so Canvas stays snappy
                    max_side = 2400
                    if max(img.size) > max_side:
                        img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                    out_ext = ".jpg"
                    out_name = f"cam_{uuid.uuid4().hex[:12]}{out_ext}"
                    out_path = os.path.join(folder, out_name)
                    img.save(out_path, format="JPEG", quality=92)
            saved.append(
                {
                    "filename": out_name,
                    "url": url_for("serve_incoming", filename=out_name),
                }
            )
        except Exception as exc:
            return jsonify({"error": f"Could not process '{f.filename}': {exc}"}), 400

    if not saved:
        return jsonify({"error": "No valid image files were uploaded."}), 400
    return jsonify({"saved": saved, "count": len(saved)}), 201


@app.route("/api/incoming/<filename>", methods=["DELETE"])
def api_delete_incoming(filename):
    safe = secure_filename(filename)
    ext = os.path.splitext(safe)[1].lower()
    if safe != filename or ext not in ALLOWED_INCOMING_EXTENSIONS:
        return jsonify({"error": "Invalid filename."}), 400
    folder = get_incoming_dir()
    target = os.path.abspath(os.path.join(folder, safe))
    base = os.path.abspath(folder)
    if not target.startswith(base + os.sep) or not os.path.isfile(target):
        return jsonify({"error": "Photo not found."}), 404
    os.remove(target)
    return jsonify({"deleted": True, "filename": safe})


@app.route("/gallery")
def gallery():
    if not session.get("is_admin"):
        return redirect(url_for("admin", next="/gallery"))
    config = load_config()
    base_url, url_source = get_public_base_url()
    frames = [frame_public_dict(f) for f in config.get("frames", [])]
    photos = [enrich_photo_dict(p, base_url) for p in database.get_all_photos()]
    wa_cfg = get_whatsapp_config()
    return render_template(
        "gallery.html",
        conference=config["conference"],
        photos=photos,
        frames=frames,
        public_url=base_url,
        url_source=url_source,
        is_localhost=is_localhost_url(base_url),
        whatsapp_api_configured=wa_cfg["api_configured"],
        whatsapp_default_cc=wa_cfg["default_country_code"],
    )


@app.route("/download/<photo_id>")
def download_page(photo_id):
    if not re.fullmatch(r"[a-f0-9]{16,32}", photo_id):
        abort(404)
    photo = database.get_photo_by_id(photo_id)
    if not photo:
        abort(404)
    file_path = os.path.join(UPLOADS_DIR, photo["filename"])
    if not os.path.isfile(file_path):
        abort(404)
    config = load_config()
    base_url, _ = get_public_base_url()
    enriched = enrich_photo_dict(photo, base_url)
    og_image_url = f"{base_url}{enriched['image_url']}"
    og_page_url = f"{base_url}{url_for('download_page', photo_id=photo['id'])}"
    return render_template(
        "download.html",
        conference=config["conference"],
        is_batch=False,
        batch_id=photo["id"],
        participant_name=photo["participant_name"],
        photos=[enriched],
        created_at=photo["created_at"],
        og_image_url=og_image_url,
        og_page_url=og_page_url,
    )


@app.route("/download/batch/<batch_id>")
def download_batch_page(batch_id):
    if not re.fullmatch(r"[a-f0-9]{16,32}", batch_id):
        abort(404)
    rows = database.get_photos_by_batch(batch_id)
    valid_rows = [r for r in rows if os.path.isfile(os.path.join(UPLOADS_DIR, r["filename"]))]
    if not valid_rows:
        abort(404)
    config = load_config()
    base_url, _ = get_public_base_url()
    enriched = [enrich_photo_dict(p, base_url) for p in valid_rows]
    og_image_url = f"{base_url}{enriched[0]['image_url']}"
    og_page_url = f"{base_url}{url_for('download_batch_page', batch_id=batch_id)}"
    return render_template(
        "download.html",
        conference=config["conference"],
        is_batch=len(enriched) > 1,
        batch_id=batch_id,
        participant_name=enriched[0]["participant_name"],
        photos=enriched,
        created_at=enriched[0]["created_at"],
        og_image_url=og_image_url,
        og_page_url=og_page_url,
    )


@app.route("/uploads/<filename>")
def serve_upload(filename):
    safe = secure_filename(filename)
    if safe != filename or not safe.lower().endswith(".png"):
        abort(404)
    return send_from_directory(UPLOADS_DIR, safe, mimetype="image/png")


@app.route("/api/download-file/<photo_id>")
def download_photo_file(photo_id):
    if not re.fullmatch(r"[a-f0-9]{16,32}", photo_id):
        abort(404)
    photo = database.get_photo_by_id(photo_id)
    if not photo:
        abort(404)
    return send_from_directory(
        UPLOADS_DIR,
        photo["filename"],
        mimetype="image/png",
        as_attachment=True,
        download_name=safe_download_filename(photo["participant_name"], photo.get("frame_name", "")),
    )


# ---------------------------------------------------------------------------
# Public APIs
# ---------------------------------------------------------------------------

@app.route("/api/frames")
def api_frames():
    config = load_config()
    active_frames = [frame_public_dict(f) for f in config.get("frames", []) if f.get("active", True)]
    return jsonify({"frames": active_frames})


@app.route("/api/gallery")
@admin_required
def api_gallery():
    query = request.args.get("q", "").strip()
    frame_id = request.args.get("frame_id", "").strip()
    base_url, url_source = get_public_base_url()
    photos = [
        enrich_photo_dict(p, base_url)
        for p in database.get_all_photos(search_query=query, frame_id=frame_id)
    ]
    return jsonify({"photos": photos, "url_source": url_source, "public_url": base_url})


@app.route("/api/generate", methods=["POST"])
def api_generate():
    """Single-frame generation endpoint (kept for compatibility)."""
    payload = request.get_json(silent=True) or {}
    frame_id = str(payload.get("frame_id", "")).strip()
    image_data = str(payload.get("image_data", "")).strip()
    batch_payload = {
        "participant_name": payload.get("participant_name", ""),
        "whatsapp_number": payload.get("whatsapp_number", ""),
        "send_format": payload.get("send_format", "image"),
        "archive_consent": payload.get("archive_consent", True),
        "items": [{"frame_id": frame_id, "image_data": image_data}],
    }
    return _process_generate_batch(batch_payload, single_response=True)


@app.route("/api/generate-batch", methods=["POST"])
def api_generate_batch():
    """Multi-frame generation endpoint — saves high-clarity PNGs and sends via WhatsApp."""
    payload = request.get_json(silent=True) or {}
    return _process_generate_batch(payload, single_response=False)


def _process_generate_batch(payload, single_response=False):
    participant_name = str(payload.get("participant_name", "")).strip()
    raw_whatsapp = str(payload.get("whatsapp_number", "")).strip()
    send_format = str(payload.get("send_format") or "image").strip().lower()
    if send_format not in ("image", "document"):
        send_format = "image"
    items = payload.get("items") or []
    archive_consent = bool(payload.get("archive_consent", True))

    if not participant_name:
        return jsonify({"error": "Please enter your full name."}), 400
    if len(participant_name) > 80:
        return jsonify({"error": "Name must be 80 characters or fewer."}), 400

    wa_cfg = get_whatsapp_config()
    normalized_wa = ""
    if raw_whatsapp:
        try:
            normalized_wa = normalize_whatsapp_number(raw_whatsapp, wa_cfg["default_country_code"])
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    if not isinstance(items, list) or not items:
        return jsonify({"error": "Please select at least one frame."}), 400
    if len(items) > MAX_BATCH_FRAMES:
        return jsonify({"error": f"You can generate up to {MAX_BATCH_FRAMES} frames at once."}), 400

    config = load_config()
    decoded_items = []
    for item in items:
        frame_id = str((item or {}).get("frame_id", "")).strip()
        image_data = str((item or {}).get("image_data", "")).strip()
        frame = find_frame(config, frame_id)
        if not frame or not frame.get("active", True):
            return jsonify({"error": f"Selected frame '{frame_id}' is unavailable."}), 400
        try:
            raw_bytes = decode_and_validate_png(image_data)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        decoded_items.append((frame, raw_bytes))

    batch_id = uuid.uuid4().hex
    base_url, url_source = get_public_base_url()
    saved_photos = []
    saved_rows = []

    for frame, raw_bytes in decoded_items:
        photo_id = uuid.uuid4().hex
        filename = f"{photo_id}.png"
        out_path = os.path.join(UPLOADS_DIR, filename)
        with open(out_path, "wb") as f:
            f.write(raw_bytes)

        created_at = database.save_photo(
            photo_id=photo_id,
            participant_name=participant_name,
            filename=filename,
            frame_id=frame["id"],
            frame_name=frame["name"],
            archive_consent=archive_consent,
            batch_id=batch_id,
            whatsapp_number=normalized_wa,
        )
        row = {
            "id": photo_id,
            "batch_id": batch_id,
            "filename": filename,
            "participant_name": participant_name,
            "frame_id": frame["id"],
            "frame_name": frame["name"],
            "created_at": created_at,
            "archive_consent": archive_consent,
            "whatsapp_number": normalized_wa,
        }
        saved_rows.append(row)
        saved_photos.append(
            {
                **row,
                "download_url": f"{base_url}{url_for('download_page', photo_id=photo_id)}",
                "image_url": url_for("serve_upload", filename=filename),
                "download_file_url": url_for("download_photo_file", photo_id=photo_id),
                "is_localhost": is_localhost_url(base_url),
                "url_source": url_source,
            }
        )

    if len(saved_photos) == 1:
        primary_download_url = saved_photos[0]["download_url"]
    else:
        primary_download_url = f"{base_url}{url_for('download_batch_page', batch_id=batch_id)}"

    whatsapp_delivery = {
        "status": "skipped",
        "sent_count": 0,
        "total_count": len(saved_rows),
        "results": [],
        "error": "",
    }
    wa_share_url = ""
    if normalized_wa:
        wa_share_url = build_whatsapp_share_url(
            normalized_wa,
            participant_name,
            primary_download_url,
            count=len(saved_photos),
            conference=config["conference"],
        )
        whatsapp_delivery = deliver_photos_via_whatsapp(saved_rows, normalized_wa, mode=send_format)
        for p in saved_photos:
            p["whatsapp_share_url"] = build_whatsapp_share_url(
                normalized_wa,
                participant_name,
                p["download_url"],
                count=1,
                conference=config["conference"],
            )

    if single_response:
        single_out = dict(saved_photos[0])
        single_out["whatsapp_delivery"] = whatsapp_delivery
        single_out["whatsapp_display"] = format_whatsapp_display(normalized_wa)
        single_out["whatsapp_share_url"] = wa_share_url
        return jsonify(single_out)

    return jsonify(
        {
            "batch_id": batch_id,
            "participant_name": participant_name,
            "whatsapp_number": normalized_wa,
            "whatsapp_display": format_whatsapp_display(normalized_wa),
            "whatsapp_api_configured": wa_cfg["api_configured"],
            "whatsapp_delivery": whatsapp_delivery,
            "whatsapp_share_url": wa_share_url,
            "send_format": send_format,
            "count": len(saved_photos),
            "photos": saved_photos,
            "download_url": primary_download_url,
            "qr_url": primary_download_url,
            "gallery_url": url_for("gallery"),
            "is_localhost": is_localhost_url(base_url),
            "url_source": url_source,
            "public_url": base_url,
        }
    )


@app.route("/api/whatsapp/send", methods=["POST"])
def api_whatsapp_send():
    """Send or resend an existing photo or batch to a WhatsApp number."""
    payload = request.get_json(silent=True) or {}
    photo_id = str(payload.get("photo_id") or "").strip()
    batch_id = str(payload.get("batch_id") or "").strip()
    raw_whatsapp = str(payload.get("whatsapp_number") or "").strip()
    send_format = str(payload.get("send_format") or "image").strip().lower()
    if send_format not in ("image", "document"):
        send_format = "image"

    wa_cfg = get_whatsapp_config()
    try:
        to_digits = normalize_whatsapp_number(raw_whatsapp, wa_cfg["default_country_code"])
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    rows = []
    if photo_id:
        row = database.get_photo_by_id(photo_id)
        if row and os.path.isfile(os.path.join(UPLOADS_DIR, row["filename"])):
            rows = [row]
            database.update_photo_whatsapp(photo_id, to_digits)
    elif batch_id:
        rows = [
            r for r in database.get_photos_by_batch(batch_id)
            if os.path.isfile(os.path.join(UPLOADS_DIR, r["filename"]))
        ]
        if rows:
            database.update_batch_whatsapp(batch_id, to_digits)
    else:
        return jsonify({"error": "Missing photo or batch ID."}), 400

    if not rows:
        return jsonify({"error": "Photo(s) not found."}), 404

    base_url, _ = get_public_base_url()
    if len(rows) == 1:
        download_url = f"{base_url}{url_for('download_page', photo_id=rows[0]['id'])}"
    else:
        download_url = f"{base_url}{url_for('download_batch_page', batch_id=batch_id or rows[0]['batch_id'])}"

    config = load_config()
    delivery = deliver_photos_via_whatsapp(rows, to_digits, mode=send_format)
    share_url = build_whatsapp_share_url(
        to_digits,
        rows[0]["participant_name"],
        download_url,
        count=len(rows),
        conference=config["conference"],
    )

    return jsonify(
        {
            "whatsapp_number": to_digits,
            "whatsapp_display": format_whatsapp_display(to_digits),
            "whatsapp_api_configured": wa_cfg["api_configured"],
            "whatsapp_delivery": delivery,
            "whatsapp_share_url": share_url,
            "download_url": download_url,
        }
    )


@app.route("/api/delete-own/<photo_id>", methods=["POST"])
def api_delete_own(photo_id):
    """Allow a participant with their private download link to delete their own photograph."""
    if not re.fullmatch(r"[a-f0-9]{16,32}", photo_id):
        return jsonify({"error": "Photo not found."}), 404
    deleted = database.delete_photo(photo_id)
    if not deleted:
        return jsonify({"error": "Photo not found or already deleted."}), 404
    remove_file_if_exists(UPLOADS_DIR, deleted["filename"])
    return jsonify({"deleted": True})


@app.route("/api/delete-batch/<batch_id>", methods=["POST"])
def api_delete_batch(batch_id):
    """Allow a participant with their batch download link to delete all photos in that batch."""
    if not re.fullmatch(r"[a-f0-9]{16,32}", batch_id):
        return jsonify({"error": "Batch not found."}), 404
    deleted_rows = database.delete_batch(batch_id)
    if not deleted_rows:
        return jsonify({"error": "Photos not found or already deleted."}), 404
    for row in deleted_rows:
        remove_file_if_exists(UPLOADS_DIR, row["filename"])
    return jsonify({"deleted": True, "count": len(deleted_rows)})


# ---------------------------------------------------------------------------
# Admin Dashboard & APIs
# ---------------------------------------------------------------------------

@app.route("/admin")
def admin():
    config = load_config()
    base_url, url_source = get_public_base_url()
    wa_cfg = get_whatsapp_config()
    next_url = request.args.get("next", "").strip()
    if next_url not in ("/gallery", "/admin"):
        next_url = "/admin"
    return render_template(
        "admin.html",
        conference=config["conference"],
        is_admin=bool(session.get("is_admin")),
        public_url=config.get("public_url", ""),
        env_public_url=bool(os.environ.get("PUBLIC_URL", "").strip()),
        resolved_public_url=base_url,
        url_source=url_source,
        lan_ip=get_lan_ip(),
        wa_cfg=wa_cfg,
        next_url=next_url,
    )


@app.route("/admin/login", methods=["POST"])
def admin_login():
    password = (request.form.get("password") or "").strip()
    next_url = (request.form.get("next") or "").strip()
    if next_url not in ("/gallery", "/admin"):
        next_url = "/admin"
    if verify_admin_password(password):
        session["is_admin"] = True
        return redirect(next_url)
    config = load_config()
    base_url, url_source = get_public_base_url()
    wa_cfg = get_whatsapp_config()
    return render_template(
        "admin.html",
        conference=config["conference"],
        is_admin=False,
        login_error="Incorrect password. Please try again.",
        public_url=config.get("public_url", ""),
        env_public_url=bool(os.environ.get("PUBLIC_URL", "").strip()),
        resolved_public_url=base_url,
        url_source=url_source,
        lan_ip=get_lan_ip(),
        wa_cfg=wa_cfg,
        next_url=next_url,
    ), 401


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    session.clear()
    return redirect(url_for("admin"))


@app.route("/api/admin/stats")
@admin_required
def api_admin_stats():
    stats = database.get_stats()
    config = load_config()
    frames = config.get("frames", [])
    base_url, url_source = get_public_base_url()
    stats["total_frames"] = len(frames)
    stats["active_frames"] = sum(1 for f in frames if f.get("active", True))
    stats["public_url"] = config.get("public_url", "")
    stats["resolved_public_url"] = base_url
    stats["url_source"] = url_source
    return jsonify(stats)


@app.route("/api/admin/photos")
@admin_required
def api_admin_photos():
    query = request.args.get("q", "").strip()
    base_url, _ = get_public_base_url()
    photos = [enrich_photo_dict(p, base_url) for p in database.get_all_photos(search_query=query)]
    return jsonify({"photos": photos})


@app.route("/api/admin/photos/<photo_id>", methods=["DELETE"])
@admin_required
def api_admin_delete_photo(photo_id):
    deleted = database.delete_photo(photo_id)
    if not deleted:
        return jsonify({"error": "Photo not found."}), 404
    remove_file_if_exists(UPLOADS_DIR, deleted["filename"])
    return jsonify({"deleted": True, "id": photo_id})


@app.route("/api/admin/frames")
@admin_required
def api_admin_frames():
    config = load_config()
    return jsonify({"frames": [frame_public_dict(f) for f in config.get("frames", [])]})


@app.route("/api/admin/frames/upload", methods=["POST"])
@admin_required
def api_admin_upload_frame():
    name = (request.form.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Please enter a frame name."}), 400
    if len(name) > 60:
        return jsonify({"error": "Frame name must be 60 characters or fewer."}), 400

    file_storage = request.files.get("frame_file")
    frame_id = make_frame_id(name)
    filename = f"{frame_id}.png"

    try:
        width, height = validate_and_save_frame_png(file_storage, filename)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    default_px = int(width * 0.08)
    default_py = int(height * 0.16)
    default_pw = int(width * 0.84)
    default_ph = int(height * 0.62)

    layer_order = request.form.get("layer_order", "frame_on_top")
    if layer_order not in ("frame_on_top", "photo_on_top"):
        layer_order = "frame_on_top"

    align = request.form.get("name_align", "center")
    if align not in ("left", "center", "right"):
        align = "center"

    new_frame = {
        "id": frame_id,
        "name": name,
        "filename": filename,
        "active": True,
        "layer_order": layer_order,
        "canvas_width": width,
        "canvas_height": height,
        "photo_area": {
            "x": parse_int(request.form.get("photo_x"), default_px, 0, width),
            "y": parse_int(request.form.get("photo_y"), default_py, 0, height),
            "width": parse_int(request.form.get("photo_width"), default_pw, 50, width),
            "height": parse_int(request.form.get("photo_height"), default_ph, 50, height),
            "border_radius": parse_int(request.form.get("border_radius"), 24, 0, 500),
        },
        "name_area": {
            "x": parse_int(request.form.get("name_x"), width // 2, 0, width),
            "y": parse_int(request.form.get("name_y"), int(height * 0.86), 0, height),
            "font_size": parse_int(request.form.get("font_size"), max(24, width // 25), 12, 200),
            "font_weight": "700",
            "font_family": "'Inter', 'Segoe UI', Arial, sans-serif",
            "color": parse_color(request.form.get("name_color"), "#FFD166"),
            "align": align,
            "max_width": parse_int(request.form.get("name_max_width"), int(width * 0.8), 100, width),
        },
    }

    config = load_config()
    config.setdefault("frames", []).append(new_frame)
    save_config(config)

    return jsonify({"frame": frame_public_dict(new_frame)}), 201


@app.route("/api/admin/frames/<frame_id>/replace", methods=["POST"])
@admin_required
def api_admin_replace_frame(frame_id):
    config = load_config()
    frame = find_frame(config, frame_id)
    if not frame:
        return jsonify({"error": "Frame not found."}), 404

    old_filename = frame["filename"]
    file_storage = request.files.get("frame_file")

    if file_storage and file_storage.filename:
        new_filename = f"{frame_id}_{secrets.token_hex(2)}.png"
        try:
            width, height = validate_and_save_frame_png(file_storage, new_filename)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        frame["filename"] = new_filename
        frame["canvas_width"] = width
        frame["canvas_height"] = height
        if old_filename != new_filename:
            remove_file_if_exists(FRAMES_DIR, old_filename)
    else:
        width = frame["canvas_width"]
        height = frame["canvas_height"]

    name = (request.form.get("name") or "").strip()
    if name:
        frame["name"] = name[:60]

    layer_order = request.form.get("layer_order")
    if layer_order in ("frame_on_top", "photo_on_top"):
        frame["layer_order"] = layer_order

    pa = frame["photo_area"]
    pa["x"] = parse_int(request.form.get("photo_x"), pa["x"], 0, width)
    pa["y"] = parse_int(request.form.get("photo_y"), pa["y"], 0, height)
    pa["width"] = parse_int(request.form.get("photo_width"), pa["width"], 50, width)
    pa["height"] = parse_int(request.form.get("photo_height"), pa["height"], 50, height)
    pa["border_radius"] = parse_int(request.form.get("border_radius"), pa.get("border_radius", 0), 0, 500)

    na = frame["name_area"]
    na["x"] = parse_int(request.form.get("name_x"), na["x"], 0, width)
    na["y"] = parse_int(request.form.get("name_y"), na["y"], 0, height)
    na["font_size"] = parse_int(request.form.get("font_size"), na.get("font_size", 46), 12, 200)
    na["color"] = parse_color(request.form.get("name_color"), na.get("color", "#FFD166"))
    na["max_width"] = parse_int(request.form.get("name_max_width"), na.get("max_width", int(width * 0.8)), 100, width)
    align = request.form.get("name_align")
    if align in ("left", "center", "right"):
        na["align"] = align

    save_config(config)
    return jsonify({"frame": frame_public_dict(frame)})


@app.route("/api/admin/frames/<frame_id>/toggle", methods=["POST"])
@admin_required
def api_admin_toggle_frame(frame_id):
    config = load_config()
    frame = find_frame(config, frame_id)
    if not frame:
        return jsonify({"error": "Frame not found."}), 404
    frame["active"] = not bool(frame.get("active", True))
    save_config(config)
    return jsonify({"frame": frame_public_dict(frame)})


@app.route("/api/admin/frames/<frame_id>", methods=["DELETE"])
@admin_required
def api_admin_delete_frame(frame_id):
    config = load_config()
    frames = config.get("frames", [])
    target = find_frame(config, frame_id)
    if not target:
        return jsonify({"error": "Frame not found."}), 404
    config["frames"] = [f for f in frames if f.get("id") != frame_id]
    save_config(config)
    remove_file_if_exists(FRAMES_DIR, target["filename"])
    return jsonify({"deleted": True, "id": frame_id})


@app.route("/api/admin/settings", methods=["POST"])
@admin_required
def api_admin_settings():
    payload = request.get_json(silent=True) or {}
    config = load_config()

    if "public_url" in payload:
        public_url = str(payload.get("public_url", "")).strip().rstrip("/")
        if public_url:
            parsed = urlparse(public_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                return jsonify({"error": "Public URL must start with http:// or https:// (e.g., https://photos.icfcsee.org)."}), 400
        config["public_url"] = public_url

    wa = config.setdefault("whatsapp", {})
    if "whatsapp_country_code" in payload:
        cc = re.sub(r"\D+", "", str(payload.get("whatsapp_country_code") or "91")) or "91"
        wa["default_country_code"] = cc[:4]
    if "whatsapp_phone_number_id" in payload:
        wa["phone_number_id"] = str(payload.get("whatsapp_phone_number_id") or "").strip()
    if "whatsapp_access_token" in payload:
        tok = str(payload.get("whatsapp_access_token") or "").strip()
        if tok:
            wa["access_token"] = tok
    if "clear_whatsapp_token" in payload and payload.get("clear_whatsapp_token"):
        wa["access_token"] = ""
    if "whatsapp_default_mode" in payload:
        mode = str(payload.get("whatsapp_default_mode") or "image").strip().lower()
        if mode in ("image", "document"):
            wa["default_send_mode"] = mode
    if "whatsapp_template_name" in payload:
        wa["template_name"] = str(payload.get("whatsapp_template_name") or "").strip()
    if "whatsapp_template_language" in payload:
        wa["template_language"] = str(payload.get("whatsapp_template_language") or "en_US").strip() or "en_US"

    save_config(config)
    base_url, url_source = get_public_base_url()
    wa_cfg = get_whatsapp_config()
    return jsonify(
        {
            "public_url": config.get("public_url", ""),
            "resolved_public_url": base_url,
            "url_source": url_source,
            "whatsapp_api_configured": wa_cfg["api_configured"],
            "whatsapp_default_country_code": wa_cfg["default_country_code"],
            "whatsapp_default_mode": wa_cfg["default_send_mode"],
            "whatsapp_template_name": wa_cfg["template_name"],
            "whatsapp_template_language": wa_cfg["template_language"],
        }
    )


@app.route("/api/admin/whatsapp/test", methods=["POST"])
@admin_required
def api_admin_whatsapp_test():
    """Send a test WhatsApp image (using the college emblem PNG) to verify Cloud API credentials."""
    payload = request.get_json(silent=True) or {}
    raw_num = str(payload.get("whatsapp_number") or "").strip()
    wa_cfg = get_whatsapp_config()
    if not wa_cfg["api_configured"]:
        return jsonify({"error": "Save your Phone Number ID and Access Token first."}), 400
    try:
        to_digits = normalize_whatsapp_number(raw_num, wa_cfg["default_country_code"])
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    test_img = os.path.join(IMAGES_DIR, "college_emblem.png")
    conf = load_config()["conference"]
    ok, info = send_whatsapp_media_cloud_api(
        to_digits=to_digits,
        file_path=test_img,
        friendly_name="IC-FCSEE-2027-Test.png",
        caption=f"✅ Test successful! {conf['event']} WhatsApp image delivery is working.",
        mode=wa_cfg["default_send_mode"],
        wa_cfg=wa_cfg,
        participant_name="Test Participant",
        frame_name=conf["event"],
    )
    if not ok:
        return jsonify({"ok": False, "error": info.get("error", "Test send failed.")}), 400
    return jsonify({"ok": True, "to": format_whatsapp_display(to_digits), **info})


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if request.path.startswith(("/api/", "/download/", "/gallery", "/incoming/")):
        response.headers["Cache-Control"] = "no-store"
    return response


if __name__ == "__main__":
    host = os.environ.get("FLASK_HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", os.environ.get("FLASK_PORT", "5000")))
    debug = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    lan_ip = get_lan_ip()
    print(f"Starting IC-FCSEE 2027 Digital Photo Experience Booth on http://{host}:{port}")
    if lan_ip:
        print(f"Local Wi-Fi URL: http://{lan_ip}:{port}")
    if not debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        start_auto_tunnel_if_needed(port)
    app.run(host=host, port=port, debug=debug)
