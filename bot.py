from datetime import datetime, timedelta, timezone
import json
import os
import sqlite3
import time
import urllib.parse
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
_LAST_SIGNAL_BY_USER = {}
_CANDLE_CACHE = {}
_CANDLE_TTL = 300
_NEWS_CACHE = {"ts": 0.0, "events": []}
_NEWS_TTL = 900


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
        cols = [r[1] for r in conn.execute("PRAGMA table_info(trade_history)").fetchall()]
        expected = {
            "id", "user_id", "asset", "expiry", "direction",
            "score", "entry_price", "lot_size", "risk_amount",
            "result", "pnl_r", "created_at",
        }
        if cols and not expected.issubset(set(cols)):
            conn.execute("DROP TABLE trade_history")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trade_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                asset TEXT NOT NULL,
                expiry TEXT NOT NULL,
                direction TEXT NOT NULL,
                score INTEGER NOT NULL DEFAULT 50,
                entry_price REAL,
                lot_size REAL NOT NULL DEFAULT 0.01,
                risk_amount REAL NOT NULL DEFAULT 0.0,
                result TEXT NOT NULL,
                pnl_r REAL NOT NULL DEFAULT 0.0,
                created_at TEXT NOT NULL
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


def calculate_position_size(asset: str, balance: float = 1000.0, risk_pct: float = 1.0, sl_pips: float = 15.0) -> dict:
    balance = max(10.0, float(balance or 1000.0))
    risk_pct = max(0.1, min(25.0, float(risk_pct or 1.0)))
    sl_pips = max(1.0, float(sl_pips or 15.0))
    risk_amount = round(balance * (risk_pct / 100.0), 2)
    pip_size = 0.01 if asset.endswith("JPY") else 0.0001
    pip_value_per_lot = 10.0
    raw_lots = risk_amount / (sl_pips * pip_value_per_lot)
    lot_size = max(0.01, round(raw_lots, 2))
    return {
        "balance": round(balance, 2),
        "risk_pct": round(risk_pct, 2),
        "risk_amount": risk_amount,
        "sl_pips": round(sl_pips, 1),
        "pip_size": pip_size,
        "lot_size": lot_size,
    }


def _fetch_historical_candles(symbol: str, days: int = 20) -> list[dict]:
    now = time.time()
    cache_key = f"{symbol}:{days}"
    cached = _CANDLE_CACHE.get(cache_key)
    if cached and (now - cached["ts"]) < _CANDLE_TTL:
        return cached["candles"]
    base = symbol[:3]
    quote = symbol[3:]
    end_dt = datetime.now(timezone.utc).date()
    start_dt = end_dt - timedelta(days=max(10, days * 2))
    query = urllib.parse.urlencode({"from": base, "to": quote})
    url = f"https://api.frankfurter.dev/v1/{start_dt.isoformat()}..{end_dt.isoformat()}?{query}"
    req = urllib.request.Request(url, headers={"User-Agent": "PandatradersPro/1.0"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    rates = payload.get("rates") or {}
    sorted_dates = sorted(rates.keys())
    closes = []
    for dt_str in sorted_dates:
        val = (rates.get(dt_str) or {}).get(quote)
        if isinstance(val, (int, float)):
            closes.append((dt_str, float(val)))
    if len(closes) < 3:
        return []
    candles = []
    for idx, (dt_str, close_px) in enumerate(closes):
        prev_px = closes[idx - 1][1] if idx > 0 else close_px
        open_px = prev_px
        high_px = max(open_px, close_px) * (1.0 + 0.0008)
        low_px = min(open_px, close_px) * (1.0 - 0.0008)
        candles.append({
            "date": dt_str,
            "open": round(open_px, 5),
            "high": round(high_px, 5),
            "low": round(low_px, 5),
            "close": round(close_px, 5),
        })
    trimmed = candles[-days:]
    _CANDLE_CACHE[cache_key] = {"ts": now, "candles": trimmed}
    return trimmed


def _analyze_price_action_and_levels(candles: list[dict], current_price) -> dict:
    if not candles or len(candles) < 3:
        return {"support": None, "resistance": None, "score_delta": 0, "notes": []}
    window = candles[:-1] if len(candles) > 3 else candles
    support = min(c["low"] for c in window)
    resistance = max(c["high"] for c in window)
    last = candles[-1]
    prev = candles[-2]
    px = float(current_price) if isinstance(current_price, (int, float)) else last["close"]
    score_delta = 0
    notes = []
    pip_tol = 0.015 if (support > 20 or resistance > 20) else 0.0008
    if px <= support + pip_tol:
        score_delta += 6
        notes.append(f"Ціна біля підтримки {support:.5f} (можливий відскок вгору)")
    elif px < support - pip_tol:
        score_delta -= 5
        notes.append(f"Пробій підтримки {support:.5f} донизу (імпульс продавців)")
    if px >= resistance - pip_tol:
        score_delta -= 6
        notes.append(f"Ціна біля опору {resistance:.5f} (можливий відкат вниз)")
    elif px > resistance + pip_tol:
        score_delta += 5
        notes.append(f"Пробій опору {resistance:.5f} вгору (імпульс покупців)")
    last_body = abs(last["close"] - last["open"])
    prev_body = abs(prev["close"] - prev["open"])
    last_range = max(last["high"] - last["low"], 1e-6)
    if last["close"] > last["open"] and prev["close"] < prev["open"] and last_body > prev_body:
        score_delta += 5
        notes.append("Price Action: бичаче поглинання на останній свічці")
    elif last["close"] < last["open"] and prev["close"] > prev["open"] and last_body > prev_body:
        score_delta -= 5
        notes.append("Price Action: ведмеже поглинання на останній свічці")
    elif last_body / last_range < 0.2:
        notes.append("Price Action: мале тіло свічки (невизначеність / можливий розворот)")
    return {
        "support": round(support, 5),
        "resistance": round(resistance, 5),
        "score_delta": score_delta,
        "notes": notes,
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


def _score_analysis(primary_ind: dict, confirm_ind: dict, primary_rec: str, confirm_rec: str, pa_info: dict):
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
    if pa_info.get("support") is not None and pa_info.get("resistance") is not None:
        reasons.append(f"Рівні: S={pa_info['support']:.5f} / R={pa_info['resistance']:.5f}")
    if pa_info.get("score_delta"):
        score += int(pa_info["score_delta"])
    for pa_note in pa_info.get("notes") or []:
        reasons.append(pa_note)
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
    user_id = str(data.get("user_id") or "default_user").strip()
    asset = str(data.get("asset", "EURUSD")).upper().strip()
    expiry = str(data.get("expiry", "5 хв")).strip()
    if asset not in ALLOWED_ASSETS:
        return jsonify({"error": f"Актив {asset} не підтримується. Доступні лише 17 форекс-пар."}), 400
    risk_plan = calculate_position_size(
        asset=asset,
        balance=data.get("balance", 1000.0),
        risk_pct=data.get("risk_pct", 1.0),
        sl_pips=data.get("sl_pips", 15.0),
    )
    tf_cfg = EXPIRIES.get(expiry, EXPIRIES["5 хв"])
    cache_key = f"{asset}:{expiry}"
    now = time.time()
    cached = _SIGNAL_CACHE.get(cache_key)
    if cached and (now - cached["ts"]) < CACHE_TTL:
        payload = dict(cached["payload"])
        payload["risk_plan"] = risk_plan
        _LAST_SIGNAL_BY_USER[user_id] = payload
        return jsonify(payload)
    try:
        primary_res = _tv_analysis(asset, tf_cfg["primary"])
        confirm_res = _tv_analysis(asset, tf_cfg["confirm"])
    except Exception as exc:
        return jsonify({"error": f"Не вдалося отримати аналіз TradingView: {exc}"}), 503
    p_ind = primary_res.indicators or {}
    c_ind = confirm_res.indicators or {}
    p_rec = (primary_res.summary or {}).get("RECOMMENDATION", "NEUTRAL")
    c_rec = (confirm_res.summary or {}).get("RECOMMENDATION", "NEUTRAL")
    price = p_ind.get("close")
    if isinstance(price, float):
        price = round(price, 5)
    try:
        candles = _fetch_historical_candles(asset, days=20)
        pa_info = _analyze_price_action_and_levels(candles, price)
    except Exception:
        pa_info = {"support": None, "resistance": None, "score_delta": 0, "notes": []}
    signal, direction, score, quality, details = _score_analysis(p_ind, c_ind, p_rec, c_rec, pa_info)
    payload = {
        "asset": asset,
        "expiry": expiry,
        "timeframes": tf_cfg["label"],
        "signal": signal,
        "direction": direction,
        "price": price,
        "score": score,
        "quality": quality,
        "levels": {
            "support": pa_info.get("support"),
            "resistance": pa_info.get("resistance"),
        },
        "risk_plan": risk_plan,
        "details": details,
        "note": (
            f"Лот під ризик {risk_plan['risk_pct']}%: {risk_plan['lot_size']} "
            f"(ризик ${risk_plan['risk_amount']} на {risk_plan['sl_pips']} п.)."
        ),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    _SIGNAL_CACHE[cache_key] = {"ts": now, "payload": payload}
    _LAST_SIGNAL_BY_USER[user_id] = dict(payload)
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
    last_sig = _LAST_SIGNAL_BY_USER.get(user_id) or {}
    asset = str(data.get("asset") or last_sig.get("asset") or "EURUSD").upper()
    expiry = str(data.get("expiry") or last_sig.get("expiry") or "5 хв")
    direction = str(data.get("direction") or last_sig.get("direction") or "NEUTRAL")
    score = int(data.get("score") if data.get("score") is not None else last_sig.get("score", 50))
    entry_price = data.get("price") if data.get("price") is not None else last_sig.get("price")
    risk_plan = last_sig.get("risk_plan") or {}
    lot_size = float(data.get("lot_size") or risk_plan.get("lot_size") or 0.01)
    risk_amount = float(data.get("risk_amount") or risk_plan.get("risk_amount") or 0.0)
    rr_ratio = float(data.get("rr") or 1.5)
    pnl_r = round(rr_ratio if result == "win" else -1.0, 2)
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            f"UPDATE user_stats SET {col} = {col} + 1 WHERE user_id = ?",
            (user_id,),
        )
        conn.execute(
            """
            INSERT INTO trade_history (
                user_id, asset, expiry, direction, score, entry_price,
                lot_size, risk_amount, result, pnl_r, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                asset,
                expir
