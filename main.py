# ==============================================
# Render Bot - نسخه اسکرین‌شات
# دریافت عکس سیگنال از تلگرام -> خواندن با AI بینایی -> ارسال به همروش (اسپات، بدون اهرم)
# ==============================================
import os
import re
import json
import time
import base64
import logging
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime
from typing import Optional, Dict

import requests
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s | %(levelname)s | %(message)s',
    handlers=[logging.FileHandler("render_bot.log", encoding='utf-8'), logging.StreamHandler()]
)
logger = logging.getLogger(__name__)


class Config:
    TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
    # فقط پیام‌های این چت‌ها پذیرفته می‌شود (آیدی عددی، چند تا را با کاما جدا کن)
    ALLOWED_CHAT_IDS = [x.strip() for x in os.getenv("ALLOWED_CHAT_IDS", os.getenv("TELEGRAM_PERSONAL_ID", "")).split(",") if x.strip()]
    TELEGRAM_PERSONAL_ID = os.getenv("TELEGRAM_PERSONAL_ID", "")
    GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
    # لیست مدل‌های بینایی به ترتیب اولویت؛ اگر یکی در اکانتت نبود، بعدی امتحان می‌شود
    VISION_MODELS = [m.strip() for m in os.getenv(
        "VISION_MODELS",
        "qwen/qwen3.8-27b,meta-models/muse-spark-open,meta-llama/llama-4-scout-17b-16e-instruct"
    ).split(",") if m.strip()]
    HAMRAVESH_WEBHOOK_URL = os.getenv("HAMRAVESH_WEBHOOK_URL", "")
    SECRET_TOKEN = os.getenv("SECRET_TOKEN", "")
    # اگر قیمت ورود با این درصد از محدوده‌ی ورود فاصله بگیرد... (فعلاً فقط برای لاگ)
    MAX_SL_DISTANCE_PCT = float(os.getenv("MAX_SL_DISTANCE_PCT", 15))


config = Config()
TG = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}"


# ==================== تلگرام ====================
def tg_send(chat_id: str, text: str):
    if not config.TELEGRAM_BOT_TOKEN or not chat_id:
        return
    try:
        requests.post(f"{TG}/sendMessage", json={"chat_id": chat_id, "text": text}, timeout=10)
    except Exception as e:
        logger.error(f"خطا در ارسال پیام تلگرام: {e}")


def tg_download_photo(file_id: str) -> Optional[bytes]:
    try:
        r = requests.get(f"{TG}/getFile", params={"file_id": file_id}, timeout=15)
        file_path = r.json()["result"]["file_path"]
        img = requests.get(f"https://api.telegram.org/file/bot{config.TELEGRAM_BOT_TOKEN}/{file_path}", timeout=30)
        return img.content if img.status_code == 200 else None
    except Exception as e:
        logger.error(f"خطا در دانلود عکس: {e}")
        return None


# ==================== خواندن اسکرین‌شات با AI بینایی ====================
VISION_PROMPT = """This is a screenshot of a crypto trading signal card (Persian UI).
Extract the data and respond ONLY with valid JSON, no markdown, exactly these keys:
{"symbol": "e.g. BNBUSDT", "side": "LONG" or "SHORT",
 "entry_low": number, "entry_high": number,
 "tp1": number, "tp2": number, "tp3": number, "tp4": number or null,
 "sl": number, "leverage": number or null}
Rules: numbers must be plain numbers (no commas, no % signs). The percentages next to TPs are NOT prices - use the TP price values (e.g. "TP 2 · 576.84" -> tp2 = 576.84).
The labels TP1..TP4 may be arranged in a grid out of order; map by the label number, not by position.
If a value is not visible use null."""


def parse_screenshot(image_bytes: bytes) -> Optional[dict]:
    if not config.GROQ_API_KEY:
        logger.error("GROQ_API_KEY تنظیم نشده.")
        return None
    b64 = base64.b64encode(image_bytes).decode()
    headers = {"Authorization": f"Bearer {config.GROQ_API_KEY}", "Content-Type": "application/json"}

    for model in config.VISION_MODELS:
        use_json_mode = True
        for attempt in range(3):
            payload = {
                "model": model,
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": VISION_PROMPT},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
                    ]
                }],
                "temperature": 0,
                "max_tokens": 1500  # مدل‌های reasoning بخشی از توکن را برای فکر کردن مصرف می‌کنند
            }
            if use_json_mode:
                payload["response_format"] = {"type": "json_object"}
            try:
                r = requests.post("https://api.groq.com/openai/v1/chat/completions",
                                  json=payload, headers=headers, timeout=60)
                if r.status_code == 429:
                    time.sleep(3 * (attempt + 1))
                    continue
                if r.status_code in (400, 422) and use_json_mode:
                    # بعضی مدل‌ها json_object را پشتیبانی نمی‌کنند؛ بدون آن دوباره امتحان کن
                    use_json_mode = False
                    continue
                if r.status_code in (400, 403, 404):
                    logger.warning(f"مدل {model} در دسترس نیست ({r.status_code}): {r.text[:200]} - رفتن به مدل بعدی")
                    break
                if r.status_code != 200:
                    logger.error(f"خطای Groq بینایی ({model}): {r.status_code} {r.text[:300]}")
                    break
                content = (r.json()["choices"][0]["message"].get("content") or "").strip()
                content = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
                m = re.search(r"\{.*\}", content, flags=re.S)
                if not m:
                    logger.error(f"پاسخ بدون JSON از {model}: {content[:200]}")
                    break
                logger.info(f"اسکرین‌شات با مدل {model} خوانده شد.")
                return json.loads(m.group(0))
            except Exception as e:
                logger.error(f"خطا در خواندن اسکرین‌شات با {model} (تلاش {attempt + 1}): {e}")
                time.sleep(2)
    return None


def to_float(v) -> Optional[float]:
    try:
        return float(str(v).replace(",", "")) if v is not None else None
    except Exception:
        return None


def validate_signal(raw: dict) -> (Optional[dict], str):
    """اعتبارسنجی خروجی AI. فقط LONG اسپات قبول می‌شود. اهرم کاملاً نادیده گرفته می‌شود."""
    side = str(raw.get("side", "")).upper()
    if side != "LONG":
        return None, f"سیگنال {side or 'نامشخص'} است؛ اسپات فقط LONG را پشتیبانی می‌کند."

    sym = re.sub(r"[^A-Z0-9]", "", str(raw.get("symbol", "")).upper())
    if not sym.endswith("USDT") or len(sym) <= 4:
        return None, f"نماد نامعتبر: {raw.get('symbol')}"
    symbol = f"{sym[:-4]}/USDT"

    lo, hi = to_float(raw.get("entry_low")), to_float(raw.get("entry_high"))
    if lo is None and hi is None:
        return None, "محدوده‌ی ورود خوانده نشد."
    lo = lo if lo is not None else hi
    hi = hi if hi is not None else lo
    if lo > hi:
        lo, hi = hi, lo
    entry = (lo + hi) / 2

    sl = to_float(raw.get("sl"))
    tps = {i: to_float(raw.get(f"tp{i}")) for i in range(1, 5)}
    if sl is None:
        return None, "حد ضرر خوانده نشد."
    # فقط TP2 استفاده می‌شود؛ بقیه‌ی تارگت‌ها نادیده گرفته می‌شوند
    tp2 = tps[2]
    if tp2 is None:
        return None, "TP2 در اسکرین‌شات خوانده نشد."

    if not (sl < entry < tp2):
        return None, f"قیمت‌ها منطقی نیستند: SL={sl} | ورود={entry} | TP2={tp2}"
    if (entry - sl) / entry * 100 > config.MAX_SL_DISTANCE_PCT:
        return None, "فاصله‌ی حد ضرر غیرعادی زیاد است؛ احتمالاً خطای خواندن."

    return {
        "symbol": symbol, "entry": round(entry, 6), "entry_low": lo, "entry_high": hi,
        "sl": sl, "tp2": tp2,
        "ignored_leverage": raw.get("leverage")
    }, ""


# ==================== وضعیت پوزیشن‌ها (سبک) ====================
class Tracker:
    def __init__(self, path="active_real_positions.json"):
        self.path = path
        self.lock = threading.Lock()
        self.positions: Dict[str, dict] = {}
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    self.positions = json.load(f)
            except Exception:
                pass

    def _save(self):
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.positions, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"ذخیره ناموفق: {e}")

    def has(self, symbol: str) -> bool:
        with self.lock:
            return symbol in self.positions

    def open(self, symbol: str, data: dict):
        with self.lock:
            self.positions[symbol] = data
            self._save()

    def close(self, symbol: str):
        with self.lock:
            p = self.positions.pop(symbol, None)
            self._save()
            return p


tracker = Tracker()
seen_file_ids = set()


# ==================== پردازش عکس ====================
def send_to_hamravesh(payload: dict) -> bool:
    if not config.HAMRAVESH_WEBHOOK_URL:
        logger.error("HAMRAVESH_WEBHOOK_URL تنظیم نشده.")
        return False
    try:
        r = requests.post(config.HAMRAVESH_WEBHOOK_URL, json=payload,
                          headers={"X-Secret-Token": config.SECRET_TOKEN}, timeout=15)
        return r.status_code == 200
    except Exception as e:
        logger.error(f"خطا در ارسال به همروش: {e}")
        return False


def handle_photo(chat_id: str, file_id: str):
    tg_send(chat_id, "🔍 در حال خواندن اسکرین‌شات...")
    img = tg_download_photo(file_id)
    if not img:
        tg_send(chat_id, "❌ دانلود عکس ناموفق بود.")
        return
    raw = parse_screenshot(img)
    if not raw:
        tg_send(chat_id, "❌ خواندن اسکرین‌شات ناموفق بود. دوباره بفرست.")
        return
    logger.info(f"خروجی خام AI: {raw}")
    sig, err = validate_signal(raw)
    if not sig:
        tg_send(chat_id, f"⛔ سیگنال رد شد: {err}")
        return
    symbol = sig["symbol"]
    if tracker.has(symbol):
        tg_send(chat_id, f"⛔ برای {symbol} از قبل پوزیشن باز داریم؛ سیگنال جدید نادیده گرفته شد.")
        return

    # همروش از کلید tp1 به‌عنوان حد سود استفاده می‌کند → TP2 اسکرین‌شات را در آن می‌گذاریم
    first_tp = sig["tp2"]
    payload = {
        "action": "execute_trade",
        "symbol": symbol,
        "side": "BUY",              # همیشه اسپات، بدون اهرم
        "price": sig["entry"],
        "tp1": first_tp,            # = TP2 اسکرین‌شات (تنها حد سود)
        "sl": sig["sl"]
    }
    if not send_to_hamravesh(payload):
        tg_send(chat_id, "❌ ارسال به همروش ناموفق بود.")
        return
    tracker.open(symbol, {"symbol": symbol, "entry": sig["entry"], "sl": sig["sl"],
                          "tp": first_tp, "open_time": datetime.now().strftime('%Y-%m-%d %H:%M')})
    lev_note = f"\n(اهرم {sig['ignored_leverage']}x نادیده گرفته شد)" if sig["ignored_leverage"] else ""
    tg_send(chat_id, f"✅ ارسال شد به همروش (اسپات)\n{symbol}\nورود: {sig['entry_low']} – {sig['entry_high']}\n"
                     f"حد سود (TP2): {first_tp}\nSL: {sig['sl']}{lev_note}")


def telegram_loop():
    if not config.TELEGRAM_BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN تنظیم نشده.")
        return
    offset = 0
    while True:
        try:
            r = requests.get(f"{TG}/getUpdates", params={
                "offset": offset, "timeout": 25,
                "allowed_updates": json.dumps(["message", "channel_post"])
            }, timeout=35)
            if r.status_code != 200:
                time.sleep(5)
                continue
            for upd in r.json().get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message") or upd.get("channel_post")
                if not msg:
                    continue
                chat_id = str(msg["chat"]["id"])
                if config.ALLOWED_CHAT_IDS and chat_id not in config.ALLOWED_CHAT_IDS:
                    logger.warning(f"پیام از چت غیرمجاز نادیده گرفته شد: {chat_id}")
                    continue
                photos = msg.get("photo")
                doc = msg.get("document")
                file_id = None
                if photos:
                    file_id = photos[-1]["file_id"]  # بزرگ‌ترین سایز
                elif doc and str(doc.get("mime_type", "")).startswith("image/"):
                    file_id = doc["file_id"]
                if not file_id or file_id in seen_file_ids:
                    continue
                seen_file_ids.add(file_id)
                threading.Thread(target=handle_photo, args=(chat_id, file_id), daemon=True).start()
        except Exception as e:
            logger.error(f"خطا در حلقه تلگرام: {e}")
            time.sleep(8)


# ==================== وب‌هوک برگشتی از همروش ====================
class Handler(BaseHTTPRequestHandler):
    def _ok(self, body: dict):
        self.send_response(200)
        self.send_header("Content-type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Render screenshot bot is alive")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_POST(self):
        try:
            # بدون توکن، هر درخواستی رد می‌شود (حتی اگر SECRET_TOKEN خالی باشد)
            if not config.SECRET_TOKEN or self.headers.get("X-Secret-Token") != config.SECRET_TOKEN:
                self.send_response(403)
                self.end_headers()
                return
            length = int(self.headers.get('Content-Length', 0))
            if not length:
                return self._ok({"status": "ok"})
            data = json.loads(self.rfile.read(length).decode())
            action = data.get("action")
            symbol = data.get("symbol") or ""

            if action == "ping":
                return self._ok({"status": "pong"})

            if action == "close_trade":
                tracker.close(symbol)
                pnl = float(data.get("pnl") or 0)
                emoji = "✅" if pnl >= 0 else "❌"
                tg_send(config.TELEGRAM_PERSONAL_ID,
                        f"{emoji} معامله {symbol} بسته شد\nقیمت خروج: {data.get('exit_price')}\nنتیجه: {pnl:+.2f}%")
            elif action == "trade_failed":
                tracker.close(symbol)
                tg_send(config.TELEGRAM_PERSONAL_ID, f"⚠️ همروش نتوانست خرید {symbol} را اجرا کند.")
            self._ok({"status": "received"})
        except Exception as e:
            logger.error(f"خطا در وب‌هوک: {e}")
            self.send_response(500)
            self.end_headers()

    def log_message(self, *a):
        return


def start_server():
    port = int(os.environ.get("PORT", 10000))
    HTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    threading.Thread(target=start_server, daemon=True).start()
    logger.info("ربات اسکرین‌شات رندر فعال شد.")
    tg_send(config.TELEGRAM_PERSONAL_ID, "🚀 ربات روشن شد؛ اسکرین‌شات سیگنال را بفرست.")
    try:
        telegram_loop()
    except KeyboardInterrupt:
        pass
