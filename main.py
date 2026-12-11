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
    # گزینه‌ی ۳: ۰٫۲۳٪ قیمت ورود (کارمزد رفت‌وبرگشت) به TP1 اضافه می‌شود
    FEE_COVER_PCT = float(os.getenv("FEE_COVER_PCT", 0.23))
    # گزینه‌ی ۱۱/۱۲ (خروج پله‌ای): درصد فروش در TP1..TP4
    LADDER_SPLIT = os.getenv("LADDER_SPLIT", "10,35,35,20")
    # سقف زمانی خروج پله‌ای: بعد از این چند روز، از TP1 به بالا با استاپ دنباله‌دار بسته می‌شود
    LADDER_MAX_DAYS = float(os.getenv("LADDER_MAX_DAYS", 5))
    LADDER_TRAIL_PCT = float(os.getenv("LADDER_TRAIL_PCT", 0.5))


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
        "sl": sl, "tp1": tp1, "tp2": tp2, "ignored_leverage": raw.get("leverage"),
        "tp3": to_float(raw.get("tp3")), "tp4": to_float(raw.get("tp4"))   # فقط برای خروج پله‌ای (۱۱/۱۲)
    }, ""


# ==================== داده‌ی بازار (برای گزینه‌های ۳ و ۴) ====================
def get_market_snapshot(symbol: str) -> Optional[dict]:
    """داده‌ی بازار «فقط» از والکس و از طریق همروش (رندر به هیچ صرافی دیگری وصل نمی‌شود)."""
    if not config.HAMRAVESH_WEBHOOK_URL:
        return None
    try:
        r = requests.post(config.HAMRAVESH_WEBHOOK_URL, json={"action": "market_snapshot", "symbol": symbol},
                          headers={"X-Secret-Token": config.SECRET_TOKEN}, timeout=15)
        if r.status_code != 200:
            logger.warning(f"اسنپ‌شات والکس از همروش: پاسخ {r.status_code}")
            return None
        snap = r.json().get("snapshot")
        return snap if snap and snap.get("price") else None
    except Exception as e:
        logger.error(f"خطا در دریافت اسنپ‌شات والکس از همروش: {e}")
        return None


def get_live_price(symbol: str) -> Optional[float]:
    snap = get_market_snapshot(symbol)
    return snap["price"] if snap else None


def compute_near_tp1(sig: dict) -> Tuple[float, str]:
    """TP1 + ۰٫۲۳٪ «قیمت ورود» (به‌صورت عدد ثابت). اگر ورود محدوده است، سمت بزرگ‌تر محدوده مبناست.
    سقف: ۳۰٪ فاصله‌ی TP1 تا TP2."""
    tp1, tp2 = sig["tp1"], sig["tp2"]
    base = max(sig["entry_low"], sig["entry_high"])
    add = base * config.FEE_COVER_PCT / 100
    target = tp1 + add
    cap = tp1 + 0.3 * (tp2 - tp1)
    note = f"TP1 + {round(add, 6)} (= {config.FEE_COVER_PCT}٪ از ورود {base})"
    if target > cap:
        target = cap
        note += " (به سقف ۳۰٪ فاصله‌ی TP1 تا TP2 محدود شد)"
    return round(max(tp1, min(target, tp2)), 6), note


def scale_signal(sig: dict, live_price: float) -> dict:
    """حالت تناسبی: همه‌ی اعداد سیگنال (ورود، TP1، TP2، SL) با نسبت «قیمت لحظه‌ی والکس ÷ قیمت ورود سیگنال»
    بازسازی می‌شوند؛ یعنی درصد سود/زیان نسبت به ورود، عیناً حفظ و روی قیمت ورود واقعی اعمال می‌شود."""
    k = live_price / sig["entry"]
    s2 = dict(sig)
    for key in ("entry_low", "entry_high", "sl", "tp1", "tp2"):
        s2[key] = round(sig[key] * k, 8)
    for key in ("tp3", "tp4"):
        if sig.get(key) is not None:
            s2[key] = round(sig[key] * k, 8)
    s2["entry"] = round(live_price, 8)
    return s2


def scale_note(sig: dict, scaled: dict) -> str:
    def pct(a, b):
        return f"{(a / b - 1) * 100:+.2f}٪"
    return (f"⚖️ حالت تناسبی (بر پایه‌ی قیمت لحظه‌ای والکس)\n"
            f"ورود سیگنال: {sig['entry']} ← ورود والکس: {scaled['entry']}\n"
            f"TP1: {sig['tp1']} ← {scaled['tp1']} ({pct(scaled['tp1'], scaled['entry'])})\n"
            f"TP2: {sig['tp2']} ← {scaled['tp2']} ({pct(scaled['tp2'], scaled['entry'])})\n"
            f"SL: {sig['sl']} ← {scaled['sl']} ({pct(scaled['sl'], scaled['entry'])})")


def _range_position(snap: dict) -> Optional[float]:
    hi, lo, price = snap.get("high_24h"), snap.get("low_24h"), snap.get("price")
    if hi and lo and hi > lo and price:
        return max(0.0, min(1.0, (price - lo) / (hi - lo)))
    return None


def compute_middle_tp(sig: dict, snap: Optional[dict]) -> Tuple[float, str]:
    """نقطه‌ای بین TP1 و TP2 بر اساس واقعیت بازار «والکس»: تغییر ۲۴ساعته، جای قیمت در بازه‌ی ۲۴ساعته، برد محتمل."""
    tp1, tp2 = sig["tp1"], sig["tp2"]
    if not snap:
        return round((tp1 + tp2) / 2, 6), "داده‌ی والکس در دسترس نبود؛ وسط ساده‌ی TP1 و TP2 استفاده شد."

    f, notes = 0.5, []
    price = snap["price"]
    pos = _range_position(snap)
    ch = snap.get("change_24h_pct")
    if ch is not None and ch >= 0.5 and pos is not None and 0.4 <= pos <= 0.85:
        f += 0.15
        notes.append("روند ۲۴ساعته صعودی و قیمت وسط بازه")
    if ch is not None and ch <= -1.0:
        f -= 0.2
        notes.append("افت ۲۴ساعته")
    if pos is not None and pos >= 0.9:
        f -= 0.2
        notes.append("قیمت نزدیک سقف ۲۴ساعته")
    f = max(0.15, min(0.85, f))
    target = tp1 + f * (tp2 - tp1)

    hi, lo = snap.get("high_24h"), snap.get("low_24h")
    if hi and lo and hi > lo:
        reach = price + 0.5 * (hi - lo)       # برد محتمل ≈ نصف دامنه‌ی ۲۴ساعته
        if reach < target:
            target = reach
            notes.append("محدود به برد محتمل (نصف دامنه‌ی ۲۴ساعته)")
    target = max(tp1, min(target, tp2))
    return round(target, 6), (" | ".join(notes) or "شرایط خنثی (حدود وسط)")


# ==================== پیشنهاد AI بین همه‌ی حالت‌ها (گزینه‌های ۵ و ۱۰) ====================
MODE_NAMES = {1: "TP1", 2: "TP2", 3: "مایل به TP1 (+۰٫۲۳٪)", 4: "حد وسط (بازار)", 11: "خروج پله‌ای TP1→TP4"}


def suggest_mode(chat_id: str, pid: str, item: dict, sig: dict, snap: Optional[dict], price: Optional[float],
                 proportional: bool):
    """AI از بین حالت‌های ۱،۲،۳،۴،۱۱ (یا معادل تناسبی ۶،۷،۸،۹،۱۲) یکی را «پیشنهاد» می‌دهد؛
    معامله فقط بعد از تأیید کاربر (همان دکمه‌ی گزینه) انجام می‌شود. رد → بازگشت به منوی گزینه‌ها."""
    def back_to_menu(text):
        with pending_lock:
            pending[pid] = item
        tg_send(chat_id, text)
        send_options(chat_id, pid, item["sig"], price)

    if proportional and not price:
        return back_to_menu("⛔ قیمت لحظه‌ای والکس در دسترس نیست، پیشنهاد تناسبی ممکن نیست. گزینه‌ی دیگری انتخاب کن:")
    s = scale_signal(sig, price) if proportional else sig
    ref = price or s["entry"]
    sl_pct = (s["sl"] / ref - 1) * 100

    cands = {1: s["tp1"], 2: s["tp2"], 3: compute_near_tp1(s)[0], 4: compute_middle_tp(s, snap)[0]}
    options = {}
    for k, tp in cands.items():
        if tp > ref:
            pct = (tp / ref - 1) * 100
            options[k] = {"name": MODE_NAMES[k], "target": tp, "gain_pct": round(pct, 3),
                          "net_after_fee_pct": round(pct - config.FEE_COVER_PCT, 3)}
    if has_ladder(s) and s["tp1"] > ref:
        fr = ladder_fractions()
        options[11] = {"name": MODE_NAMES[11], "targets": [s["tp1"], s["tp2"], s["tp3"], s["tp4"]],
                       "targets_pct": [round((t / ref - 1) * 100, 3) for t in (s["tp1"], s["tp2"], s["tp3"], s["tp4"])],
                       "sell_fractions": fr,
                       "rules": "trailing stop: after TP1 -> TP1, after TP2 -> stays TP1, after TP3 -> TP2; "
                                f"after {config.LADDER_MAX_DAYS:g} days the user is asked to confirm an exit mode at >= TP1 with trailing stop"}
    if not options:
        return back_to_menu("⛔ قیمت فعلی از همه‌ی حد سودها گذشته؛ پیشنهادی ممکن نیست. گزینه‌ی دیگری انتخاب کن:")

    tg_send(chat_id, "🤖 AI در حال بررسی همه‌ی حالت‌ها" + (" (تناسبی)" if proportional else "") + "...")
    ctx = {"symbol": s["symbol"], "reference_price": ref, "stop_loss": s["sl"], "stop_loss_pct": round(sl_pct, 3),
           "round_trip_fee_pct": config.FEE_COVER_PCT, "options": options,
           "wallex_now": {k: (round(v, 6) if isinstance(v, float) else v) for k, v in (snap or {}).items()}}
    c15 = get_candles(s["symbol"], "15", 200)
    if c15:
        ind = compute_indicators(c15, None)
        ctx["indicators_15m"] = {k: (round(v, 6) if isinstance(v, float) else v) for k, v in ind.items()}
    prompt = f"""You are a pragmatic spot crypto trader (long only, no leverage) on the Wallex exchange.
Choose the single best take-profit mode for this trade among the options below (keys are option ids).
Weigh reward vs the stop-loss distance, the round-trip fee, how reachable each target is given the real current Wallex data and 15m indicators,
and that the ladder mode sells gradually with a trailing stop (most upside, but slower).
Data: {json.dumps(ctx)}
Respond ONLY JSON: {{"option": one of {list(options.keys())}, "reason": "two short sentences in Persian"}}"""
    res = groq_chat_json(config.TEXT_MODELS, prompt, max_tokens=900, temperature=0.2)
    try:
        choice = int((res or {}).get("option"))
    except Exception:
        choice = None
    if choice not in options:
        return back_to_menu("⚠️ AI در دسترس نبود یا پاسخ نامعتبر داد. خودت انتخاب کن:")

    opt_id = choice + 1 if proportional and choice == 11 else (choice + 5 if proportional else choice)
    o = options[choice]
    detail = (f"هدف: {o['target']} ({o['gain_pct']:+}٪، خالص ~{o['net_after_fee_pct']:+}٪)" if "target" in o else
              "پله‌ها: " + " | ".join(f"{t} ({pc:+}٪)" for t, pc in zip(o["targets"], o["targets_pct"])))
    with pending_lock:
        pending[pid] = item                         # تا تأیید یا بازگشت، سیگنال معتبر می‌ماند
    tg_send(chat_id,
            f"🤖 پیشنهاد AI{' (تناسبی)' if proportional else ''}: گزینه‌ی {opt_id} — {o['name']}\n{detail}\n"
            f"حد ضرر: {s['sl']} ({sl_pct:+.2f}٪)\nدلیل: {str(res.get('reason', ''))[:400]}\n\n"
            f"تأیید می‌کنی؟ (بدون تأیید معامله‌ای انجام نمی‌شود)",
            {"inline_keyboard": [
                [{"text": f"✅ تأیید گزینه‌ی {opt_id}", "callback_data": f"tp:{pid}:{opt_id}"}],
                [{"text": "↩️ نه، برگرد به گزینه‌ها", "callback_data": f"bk:{pid}"}]]})


# ==================== خروج پله‌ای (گزینه‌های ۱۱ و ۱۲) ====================
def ladder_fractions() -> list:
    """درصدهای فروش در TP1..TP4 از LADDER_SPLIT (پیش‌فرض ۱۰/۳۰/۳۰/۳۰) — نرمال به جمع ۱."""
    try:
        vals = [float(x) for x in config.LADDER_SPLIT.split(",")]
        if len(vals) == 4 and all(v >= 0 for v in vals) and sum(vals) > 0:
            return [round(v / sum(vals), 6) for v in vals]
    except Exception:
        pass
    return [0.1, 0.3, 0.3, 0.3]


def has_ladder(sig: dict) -> bool:
    return (sig.get("tp3") is not None and sig.get("tp4") is not None
            and sig["tp1"] < sig["tp2"] < sig["tp3"] < sig["tp4"])


def handle_ladder(chat_id: str, pid: str, item: dict, sig: dict, price: Optional[float], proportional: bool):
    """فروش پله‌ای در TP1..TP4 + استاپ متحرک (بعد TP1: ورود+کارمزد | بعد TP2: TP1 | بعد TP3: TP2).
    خود فروش‌ها و جابه‌جایی استاپ در همروش انجام می‌شود."""
    if not has_ladder(sig):
        with pending_lock:
            pending[pid] = item
        tg_send(chat_id, "⛔ TP3/TP4 در اسکرین‌شات خوانده نشد یا ترتیبشان منطقی نیست؛ خروج پله‌ای ممکن نیست. گزینه‌ی دیگری انتخاب کن:")
        send_options(chat_id, pid, item["sig"], price)
        return

    prop_note = ""
    if proportional:
        if not price:
            with pending_lock:
                pending[pid] = item
            tg_send(chat_id, "⛔ قیمت لحظه‌ای والکس در دسترس نیست، حالت تناسبی ممکن نیست. دوباره امتحان کن یا گزینه‌ی عادی را بزن:")
            send_options(chat_id, pid, item["sig"], None)
            return
        orig = sig
        sig = scale_signal(orig, price)
        prop_note = (scale_note(orig, sig) +
                     f"\nTP3: {orig['tp3']} ← {sig['tp3']} ({(sig['tp3'] / sig['entry'] - 1) * 100:+.2f}٪)"
                     f"\nTP4: {orig['tp4']} ← {sig['tp4']} ({(sig['tp4'] / sig['entry'] - 1) * 100:+.2f}٪)\n")

    targets = [sig["tp1"], sig["tp2"], sig["tp3"], sig["tp4"]]
    if price and price <= sig["sl"]:
        tg_send(chat_id, f"⛔ قیمت فعلی ({price}) پایین‌تر از حد ضرر ({sig['sl']}) است؛ معامله انجام نشد.")
        return
    if price and price >= targets[0]:
        with pending_lock:
            pending[pid] = item
        tg_send(chat_id, f"⛔ قیمت فعلی ({price}) از TP1 ({targets[0]}) گذشته؛ خروج پله‌ای انجام نشد. گزینه‌ی دیگری انتخاب کن:")
        send_options(chat_id, pid, item["sig"], price)
        return

    fr = ladder_fractions()
    ladder = {"targets": targets, "fractions": fr,
              "max_days": config.LADDER_MAX_DAYS, "trail_pct": config.LADDER_TRAIL_PCT}
    steps = "\n".join(f"TP{i + 1}: {t} ← فروش {fr[i] * 100:.0f}٪" for i, t in enumerate(targets))
    note = (prop_note + f"انتخاب: خروج پله‌ای\n{steps}\n"
            "استاپ متحرک: بعد TP1 → TP1 | بعد TP2 → همان TP1 | بعد TP3 → TP2\n"
            f"سقف زمانی: بعد {config.LADDER_MAX_DAYS:g} روز در تلگرام می‌پرسم؛ با تأیید تو، از TP1 به بالا با استاپ دنباله‌دار {config.LADDER_TRAIL_PCT}٪ بسته می‌شود")
    execute_trade(chat_id, sig, targets[-1], price, note, ladder=ladder)


# ==================== تحلیل لحظه‌ای ارز (منو) ====================
ANALYZE_BTN = "🔎 تحلیل لحظه‌ای ارز"
COINS = ["BTC", "ETH", "XAU", "PAXG", "TRX", "BNB", "XRP", "BCH", "LTC", "XLM", "AVAX", "LINK",
         "SOL", "ADA", "HBAR", "SUI", "UNI", "NEAR", "GRAM", "DOT", "TAO", "HYPE", "ATOM", "QNT",
         "ARB", "ICP", "CAKE", "ALGO", "AAVE", "ETC", "ASTER", "DASH", "ONDO", "WLD", "INJ", "APT",
         "OP", "LIT", "ENA", "FIL", "AERO", "VET", "DOGE", "ZRO", "1000PEPE", "TIA", "1000SHIB", "FET",
         "PUMP", "TRUMP", "PENGU", "KAITO", "ANT", "APE", "BAND", "BMT", "BZ", "CL", "COPPER", "KSM",
         "MSTR", "NOT", "NVDA", "SAND", "SPCX", "TSLA", "TUT", "XAG"]
WALLEX_ALIAS = {"1000PEPE": "PEPE", "1000SHIB": "SHIB"}   # در والکس بدون ۱۰۰۰ معامله می‌شوند


def send_main_menu(chat_id: str):
    tg_send(chat_id, "سلام 👋\nبرای معامله، اسکرین‌شات سیگنال را بفرست.\n"
                     f"برای پیش‌بینی جهت سیگنال یک ارز، دکمه‌ی «{ANALYZE_BTN}» را بزن.",
            {"keyboard": [[{"text": ANALYZE_BTN}]], "resize_keyboard": True, "is_persistent": True})


def send_coin_picker(chat_id: str):
    rows = [[{"text": c, "callback_data": f"an:{c}"} for c in COINS[i:i + 3]] for i in range(0, len(COINS), 3)]
    tg_send(chat_id, "یک ارز انتخاب کن:", {"inline_keyboard": rows})


def handle_text(chat_id: str, text: str):
    if text.strip() == ANALYZE_BTN:
        send_coin_picker(chat_id)
    else:
        send_main_menu(chat_id)


def get_candles(symbol: str, resolution: str, count: int = 200) -> Optional[dict]:
    """کندل‌های والکس از طریق همروش (مثل اسنپ‌شات)."""
    if not config.HAMRAVESH_WEBHOOK_URL:
        return None
    try:
        r = requests.post(config.HAMRAVESH_WEBHOOK_URL,
                          json={"action": "candles", "symbol": symbol, "resolution": resolution, "count": count},
                          headers={"X-Secret-Token": config.SECRET_TOKEN}, timeout=25)
        if r.status_code != 200:
            return None
        c = r.json().get("candles")
        return c if c and len(c.get("c", [])) >= 60 else None
    except Exception as e:
        logger.error(f"خطا در دریافت کندل {symbol} از همروش: {e}")
        return None


def _ema(vals: list, n: int) -> list:
    k, out = 2 / (n + 1), [vals[0]]
    for v in vals[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def _rsi(vals: list, n: int = 14) -> float:
    gains = [max(b - a, 0) for a, b in zip(vals, vals[1:])]
    losses = [max(a - b, 0) for a, b in zip(vals, vals[1:])]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        ag, al = (ag * (n - 1) + g) / n, (al * (n - 1) + l) / n
    return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)


def compute_indicators(c15: dict, c60: Optional[dict]) -> dict:
    cl = c15["c"]
    e20, e50 = _ema(cl, 20), _ema(cl, 50)
    macd = [a - b for a, b in zip(_ema(cl, 12), _ema(cl, 26))]
    hist = [m - s for m, s in zip(macd, _ema(macd, 9))]
    ind = {"price": cl[-1], "ema20_15m": e20[-1], "ema50_15m": e50[-1], "rsi_15m": round(_rsi(cl), 1),
           "macd_hist_15m": hist[-1], "macd_hist_rising": hist[-1] > hist[-2],
           "change_6h_pct": round((cl[-1] / cl[-25] - 1) * 100, 2)}
    if c60:
        h = c60["c"]
        ind.update({"ema20_1h": _ema(h, 20)[-1], "ema50_1h": _ema(h, 50)[-1], "rsi_1h": round(_rsi(h), 1),
                    "change_24h_pct": round((h[-1] / h[-25] - 1) * 100, 2) if len(h) > 25 else None})
    score = 0.0
    if c60:
        if h[-1] > ind["ema50_1h"] and ind["ema20_1h"] > ind["ema50_1h"]:
            score += 2
        elif h[-1] < ind["ema50_1h"] and ind["ema20_1h"] < ind["ema50_1h"]:
            score -= 2
    if cl[-1] > e20[-1] > e50[-1]:
        score += 1
    elif cl[-1] < e20[-1] < e50[-1]:
        score -= 1
    if hist[-1] > 0 and ind["macd_hist_rising"]:
        score += 1
    elif hist[-1] < 0 and not ind["macd_hist_rising"]:
        score -= 1
    r = ind["rsi_15m"]
    score += -1 if r > 70 else 1 if r < 30 else 0.5 if r >= 50 else -0.5
    ind["score"] = score
    ind["rule_verdict"] = "LONG" if score >= 2 else "SHORT" if score <= -2 else "NEUTRAL"
    return ind


def analyze_coin(chat_id: str, coin: str):
    tg_send(chat_id, f"⏳ در حال تحلیل {coin} با داده‌ی لحظه‌ای والکس...")
    symbol = f"{WALLEX_ALIAS.get(coin, coin)}/USDT"
    c15 = get_candles(symbol, "15", 200)
    if not c15:
        tg_send(chat_id, f"⛔ داده‌ی {coin} در والکس پیدا نشد (احتمالاً این ارز در والکس بازار تتری ندارد).")
        return
    ind = compute_indicators(c15, get_candles(symbol, "60", 200))
    ctx = {k: (round(v, 8) if isinstance(v, float) else v) for k, v in ind.items()}
    ctx["last_20_closes_15m"] = [round(x, 8) for x in c15["c"][-20:]]
    prompt = f"""You are analyzing {coin}/USDT using real current Wallex data (15m and 1h candles).
A third-party signal bot issues LONG or SHORT signals on the 15m timeframe based on trend and momentum.
Predict which direction such a bot would most likely signal RIGHT NOW. Use NEUTRAL only if the data is truly mixed.
Indicators and a rule-based score (>=2 LONG, <=-2 SHORT): {json.dumps(ctx)}
Respond ONLY JSON: {{"verdict": "LONG" or "SHORT" or "NEUTRAL", "confidence": 0-100, "reason": "two short sentences in Persian"}}"""
    res = groq_chat_json(config.TEXT_MODELS, prompt, max_tokens=800, temperature=0.2)
    verdict = str((res or {}).get("verdict", "")).upper()
    if verdict not in ("LONG", "SHORT", "NEUTRAL"):
        verdict, conf, reason = ind["rule_verdict"], None, "AI در دسترس نبود؛ نتیجه فقط از امتیاز اندیکاتورهاست."
    else:
        conf, reason = res.get("confidence"), str(res.get("reason", ""))[:400]
    icon = {"LONG": "🟢 LONG", "SHORT": "🔴 SHORT", "NEUTRAL": "⚪️ خنثی"}[verdict]
    spot = {"LONG": "برای اسپات: مناسب خرید", "SHORT": "برای اسپات: فعلاً خرید نکن",
            "NEUTRAL": "برای اسپات: صبر کن تا جهت مشخص شود"}[verdict]
    p = ind["price"]
    trend_1h = ("صعودی" if ind.get("ema20_1h", 0) > ind.get("ema50_1h", 0) else "نزولی") if "ema20_1h" in ind else "نامشخص"
    tg_send(chat_id,
            f"📊 تحلیل {coin} (والکس، لحظه‌ای)\n"
            f"قیمت: {p:.8g}\n"
            f"روند ۱ساعته: {trend_1h} | RSI ۱۵م: {ind['rsi_15m']}\n"
            f"تغییر ۶ ساعت: {ind['change_6h_pct']:+}٪"
            + (f" | ۲۴ ساعت: {ind['change_24h_pct']:+}٪" if ind.get("change_24h_pct") is not None else "") +
            f"\nامتیاز اندیکاتورها: {ind['score']:+g} (قانونی: {ind['rule_verdict']})\n\n"
            f"پیش‌بینی: {icon}" + (f" (اطمینان ~{conf}٪)" if conf is not None else "") +
            f"\n{reason}\n{spot}\n\n"
            f"⚠️ این تخمین خود ماست؛ الگوریتم ربات سیگنال معلوم نیست و ممکن است جهت دیگری بدهد.")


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
pending: Dict[str, dict] = {}
pending_lock = threading.Lock()


# ==================== ارسال به همروش ====================
def send_to_hamravesh(payload: dict) -> Tuple[bool, Optional[bool]]:
    """خروجی: (ارسال موفق بود؟، آیا همروش واقعاً خرید را انجام داد؟ — None اگر همروش قدیمی باشد)"""
    if not config.HAMRAVESH_WEBHOOK_URL:
        logger.error("HAMRAVESH_WEBHOOK_URL تنظیم نشده.")
        return False, None
    try:
        r = requests.post(config.HAMRAVESH_WEBHOOK_URL, json=payload,
                          headers={"X-Secret-Token": config.SECRET_TOKEN}, timeout=30)
        if r.status_code != 200:
            logger.error(f"همروش پاسخ {r.status_code} داد: {r.text[:200]}")
            return False, None
        try:
            executed = r.json().get("executed")
        except Exception:
            executed = None
        return True, executed
    except Exception as e:
        logger.error(f"خطا در ارسال به همروش: {e}")
        return False, None


def execute_trade(chat_id: str, sig: dict, tp: float, price: Optional[float], note: str, ladder: Optional[dict] = None):
    symbol = sig["symbol"]
    payload = {
        "action": "execute_trade",
        "symbol": symbol,
        "side": "BUY",                      # همیشه اسپات، بدون اهرم
        "price": price if price else sig["entry"],
        "tp1": tp,                          # همروش این کلید را به‌عنوان حد سود می‌خواند
        "sl": sig["sl"]
    }
    if ladder:
        payload["ladder"] = ladder          # فقط گزینه‌های ۱۱/۱۲؛ برای بقیه چیزی عوض نمی‌شود
    # ثبت پوزیشن «قبل» از ارسال: همروش در همان درخواست ممکن است trade_failed برگرداند
    tracker.open(symbol, {"symbol": symbol, "entry": payload["price"], "sl": sig["sl"],
                          "tp": tp, "open_time": datetime.now().strftime('%Y-%m-%d %H:%M')})
    ok, executed = send_to_hamravesh(payload)
    if not ok:
        tracker.close(symbol)
        tg_send(chat_id, "❌ ارسال به همروش ناموفق بود.")
        return
    if executed is False:
        # همروش خودش پیام «اجرا نشد + دلیل» را فرستاده؛ پیام موفقیت اشتباه نفرست
        tracker.close(symbol)
        return
    lev_note = f"\n(اهرم {sig['ignored_leverage']}x نادیده گرفته شد)" if sig.get("ignored_leverage") else ""
    status = "✅ خرید انجام شد (اسپات)" if executed else "📨 دستور به همروش رسید (اسپات)"
    tg_send(chat_id, f"{status}\n{symbol}\nقیمت مبنا: {payload['price']}\n"
                     f"حد سود: {tp}\nحد ضرر: {sig['sl']}\n{note}{lev_note}")


# ==================== دکمه‌ها ====================
def send_options(chat_id: str, pid: str, sig: dict, price: Optional[float]):
    # ستون راست = همان گزینه‌های قبلی (۱ تا ۵) | ستون چپ = همان حالت‌ها، تناسبی روی قیمت لحظه‌ی والکس (۶ تا ۱۰)
    sc = scale_signal(sig, price) if price else None
    t1p = f" ({sc['tp1']})" if sc else ""
    t2p = f" ({sc['tp2']})" if sc else ""
    kb = {"inline_keyboard": [
        [{"text": f"1️⃣ TP1 ({sig['tp1']})", "callback_data": f"tp:{pid}:1"},
         {"text": f"6️⃣ TP1 تناسبی{t1p}", "callback_data": f"tp:{pid}:6"}],
        [{"text": f"2️⃣ TP2 ({sig['tp2']})", "callback_data": f"tp:{pid}:2"},
         {"text": f"7️⃣ TP2 تناسبی{t2p}", "callback_data": f"tp:{pid}:7"}],
        [{"text": "3️⃣ مایل به TP1 (+۰٫۲۳٪)", "callback_data": f"tp:{pid}:3"},
         {"text": "8️⃣ مایل به TP1 تناسبی", "callback_data": f"tp:{pid}:8"}],
        [{"text": "4️⃣ حد وسط (بازار)", "callback_data": f"tp:{pid}:4"},
         {"text": "9️⃣ حد وسط تناسبی", "callback_data": f"tp:{pid}:9"}],
        [{"text": "5️⃣ پیشنهاد AI (همه‌ی حالت‌ها)", "callback_data": f"tp:{pid}:5"},
         {"text": "🔟 پیشنهاد AI تناسبی", "callback_data": f"tp:{pid}:10"}],
    ]}
    if has_ladder(sig):
        kb["inline_keyboard"].append(
            [{"text": "1️⃣1️⃣ پله‌ای TP1→TP4", "callback_data": f"tp:{pid}:11"},
             {"text": "1️⃣2️⃣ پله‌ای تناسبی", "callback_data": f"tp:{pid}:12"}])
    kb["inline_keyboard"].append([{"text": "🚫 لغو معامله", "callback_data": f"tp:{pid}:0"}])
    price_txt = f"\nقیمت فعلی بازار: {price}" if price else ""
    if has_ladder(sig):
        fr = ladder_fractions()
        price_txt += (f"\nTP3: {sig['tp3']} | TP4: {sig['tp4']}\n"
                      f"۱۱/۱۲ = خروج پله‌ای {'/'.join(f'{x * 100:.0f}' for x in fr)} با استاپ متحرک")
    msg_id = tg_send(chat_id,
                     f"📩 سیگنال خوانده شد (اسپات، بدون اهرم)\n{sig['symbol']}\n"
                     f"ورود: {sig['entry_low']} – {sig['entry_high']}\n"
                     f"TP1: {sig['tp1']} | TP2: {sig['tp2']}\nSL: {sig['sl']}{price_txt}\n\n"
                     f"ستون راست: اعداد خود سیگنال\n"
                     f"ستون چپ (تناسبی): همان حالت، ولی TP/SL با قیمت ورود لحظه‌ی والکس تناسب می‌بندد\n\n"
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
    if data.startswith("dl:"):                     # تأیید/رد حالت خروج بعد از سقف زمانی
        _, choice, sym = data.split(":", 2)
        tg_answer_callback(cq_id)
        if msg.get("message_id"):
            tg_clear_keyboard(chat_id, msg["message_id"])
        if choice == "y":
            try:
                r = requests.post(config.HAMRAVESH_WEBHOOK_URL, json={"action": "deadline_exit", "symbol": sym},
                                  headers={"X-Secret-Token": config.SECRET_TOKEN}, timeout=20)
                ok = r.status_code == 200 and r.json().get("ok")
            except Exception as e:
                logger.error(f"خطا در ارسال تأیید حالت خروج {sym}: {e}")
                ok = False
            tg_send(chat_id, f"✅ حالت خروج برای {sym} شروع شد." if ok else
                    f"⚠️ فعال‌سازی انجام نشد (پوزیشن بسته شده یا همروش در دسترس نیست). دوباره امتحان کن.")
        else:
            tg_send(chat_id, f"باشه، {sym} مثل قبل ادامه پیدا می‌کند. ۲۴ ساعت بعد دوباره می‌پرسم.")
        return
    if data.startswith("an:"):                     # منوی تحلیل لحظه‌ای ارز
        coin = data[3:]
        tg_answer_callback(cq_id, f"تحلیل {coin}...")
        if coin in COINS:
            analyze_coin(chat_id, coin)
        return
    bm = re.match(r"^bk:([0-9a-f]{8})$", data)
    if bm:                                          # رد پیشنهاد AI → بازگشت به منوی گزینه‌ها
        tg_answer_callback(cq_id)
        if msg.get("message_id"):
            tg_clear_keyboard(chat_id, msg["message_id"])
        with pending_lock:
            item = pending.get(bm.group(1))
        if not item or time.time() - item["created"] > config.PENDING_TTL_MIN * 60:
            tg_send(chat_id, "⌛ این سیگنال منقضی شده است. اسکرین‌شات را دوباره بفرست.")
            return
        send_options(chat_id, bm.group(1), item["sig"], get_live_price(item["sig"]["symbol"]))
        return
    m = re.match(r"^tp:([0-9a-f]{8}):(\d{1,2})$", data)
    if not m:
        tg_answer_callback(cq_id)
        return
    pid, opt = m.group(1), int(m.group(2))   # opt 0 = لغو | 1-5 = سیگنال عیناً | 6-10 = همان‌ها تناسبی
    if opt > 12:
        tg_answer_callback(cq_id)
        return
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

    snap = get_market_snapshot(sig["symbol"])      # قیمت و آمار والکس (از طریق همروش)
    price = snap["price"] if snap else None

    if opt in (5, 10):                              # پیشنهاد AI بین همه‌ی حالت‌ها (فقط با تأیید کاربر)
        suggest_mode(chat_id, pid, item, sig, snap, price, proportional=(opt == 10))
        return

    if opt in (11, 12):                             # خروج پله‌ای (۱۱ = اعداد سیگنال | ۱۲ = تناسبی)
        handle_ladder(chat_id, pid, item, sig, price, proportional=(opt == 12))
        return

    proportional = opt >= 6
    base_opt = opt - 5 if proportional else opt
    prop_note = ""
    if proportional:
        if not price:
            with pending_lock:
                pending[pid] = item  # دوباره قابل انتخاب
            tg_send(chat_id, "⛔ قیمت لحظه‌ای والکس در دسترس نیست، حالت تناسبی ممکن نیست. دوباره امتحان کن یا گزینه‌ی عادی را بزن:")
            send_options(chat_id, pid, sig, None)
            return
        orig_sig = sig
        sig = scale_signal(orig_sig, price)       # از اینجا به بعد همه‌چیز روی اعداد تناسبی کار می‌کند
        prop_note = scale_note(orig_sig, sig) + "\n"

    if base_opt == 1:
        tp, note = sig["tp1"], "انتخاب: TP1"
    elif base_opt == 2:
        tp, note = sig["tp2"], "انتخاب: TP2"
    elif base_opt == 3:
        tp, why = compute_near_tp1(sig)
        note = f"انتخاب: حد وسط مایل به TP1 ({tp})\nدلیل: {why}"
    elif base_opt == 4:
        tp, why = compute_middle_tp(sig, snap)
        note = f"انتخاب: حد وسط ({tp})\nدلیل: {why}"
    else:
        return
    note = prop_note + note

    # گاردهای واقعیت بازار
    if price and price <= sig["sl"]:
        tg_send(chat_id, f"⛔ قیمت فعلی ({price}) پایین‌تر از حد ضرر ({sig['sl']}) است؛ معامله انجام نشد.")
        return
    problem = None
    if price and price >= tp:
        problem = f"⛔ قیمت فعلی ({price}) از حد سود انتخابی ({tp}) گذشته؛ معامله انجام نشد. گزینه‌ی دیگری انتخاب کن:"
    if problem:
        with pending_lock:
            pending[pid] = item  # دوباره قابل انتخاب
        tg_send(chat_id, problem)
        send_options(chat_id, pid, item["sig"], price)
        return

    execute_trade(chat_id, sig, tp, price, note)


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
                logger.error(f"getUpdates پاسخ {r.status_code} داد: {r.text[:200]}")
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
                logger.info(f"پیام دریافت شد از چت {chat_id} | {'عکس' if file_id else 'غیرعکس (نادیده)'}")
                if not file_id:
                    if msg.get("text"):
                        threading.Thread(target=handle_text, args=(chat_id, msg["text"]), daemon=True).start()
                    continue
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
            elif action == "deadline_prompt":
                tg_send(config.TELEGRAM_PERSONAL_ID,
                        f"⏰ {symbol}: {float(data.get('days') or 5):g} روز از ورود گذشت.\n"
                        f"قیمت فعلی: {data.get('price')} | TP1: {data.get('tp1')}\n\n"
                        f"اگر تأیید کنی، حالت خروج شروع می‌شود: اگر قیمت بالای TP1 باشد با استاپ دنباله‌دار "
                        f"{data.get('trail_pct')}٪ همه‌ی باقی‌مانده فروخته می‌شود؛ اگر زیر TP1 باشد صبر می‌کند "
                        f"(حد ضرر فعال می‌ماند). شروع شود؟",
                        {"inline_keyboard": [
                            [{"text": "✅ شروع حالت خروج", "callback_data": f"dl:y:{symbol}"}],
                            [{"text": "❌ ادامه‌ی عادی (۲۴ ساعت بعد دوباره بپرس)", "callback_data": f"dl:n:{symbol}"}]]})
            elif action == "trade_failed":
                tracker.close(symbol)
                reason = str(data.get("reason") or "").strip()
                tg_send(config.TELEGRAM_PERSONAL_ID,
                        f"⚠️ همروش نتوانست خرید {symbol} را اجرا کند." + (f"\nدلیل: {reason}" if reason else ""))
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
