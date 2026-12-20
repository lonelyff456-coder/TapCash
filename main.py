import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import telebot
from telebot import types

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/reward"):
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok": true}')
            print("Reward for:", self.path)
            return
        try:
            with open("index.html", "rb") as f:
                content = f.read()
            self.send_response(200)
            self.send_header("Content-type", "text/html")
            self.end_headers()
            self.wfile.write(content)
        except:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"TapCash Bot is running!")
    def log_message(self, format, *args):
        pass

def run_server():
    port = int(os.environ.get("PORT", 10000))
    HTTPServer(("0.0.0.0", port), Handler).serve_forever()

threading.Thread(target=run_server, daemon=True).start()

TOKEN = os.environ.get("BOT_TOKEN", "")
WEBAPP_URL = os.environ.get("WEBAPP_URL", "https://tapcash-liq6.onrender.com")
# Owner's numeric Telegram ID. Set ADMIN_ID in Render > Environment.
# The owner can get it by sending /myid to the bot. Never hard-code the bot token.
ADMIN_ID = os.environ.get("ADMIN_ID", "").strip()

BEP20_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")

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
    """Send the request to the owner with Paid / Reject buttons.
    Returns True only if it was actually delivered to the admin chat."""
    if not ADMIN_ID:
        return False
    username = ("@" + user.username) if getattr(user, "username", None) else "(no username)"
    text = (
        "💰 New TapCash withdrawal request\n\n"
        f"Request ID: {req['id']}\n"
        f"Amount: ${req['amount']:.2f} USDT\n"
        "Network: BEP20 (BNB Smart Chain)\n"
        f"Wallet address: {req['address']}\n"
        f"From: {user.first_name} {username}\n"
        f"Telegram ID: {user.id}\n\n"
        "Check the address and network carefully before paying. "
        "Tap Paid only after you have actually sent the USDT."
    )
    markup = types.InlineKeyboardMarkup()
    markup.add(
        types.InlineKeyboardButton("✅ Paid", callback_data=f"wd_paid:{user.id}:{req['id'][:40]}"),
        types.InlineKeyboardButton("❌ Reject", callback_data=f"wd_reject:{user.id}:{req['id'][:40]}"),
    )
    bot.send_message(int(ADMIN_ID), text, reply_markup=markup)
    return True

def handle_withdraw_request(req, message):
    if req is None:
        bot.reply_to(message, "⚠️ I could not read that withdrawal request. "
                               "Please copy it again from the game and paste the full text here.")
        return
    try:
        delivered = forward_withdraw_request(req, message.from_user)
    except Exception:
        delivered = False
    if delivered:
        bot.reply_to(message, f"✅ Withdrawal request {req['id']} received and sent to the admin.\n"
                               f"Amount: ${req['amount']:.2f} USDT (BEP20)\n"
                               "Status: Pending — you will get a message here when it is paid.")
    else:
        bot.reply_to(message, "⚠️ The admin receiving account is not set up yet, so your request "
                               "has NOT been delivered. Please keep your request text safe and try again later.")

bot = telebot.TeleBot(TOKEN)

def main_menu():
    markup = types.InlineKeyboardMarkup()
    markup.add(
        types.InlineKeyboardButton("PLAY TAPCASH ARENA", web_app=types.WebAppInfo(url=WEBAPP_URL))
    )
    return markup

@bot.message_handler(commands=['start'])
def start(message):
    name = message.from_user.first_name
    text = f"Welcome {name} to TapCash Arena!\n\n"
    text += "Play the tapping game.\n"
    text += "Collect Coins and level up.\n"
    text += "Get bonus Energy.\n\n"
    text += "Press PLAY below to open the game."
    bot.send_message(message.chat.id, text, reply_markup=main_menu())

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

@bot.callback_query_handler(func=lambda c: c.data.startswith(("wd_paid:", "wd_reject:")))
def withdraw_decision(call):
    if not ADMIN_ID or str(call.from_user.id) != ADMIN_ID:
        bot.answer_callback_query(call.id, "Only the admin can do this.")
        return
    action, user_id, req_id = call.data.split(":", 2)
    paid = action == "wd_paid"
    try:
        bot.send_message(int(user_id),
                         (f"🎉 Your TapCash withdrawal {req_id} has been PAID. "
                          "Please check your USDT wallet (BEP20).") if paid else
                         (f"❌ Your TapCash withdrawal {req_id} was rejected by the admin. "
                          "Please contact the admin if you think this is a mistake."))
    except Exception:
        pass
    bot.answer_callback_query(call.id, "Done")
    try:
        bot.edit_message_text(call.message.text + ("\n\n✅ Marked PAID by admin." if paid
                                                   else "\n\n❌ Rejected by admin."),
                              call.message.chat.id, call.message.message_id)
    except Exception:
        pass

print("TapCash Arena Bot is running...")
bot.infinity_polling()
