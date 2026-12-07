"""
Flask backend for WhatsApp Payment Photo Verifier.
Now powered by Twilio WhatsApp Sandbox (free, no business registration required).
Persistence layer: MongoDB (via pymongo) instead of SQLite.

Quick Start (3 steps):
1. Sign up at twilio.com -> Console -> Messaging -> Try WhatsApp
2. Scan the QR code with your WhatsApp phone
3. Set environment variables below and run:

   $env:TWILIO_ACCOUNT_SID = "ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
   $env:TWILIO_AUTH_TOKEN  = "your_auth_token_here"
   $env:MONGO_URI          = "mongodb+srv://user:pass@cluster0.xxxxx.mongodb.net/?retryWrites=true&w=majority"
   python app.py

Webhook Setup in Twilio Console:
- Go to: Messaging -> Settings -> WhatsApp Sandbox Settings
- Set 'When a message comes in' to: http://<YOUR_IP>:5000/webhook
- Use ngrok for testing: ngrok http 5000 -> set https://xxxx.ngrok.io/webhook

Available API Endpoints:
- /webhook (POST) -> Twilio WhatsApp webhook receiver
- /api/payments?phone=...&from=YYYY-MM-DD&to=YYYY-MM-DD -> payment history
- /api/unverified?limit=50 -> transactions pending review
- /api/verify (POST {"id": "<msg_id>"}) -> mark transaction as verified
- /admin/whitelist (POST {"txn": "<txn_id>"}) -> whitelist a transaction ID
- /admin/cleanup (POST) -> manually purge expired upload files
"""
import os
import re
import uuid
import time
import threading
import requests
import pytesseract
pytesseract.pytesseract.tesseract_cmd=r"C:\Program Files\Tesseract-OCR\tesseract.exe"
from datetime import datetime, timezone, timedelta
from pathlib import Path

from flask import Flask, request, jsonify, send_from_directory, render_template, url_for

from PIL import Image
try:
    import pytesseract
    OCR_AVAILABLE = True
except Exception:
    OCR_AVAILABLE = False

from pymongo import MongoClient, ASCENDING, DESCENDING
from pymongo.errors import PyMongoError

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent

try:
    from dotenv import load_dotenv
    load_dotenv(BASE_DIR / ".env")
    load_dotenv(BASE_DIR.parent / ".env")
except Exception:
    pass

# --- Green API credentials (set as environment variables via start.bat or .env) ---
GREEN_API_INSTANCE_ID = os.environ.get("GREEN_API_INSTANCE_ID", "")
GREEN_API_TOKEN       = os.environ.get("GREEN_API_TOKEN", "")
GREEN_API_URL         = os.environ.get("GREEN_API_URL", "https://api.greenapi.com")

# --- Twilio credentials (kept for compatibility) ---
TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN  = os.environ.get("TWILIO_AUTH_TOKEN", "")

# --- Meta Cloud API credentials (kept for compatibility) ---
WHATSAPP_TOKEN        = os.environ.get("WHATSAPP_TOKEN", "")
WHATSAPP_VERIFY_TOKEN = os.environ.get("WHATSAPP_VERIFY_TOKEN", "verify_token_example")

# --- MongoDB configuration with safe local fallbacks ---
raw_mongo_uri = os.environ.get("MONGO_URI", "").strip()
if not raw_mongo_uri or "PASTE_" in raw_mongo_uri or "<" in raw_mongo_uri:
    MONGO_URI = "mongodb://localhost:27017"
else:
    MONGO_URI = raw_mongo_uri

raw_db_name = os.environ.get("MONGO_DB_NAME", "").strip()
if not raw_db_name or "PASTE_" in raw_db_name:
    MONGO_DB_NAME = "payshield"
else:
    MONGO_DB_NAME = raw_db_name

UPLOAD_DIR = BASE_DIR / "uploads"

UPLOAD_EXPIRE_DAYS       = int(os.environ.get("UPLOAD_EXPIRE_DAYS", "30"))
CLEANUP_INTERVAL_SECONDS = int(os.environ.get("CLEANUP_INTERVAL_SECONDS", "3600"))

UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

FRONTEND_DIR = BASE_DIR.parent / "frontend"
app = Flask(__name__, static_folder=str(FRONTEND_DIR), static_url_path="")
app.config["UPLOAD_DIR"] = str(UPLOAD_DIR)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev_secret_key")

# ---------------------------------------------------------------------------
# MongoDB connection
# ---------------------------------------------------------------------------
mongo_client = MongoClient(MONGO_URI)
db = mongo_client[MONGO_DB_NAME]
messages_col = db["messages"]
whitelist_col = db["txn_whitelist"]

# Automatically migrate existing messages from legacy payment_verifier if empty
try:
    if MONGO_DB_NAME == "payshield" and messages_col.count_documents({}) == 0:
        old_col = mongo_client["payment_verifier"]["messages"]
        if old_col.count_documents({}) > 0:
            for d in old_col.find():
                messages_col.update_one({"_id": d["_id"]}, {"$set": d}, upsert=True)
            for w in mongo_client["payment_verifier"]["txn_whitelist"].find():
                whitelist_col.update_one({"txn_id": w.get("txn_id")}, {"$set": w}, upsert=True)
except Exception:
    pass


def verify_database_connection():
    try:
        mongo_client.admin.command("ping")
        database_host = mongo_client.address[0] if mongo_client.address else "configured host"
        message = f"Database is connected: {MONGO_DB_NAME} on {database_host}"
        app.logger.info(message)
        print(message, flush=True)
    except PyMongoError as error:
        message = f"Database connection failed: {error}"
        app.logger.error(message)
        print(message, flush=True)
        raise RuntimeError(message) from error



def init_db():
    """Create indexes. MongoDB creates collections lazily on first write,
    so this just ensures fast lookups for the fields we query on."""
    try:
        messages_col.create_index([("phone", ASCENDING)])
        messages_col.create_index([("timestamp", ASCENDING)])
        messages_col.create_index([("transaction_id", ASCENDING)])
        messages_col.create_index([("secure", ASCENDING), ("timestamp", DESCENDING)])
        whitelist_col.create_index([("txn_id", ASCENDING)], unique=True)
        app.logger.info("MongoDB indexes ensured on database '%s'", MONGO_DB_NAME)
    except PyMongoError:
        app.logger.exception("Failed to create MongoDB indexes")


@app.before_request
def handle_options():
    if request.method == "OPTIONS":
        response = jsonify({"status": "ok"})
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS, PUT, DELETE"
        return response


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS, PUT, DELETE"
    return response


def normalize_phone(phone):
    if not phone:
        return ""
    if phone.lower() == "system-stats":
        return "system-stats"
    # Strip all non-digits
    return re.sub(r"\D", "", phone)


def build_phone_query(raw_phone):
    """
    Builds a flexible MongoDB query so that searching:
    - 8985723829 (10-digit number)
    - 918985723829 (with 91 country code)
    - +91 8985723829 (with formatting)
    all match regardless of how the phone number was saved.
    """
    if not raw_phone:
        return {}
    raw_phone = raw_phone.strip()
    if raw_phone.lower() == "system-stats":
        return {"phone": "system-stats"}

    clean = re.sub(r"\D", "", raw_phone)
    if not clean:
        return {"phone": raw_phone}

    candidates = [clean]
    if len(clean) >= 10:
        last_10 = clean[-10:]
        candidates.extend([
            last_10,
            "91" + last_10,
            "+91" + last_10,
            "0" + last_10,
        ])
        return {
            "$or": [
                {"phone": {"$in": list(set(candidates))}},
                {"phone": {"$regex": f"{last_10}$"}},
            ]
        }
    return {
        "$or": [
            {"phone": clean},
            {"phone": {"$regex": f"{clean}$"}},
        ]
    }


verify_database_connection()
init_db()

# ---------------------------------------------------------------------------
# Auto-expiring uploads
# ---------------------------------------------------------------------------
def cleanup_expired_uploads():
    """Delete media files older than UPLOAD_EXPIRE_DAYS and clear their DB references.
    The message record itself (amount, transaction id, etc.) is kept for history;
    only the stored photo files are removed to save disk space."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=UPLOAD_EXPIRE_DAYS)
    removed_files = 0

    cursor = messages_col.find(
        {"media_paths": {"$exists": True, "$ne": []}},
        {"_id": 1, "timestamp": 1, "media_paths": 1},
    )

    for doc in cursor:
        ts = doc.get("timestamp")
        try:
            ts_dt = datetime.fromisoformat(ts)
            if ts_dt.tzinfo is None:
                ts_dt = ts_dt.replace(tzinfo=timezone.utc)
        except Exception:
            continue
        if ts_dt >= cutoff:
            continue

        media_list = doc.get("media_paths") or []
        if not media_list:
            continue

        for fn in media_list:
            path = UPLOAD_DIR / fn
            try:
                if path.exists():
                    path.unlink()
                    removed_files += 1
            except Exception:
                app.logger.exception("Failed deleting expired upload %s", fn)

        messages_col.update_one({"_id": doc["_id"]}, {"$set": {"media_paths": []}})

    if removed_files:
        app.logger.info("Cleanup: removed %d expired upload file(s)", removed_files)
    return removed_files


def start_cleanup_scheduler():
    def loop():
        while True:
            try:
                cleanup_expired_uploads()
            except Exception:
                app.logger.exception("Scheduled cleanup failed")
            time.sleep(CLEANUP_INTERVAL_SECONDS)
    t = threading.Thread(target=loop, daemon=True)
    t.start()


start_cleanup_scheduler()


def save_message_record(msg_id, phone, timestamp_iso, text, media_filenames, txn_id, amount, secure):
    messages_col.update_one(
        {"_id": msg_id},
        {
            "$set": {
                "phone": phone,
                "timestamp": timestamp_iso,
                "text": text or "",
                "media_paths": media_filenames or [],
                "transaction_id": txn_id or "",
                "amount": amount if amount is not None else None,
                "secure": bool(secure),
            }
        },
        upsert=True,
    )


# ---------------------------------------------------------------------------
# Media Download — Green API (primary) + Twilio + Meta/Cloud API (fallback)
# ---------------------------------------------------------------------------
def download_media_greenapi(download_url):
    """
    Downloads media from Green API's downloadUrl.
    Returns saved filename or None on failure.
    """
    if not GREEN_API_INSTANCE_ID or not GREEN_API_TOKEN:
        app.logger.warning("Green API credentials not set; cannot download media")
        return None
    try:
        res = requests.get(
            download_url,
            params={"token": GREEN_API_TOKEN},
            timeout=20,
        )
        if res.status_code != 200:
            app.logger.warning("Green API media download failed %s", res.status_code)
            return None
        content_type = res.headers.get("Content-Type", "image/jpeg")
        raw_ext = content_type.split("/")[-1].split(";")[0].strip()
        ext = "".join(c for c in raw_ext if c.isalnum()) or "jpg"
        filename = f"{uuid.uuid4().hex}.{ext}"
        path = UPLOAD_DIR / filename
        with open(path, "wb") as f:
            f.write(res.content)
        app.logger.info("Green API media saved: %s", filename)
        return filename
    except Exception as e:
        app.logger.exception("Green API media download exception: %s", e)
        return None


def download_media_twilio(media_url):
    """
    Downloads media from a Twilio MediaUrl using Account SID + Auth Token.
    Returns saved filename or None on failure.
    """
    if not TWILIO_ACCOUNT_SID or not TWILIO_AUTH_TOKEN:
        app.logger.warning("Twilio credentials not set; cannot download media")
        return None
    try:
        res = requests.get(
            media_url,
            auth=(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN),
            timeout=15,
        )
        if res.status_code != 200:
            app.logger.warning("Twilio media download failed %s", res.status_code)
            return None
        content_type = res.headers.get("Content-Type", "image/jpeg")
        raw_ext = content_type.split("/")[-1].split(";")[0].strip()
        ext = "".join(c for c in raw_ext if c.isalnum()) or "jpg"
        filename = f"{uuid.uuid4().hex}.{ext}"
        path = UPLOAD_DIR / filename
        with open(path, "wb") as f:
            f.write(res.content)
        app.logger.info("Twilio media saved: %s", filename)
        return filename
    except Exception as e:
        app.logger.exception("Twilio media download exception: %s", e)
        return None


def download_media_meta(media_id):
    """
    Downloads media by media_id using Facebook Graph API (WhatsApp Cloud).
    Returns the saved filename or None on failure.
    """
    if not WHATSAPP_TOKEN:
        app.logger.warning("WHATSAPP_TOKEN not set; cannot download meta media")
        return None
    try:
        meta_url = f"https://graph.facebook.com/v17.0/{media_id}"
        res = requests.get(
            meta_url,
            params={"access_token": WHATSAPP_TOKEN},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=10,
        )
        if res.status_code != 200:
            app.logger.warning("Meta media metadata fetch failed %s", res.status_code)
            return None
        meta = res.json()
        media_url = meta.get("url")
        mime = meta.get("mime_type", "image/jpeg")
        if not media_url:
            return None
        media_res = requests.get(
            media_url,
            headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}", "User-Agent": "Mozilla/5.0"},
            timeout=15,
        )
        if media_res.status_code != 200:
            return None
        raw_ext = mime.split("/")[-1].split(";")[0].strip() if "/" in mime else "jpg"
        ext = "".join(c for c in raw_ext if c.isalnum()) or "jpg"
        filename = f"{uuid.uuid4().hex}.{ext}"
        with open(UPLOAD_DIR / filename, "wb") as f:
            f.write(media_res.content)
        return filename
    except Exception as e:
        app.logger.exception("Meta media download exception: %s", e)
        return None


# ---------------------------------------------------------------------------
# OCR + parsing
# ---------------------------------------------------------------------------
AMOUNT_REGEX = re.compile(
    r"(?:"
    r"(?:Rs\.?|INR|₹|\$|€|£)\s*([0-9]+(?:[,\s][0-9]+)*(?:\.[0-9]{1,2})?)"
    r"|([0-9]+(?:,[0-9]+)*(?:\.[0-9]{1,2})?)\s*(?:Rs\.?|INR|₹)"
    r"|(?:paid|amount|total)[\s:]*([0-9]+(?:\.[0-9]{1,2})?)"
    r"|([0-9]+(?:\.[0-9]{1,2})?)\s*(?:paid|sent)"
    r")",
    re.IGNORECASE,
)

# Covers: UPI UTR (T + 15+ digits), UTR numbers, TXN-1234, TRX1234, and Transaction ID: ABC-123
TXN_REGEX = re.compile(
    r"(?:"
    r"(T\d{15,})"                                               # UPI UTR: T2609030836503654021268
    r"|(?:UTR|Ref(?:erence)?)\s*(?:No\.?|:)?\s*([A-Z0-9]{10,})" # UTR No: XXXXXXXXXX
    r"|(TXN[-]?\d+)"                                            # TXN-1234
    r"|(TRX[-]?\d+)"                                            # TRX1234
    r"|Transaction\s*(?:ID|Id|id)?[:\s]*([A-Za-z0-9\-]+)"       # Transaction ID: XYZ
    r")",
    re.IGNORECASE,
)


def parse_amount_and_txn_from_text(text):
    """Extracts amount and transaction ID directly from text message / caption."""
    if not text:
        return None, None
    t = " ".join(text.split())
    amt = None
    m = AMOUNT_REGEX.search(t)
    if m:
        for g in m.groups():
            if g:
                try:
                    norm = g.replace(",", "").replace(" ", "")
                    amt = float(norm)
                    break
                except Exception:
                    pass
    txn = None
    m2 = TXN_REGEX.search(t)
    if m2:
        txn = next((g for g in m2.groups() if g), None) or m2.group(0)
        if txn:
            txn = txn.strip()
    return amt, txn


def extract_amount_and_txn(image_path):
    if not OCR_AVAILABLE:
        return None, None
    try:
        img = Image.open(image_path).convert("RGB")
        # Upscale small images for better OCR accuracy
        w, h = img.size
        if w < 1000:
            img = img.resize((w * 2, h * 2), Image.LANCZOS)
        text = pytesseract.image_to_string(img, config="--psm 6")
    except Exception as e:
        app.logger.exception("OCR failure: %s", e)
        return None, None

    app.logger.info("OCR raw text: %s", text[:300])
    return parse_amount_and_txn_from_text(text)



def txn_is_secure(txn):
    if not txn:
        return False
    if whitelist_col.find_one({"txn_id": txn}):
        return True
    m = re.match(r"TXN[-]?(\d+)$", txn, re.IGNORECASE)
    if m:
        digits = m.group(1)
        s = sum(int(d) for d in digits)
        return (s % 7) == 0
    return False


# ---------------------------------------------------------------------------
# Webhook endpoint — handles Green API, Twilio (form-encoded), and Meta (JSON)
# ---------------------------------------------------------------------------
@app.route("/webhook", methods=["GET", "POST", "OPTIONS"])
def webhook():
    # Meta Cloud API verification handshake (GET)
    if request.method == "GET":
        mode      = request.args.get("hub.mode")
        token     = request.args.get("hub.verify_token")
        challenge = request.args.get("hub.challenge")
        if mode == "subscribe" and token == WHATSAPP_VERIFY_TOKEN:
            return challenge or "OK", 200
        return "Webhook ready", 200

    # ---------- Detect payload type ----------
    content_type = request.content_type or ""
    data = request.get_json(force=True, silent=True)

    # ========== GREEN API FORMAT (JSON with typeWebhook) ==========
    if data and "typeWebhook" in data:
        try:
            webhook_type = data.get("typeWebhook", "")
            # Only process incoming messages
            if webhook_type != "incomingMessageReceived":
                return jsonify({"status": "ok"}), 200

            msg_id      = data.get("idMessage") or uuid.uuid4().hex
            ts          = data.get("timestamp")
            sender_data = data.get("senderData", {})
            msg_data    = data.get("messageData", {})
            msg_type    = msg_data.get("typeMessage", "")

            try:
                timestamp = datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat() if ts else datetime.now(timezone.utc).isoformat()
            except Exception:
                timestamp = datetime.now(timezone.utc).isoformat()

            # sender phone: "919876543210@c.us" -> strip @c.us
            raw_sender = sender_data.get("sender", "") or sender_data.get("chatId", "")
            from_phone = normalize_phone(raw_sender.split("@")[0])

            # Text body
            body_text = ""
            if msg_type == "textMessage":
                body_text = msg_data.get("textMessageData", {}).get("textMessage", "")
            elif msg_type == "extendedTextMessage":
                body_text = msg_data.get("extendedTextMessageData", {}).get("text", "")

            # Media download
            media_filenames = []
            file_data = msg_data.get("fileMessageData", {})
            if not file_data:
                file_data = msg_data.get("imageMessageData",
                            msg_data.get("documentMessageData",
                            msg_data.get("videoMessageData", {})))

            if not body_text and file_data:
                body_text = file_data.get("caption", "") or ""

            download_url = file_data.get("downloadUrl") if file_data else None
            if download_url:
                saved = download_media_greenapi(download_url)
                if saved:
                    media_filenames.append(saved)

            # OCR on media attachments
            parsed_txn, parsed_amount = None, None
            for fn in media_filenames:
                try:
                    amt, txn = extract_amount_and_txn(UPLOAD_DIR / fn)
                    if amt is not None and parsed_amount is None:
                        parsed_amount = amt
                    if txn and parsed_txn is None:
                        parsed_txn = txn
                except Exception:
                    app.logger.exception("OCR failed for %s", fn)

            # Fallback to text message / caption if OCR did not yield amount or txn
            if body_text and (parsed_amount is None or parsed_txn is None):
                t_amt, t_txn = parse_amount_and_txn_from_text(body_text)
                if parsed_amount is None:
                    parsed_amount = t_amt
                if parsed_txn is None:
                    parsed_txn = t_txn

            secure_flag = txn_is_secure(parsed_txn)
            save_message_record(msg_id, from_phone, timestamp, body_text,
                                media_filenames, parsed_txn, parsed_amount, secure_flag)

            app.logger.info("Green API message from %s, type=%s, media=%d, amount=%s, txn=%s",
                            from_phone, msg_type, len(media_filenames), parsed_amount, parsed_txn)
            return jsonify({"status": "ok"}), 200

        except Exception as e:
            app.logger.exception("Green API webhook handling failed: %s", e)
            return jsonify({"status": "ok"}), 200

    # ========== TWILIO FORMAT (form-encoded) ==========
    if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
        try:
            form = request.form
            msg_sid   = form.get("MessageSid") or uuid.uuid4().hex
            from_raw  = form.get("From", "")          # e.g. "whatsapp:+919876543210"
            body_text = form.get("Body", "")
            num_media = int(form.get("NumMedia", 0))
            timestamp = datetime.now(timezone.utc).isoformat()

            # Normalize phone: strip "whatsapp:" prefix then strip non-digits
            from_phone = normalize_phone(from_raw.replace("whatsapp:", "").replace("+", ""))

            media_filenames = []
            for i in range(num_media):
                media_url = form.get(f"MediaUrl{i}")
                if media_url:
                    saved = download_media_twilio(media_url)
                    if saved:
                        media_filenames.append(saved)

            # Run OCR on downloaded images
            parsed_txn, parsed_amount = None, None
            for fn in media_filenames:
                try:
                    amt, txn = extract_amount_and_txn(UPLOAD_DIR / fn)
                    if amt is not None and parsed_amount is None:
                        parsed_amount = amt
                    if txn and parsed_txn is None:
                        parsed_txn = txn
                except Exception:
                    app.logger.exception("OCR failed for %s", fn)

            # Fallback to body_text if OCR did not yield amount or txn
            if body_text and (parsed_amount is None or parsed_txn is None):
                t_amt, t_txn = parse_amount_and_txn_from_text(body_text)
                if parsed_amount is None:
                    parsed_amount = t_amt
                if parsed_txn is None:
                    parsed_txn = t_txn

            secure_flag = txn_is_secure(parsed_txn)
            save_message_record(msg_sid, from_phone, timestamp, body_text,
                                media_filenames, parsed_txn, parsed_amount, secure_flag)

            app.logger.info("Twilio message from %s, media=%d, amount=%s, txn=%s",
                            from_phone, len(media_filenames), parsed_amount, parsed_txn)
            # Twilio expects a TwiML response (empty is fine)
            return '<Response></Response>', 200, {'Content-Type': 'text/xml'}

        except Exception as e:
            app.logger.exception("Twilio webhook handling failed: %s", e)
            return '<Response></Response>', 200, {'Content-Type': 'text/xml'}

    # ========== META / CLOUD API FORMAT (JSON) ==========
    data = request.get_json(force=True, silent=True)
    if not data:
        app.logger.warning("Webhook POST received with unknown/no payload")
        return "OK", 200
    try:
        entries = data.get("entry", [])
        for entry in entries:
            changes = entry.get("changes", [])
            for change in changes:
                value    = change.get("value", {})
                messages = value.get("messages", []) or []
                for msg in messages:
                    msg_id = msg.get("id") or uuid.uuid4().hex
                    ts = msg.get("timestamp")
                    try:
                        timestamp = datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat() if ts else datetime.now(timezone.utc).isoformat()
                    except Exception:
                        timestamp = datetime.now(timezone.utc).isoformat()
                    from_phone = normalize_phone(msg.get("from") or msg.get("sender", {}).get("id") or "")
                    text_obj   = msg.get("text") or {}
                    text       = text_obj.get("body", "") if isinstance(text_obj, dict) else ""
                    media_filenames = []
                    for field in ["image", "document"]:
                        if field in msg and isinstance(msg[field], dict):
                            media_id = msg[field].get("id")
                            if media_id:
                                saved = download_media_meta(media_id)
                                if saved:
                                    media_filenames.append(saved)
                    if "type" in msg and msg.get("type") in ("image", "document") and isinstance(msg.get(msg.get("type")), dict):
                        media_id = msg[msg.get("type")].get("id")
                        if media_id:
                            saved = download_media_meta(media_id)
                            if saved:
                                media_filenames.append(saved)
                    parsed_txn, parsed_amount = None, None
                    for fn in media_filenames:
                        path = UPLOAD_DIR / fn
                        try:
                            amt, txn = extract_amount_and_txn(path)
                            if amt is not None and parsed_amount is None:
                                parsed_amount = amt
                            if txn and parsed_txn is None:
                                parsed_txn = txn
                        except Exception:
                            app.logger.exception("OCR parse failed for %s", fn)

                    if text and (parsed_amount is None or parsed_txn is None):
                        t_amt, t_txn = parse_amount_and_txn_from_text(text)
                        if parsed_amount is None:
                            parsed_amount = t_amt
                        if parsed_txn is None:
                            parsed_txn = t_txn

                    secure_flag = txn_is_secure(parsed_txn)
                    save_message_record(msg_id, from_phone, timestamp, text,
                                        media_filenames, parsed_txn, parsed_amount, secure_flag)
        return "EVENT_RECEIVED", 200
    except Exception as e:
        app.logger.exception("Meta webhook handling failed: %s", e)
        return "Error", 500


# Serve saved images
@app.route("/uploads/<path:filename>")
def serve_upload(filename):
    return send_from_directory(app.config["UPLOAD_DIR"], filename)


# API to fetch payments by phone and date range
@app.route("/api/payments", methods=["GET"])
def api_payments():
    raw_phone = request.args.get("phone", "").strip()
    from_date = request.args.get("from")
    to_date = request.args.get("to")
    if not raw_phone:
        return jsonify({"error": "phone parameter required"}), 400

    phone_filter = build_phone_query(raw_phone)
    cursor = messages_col.find(phone_filter)

    from_dt = None
    to_dt = None
    if from_date:
        try:
            if len(from_date) == 10:
                from_dt = datetime.combine(datetime.fromisoformat(from_date).date(), datetime.min.time()).replace(tzinfo=timezone.utc)
            else:
                from_dt = datetime.fromisoformat(from_date)
                if from_dt.tzinfo is None:
                    from_dt = from_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return jsonify({"error": "from must be a valid ISO date or datetime"}), 400

    if to_date:
        try:
            if len(to_date) == 10:
                to_dt = datetime.combine(datetime.fromisoformat(to_date).date(), datetime.max.time()).replace(tzinfo=timezone.utc)
            else:
                to_dt = datetime.fromisoformat(to_date)
                if to_dt.tzinfo is None:
                    to_dt = to_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return jsonify({"error": "to must be a valid ISO date or datetime"}), 400

    if from_dt and to_dt and from_dt > to_dt:
        return jsonify({"error": "from must be earlier than or equal to to"}), 400

    results = []
    total = 0.0
    for doc in cursor:
        ts = doc.get("timestamp")
        ts_dt = None
        if ts:
            try:
                ts_dt = datetime.fromisoformat(ts)
                if ts_dt.tzinfo is None:
                    ts_dt = ts_dt.replace(tzinfo=timezone.utc)
            except Exception:
                try:
                    ts_dt = datetime.fromtimestamp(int(ts), tz=timezone.utc)
                except Exception:
                    pass

        # Apply date bounds only if requested by user
        if (from_dt or to_dt) and ts_dt is None:
            continue
        if from_dt and ts_dt and ts_dt < from_dt:
            continue
        if to_dt and ts_dt and ts_dt > to_dt:
            continue

        media_list = doc.get("media_paths") or []
        media_urls = []
        for fn in media_list:
            try:
                media_urls.append(url_for("serve_upload", filename=fn, _external=True))
            except Exception:
                media_urls.append(request.host_url.rstrip("/") + "/uploads/" + fn)

        amount = doc.get("amount")
        # If amount is None or 0, fallback to parsing from text
        if (amount is None or amount == 0) and doc.get("text"):
            t_amt, _ = parse_amount_and_txn_from_text(doc.get("text"))
            if t_amt is not None:
                amount = t_amt

        amt = float(amount) if amount is not None else 0.0
        total += amt

        txn_id = doc.get("transaction_id", "")
        if not txn_id and doc.get("text"):
            _, t_txn = parse_amount_and_txn_from_text(doc.get("text"))
            if t_txn:
                txn_id = t_txn

        results.append({
            "id": str(doc.get("_id")),
            "phone": doc.get("phone"),
            "timestamp": ts,
            "text": doc.get("text", ""),
            "media": media_urls,
            "transaction_id": txn_id,
            "amount": amt,
            "secure": bool(doc.get("secure", False)),
        })
    return jsonify({"payments": results, "total": round(total, 2)})


# Dashboard: list transactions that failed the security check, across all phones
@app.route("/api/unverified", methods=["GET"])
def api_unverified():
    limit = request.args.get("limit", 50)
    try:
        limit = int(limit)
    except Exception:
        limit = 50

    cursor = messages_col.find({"secure": False}).sort("timestamp", DESCENDING).limit(limit)
    results = []
    for doc in cursor:
        media_list = doc.get("media_paths") or []
        media_urls = []
        for fn in media_list:
            try:
                media_urls.append(url_for("serve_upload", filename=fn, _external=True))
            except Exception:
                media_urls.append(request.host_url.rstrip("/") + "/uploads/" + fn)
        results.append({
            "id": doc.get("_id"),
            "phone": doc.get("phone"),
            "timestamp": doc.get("timestamp"),
            "text": doc.get("text", ""),
            "media": media_urls,
            "transaction_id": doc.get("transaction_id", ""),
            "amount": doc.get("amount") if doc.get("amount") is not None else 0.0,
            "secure": bool(doc.get("secure", False)),
        })
    return jsonify({"unverified": results, "count": len(results)})


# Dashboard action: mark a single message as verified (and whitelist its txn id)
@app.route("/api/verify", methods=["POST"])
def api_verify():
    data = request.get_json(force=True, silent=True) or {}
    msg_id = data.get("id")
    if not msg_id:
        return jsonify({"error": "id required"}), 400

    doc = messages_col.find_one({"_id": msg_id}, {"transaction_id": 1})
    if not doc:
        return jsonify({"error": "message not found"}), 404

    txn_id = doc.get("transaction_id")
    messages_col.update_one({"_id": msg_id}, {"$set": {"secure": True}})
    if txn_id:
        whitelist_col.update_one(
            {"txn_id": txn_id},
            {"$setOnInsert": {"txn_id": txn_id}},
            upsert=True,
        )
    return jsonify({"verified": msg_id})


# Simple frontend
@app.route("/")
def index():
    return send_from_directory(FRONTEND_DIR, "index.html")


# Admin to add whitelist txn (for testing)
@app.route("/admin/whitelist", methods=["POST"])
def add_whitelist():
    data = request.get_json(force=True)
    txn = data.get("txn")
    if not txn:
        return jsonify({"error": "txn required"}), 400
    whitelist_col.update_one(
        {"txn_id": txn},
        {"$setOnInsert": {"txn_id": txn}},
        upsert=True,
    )
    return jsonify({"added": txn})


# Admin: run the upload-expiry cleanup immediately (it also runs automatically every hour)
@app.route("/admin/cleanup", methods=["POST"])
def admin_cleanup():
    removed = cleanup_expired_uploads()
    return jsonify({"removed_files": removed})


# ---------------------------------------------------------------------------
# /api/transactions  — full transaction list (optionally filtered by phone)
# ---------------------------------------------------------------------------
@app.route("/api/transactions", methods=["GET"])
def api_transactions():
    """
    Returns all transactions stored in MongoDB.
    Optional query param: ?phone=91XXXXXXXXXX or ?phone=XXXXXXXXXX to filter by sender.
    Optional query param: ?limit=100 (default 200)
    """
    phone = request.args.get("phone", "").strip()
    limit = request.args.get("limit", 200)
    try:
        limit = int(limit)
    except Exception:
        limit = 200

    query = build_phone_query(phone) if phone else {}

    cursor = messages_col.find(query, {"_id": 1, "phone": 1, "timestamp": 1,
                                       "transaction_id": 1, "amount": 1,
                                       "secure": 1, "text": 1, "media_paths": 1}
                               ).sort("timestamp", DESCENDING).limit(limit)

    results = []
    for doc in cursor:
        media_list = doc.get("media_paths") or []
        media_urls = []
        for fn in media_list:
            media_urls.append(request.host_url.rstrip("/") + "/uploads/" + fn)

        amount = doc.get("amount")
        if (amount is None or amount == 0) and doc.get("text"):
            t_amt, _ = parse_amount_and_txn_from_text(doc.get("text"))
            if t_amt is not None:
                amount = t_amt

        amt = float(amount) if amount is not None else 0.0

        txn_id = doc.get("transaction_id", "")
        if not txn_id and doc.get("text"):
            _, t_txn = parse_amount_and_txn_from_text(doc.get("text"))
            if t_txn:
                txn_id = t_txn

        results.append({
            "id":             str(doc.get("_id")),
            "phone":          doc.get("phone", ""),
            "timestamp":      doc.get("timestamp", ""),
            "transaction_id": txn_id,
            "amount":         amt,
            "secure":         bool(doc.get("secure", False)),
            "text":           doc.get("text", ""),
            "media":          media_urls,
            "status":         "Verified" if doc.get("secure") else "Pending Review",
        })

    return jsonify(results)


# ---------------------------------------------------------------------------
# /api/stats  — quick summary numbers for dashboard cards
# ---------------------------------------------------------------------------
@app.route("/api/stats", methods=["GET"])
def api_stats():
    total       = messages_col.count_documents({})
    verified    = messages_col.count_documents({"secure": True})
    pending     = messages_col.count_documents({"secure": False})
    pipeline    = [{"$group": {"_id": None, "total_amount": {"$sum": "$amount"}}}]
    agg         = list(messages_col.aggregate(pipeline))
    total_amount = agg[0]["total_amount"] if agg else 0
    return jsonify({
        "total_transactions": total,
        "verified":           verified,
        "pending_review":     pending,
        "total_amount":       round(total_amount or 0, 2),
    })


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
