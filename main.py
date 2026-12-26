import gzip
import hashlib
import hmac
import html
import json
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlparse, parse_qs
import telebot
from telebot import types

TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN_ID = os.environ.get("ADMIN_ID", "").strip()

# Unlock gate: players must join the Telegram channel (verified by the bot
# via getChatMember — the bot must be an ADMIN of the channel for this to
# work) and the WhatsApp channel (honor confirmation in the app).
TELEGRAM_CHANNEL = os.environ.get("TELEGRAM_CHANNEL", "@TapCashArenaUpdates")
TELEGRAM_CHANNEL_URL = "https://t.me/TapCashArenaUpdates"
WHATSAPP_CHANNEL_URL = "https://whatsapp.com/channel/0029Vb8spdvBPzjOlSQBDt3p"

# Only ONE Render service may poll the Telegram bot. tapcash-2 is the real
# Mini App service; the older tapcash-liq6 duplicate must not poll, or
# Telegram returns 409 Conflict and Sent/Decline buttons can go to the
# wrong instance (whose withdraw store is empty).
DUPLICATE_HOSTNAMES = {"tapcash-liq6.onrender.com"}
def should_poll_bot(hostname=None):
    host = (hostname if hostname is not None
            else os.environ.get("RENDER_EXTERNAL_HOSTNAME", "")).strip().lower()
    return host not in DUPLICATE_HOSTNAMES
BEP20_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_seen_withdraw_ids = set()
_seen_lock = threading.Lock()
# Withdrawal request store: in-memory dict + JSON file (best effort; Render disk is ephemeral).
WITHDRAW_STORE_FILE = os.environ.get("WITHDRAW_STORE_FILE", "withdraw_requests.json")
_withdraw_requests = {}
_store_lock = threading.Lock()

def _load_withdraw_store():
    try:
        with open(WITHDRAW_STORE_FILE) as f:
            data = json.load(f)
        if isinstance(data, dict):
            _withdraw_requests.update(data)
            _seen_withdraw_ids.update(data.keys())
    except Exception:
        pass

def _save_withdraw_store():
    try:
        tmp = WITHDRAW_STORE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_withdraw_requests, f)
        os.replace(tmp, WITHDRAW_STORE_FILE)
    except Exception:
        pass

def store_withdraw_request(req, user):
    with _store_lock:
        _withdraw_requests[req["id"]] = {
            "id": req["id"], "amount": req["amount"], "tap": req.get("tap", round(req["amount"]*5000)),
            "network": "BEP20", "address": req["address"], "status": "Pending",
            "userId": int(user.id), "name": getattr(user, "first_name", "Player"),
            "username": getattr(user, "username", None), "date": _today_lagos()}
        _seen_withdraw_ids.add(req["id"])
        _save_withdraw_store()

def remove_withdraw_request(req_id):
    with _store_lock:
        _withdraw_requests.pop(req_id, None)
        _seen_withdraw_ids.discard(req_id)
        _save_withdraw_store()

def set_withdraw_status(req_id, status, user_id=None, amount=None, address=None):
    """Returns (record, changed). changed=False if already decided.

    Unknown IDs (store wiped by a Render redeploy) get a recovered record
    with the decided status, so /api/withdraw/status can answer the app
    poll instead of 404ing forever and leaving the request Pending."""
    with _store_lock:
        rec = _withdraw_requests.get(req_id)
        if not rec:
            try:
                amt = round(float(amount), 2) if amount is not None else 0.0
            except Exception:
                amt = 0.0
            rec = {"id": req_id, "amount": amt, "tap": round(amt * 5000),
                   "network": "BEP20", "address": address or "",
                   "status": status,
                   "userId": int(user_id) if str(user_id or "").isdigit() else user_id,
                   "name": "Player", "username": None,
                   "date": _today_lagos(), "recovered": True}
            _withdraw_requests[req_id] = rec
            _seen_withdraw_ids.add(req_id)
            _save_withdraw_store()
            return rec, True
        if rec.get("status") != "Pending":
            return rec, False
        rec["status"] = status
        _save_withdraw_store()
        return rec, True

def get_withdraw_status(req_id):
    with _store_lock:
        rec = _withdraw_requests.get(req_id)
        return rec.get("status") if rec else None

def _today_lagos():
    return datetime.now(timezone(timedelta(hours=1))).date().isoformat()

def daily_limit_for(user_id, verified=True):
    return 3.00

def daily_withdraw_total(user_id, today=None):
    today = today or _today_lagos()
    total = 0.0
    with _store_lock:
        for rec in _withdraw_requests.values():
            if str(rec.get("userId")) != str(user_id):
                continue
            if rec.get("status") == "Declined":
                continue
            # Records before date tracking count as today (safe side).
            if rec.get("date", today) != today:
                continue
            try:
                total += float(rec.get("amount", 0))
            except Exception:
                pass
    return round(total, 2)

def daily_limit_error(user_id, amount, verified=True):
    limit = daily_limit_for(user_id, verified)
    used = daily_withdraw_total(user_id)
    if round(used + amount, 2) > limit:
        return (f"Daily withdrawal limit is ${limit:.2f}. "
                f"You have already requested ${used:.2f} today.")
    return None

_load_withdraw_store()

def verify_init_data(init_data, token):
    """Verify Telegram WebApp initData HMAC. Returns user dict or None."""
    if not init_data or not token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        given_hash = pairs.pop("hash", "")
        if not given_hash:
            return None
        check = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, given_hash):
            return None
        return json.loads(pairs.get("user", "{}"))
    except Exception:
        return None

def check_channel_membership(user_id, bot_obj=None):
    """Ask Telegram whether user_id is in the TapCash channel.

    Returns (joined, error): joined True/False, or (None, message) when the
    check itself could not run — most commonly because the bot is not an
    admin of the channel yet, so Telegram refuses getChatMember."""
    b = bot_obj if bot_obj is not None else globals().get("bot")
    if b is None:
        return None, "Channel check is not available right now. Please try again later."
    try:
        member = b.get_chat_member(TELEGRAM_CHANNEL, int(user_id))
    except Exception as e:
        desc = str(getattr(e, "description", "") or e).lower()
        if any(s in desc for s in ("chat not found", "bot is not a member",
                                   "not enough rights", "member list is inaccessible",
                                   "chat_admin_required", "have no rights")):
            return None, ("We could not verify your channel membership yet. "
                          "The TapCash bot must be added as an admin of "
                          f"{TELEGRAM_CHANNEL}. Please try again later.")
        if "user not found" in desc or "participant_id_invalid" in desc:
            return False, None
        return None, "Channel check failed. Please check your connection and try again."
    status = str(getattr(member, "status", "") or "").lower()
    if status in ("creator", "administrator", "member"):
        return True, None
    if status == "restricted":
        return bool(getattr(member, "is_member", False)), None
    return False, None  # left / kicked / anything else

def validate_channel_check_payload(data, token=""):
    """Validate /api/check-channel JSON. Returns (user, error).
    Identity comes only from HMAC-verified Telegram initData."""
    if not isinstance(data, dict):
        return None, "Invalid request."
    init_data = str(data.get("initData", "") or "")
    if not init_data:
        return None, "Open TapCash inside Telegram to unlock the game."
    verified = verify_init_data(init_data, token)
    if not verified or not verified.get("id"):
        return None, "Telegram verification failed. Reopen the app and try again."
    return SimpleNamespace(id=int(verified["id"]),
                           first_name=verified.get("first_name", "Player"),
                           username=verified.get("username")), None

def validate_admin_reset_payload(data, token="", admin_id=None):
    """Validate /api/admin-reset-check JSON. Returns (reset, error).

    reset is True only when HMAC-verified Telegram initData proves the
    caller is the ADMIN_ID account. A verified non-admin gets
    (False, None) so the app silently does nothing; missing/forged
    initData gets (False, error). The admin ID itself is never returned."""
    if not isinstance(data, dict):
        return False, "Invalid request."
    init_data = str(data.get("initData", "") or "")
    if not init_data:
        return False, "Open TapCash inside Telegram."
    verified = verify_init_data(init_data, token)
    if not verified or not verified.get("id"):
        return False, "Telegram verification failed."
    admin = (ADMIN_ID if admin_id is None else str(admin_id)).strip()
    if not admin:
        return False, None
    return str(verified["id"]) == admin, None

def validate_withdraw_payload(data, token=""):
    """Validate /api/withdraw JSON. Returns (req, user, error)."""
    if not isinstance(data, dict):
        return None, None, "Invalid request."
    req_id = str(data.get("requestId", "")).strip()
    wallet = str(data.get("wallet", "")).strip()
    network = str(data.get("network", "")).strip().upper()
    try:
        amount = round(float(data.get("amountUsd")), 2)
        tap = int(data.get("tap"))
    except Exception:
        return None, None, "Invalid amount."
    if not re.match(r"^WD-[A-Z0-9]{4,32}$", req_id):
        return None, None, "Invalid request ID."
    if network != "BEP20":
        return None, None, "Withdrawals are BEP20 only."
    if not BEP20_RE.match(wallet):
        return None, None, "Invalid BEP20 wallet address."
    if tap != round(amount * 5000):
        return None, None, "TAP amount does not match USD amount."
    # Identity: verified initData wins; payload id is fallback (e.g. browser test).
    user = None
    identity_verified = False
    init_data = str(data.get("initData", "") or "")
    if init_data:
        verified = verify_init_data(init_data, token)
        if not verified or not verified.get("id"):
            return None, None, "Telegram verification failed. Reopen the app and try again."
        identity_verified = True
        user = SimpleNamespace(id=int(verified["id"]),
                               first_name=verified.get("first_name", "Player"),
                               username=verified.get("username"))
    else:
        return None, None, "Open TapCash inside Telegram to withdraw."
    max_amount = daily_limit_for(user.id, identity_verified)
    if amount < 0.50 or amount > max_amount:
        return None, None, f"Amount must be between $0.50 and ${max_amount:.2f}."
    req = {"id": req_id, "amount": amount, "tap": tap, "network": "BEP20", "address": wallet}
    return req, user, None

_index_cache = {"mtime": None, "raw": b"", "gz": b""}
def _index_bytes():
    # Serve from memory, pre-gzipped: 111KB page -> ~31KB on slow mobile
    # networks. Reloads automatically if index.html changes on disk.
    mtime = os.path.getmtime("index.html")
    if _index_cache["mtime"] != mtime:
        with open("index.html", "rb") as f:
            raw = f.read()
        _index_cache.update(mtime=mtime, raw=raw, gz=gzip.compress(raw, 6))
    return _index_cache["raw"], _index_cache["gz"]

class Handler(BaseHTTPRequestHandler):
    timeout = 30
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    def do_HEAD(self):
        # Health checks: headers only, no body, never 501.
        try:
            raw, gz = _index_bytes()
            use_gz = "gzip" in (self.headers.get("Accept-Encoding") or "")
            content = gz if use_gz else raw
            self.send_response(200)
            self.send_header("Content-type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            if use_gz:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Cache-Control",
                             "no-store, no-cache, must-revalidate, max-age=0")
            self.end_headers()
        except Exception:
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_GET(self):
        if self.path.split("?")[0] in ("/healthz", "/health"):
            body = b"TapCash ok"
            self.send_response(200)
            self.send_header("Content-type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?")[0] == "/api/withdraw/status":
            req_id = (parse_qs(urlparse(self.path).query).get("requestId") or [""])[0].strip()
            status = get_withdraw_status(req_id)
            if status is None:
                self._json(404, {"ok": False, "error": "Request not found."})
            else:
                self._json(200, {"ok": True, "requestId": req_id, "status": status})
            return
        if self.path.startswith("/reward"):
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            print("Reward for:", self.path)
            return
        try:
            raw, gz = _index_bytes()
            use_gz = "gzip" in (self.headers.get("Accept-Encoding") or "")
            content = gz if use_gz else raw
            self.send_response(200)
            self.send_header("Content-type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            if use_gz:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            # Never let Telegram's webview serve a stale index.html after
            # a loading fix: no-cache alone still allows storing.
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.end_headers()
            self.wfile.write(content)
        except:
            body = b"TapCash Bot is running!"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in ("/api/withdraw", "/api/check-channel",
                        "/api/admin-reset-check"):
            self._json(404, {"ok": False, "error": "Not found."})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length <= 0 or length > 16384:
                raise ValueError("bad length")
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self._json(400, {"ok": False, "error": "Invalid request."})
            return
        if path == "/api/check-channel":
            user, error = validate_channel_check_payload(data, TOKEN)
            if error:
                self._json(400, {"ok": False, "error": error})
                return
            joined, check_error = check_channel_membership(user.id)
            if joined is None:
                self._json(502, {"ok": False, "error": check_error})
                return
            self._json(200, {"ok": True, "joined": joined,
                             "channel": TELEGRAM_CHANNEL})
            return
        if path == "/api/admin-reset-check":
            reset, error = validate_admin_reset_payload(data, TOKEN)
            if error:
                self._json(400, {"ok": False, "reset": False, "error": error})
                return
            self._json(200, {"ok": True, "reset": reset})
            return
        req, user, error = validate_withdraw_payload(data, TOKEN)
        if error:
            self._json(400, {"ok": False, "error": error})
            return
        with _seen_lock:
            if req["id"] in _seen_withdraw_ids:
                self._json(200, {"ok": True, "requestId": req["id"],
                                 "status": get_withdraw_status(req["id"]) or "Pending", "duplicate": True})
                return
            _seen_withdraw_ids.add(req["id"])
        limit_error = daily_limit_error(user.id, req["amount"], verified=True)
        if limit_error:
            with _seen_lock:
                _seen_withdraw_ids.discard(req["id"])
            self._json(400, {"ok": False, "error": limit_error})
            return
        store_withdraw_request(req, user)
        try:
            delivered = forward_withdraw_request(req, user)
        except Exception:
            delivered = False
        if not delivered:
            remove_withdraw_request(req["id"])
            self._json(502, {"ok": False, "error": "Could not submit your withdrawal. Your TAP was not deducted. Try again later."})
            return
        self._json(200, {"ok": True, "requestId": req["id"], "status": "Pending"})

    def log_message(self, format, *args):
        pass

class _Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

def run_server():
    port = int(os.environ.get("PORT", 10000))
    # Warm the gzipped index cache before accepting traffic so the very
    # first player after a restart/spin-up gets a fast first response.
    try:
        _index_bytes()
    except Exception:
        pass
    # Threaded: one slow/hung phone connection must never block every
    # other player on a blank loading screen (single-threaded HTTPServer did).
    server = _Server(("0.0.0.0", port), Handler)
    server.serve_forever()

threading.Thread(target=run_server, daemon=True).start()

WEBAPP_URL = os.environ.get("WEBAPP_URL", "https://tapcash-2.onrender.com")
# Owner's numeric Telegram ID. Set ADMIN_ID in Render > Environment.
# The owner can get it by sending /myid to the bot. Never hard-code the bot token.
def parse_withdraw_text(text):
    """Parse the request text the game copies for the user to paste here.
    Returns a dict, or None if this is not a valid withdrawal request."""
    if not text or "TapCash Arena withdrawal request" not in text:
        return None
    def grab(label):
        m = re.search(label + r":\s*(.+)", text)
        return m.group(1).strip() if m else ""
    req_id = grab("Request ID")
    amount_m = re.search(r"Amount:\s*\$?([0-9]+(?:\.[0-9]{1,2})?)", text)
    address = grab("Wallet address")
    if not req_id or not amount_m or not BEP20_RE.match(address):
        return None
    amount = float(amount_m.group(1))
    if amount < 0.50 or amount > 3.00:
        return None
    return {"id": req_id, "amount": amount, "network": "BEP20", "address": address}

def parse_withdraw_data(raw):
    """Parse Telegram WebApp sendData JSON from the game, if it ever arrives."""
    try:
        data = json.loads(raw or "")
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("type") != "withdraw_request":
        return None
    r = data.get("request") or {}
    address = str(r.get("address", "")).strip()
    try:
        amount = float(r.get("amount"))
    except Exception:
        return None
    if not r.get("id") or not BEP20_RE.match(address) or amount < 0.50 or amount > 3.00:
        return None
    return {"id": str(r["id"]), "amount": amount, "network": "BEP20", "address": address}

def forward_withdraw_request(req, user):
    """Send the request to the owner with Sent / Decline buttons.
    Returns True only if it was actually delivered to the admin chat."""
    if not ADMIN_ID:
        return False
    username = ("@" + user.username) if getattr(user, "username", None) else "(no username)"
    # HTML parse mode so the wallet address is <code> = tap-to-copy in
    # Telegram (no manual copying mistakes). Escape all user-supplied fields.
    text = (
        "💰 New TapCash withdrawal request\n\n"
        f"Request ID: {html.escape(str(req['id']))}\n"
        f"Amount: ${req['amount']:.2f} USDT\n"
        "Network: BEP20 (BNB Smart Chain)\n"
        f"Wallet address (tap to copy):\n<code>{html.escape(str(req['address']))}</code>\n"
        f"From: {html.escape(str(user.first_name or ''))} {html.escape(username)}\n"
        f"Telegram ID: {user.id}\n\n"
        "Check the address and network carefully before paying. "
        "Tap Sent only after you have actually sent the USDT. Tap Decline if you will not pay this request."
    )
    markup = types.InlineKeyboardMarkup()
    markup.add(
        types.InlineKeyboardButton("✅ Sent", callback_data=f"wd_sent:{user.id}:{req['id'][:40]}"),
        types.InlineKeyboardButton("❌ Decline", callback_data=f"wd_decline:{user.id}:{req['id'][:40]}"),
    )
    bot.send_message(int(ADMIN_ID), text, reply_markup=markup, parse_mode="HTML")
    return True

def handle_withdraw_request(req, message):
    if req is None:
        bot.reply_to(message, "⚠️ I could not read that withdrawal request. "
                               "Please copy it again from the game and paste the full text here.")
        return
    if req["id"] not in _seen_withdraw_ids:
        limit_error = daily_limit_error(message.from_user.id, req["amount"], verified=True)
        if limit_error:
            bot.reply_to(message, "⚠️ " + limit_error)
            return
        store_withdraw_request(req, message.from_user)
    try:
        delivered = forward_withdraw_request(req, message.from_user)
    except Exception:
        delivered = False
    if not delivered:
        remove_withdraw_request(req["id"])
    if delivered:
        bot.reply_to(message, f"✅ Withdrawal Pending\n"
                               f"Request ID: {req['id']}\n"
                               f"Amount: ${req['amount']:.2f} USDT (BEP20)\n"
                               "Check your withdrawal history in the app for updates.")
    else:
        bot.reply_to(message, "⚠️ Your withdrawal could not be submitted yet. "
                               "Please keep your request text safe and try again later.")

bot = telebot.TeleBot(TOKEN)

def parse_ref_code(text, user_id=None):
    """Extract a valid referral code from a /start payload, e.g. '/start ref_123'.
    Returns the code, or None for missing/invalid/self-referral payloads."""
    parts = (text or "").split()
    if len(parts) < 2:
        return None
    m = re.match(r"^ref_([A-Za-z0-9]{3,32})$", parts[1])
    if not m:
        return None
    code = m.group(1)
    if user_id is not None and code == str(user_id):
        return None
    return code

def main_menu(ref_code=None):
    webapp_url = WEBAPP_URL
    if ref_code:
        sep = "&" if "?" in webapp_url else "?"
        webapp_url = f"{webapp_url}{sep}startapp=ref_{ref_code}"
    markup = types.InlineKeyboardMarkup()
    markup.add(
        types.InlineKeyboardButton("▶️ PLAY TAPCASH ARENA", web_app=types.WebAppInfo(url=webapp_url))
    )
    markup.add(
        types.InlineKeyboardButton("✈️ Join Telegram Channel", url=TELEGRAM_CHANNEL_URL),
        types.InlineKeyboardButton("💬 Join WhatsApp Channel", url=WHATSAPP_CHANNEL_URL),
    )
    return markup

def start_text(name):
    return (
        "🪙✨ TAPCASH ARENA ✨🪙\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Welcome, {name}! 👋\n\n"
        "Tap the coin, play Arena games, watch ads and earn TAP every day. 💰\n\n"
        "🏆 How it works:\n"
        "👆 Tap & play games to earn TAP\n"
        "👥 Invite friends and earn 20% bonus\n"
        "💸 5,000 TAP = $1 USDT (BEP20)\n"
        "🎁 First withdrawal from just $0.50\n\n"
        "🔓 To unlock the game, join our Telegram and WhatsApp channels "
        "inside the app — it takes less than a minute.\n\n"
        "👇 Press PLAY below to start earning!"
    )

@bot.message_handler(commands=['start'])
def start(message):
    name = message.from_user.first_name or "Player"
    ref_code = parse_ref_code(message.text, message.from_user.id)
    bot.send_message(message.chat.id, start_text(name), reply_markup=main_menu(ref_code))

@bot.message_handler(commands=['privacy'])
def privacy(message):
    text = "TapCash Arena Privacy Policy:\n\n"
    text += "We only use your Telegram ID.\n"
    text += "We save your game progress.\n"
    text += "We do not collect password."
    bot.send_message(message.chat.id, text)

@bot.message_handler(commands=['about'])
def about(message):
    text = "About TapCash Arena:\n\n"
    text += "TapCash Arena is a fun game.\n"
    text += "Play, level up and collect Coins."
    bot.send_message(message.chat.id, text)

@bot.message_handler(commands=['help'])
def help_cmd(message):
    text = "Tap /start to open game.\n"
    text += "Tap /about for info.\n"
    text += "Tap /privacy for policy."
    bot.send_message(message.chat.id, text)

@bot.message_handler(commands=['myid'])
def myid(message):
    bot.reply_to(message, f"Your Telegram ID is: {message.from_user.id}\n"
                           "Owner: put this number in Render as ADMIN_ID so withdrawal requests reach you.")

@bot.message_handler(content_types=['web_app_data'])
def web_app_data(message):
    handle_withdraw_request(parse_withdraw_data(message.web_app_data.data), message)

@bot.message_handler(func=lambda m: bool(m.text) and "TapCash Arena withdrawal request" in m.text)
def pasted_withdraw_request(message):
    handle_withdraw_request(parse_withdraw_text(message.text), message)

@bot.message_handler(commands=['wddecline', 'wdsent'])
def withdraw_decision_command(message):
    """Admin recovery for requests decided before the store-wipe fix:
    /wddecline WD-XXXX or /wdsent WD-XXXX recreates the status record
    so the player's app syncs (and refunds TAP on Declined)."""
    if not ADMIN_ID or str(message.from_user.id) != ADMIN_ID:
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not re.match(r"^WD-[A-Z0-9]{4,32}$", parts[1].strip().upper()):
        bot.reply_to(message, "Usage: /wddecline WD-REQUESTID  or  /wdsent WD-REQUESTID")
        return
    status = "Declined" if parts[0].lower().startswith("/wddecline") else "Sent"
    rec, changed = set_withdraw_status(parts[1].strip().upper(), status)
    bot.reply_to(message, f"{'Marked' if changed else 'Already'} {rec.get('status')}: {rec['id']}")

@bot.callback_query_handler(func=lambda c: c.data.startswith(("wd_sent:", "wd_decline:", "wd_paid:", "wd_reject:")))
def withdraw_decision(call):
    if not ADMIN_ID or str(call.from_user.id) != ADMIN_ID:
        bot.answer_callback_query(call.id, "Only the admin can do this.")
        return
    action, user_id, req_id = call.data.split(":", 2)
    sent = action in ("wd_sent", "wd_paid")
    status = "Sent" if sent else "Declined"
    # Recover amount/address from the admin message so a record can be
    # recreated if a redeploy wiped the store before this decision.
    msg_text = getattr(call.message, "text", "") or ""
    amt_m = re.search(r"Amount:\s*\$([0-9]+(?:\.[0-9]{1,2})?)", msg_text)
    addr_m = re.search(r"0x[0-9a-fA-F]{40}", msg_text)
    rec, changed = set_withdraw_status(
        req_id, status, user_id=user_id,
        amount=float(amt_m.group(1)) if amt_m else None,
        address=addr_m.group(0) if addr_m else None)
    if rec is not None and not changed:
        bot.answer_callback_query(call.id, f"Already {rec.get('status')}.")
        return
    # No Telegram message to player: status shows in app withdrawal history.
    bot.answer_callback_query(call.id, f"Marked {status}")
    try:
        bot.edit_message_text(call.message.text + (f"\n\n✅ Marked SENT by admin." if sent
                                                   else "\n\n❌ Declined by admin."),
                              call.message.chat.id, call.message.message_id)
    except Exception:
        pass

if should_poll_bot():
    print("TapCash Arena Bot is running...")
    bot.infinity_polling()
else:
    print("Duplicate TapCash service: web server only, bot polling disabled "
          "so the main tapcash-2 service owns the bot.")
    threading.Event().wait()
