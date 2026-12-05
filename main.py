# ==============================================
# Render Bot - نسخه اسکرین‌شات + انتخاب حد سود با دکمه
# عکس سیگنال -> خواندن با AI بینایی -> دکمه‌های انتخاب حد سود -> همروش (اسپات، بدون اهرم)
# ==============================================
import os
import re
import json
import time
import uuid
import base64
import logging
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime
from typing import Optional, Dict, Tuple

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
    ALLOWED_CHAT_IDS = [x.strip() for x in os.getenv("ALLOWED_CHAT_IDS", os.getenv("TELEGRAM_PERSONAL_ID", "")).split(",") if x.strip()]
    TELEGRAM_PERSONAL_ID = os.getenv("TELEGRAM_PERSONAL_ID", "")
    GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
    VISION_MODELS = [m.strip() for m in os.getenv(
        "VISION_MODELS",
        "qwen/qwen3.8-27b,meta-models/muse-spark-open,meta-llama/llama-4-scout-17b-16e-instruct"
    ).split(",") if m.strip()]
    TEXT_MODELS = [m.strip() for m in os.getenv(
        "TEXT_MODELS", "openai/gpt-oss-120b,qwen/qwen3.8-27b"
    ).split(",") if m.strip()]
    HAMRAVESH_WEBHOOK_URL = os.getenv("HAMRAVESH_WEBHOOK_URL", "")
    SECRET_TOKEN = os.getenv("SECRET_TOKEN", "")
    MAX_SL_DISTANCE_PCT = float(os.getenv("MAX_SL_DISTANCE_PCT", 15))
    # بعد از این مدت دکمه‌ها منقضی می‌شوند (قیمت بازار عوض شده)
    PENDING_TTL_MIN = int(os.getenv("PENDING_TTL_MIN", 30))
    MARKET_EXCHANGE = os.getenv("MARKET_EXCHANGE", "coinex")
    # گزینه‌ی «نزدیک TP1»: چند درصد بالاتر از TP1 (کارمزد رفت‌وبرگشت والکس = ۰٫۲۳٪)
    FEE_COVER_PCT = float(os.getenv("FEE_COVER_PCT", 0.23))


config = Config()
TG = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}"


# ==================== تلگرام ====================
def tg_send(chat_id: str, text: str, reply_markup: Optional[dict] = None) -> Optional[int]:
    if not config.TELEGRAM_BOT_TOKEN or not chat_id:
        return None
    try:
        payload = {"chat_id": chat_id, "text": text}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        r = requests.post(f"{TG}/sendMessage", json=payload, timeout=10)
        return r.json().get("result", {}).get("message_id")
    except Exception as e:
        logger.error(f"خطا در ارسال پیام تلگرام: {e}")
        return None


def tg_answer_callback(cq_id: str, text: str = ""):
    try:
        requests.post(f"{TG}/answerCallbackQuery", json={"callback_query_id": cq_id, "text": text}, timeout=8)
    except Exception as e:
        logger.error(f"خطا در answerCallbackQuery: {e}")


def tg_clear_keyboard(chat_id: str, message_id: int):
    try:
        requests.post(f"{TG}/editMessageReplyMarkup",
                      json={"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}},
                      timeout=8)
    except Exception as e:
        logger.error(f"خطا در پاک کردن دکمه‌ها: {e}")


def tg_download_photo(file_id: str) -> Optional[bytes]:
    try:
        r = requests.get(f"{TG}/getFile", params={"file_id": file_id}, timeout=15)
        file_path = r.json()["result"]["file_path"]
        img = requests.get(f"https://api.telegram.org/file/bot{config.TELEGRAM_BOT_TOKEN}/{file_path}", timeout=30)
        return img.content if img.status_code == 200 else None
    except Exception as e:
        logger.error(f"خطا در دانلود عکس: {e}")
        return None


# ==================== Groq (متن و بینایی) با fallback بین مدل‌ها ====================
def groq_chat_json(models: list, content, max_tokens: int = 1500, temperature: float = 0) -> Optional[dict]:
    if not config.GROQ_API_KEY:
        logger.error("GROQ_API_KEY تنظیم نشده.")
        return None
    headers = {"Authorization": f"Bearer {config.GROQ_API_KEY}", "Content-Type": "application/json"}
    for model in models:
        use_json_mode = True
        for attempt in range(3):
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": content}],
                "temperature": temperature,
                "max_tokens": max_tokens
            }
            if model.startswith("openai/gpt-oss"):
                payload["reasoning_effort"] = "low"
            if use_json_mode:
                payload["response_format"] = {"type": "json_object"}
            try:
                r = requests.post("https://api.groq.com/openai/v1/chat/completions",
                                  json=payload, headers=headers, timeout=60)
                if r.status_code == 429:
                    time.sleep(3 * (attempt + 1))
                    continue
                if r.status_code in (400, 422) and use_json_mode:
                    use_json_mode = False
                    continue
                if r.status_code in (400, 403, 404):
                    logger.warning(f"مدل {model} در دسترس نیست ({r.status_code}): {r.text[:200]} - مدل بعدی")
                    break
                if r.status_code != 200:
                    logger.error(f"خطای Groq ({model}): {r.status_code} {r.text[:300]}")
                    break
                text = (r.json()["choices"][0]["message"].get("content") or "").strip()
                text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
                m = re.search(r"\{.*\}", text, flags=re.S)
                if not m:
                    logger.error(f"پاسخ بدون JSON از {model}: {text[:200]}")
                    break
                logger.info(f"پاسخ Groq با مدل {model} دریافت شد.")
                return json.loads(m.group(0))
            except Exception as e:
                logger.error(f"خطا در Groq با {model} (تلاش {attempt + 1}): {e}")
                time.sleep(2)
    return None


VISION_PROMPT = """This is a screenshot of a crypto trading signal card (Persian UI).
Extract the data and respond ONLY with valid JSON, no markdown, exactly these keys:
{"symbol": "e.g. BNBUSDT", "side": "LONG" or "SHORT",
 "entry_low": number, "entry_high": number,
 "tp1": number, "tp2": number, "tp3": number or null, "tp4": number or null,
 "sl": number, "leverage": number or null}
Rules: numbers must be plain numbers (no commas, no % signs). The percentages next to TPs are NOT prices - use the TP price values (e.g. "TP 2 · 576.84" -> tp2 = 576.84).
The labels TP1..TP4 may be arranged in a grid out of order; map by the label number, not by position.
If a value is not visible use null."""


def parse_screenshot(image_bytes: bytes) -> Optional[dict]:
    b64 = base64.b64encode(image_bytes).decode()
    content = [
        {"type": "text", "text": VISION_PROMPT},
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
    ]
    return groq_chat_json(config.VISION_MODELS, content, max_tokens=1500, temperature=0)


def to_float(v) -> Optional[float]:
    try:
        return float(str(v).replace(",", "")) if v is not None else None
    except Exception:
        return None


def validate_signal(raw: dict) -> Tuple[Optional[dict], str]:
    """فقط LONG اسپات. اهرم نادیده گرفته می‌شود. TP1 و TP2 هر دو لازمند (برای گزینه‌های انتخاب)."""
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
    tp1, tp2 = to_float(raw.get("tp1")), to_float(raw.get("tp2"))
    if sl is None:
        return None, "حد ضرر خوانده نشد."
    if tp1 is None or tp2 is None:
        return None, "TP1 یا TP2 در اسکرین‌شات خوانده نشد."
    if not (sl < entry < tp1 < tp2):
        return None, f"قیمت‌ها منطقی نیستند: SL={sl} | ورود={entry} | TP1={tp1} | TP2={tp2}"
    if (entry - sl) / entry * 100 > config.MAX_SL_DISTANCE_PCT:
        return None, "فاصله‌ی حد ضرر غیرعادی زیاد است؛ احتمالاً خطای خواندن."

    return {
        "symbol": symbol, "entry": round(entry, 6), "entry_low": lo, "entry_high": hi,
        "sl": sl, "tp1": tp1, "tp2": tp2, "ignored_leverage": raw.get("leverage")
    }, ""


# ==================== داده‌ی بازار (برای گزینه‌های ۳ و ۴) ====================
_exchange = None


def get_exchange():
    global _exchange
    if _exchange is None:
        import ccxt
        _exchange = getattr(ccxt, config.MARKET_EXCHANGE)({'enableRateLimit': True, 'options': {'defaultType': 'spot'}})
    return _exchange


def _ema(vals, span):
    k = 2 / (span + 1)
    e = vals[0]
    for v in vals[1:]:
        e = v * k + e * (1 - k)
    return e


def _rsi(closes, n=14):
    diffs = [closes[i] - closes[i - 1] for i in range(len(closes) - n, len(closes))]
    gain = sum(d for d in diffs if d > 0) / n
    loss = sum(-d for d in diffs if d < 0) / n
    if loss == 0:
        return 100.0
    return 100 - 100 / (1 + gain / loss)


def _atr(candles, n=14):
    trs = []
    for i in range(len(candles) - n, len(candles)):
        h, l, pc = candles[i][2], candles[i][3], candles[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs) / n


def get_market_snapshot(symbol: str) -> Optional[dict]:
    try:
        ex = get_exchange()
        c15 = ex.fetch_ohlcv(symbol, '15m', limit=120)
        c1h = ex.fetch_ohlcv(symbol, '1h', limit=100)
        if len(c15) < 60 or len(c1h) < 60:
            return None
        closes = [c[4] for c in c15]
        try:
            price = float(ex.fetch_ticker(symbol)['last'])
        except Exception:
            price = closes[-1]
        vols = [c[5] for c in c15]
        base_vol = sum(vols[-22:-2]) / 20
        closes_1h = [c[4] for c in c1h]
        return {
            "price": price,
            "rsi_15m": round(_rsi(closes), 1),
            "atr_15m": _atr(c15),
            "ema20_15m": _ema(closes, 20),
            "ema50_15m": _ema(closes, 50),
            "volume_ratio": round(vols[-2] / base_vol, 2) if base_vol else None,
            "recent_high_40c": max(c[2] for c in c15[-40:]),
            "trend_1h": "UP" if _ema(closes_1h, 20) > _ema(closes_1h, 50) else "DOWN",
            "change_1h_pct": round((closes_1h[-1] - closes_1h[-2]) / closes_1h[-2] * 100, 2),
        }
    except Exception as e:
        logger.error(f"خطا در دریافت داده‌ی بازار {symbol}: {e}")
        return None


def get_live_price(symbol: str) -> Optional[float]:
    """فقط قیمت لحظه‌ای (سریع‌تر از snapshot کامل) - برای گزینه‌هایی که اندیکاتور نمی‌خواهند."""
    try:
        return float(get_exchange().fetch_ticker(symbol)['last'])
    except Exception as e:
        logger.error(f"خطا در دریافت قیمت لحظه‌ای {symbol}: {e}")
        return None


def compute_near_tp1(sig: dict) -> Tuple[float, str]:
    """کمی بالاتر از TP1، فقط به‌اندازه‌ی پوشش اختلاف کارمزد (سقف: ۳۰٪ فاصله‌ی TP1 تا TP2)."""
    tp1, tp2 = sig["tp1"], sig["tp2"]
    target = tp1 * (1 + config.FEE_COVER_PCT / 100)
    cap = tp1 + 0.3 * (tp2 - tp1)
    note = f"TP1 + {config.FEE_COVER_PCT}% برای پوشش اختلاف کارمزد"
    if target > cap:
        target = cap
        note += " (به سقف ۳۰٪ فاصله‌ی TP1 تا TP2 محدود شد)"
    return round(target, 6), note


def compute_middle_tp(sig: dict, snap: Optional[dict]) -> Tuple[float, str]:
    """نقطه‌ای بین TP1 و TP2 بر اساس شرایط واقعی بازار (مومنتوم، RSI، حجم، مقاومت، دسترس‌پذیری با ATR)."""
    tp1, tp2 = sig["tp1"], sig["tp2"]
    if not snap:
        return round((tp1 + tp2) / 2, 6), "داده‌ی بازار در دسترس نبود؛ وسط ساده‌ی TP1 و TP2 استفاده شد."

    f = 0.5
    notes = []
    price = snap["price"]
    up = snap["ema20_15m"] > snap["ema50_15m"] and snap["trend_1h"] == "UP"
    if up and 48 <= snap["rsi_15m"] <= 68 and (snap["volume_ratio"] or 0) >= 1.0:
        f += 0.2
        notes.append("مومنتوم صعودی و حجم مناسب")
    elif snap["trend_1h"] == "DOWN" or snap["ema20_15m"] < snap["ema50_15m"]:
        f -= 0.25
        notes.append("روند کوتاه‌مدت ضعیف")
    if snap["rsi_15m"] > 72:
        f -= 0.2
        notes.append("RSI بالا (اشباع خرید)")
    if (snap["volume_ratio"] or 1) < 0.7:
        f -= 0.1
        notes.append("حجم کم")
    f = max(0.15, min(0.85, f))
    target = tp1 + f * (tp2 - tp1)

    res = snap["recent_high_40c"]
    if price < res and tp1 < res < tp2:
        capped = res * 0.998
        if capped < target:
            target = capped
            notes.append("نزدیک مقاومت اخیر")

    reach = price + 4 * snap["atr_15m"]
    if reach < target:
        target = reach
        notes.append("محدود به برد محتمل ATR")

    target = max(tp1, min(target, tp2))
    return round(target, 6), (" | ".join(notes) or "شرایط خنثی (حدود وسط)")


def ai_decide_tp(sig: dict, snap: Optional[dict]) -> Tuple[str, str]:
    """AI بین TP1 و TP2 انتخاب می‌کند. اگر AI در دسترس نبود → TP1 (محافظه‌کارانه)."""
    if not snap:
        return "TP1", "داده‌ی بازار در دسترس نبود؛ گزینه‌ی محافظه‌کارانه (TP1) انتخاب شد."
    ctx = {
        "symbol": sig["symbol"], "entry_range": [sig["entry_low"], sig["entry_high"]],
        "tp1": sig["tp1"], "tp2": sig["tp2"], "sl": sig["sl"],
        "market_now": {k: (round(v, 6) if isinstance(v, float) else v) for k, v in snap.items()}
    }
    prompt = f"""You are a pragmatic spot crypto trader. A long spot trade is about to be opened (no leverage).
Decide whether the whole position should take profit at TP1 (closer, safer) or TP2 (farther, bigger), based ONLY on the real current market data below (momentum, RSI, volume, 1h trend, nearby resistance via recent_high_40c, and how reachable each target is relative to ATR).
Prefer TP2 only if the market clearly supports continuation; otherwise TP1.
Data: {json.dumps(ctx)}
Respond ONLY JSON: {{"choice": "TP1" or "TP2", "reason": "one short sentence in Persian"}}"""
    res = groq_chat_json(config.TEXT_MODELS, prompt, max_tokens=800, temperature=0.2)
    if not res or str(res.get("choice", "")).upper() not in ("TP1", "TP2"):
        return "TP1", "AI در دسترس نبود؛ گزینه‌ی محافظه‌کارانه (TP1) انتخاب شد."
    return str(res["choice"]).upper(), str(res.get("reason", ""))[:200]


# ==================== وضعیت پوزیشن‌ها ====================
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
pending: Dict[str, dict] = {}
pending_lock = threading.Lock()


# ==================== ارسال به همروش ====================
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


def execute_trade(chat_id: str, sig: dict, tp: float, price: Optional[float], note: str, adapt: bool = False):
    symbol = sig["symbol"]
    payload = {
        "action": "execute_trade",
        "symbol": symbol,
        "side": "BUY",                      # همیشه اسپات، بدون اهرم
        "price": price if price else sig["entry"],
        "tp1": tp,                          # همروش این کلید را به‌عنوان حد سود می‌خواند
        "sl": sig["sl"]
    }
    if adapt:
        # همروش با قیمت لحظه‌ای والکس نسبت می‌گیرد و TP/SL را متناسب می‌کند
        payload["adapt_to_wallex"] = True
        payload["ref_price"] = price        # قیمت جهانی لحظه‌ی کلیک (مرجع)

    # ثبت پوزیشن «قبل» از ارسال: همروش در همان درخواست ممکن است trade_failed برگرداند
    # و اگر بعد از ارسال ثبت کنیم، پوزیشن ساختگی باقی می‌ماند.
    tracker.open(symbol, {"symbol": symbol, "entry": payload["price"], "sl": sig["sl"],
                          "tp": tp, "wallex_adapted": adapt,
                          "open_time": datetime.now().strftime('%Y-%m-%d %H:%M')})
    if not send_to_hamravesh(payload):
        tracker.close(symbol)
        tg_send(chat_id, "❌ ارسال به همروش ناموفق بود.")
        return
    lev_note = f"\n(اهرم {sig['ignored_leverage']}x نادیده گرفته شد)" if sig.get("ignored_leverage") else ""
    mode = "🇮🇷 متناسب با قیمت والکس (محاسبه در همروش)" if adapt else "اعداد اصلی سیگنال"
    tg_send(chat_id, f"✅ ارسال شد به همروش (اسپات) - {mode}\n{symbol}\nقیمت مرجع: {payload['price']}\n"
                     f"حد سود: {tp}\nحد ضرر: {sig['sl']}\n{note}{lev_note}")


# ==================== دکمه‌ها ====================
def send_options(chat_id: str, pid: str, sig: dict, price: Optional[float]):
    def row(opt: int, label: str, wlabel: str):
        return [{"text": label, "callback_data": f"tp:{pid}:{opt}:0"},
                {"text": f"🇮🇷 {wlabel}", "callback_data": f"tp:{pid}:{opt}:1"}]

    kb = {"inline_keyboard": [
        row(1, f"1️⃣ TP1 ({sig['tp1']})", "TP1 والکس"),
        row(2, f"2️⃣ TP2 ({sig['tp2']})", "TP2 والکس"),
        row(3, "3️⃣ نزدیک TP1 (+کارمزد)", "نزدیک TP1 والکس"),
        row(4, "4️⃣ حد وسط (بازار)", "حد وسط والکس"),
        row(5, "5️⃣ تصمیم AI (TP1/TP2)", "تصمیم AI والکس"),
        [{"text": "🚫 لغو معامله", "callback_data": f"tp:{pid}:0:0"}],
    ]}
    price_txt = f"\nقیمت فعلی بازار: {price}" if price else ""
    msg_id = tg_send(chat_id,
                     f"📩 سیگنال خوانده شد (اسپات، بدون اهرم)\n{sig['symbol']}\n"
                     f"ورود: {sig['entry_low']} – {sig['entry_high']}\n"
                     f"TP1: {sig['tp1']} | TP2: {sig['tp2']}\nSL: {sig['sl']}{price_txt}\n\n"
                     f"دکمه‌های 🇮🇷 = همان گزینه، با تناسب به قیمت لحظه‌ای والکس (TP و SL هر دو متناسب می‌شوند).\n"
                     f"بقیه = اعداد اصلی سیگنال.\n"
                     f"حد سود را انتخاب کن (اعتبار {config.PENDING_TTL_MIN} دقیقه):", kb)
    with pending_lock:
        if pid in pending:
            pending[pid]["message_id"] = msg_id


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
    if tracker.has(sig["symbol"]):
        tg_send(chat_id, f"⛔ برای {sig['symbol']} از قبل پوزیشن باز داریم؛ سیگنال جدید نادیده گرفته شد.")
        return

    pid = uuid.uuid4().hex[:8]
    with pending_lock:
        # پاک کردن موارد منقضی
        now = time.time()
        for k in [k for k, v in pending.items() if now - v["created"] > config.PENDING_TTL_MIN * 60]:
            pending.pop(k, None)
        pending[pid] = {"sig": sig, "chat_id": chat_id, "created": now, "message_id": None}

    send_options(chat_id, pid, sig, get_live_price(sig["symbol"]))


def handle_callback(cq: dict):
    cq_id = cq.get("id", "")
    data = cq.get("data", "")
    msg = cq.get("message") or {}
    chat_id = str(msg.get("chat", {}).get("id", ""))
    if config.ALLOWED_CHAT_IDS and chat_id not in config.ALLOWED_CHAT_IDS:
        tg_answer_callback(cq_id)
        return
    m = re.match(r"^tp:([0-9a-f]{8}):([0-5]):([01])$", data)
    if not m:
        tg_answer_callback(cq_id)
        return
    pid, opt, wallex = m.group(1), int(m.group(2)), m.group(3) == "1"   # opt 0 = لغو
    tg_answer_callback(cq_id, "در حال پردازش...")

    with pending_lock:
        item = pending.pop(pid, None)
    if not item or time.time() - item["created"] > config.PENDING_TTL_MIN * 60:
        tg_send(chat_id, "⌛ این سیگنال منقضی شده یا قبلاً انتخاب شده است. اسکرین‌شات را دوباره بفرست.")
        return
    if msg.get("message_id"):
        tg_clear_keyboard(chat_id, msg["message_id"])

    sig = item["sig"]
    if opt == 0:
        tg_send(chat_id, f"🚫 معامله {sig['symbol']} لغو شد.")
        return
    if tracker.has(sig["symbol"]):
        tg_send(chat_id, f"⛔ برای {sig['symbol']} از قبل پوزیشن باز داریم.")
        return

    # برای سرعت: فقط گزینه‌های ۴ و ۵ داده‌ی کامل بازار (اندیکاتورها) لازم دارند؛ بقیه فقط قیمت لحظه‌ای
    snap = None
    if opt in (4, 5):
        snap = get_market_snapshot(sig["symbol"])
        price = snap["price"] if snap else None
    else:
        price = get_live_price(sig["symbol"])

    if opt == 1:
        tp, note = sig["tp1"], "انتخاب: TP1"
    elif opt == 2:
        tp, note = sig["tp2"], "انتخاب: TP2"
    elif opt == 3:
        tp, why = compute_near_tp1(sig)
        note = f"انتخاب: نزدیک TP1 ({tp})\nدلیل: {why}"
    elif opt == 4:
        tp, why = compute_middle_tp(sig, snap)
        note = f"انتخاب: حد وسط ({tp})\nدلیل: {why}"
    else:
        choice, why = ai_decide_tp(sig, snap)
        tp = sig["tp1"] if choice == "TP1" else sig["tp2"]
        note = f"تصمیم AI: {choice}\nدلیل: {why}"

    # گاردهای واقعیت بازار
    if price and price <= sig["sl"]:
        tg_send(chat_id, f"⛔ قیمت فعلی ({price}) پایین‌تر از حد ضرر ({sig['sl']}) است؛ معامله انجام نشد.")
        return
    problem = None
    if wallex and not price:
        problem = "⛔ قیمت مرجع بازار در دسترس نبود؛ تطبیق با والکس ممکن نیست. دوباره امتحان کن یا گزینه‌ی اعداد اصلی را بزن:"
    elif price and price >= tp:
        problem = f"⛔ قیمت فعلی ({price}) از حد سود انتخابی ({tp}) گذشته؛ معامله انجام نشد. گزینه‌ی دیگری انتخاب کن:"
    if problem:
        with pending_lock:
            pending[pid] = item  # دوباره قابل انتخاب
        tg_send(chat_id, problem)
        send_options(chat_id, pid, sig, price)
        return

    execute_trade(chat_id, sig, tp, price, note, adapt=wallex)


# ==================== حلقه تلگرام ====================
def telegram_loop():
    if not config.TELEGRAM_BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN تنظیم نشده.")
        return
    offset = 0
    while True:
        try:
            r = requests.get(f"{TG}/getUpdates", params={
                "offset": offset, "timeout": 25,
                "allowed_updates": json.dumps(["message", "channel_post", "callback_query"])
            }, timeout=35)
            if r.status_code != 200:
                time.sleep(5)
                continue
            for upd in r.json().get("result", []):
                offset = upd["update_id"] + 1

                cq = upd.get("callback_query")
                if cq:
                    threading.Thread(target=handle_callback, args=(cq,), daemon=True).start()
                    continue

                msg = upd.get("message") or upd.get("channel_post")
                if not msg:
                    continue
                chat_id = str(msg["chat"]["id"])
                if config.ALLOWED_CHAT_IDS and chat_id not in config.ALLOWED_CHAT_IDS:
                    logger.warning(f"پیام از چت غیرمجاز نادیده گرفته شد: {chat_id}")
                    continue
                photos, doc = msg.get("photo"), msg.get("document")
                file_id = None
                if photos:
                    file_id = photos[-1]["file_id"]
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
            elif action == "trade_info":
                tg_send(config.TELEGRAM_PERSONAL_ID, str(data.get("text", ""))[:1500])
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
