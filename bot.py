from datetime import datetime, timezone
import json
import os
import sqlite3
import time
import urllib.request

from flask import Flask, jsonify, render_template, request
from tradingview_ta import Interval, TA_Handler

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "pandatraders.db")

ALLOWED_ASSETS = [
    "EURUSD", "GBPUSD", "USDJPY", "USDCHF", "USDCAD", "AUDUSD",
    "NZDUSD", "EURGBP", "EURJPY", "GBPJPY", "EURCHF", "AUDJPY",
    "EURAUD", "GBPAUD", "AUDCAD", "CADJPY", "CHFJPY",
]

EXPIRIES = {
    "2 хв": {"primary": Interval.INTERVAL_1_MINUTE, "confirm": Interval.INTERVAL_5_MINUTES, "label": "1m + 5m"},
    "3 хв": {"primary": Interval.INTERVAL_1_MINUTE, "confirm": Interval.INTERVAL_5_MINUTES, "label": "1m + 5m"},
    "5 хв": {"primary": Interval.INTERVAL_5_MINUTES, "confirm": Interval.INTERVAL_15_MINUTES, "label": "5m + 15m"},
    "15 хв": {"primary": Interval.INTERVAL_15_MINUTES, "confirm": Interval.INTERVAL_1_HOUR, "label": "15m + 1h"},
    "30 хв": {"primary": Interval.INTERVAL_30_MINUTES, "confirm": Interval.INTERVAL_1_HOUR, "label": "30m + 1h"},
    "1 год": {"primary": Interval.INTERVAL_1_HOUR, "confirm": Interval.INTERVAL_4_HOURS, "label": "1h + 4h"},
}

CACHE_TTL = 30
_SIGNAL_CACHE = {}

_NEWS_CACHE = {"ts": 0.0, "events": []}
_NEWS_TTL = 900  # 15 хвилин кешу для календаря новин


def init_db():
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_stats (
                user_id TEXT PRIMARY KEY,
                wins INTEGER NOT NULL DEFAULT 0,
                losses INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def get_user_stats(user_id: str) -> dict:
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT wins, losses FROM user_stats WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO user_stats (user_id, wins, losses) VALUES (?, 0, 0)",
                (user_id,),
            )
            conn.commit()
            wins, losses = 0, 0
        else:
            wins, losses = int(row[0]), int(row[1])
    finally:
        conn.close()

    total = wins + losses
    win_rate = round((wins / total) * 100, 1) if total > 0 else 0.0
    return {
        "user_id": user_id,
        "wins": wins,
        "losses": losses,
        "total": total,
        "win_rate": win_rate,
    }


def _tv_analysis(symbol: str, interval):
    handler = TA_Handler(
        symbol=symbol,
        screener="forex",
        exchange="FX_IDC",
        interval=interval,
    )
    return handler.get_analysis()


def _trend_bias(ind: dict) -> tuple[str, int]:
    """Повертає ('up' | 'down' | 'flat', зсув) за EMA20/EMA50 та положенням ціни."""
    close = ind.get("close")
    ema20 = ind.get("EMA20")
    ema50 = ind.get("EMA50")

    if not all(isinstance(v, (int, float)) for v in (close, ema20, ema50)):
        return "flat", 0

    if close > ema20 > ema50:
        return "up", 1
    if close < ema20 < ema50:
        return "down", -1
    if ema20 > ema50 and close >= ema50:
        return "up", 1
    if ema20 < ema50 and close <= ema50:
        return "down", -1
    return "flat", 0


def _score_analysis(primary_ind: dict, confirm_ind: dict, primary_rec: str, confirm_rec: str):
    score = 50
    reasons = []

    rsi = primary_ind.get("RSI")
    stoch = primary_ind.get("Stoch.K")
    macd = primary_ind.get("MACD.macd")
    macd_sig = primary_ind.get("MACD.signal")
    active_close = primary_ind.get("close")
    bb_upper = primary_ind.get("BB.upper")
    bb_lower = primary_ind.get("BB.lower")
    ema20 = primary_ind.get("EMA20")
    ema50 = primary_ind.get("EMA50")

    if isinstance(rsi, (int, float)):
        if rsi < 30:
            score += 14
            reasons.append(f"RSI {rsi:.1f} у зоні перепроданості (+14)")
        elif rsi > 70:
            score -= 14
            reasons.append(f"RSI {rsi:.1f} у зоні перекупленості (-14)")
        else:
            if 40 <= rsi <= 60:
                zone_txt = "у нейтральній зоні"
            elif rsi > 50:
                zone_txt = "вище середини (помірний бичачий імпульс)"
            else:
                zone_txt = "нижче середини (помірний ведмежий тиск)"
            reasons.append(f"RSI {rsi:.1f} {zone_txt}")

    if isinstance(stoch, (int, float)):
        if stoch < 20:
            score += 9
            reasons.append(f"Stochastic K ({stoch:.1f}) у зоні перепроданості")
        elif stoch > 80:
            score -= 9
            reasons.append(f"Stochastic K ({stoch:.1f}) у зоні перекупленості")
        else:
            reasons.append(f"Stochastic K ({stoch:.1f}) у нейтральному діапазоні")

    if isinstance(macd, (int, float)) and isinstance(macd_sig, (int, float)):
        if macd > macd_sig:
            score += 11
            reasons.append("MACD вище сигнальної лінії (імпульс вгору)")
        elif macd < macd_sig:
            score -= 11
            reasons.append("MACD нижче сигнальної лінії (імпульс вниз)")

    p_trend, _ = _trend_bias(primary_ind)
    c_trend, _ = _trend_bias(confirm_ind)

    if isinstance(active_close, (int, float)):
        if isinstance(bb_lower, (int, float)) and active_close < bb_lower:
            score += 8
            reasons.append(
                f"Пробій/вихід нижче нижньої смуги Боллінджера ({active_close:.5f} < {bb_lower:.5f}) — можливий імпульс або відскок"
            )
        elif isinstance(bb_upper, (int, float)) and active_close > bb_upper:
            score -= 8
            reasons.append(
                f"Пробій/вихід вище верхньої смуги Боллінджера ({active_close:.5f} > {bb_upper:.5f}) — можливий імпульс або відкат"
            )
        else:
            reasons.append(f"Ціна {active_close:.5f} всередині смуг Боллінджера")

        if isinstance(ema20, (int, float)) and isinstance(ema50, (int, float)):
            if active_close > ema20 > ema50:
                score += 6
                reasons.append("Структура висхідна: ціна вище EMA20 та EMA50")
            elif active_close < ema20 < ema50:
                score -= 6
                reasons.append("Структура низхідна: ціна нижче EMA20 та EMA50")
            elif ema20 != ema50 and abs(active_close - ema20) <= abs(ema20 - ema50) * 0.25:
                reasons.append("Ціна тестує зону EMA20/EMA50 (можливий пробій або відкат)")

    # Перевірка тренду та потенційної зміни/розбіжності між ТФ
    if p_trend == "up" and c_trend == "up":
        score += 5
        reasons.append("Тренд підтверджений на обох ТФ (висхідний)")
    elif p_trend == "down" and c_trend == "down":
        score -= 5
        reasons.append("Тренд підтверджений на обох ТФ (низхідний)")
    elif p_trend != "flat" and c_trend != "flat" and p_trend != c_trend:
        if p_trend == "up" and c_trend == "down":
            score += 3
            reasons.append("Можливий відкат або рання зміна тренду вгору проти старшого низхідного ТФ")
        elif p_trend == "down" and c_trend == "up":
            score -= 3
            reasons.append("Можливий відкат або рання зміна тренду вниз проти старшого висхідного ТФ")
    elif p_trend == "flat":
        reasons.append("Чіткого тренду по EMA на основному ТФ немає (боковий рух/консолідація)")

    tv_weight = 13
    if primary_rec in ("STRONG_BUY", "BUY"):
        score += tv_weight
        reasons.append(f"Основний ТФ TradingView: {primary_rec}")
    elif primary_rec in ("STRONG_SELL", "SELL"):
        score -= tv_weight
        reasons.append(f"Основний ТФ TradingView: {primary_rec}")
    else:
        reasons.append(f"Основний ТФ TradingView: {primary_rec}")

    conf_weight = 7
    if confirm_rec in ("STRONG_BUY", "BUY"):
        score += conf_weight
        reasons.append(f"Старший ТФ: {confirm_rec}")
    elif confirm_rec in ("STRONG_SELL", "SELL"):
        score -= conf_weight
        reasons.append(f"Старший ТФ: {confirm_rec}")
    else:
        reasons.append(f"Старший ТФ: {confirm_rec}")

    score = max(0, min(100, int(round(score))))

    if score >= 65:
        signal = "🟢 КУПУВАТИ (CALL)"
        direction = "CALL"
    elif score <= 35:
        signal = "🔴 ПРОДАВАТИ (PUT)"
        direction = "PUT"
    else:
        signal = "🟡 НЕЙТРАЛЬНО / ОЧІКУВАННЯ"
        direction = "NEUTRAL"

    strength = abs(score - 50)
    if strength >= 20:
        quality = "Висока"
    elif strength >= 10:
        quality = "Середня"
    else:
        quality = "Низька"

    details = " · ".join(reasons) + "."
    return signal, direction, score, quality, details


def _fetch_forex_factory_calendar():
    url = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (PandatradersPro/1.0)"},
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        raw = json.loads(resp.read().decode("utf-8"))

    parsed = []
    for item in raw:
        parsed.append({
            "currency": item.get("country") or "ALL",
            "time": item.get("date") or "",
            "impact": item.get("impact") or "Low",
            "title": item.get("title") or "Економічна подія",
        })
    return parsed


@app.route("/")
def index():
    return render_template("index.html", assets=ALLOWED_ASSETS)


@app.route("/api/signal", methods=["POST"])
def api_signal():
    data = request.get_json(silent=True) or {}
    asset = str(data.get("asset", "EURUSD")).upper().strip()
    expiry = str(data.get("expiry", "5 хв")).strip()

    if asset not in ALLOWED_ASSETS:
        return jsonify({"error": f"Актив {asset} не підтримується. Доступні лише 17 форекс-пар."}), 400

    tf_cfg = EXPIRIES.get(expiry, EXPIRIES["5 хв"])
    cache_key = f"{asset}:{expiry}"
    now = time.time()

    cached = _SIGNAL_CACHE.get(cache_key)
    if cached and (now - cached["ts"]) < CACHE_TTL:
        return jsonify(cached["payload"])

    try:
        primary_res = _tv_analysis(asset, tf_cfg["primary"])
        confirm_res = _tv_analysis(asset, tf_cfg["confirm"])
    except Exception as exc:
        return jsonify({"error": f"Не вдалося отримати аналіз TradingView: {exc}"}), 503

    p_ind = primary_res.indicators or {}
    c_ind = confirm_res.indicators or {}
    p_rec = (primary_res.summary or {}).get("RECOMMENDATION", "NEUTRAL")
    c_rec = (confirm_res.summary or {}).get("RECOMMENDATION", "NEUTRAL")

    signal, direction, score, quality, details = _score_analysis(p_ind, c_ind, p_rec, c_rec)
    price = p_ind.get("close")
    if isinstance(price, float):
        price = round(price, 5)

    payload = {
        "asset": asset,
        "expiry": expiry,
        "timeframes": tf_cfg["label"],
        "signal": signal,
        "direction": direction,
        "price": price,
        "score": score,
        "quality": quality,
        "details": details,
        "note": "Індикатори доповнюють один одного; завжди враховуйте ризик-менеджмент.",
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    _SIGNAL_CACHE[cache_key] = {"ts": now, "payload": payload}
    return jsonify(payload)


@app.route("/api/stats/get", methods=["POST"])
def api_stats_get():
    data = request.get_json(silent=True) or {}
    user_id = str(data.get("user_id") or "default_user").strip()
    return jsonify(get_user_stats(user_id))


@app.route("/api/stats/update", methods=["POST"])
def api_stats_update():
    data = request.get_json(silent=True) or {}
    user_id = str(data.get("user_id") or "default_user").strip()
    result = str(data.get("result") or "").lower().strip()

    if result not in ("win", "loss"):
        return jsonify({"error": "Некоректний результат угоди. Очікується 'win' або 'loss'."}), 400

    get_user_stats(user_id)
    col = "wins" if result == "win" else "losses"

    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            f"UPDATE user_stats SET {col} = {col} + 1 WHERE user_id = ?",
            (user_id,),
        )
        conn.commit()
    finally:
        conn.close()

    return jsonify(get_user_stats(user_id))


@app.route("/api/stats/reset", methods=["POST"])
def api_stats_reset():
    data = request.get_json(silent=True) or {}
    user_id = str(data.get("user_id") or "default_user").strip()

    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO user_stats (user_id, wins, losses) VALUES (?, 0, 0)",
            (user_id,),
        )
        conn.commit()
    finally:
        conn.close()

    return jsonify(get_user_stats(user_id))


@app.route("/api/news", methods=["GET"])
def api_news():
    now = time.time()
    if _NEWS_CACHE["events"] and (now - _NEWS_CACHE["ts"]) < _NEWS_TTL:
        return jsonify({"events": _NEWS_CACHE["events"]})

    try:
        events = _fetch_forex_factory_calendar()
        if events:
            _NEWS_CACHE["events"] = events[:30]
            _NEWS_CACHE["ts"] = now
            return jsonify({"events": _NEWS_CACHE["events"]})
    except Exception:
        pass

    fallback_events = [
        {"currency": "USD", "time": "15:30", "impact": "High", "title": "Non-Farm Payrolls (NFP)"},
        {"currency": "EUR", "time": "12:00", "impact": "Medium", "title": "CPI YoY (Індекс споживчих цін)"},
        {"currency": "GBP", "time": "09:00", "impact": "Medium", "title": "GDP m/m (ВВП)"},
    ]
    return jsonify({"events": fallback_events})


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
                    
