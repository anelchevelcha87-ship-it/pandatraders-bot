import os
import re
import time
import random
import sqlite3
import threading
from datetime import datetime, timezone

from flask import Flask, jsonify, render_template, request
from tradingview_ta import TA_Handler, Interval

app = Flask(__name__, template_folder="templates")

DB_PATH = os.environ.get("DB_PATH", "trading_stats.db")
CACHE_TTL = 30
_cache = {}
_cache_lock = threading.Lock()

# 2/3 хв — час експірації, а не окремий таймфрейм TradingView:
# аналіз 1m + підтвердження 5m.
EXPIRIES = {
    "2 хв": (Interval.INTERVAL_1_MINUTE, Interval.INTERVAL_5_MINUTES),
    "3 хв": (Interval.INTERVAL_1_MINUTE, Interval.INTERVAL_5_MINUTES),
    "5 хв": (Interval.INTERVAL_5_MINUTES, Interval.INTERVAL_15_MINUTES),
    "15 хв": (Interval.INTERVAL_15_MINUTES, Interval.INTERVAL_1_HOUR),
    "30 хв": (Interval.INTERVAL_30_MINUTES, Interval.INTERVAL_1_HOUR),
    "1 год": (Interval.INTERVAL_1_HOUR, Interval.INTERVAL_4_HOURS),
}

ALLOWED_ASSETS = {
    "EURUSD", "GBPUSD", "USDJPY", "USDCHF", "USDCAD", "AUDUSD",
    "NZDUSD", "EURGBP", "EURJPY", "GBPJPY", "EURCHF", "AUDJPY",
    "EURAUD", "GBPAUD", "AUDCAD", "CADJPY", "CHFJPY", "XAUUSD",
    "XAGUSD",
}


# -------------------- DATABASE --------------------

def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS stats (
                user_id TEXT PRIMARY KEY,
                wins INTEGER NOT NULL DEFAULT 0,
                losses INTEGER NOT NULL DEFAULT 0,
                last_update TEXT
            )
        """)
        conn.commit()


def normalize_user_id(value):
    return str(value or "default_user").strip()[:100] or "default_user"


def stats_payload(user_id):
    with get_db() as conn:
        row = conn.execute(
            "SELECT wins, losses FROM stats WHERE user_id = ?",
            (user_id,)
        ).fetchone()

    wins = int(row["wins"]) if row else 0
    losses = int(row["losses"]) if row else 0
    total = wins + losses
    rate = round(wins * 100 / total, 1) if total else 0

    return {
        "wins": wins,
        "losses": losses,
        "total": total,
        "win_rate": rate,
        "winRate": rate
    }


init_db()


# -------------------- TRADINGVIEW DATA --------------------

def market_settings(symbol):
    if symbol in ("XAUUSD", "XAGUSD"):
        return "cfd", "OANDA"
    return "forex", "FX_IDC"


def get_analysis(symbol, exchange, screener, interval):
    key = f"{symbol}:{exchange}:{screener}:{interval}"
    now = time.time()

    with _cache_lock:
        cached = _cache.get(key)
        if cached and now - cached[1] < CACHE_TTL:
            return cached[0]

    last_error = None
    for attempt in range(2):
        try:
            handler = TA_Handler(
                symbol=symbol,
                screener=screener,
                exchange=exchange,
                interval=interval
            )
            result = handler.get_analysis()
            if result and result.indicators:
                with _cache_lock:
                    _cache[key] = (result, time.time())
                return result
        except Exception as exc:
            last_error = exc
            app.logger.warning("TradingView error for %s: %s", key, exc)
            if attempt == 0:
                time.sleep(0.5 + random.random() * 0.3)

    raise RuntimeError(str(last_error or "TradingView data unavailable"))


def number(indicators, key):
    try:
        value = float(indicators.get(key))
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return value
    except (TypeError, ValueError):
        return None


def recommendation(analysis):
    try:
        return str(analysis.summary.get("RECOMMENDATION", "NEUTRAL")).upper()
    except Exception:
        return "NEUTRAL"


def direction_from_recommendation(value):
    if value in ("BUY", "STRONG_BUY"):
        return "CALL"
    if value in ("SELL", "STRONG_SELL"):
        return "PUT"
    return "NEUTRAL"


# -------------------- TECHNICAL ANALYSIS --------------------

def score_analysis(analysis):
    ind = analysis.indicators or {}
    rec = recommendation(analysis)

    close = number(ind, "close")
    rsi = number(ind, "RSI")
    stoch = number(ind, "Stoch.K")
    macd = number(ind, "MACD.macd")
    macd_signal = number(ind, "MACD.signal")
    adx = number(ind, "ADX")
    ema20 = number(ind, "EMA20")
    ema50 = number(ind, "EMA50")
    ema200 = number(ind, "EMA200")
    bb_upper = number(ind, "BB.upper")
    bb_lower = number(ind, "BB.lower")

    required_missing = [
        label for label, val in (
            ("ціна", close), ("RSI", rsi),
            ("MACD", macd), ("MACD signal", macd_signal)
        ) if val is None
    ]
    if required_missing:
        return {
            "direction": "NEUTRAL",
            "score": 0,
            "price": close,
            "rsi": rsi,
            "stoch": stoch,
            "adx": adx,
            "recommendation": rec,
            "reasons": ["Немає показників: " + ", ".join(required_missing)]
        }

    call = 0
    put = 0
    call_reasons = []
    put_reasons = []

    # EMA trend
    if ema20 is not None and ema50 is not None:
        if close > ema20 > ema50:
            call += 20
            call_reasons.append("Ціна вище EMA20 та EMA50")
        elif close < ema20 < ema50:
            put += 20
            put_reasons.append("Ціна нижче EMA20 та EMA50")

    if ema50 is not None and ema200 is not None:
        if ema50 > ema200:
            call += 10
            call_reasons.append("EMA50 вище EMA200")
        elif ema50 < ema200:
            put += 10
            put_reasons.append("EMA50 нижче EMA200")

    # MACD
    if macd > macd_signal:
        call += 15
        call_reasons.append("MACD бичачий")
    elif macd < macd_signal:
        put += 15
        put_reasons.append("MACD ведмежий")

    # RSI
    if 50 < rsi < 68:
        call += 10
        call_reasons.append("RSI підтримує висхідний рух")
    elif 32 < rsi < 50:
        put += 10
        put_reasons.append("RSI підтримує низхідний рух")
    if rsi >= 75:
        call = max(0, call - 15)
    if rsi <= 25:
        put = max(0, put - 15)

    # Stochastic
    if stoch is not None:
        if 50 < stoch < 85:
            call += 10
            call_reasons.append("Stochastic спрямований вгору")
        elif 15 < stoch < 50:
            put += 10
            put_reasons.append("Stochastic спрямований вниз")

    # ADX: strength only, not direction
    if adx is not None:
        if adx >= 25:
            if call > put:
                call += 10
                call_reasons.append("ADX підтверджує силу тренду")
            elif put > call:
                put += 10
                put_reasons.append("ADX підтверджує силу тренду")
        elif adx < 15:
            call = max(0, call - 10)
            put = max(0, put - 10)

    # Bollinger Bands
    if bb_lower is not None and close <= bb_lower * 1.002:
        call += 5
        call_reasons.append("Ціна біля нижньої смуги Bollinger")
    if bb_upper is not None and close >= bb_upper * 0.998:
        put += 5
        put_reasons.append("Ціна біля верхньої смуги Bollinger")

    # TradingView overall recommendation
    if rec in ("BUY", "STRONG_BUY"):
        call += 10
        call_reasons.append("Загальна оцінка TradingView: BUY")
    elif rec in ("SELL", "STRONG_SELL"):
        put += 10
        put_reasons.append("Загальна оцінка TradingView: SELL")

    if call >= 70 and call > put + 10:
        direction = "CALL"
        score = min(100, call)
        reasons = call_reasons
    elif put >= 70 and put > call + 10:
        direction = "PUT"
        score = min(100, put)
        reasons = put_reasons
    else:
        direction = "NEUTRAL"
        score = min(100, max(call, put))
        reasons = []

    return {
        "direction": direction,
        "score": score,
        "price": close,
        "rsi": rsi,
        "stoch": stoch,
        "adx": adx,
        "recommendation": rec,
        "reasons": reasons
    }


def analyze(symbol, expiry):
    main_interval, higher_interval = EXPIRIES[expiry]
    screener, exchange = market_settings(symbol)

    main = get_analysis(symbol, exchange, screener, main_interval)
    primary = score_analysis(main)

    higher = None
    higher_error = None
    try:
        higher_analysis = get_analysis(
            symbol, exchange, screener, higher_interval
        )
        higher = score_analysis(higher_analysis)
    except Exception as exc:
        higher_error = str(exc)
        app.logger.warning("Higher timeframe unavailable: %s", exc)

    direction = primary["direction"]
    score = primary["score"]
    confirmation = "Немає даних"

    if higher:
        if direction in ("CALL", "PUT") and higher["direction"] == direction:
            score = min(100, score + 10)
            confirmation = "Підтверджено старшим ТФ"
        elif direction in ("CALL", "PUT") and higher["direction"] in ("CALL", "PUT"):
            score = max(0, score - 15)
            confirmation = "Конфлікт таймфреймів"
        else:
            confirmation = "Немає чіткого підтвердження"

    if direction == "NEUTRAL" or score < 55:
        signal = "WAIT"
        signal_text = "⚪ WAIT — УТРИМАТИСЬ"
        quality = "Низька"
    elif direction == "CALL":
        signal = "CALL"
        signal_text = "📈 ВГОРУ (CALL)"
        quality = "Висока" if score >= 85 else "Середня"
    else:
        signal = "PUT"
        signal_text = "📉 ВНИЗ (PUT)"
        quality = "Висока" if score >= 85 else "Середня"

    details = (
        f"RSI: {primary['rsi']:.2f} | "
        f"Stoch: {primary['stoch']:.2f}" if primary["stoch"] is not None
        else f"RSI: {primary['rsi']:.2f} | Stoch: N/A"
    )
    details += f" | ADX: {primary['adx']:.2f}" if primary["adx"] is not None else " | ADX: N/A"
    details += f" | MACD: {primary['recommendation']}"
    details += f" | Старший ТФ: {confirmation}"
    details += f" | Причини: {', '.join(primary['reasons']) or 'Недостатньо підтверджень'}"
    details += " | Економічний календар не підключений — перевіряйте новини окремо."
    if higher_error:
        details += " | Старший таймфрейм тимчасово недоступний."

    return {
        "signal": signal_text,
        "direction": signal,
        "price": primary["price"],
        "details": details,
        "quality": quality,
        "score": score,
        "asset": symbol,
        "expiry": expiry,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "note": "Оцінка збігу індикаторів, а не ймовірність виграшу."
    }


# -------------------- FLASK ROUTES --------------------

@app.route("/")
def home():
    return render_template("index.html")


@app.route("/api/signal", methods=["GET", "POST"])
def api_signal():
    payload = request.get_json(silent=True) or {}
    symbol = (
        request.values.get("asset")
        or request.values.get("symbol")
        or payload.get("asset")
        or payload.get("symbol")
        or "EURUSD"
    )
    symbol = str(symbol).upper().strip()

    expiry = (
        request.values.get("expiry")
        or payload.get("expiry")
        or "5 хв"
    )
    expiry = str(expiry).strip()

    # Accept common frontend formats such as "2", "2m", "2 min".
    expiry_aliases = {
        "2": "2 хв", "2m": "2 хв", "2 min": "2 хв",
        "3": "3 хв", "3m": "3 хв", "3 min": "3 хв",
        "5": "5 хв", "5m": "5 хв", "5 min": "5 хв",
        "15": "15 хв", "15m": "15 хв", "15 min": "15 хв",
        "30": "30 хв", "30m": "30 хв", "30 min": "30 хв",
        "60": "1 год", "60m": "1 год", "1h": "1 год",
        "1 hour": "1 год"
    }
    expiry = expiry_aliases.get(expiry.lower(), expiry)

    if not re.fullmatch(r"[A-Z0-9]{3,12}", symbol) or symbol not in ALLOWED_ASSETS:
        return jsonify({"error": "Некоректний або непідтримуваний актив"}), 400
    if expiry not in EXPIRIES:
        return jsonify({"error": "Невідомий час експірації"}), 400

    try:
        result = analyze(symbol, expiry)
        return jsonify(result)
    except Exception as exc:
        app.logger.exception("Signal analysis failed")
        return jsonify({
            "error": "Не вдалося отримати аналіз TradingView. Спробуйте ще раз.",
            "message": str(exc)
        }), 503


@app.route("/api/stats/get", methods=["GET", "POST"])
def stats_get():
    payload = request.get_json(silent=True) or {}
    user_id = normalize_user_id(
        request.values.get("userId")
        or request.values.get("user_id")
        or payload.get("userId")
        or payload.get("user_id")
    )
    return jsonify(stats_payload(user_id))


@app.route("/api/stats/update", methods=["POST"])
def stats_update():
    payload = request.get_json(silent=True) or {}
    user_id = normalize_user_id(payload.get("userId") or payload.get("user_id"))
    result = str(payload.get("result") or payload.get("outcome") or "").lower()

    if result not in ("win", "loss"):
        return jsonify({"error": "Передай result: win або loss"}), 400

    wins = 1 if result == "win" else 0
    losses = 1 if result == "loss" else 0

    with get_db() as conn:
        conn.execute("""
            INSERT INTO stats (user_id, wins, losses, last_update)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                wins = wins + excluded.wins,
                losses = losses + excluded.losses,
                last_update = excluded.last_update
        """, (
            user_id, wins, losses,
            datetime.now(timezone.utc).isoformat()
        ))
        conn.commit()

    response = stats_payload(user_id)
    response["success"] = True
    return jsonify(response)


@app.route("/api/stats/reset", methods=["POST"])
def stats_reset():
    payload = request.get_json(silent=True) or {}
    user_id = normalize_user_id(payload.get("userId") or payload.get("user_id"))

    with get_db() as conn:
        conn.execute("""
            INSERT INTO stats (user_id, wins, losses, last_update)
            VALUES (?, 0, 0, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                wins = 0,
                losses = 0,
                last_update = excluded.last_update
        """, (user_id, datetime.now(timezone.utc).isoformat()))
        conn.commit()

    response = stats_payload(user_id)
    response["success"] = True
    return jsonify(response)


@app.errorhandler(404)
def not_found(error):
    if request.path.startswith("/api/"):
        return jsonify({"error": "API endpoint не знайдено"}), 404
    return "Сторінку не знайдено", 404


@app.errorhandler(500)
def server_error(error):
    app.logger.exception("Internal server error: %s", error)
    if request.path.startswith("/api/"):
        return jsonify({"error": "Внутрішня помилка сервера"}), 500
    return "Внутрішня помилка сервера", 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)
           
