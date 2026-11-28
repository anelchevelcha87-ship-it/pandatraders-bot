from datetime import datetime, timedelta, timezone
import json, os, sqlite3, time, urllib.parse, urllib.request
from flask import Flask, jsonify, render_template, request
from tradingview_ta import Interval, TA_Handler

app = Flask(__name__)
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pandatraders.db")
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
CACHE_TTL, _CANDLE_TTL, _NEWS_TTL = 30, 300, 900
_SIGNAL_CACHE, _LAST_SIGNAL_BY_USER, _CANDLE_CACHE = {}, {}, {}
_NEWS_CACHE = {"ts": 0.0, "events": []}

def init_db():
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS user_stats (user_id TEXT PRIMARY KEY, wins INTEGER NOT NULL DEFAULT 0, losses INTEGER NOT NULL DEFAULT 0)")
        cols = [r[1] for r in conn.execute("PRAGMA table_info(trade_history)").fetchall()]
        expected = {"id", "user_id", "asset", "expiry", "direction", "score", "entry_price", "lot_size", "risk_amount", "result", "pnl_r", "created_at"}
        if cols and not expected.issubset(set(cols)):
            conn.execute("DROP TABLE trade_history")
        conn.execute("""CREATE TABLE IF NOT EXISTS trade_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL, asset TEXT NOT NULL,
            expiry TEXT NOT NULL, direction TEXT NOT NULL, score INTEGER NOT NULL DEFAULT 50,
            entry_price REAL, lot_size REAL NOT NULL DEFAULT 0.01, risk_amount REAL NOT NULL DEFAULT 0.0,
            result TEXT NOT NULL, pnl_r REAL NOT NULL DEFAULT 0.0, created_at TEXT NOT NULL)""")
        conn.commit()
    finally:
        conn.close()

def get_user_stats(user_id: str) -> dict:
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute("SELECT wins, losses FROM user_stats WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            conn.execute("INSERT INTO user_stats (user_id, wins, losses) VALUES (?, 0, 0)", (user_id,))
            conn.commit()
            wins, losses = 0, 0
        else:
            wins, losses = int(row[0]), int(row[1])
    finally:
        conn.close()
    total = wins + losses
    return {"user_id": user_id, "wins": wins, "losses": losses, "total": total, "win_rate": round((wins / total) * 100, 1) if total else 0.0}

def calculate_position_size(asset: str, balance=1000.0, risk_pct=1.0, sl_pips=15.0) -> dict:
    bal = max(10.0, float(balance or 1000.0))
    rp = max(0.1, min(25.0, float(risk_pct or 1.0)))
    sl = max(1.0, float(sl_pips or 15.0))
    risk_amt = round(bal * (rp / 100.0), 2)
    return {
        "balance": round(bal, 2), "risk_pct": round(rp, 2), "risk_amount": risk_amt,
        "sl_pips": round(sl, 1), "pip_size": 0.01 if asset.endswith("JPY") else 0.0001,
        "lot_size": max(0.01, round(risk_amt / (sl * 10.0), 2)),
    }

def _fetch_historical_candles(symbol: str, days: int = 20) -> list[dict]:
    now, key = time.time(), f"{symbol}:{days}"
    if key in _CANDLE_CACHE and (now - _CANDLE_CACHE[key]["ts"]) < _CANDLE_TTL:
        return _CANDLE_CACHE[key]["candles"]
    end_dt = datetime.now(timezone.utc).date()
    start_dt = end_dt - timedelta(days=max(10, days * 2))
    q = urllib.parse.urlencode({"from": symbol[:3], "to": symbol[3:]})
    req = urllib.request.Request(f"https://api.frankfurter.dev/v1/{start_dt}..{end_dt}?{q}", headers={"User-Agent": "PandatradersPro/1.0"})
    with urllib.request.urlopen(req, timeout=8) as r:
        rates = (json.loads(r.read().decode("utf-8")).get("rates") or {})
    closes = [(d, float(rates[d][symbol[3:]])) for d in sorted(rates) if isinstance((rates[d] or {}).get(symbol[3:]), (int, float))]
    if len(closes) < 3:
        return []
    candles = []
    for i, (d, c) in enumerate(closes):
        o = closes[i - 1][1] if i > 0 else c
        candles.append({"date": d, "open": round(o, 5), "high": round(max(o, c) * 1.0008, 5), "low": round(min(o, c) * 0.9992, 5), "close": round(c, 5)})
    trimmed = candles[-days:]
    _CANDLE_CACHE[key] = {"ts": now, "candles": trimmed}
    return trimmed

def _analyze_price_action_and_levels(candles: list[dict], current_price) -> dict:
    if not candles or len(candles) < 3:
        return {"support": None, "resistance": None, "score_delta": 0, "notes": []}
    win = candles[:-1] if len(candles) > 3 else candles
    sup, res = min(c["low"] for c in win), max(c["high"] for c in win)
    last, prev = candles[-1], candles[-2]
    px = float(current_price) if isinstance(current_price, (int, float)) else last["close"]
    delta, notes = 0, []
    tol = 0.015 if (sup > 20 or res > 20) else 0.0008
    if px <= sup + tol:
        delta += 6; notes.append(f"Біля підтримки {sup:.5f} (відскок)")
    elif px < sup - tol:
        delta -= 5; notes.append(f"Пробій підтримки {sup:.5f} вниз")
    if px >= res - tol:
        delta -= 6; notes.append(f"Біля опору {res:.5f} (відкат)")
    elif px > res + tol:
        delta += 5; notes.append(f"Пробій опору {res:.5f} вгору")
    lb, pb, lr = abs(last["close"] - last["open"]), abs(prev["close"] - prev["open"]), max(last["high"] - last["low"], 1e-6)
    if last["close"] > last["open"] and prev["close"] < prev["open"] and lb > pb:
        delta += 5; notes.append("Бичаче поглинання")
    elif last["close"] < last["open"] and prev["close"] > prev["open"] and lb > pb:
        delta -= 5; notes.append("Ведмеже поглинання")
    elif lb / lr < 0.2:
        notes.append("Мале тіло свічки (невизначеність)")
    return {"support": round(sup, 5), "resistance": round(res, 5), "score_delta": delta, "notes": notes}

def _tv_analysis(symbol: str, interval):
    return TA_Handler(symbol=symbol, screener="forex", exchange="FX_IDC", interval=interval).get_analysis()

def _trend_bias(ind: dict) -> str:
    c, e20, e50 = ind.get("close"), ind.get("EMA20"), ind.get("EMA50")
    if not all(isinstance(v, (int, float)) for v in (c, e20, e50)):
        return "flat"
    if c > e20 > e50 or (e20 > e50 and c >= e50):
        return "up"
    if c < e20 < e50 or (e20 < e50 and c <= e50):
        return "down"
    return "flat"

def _score_analysis(p_ind: dict, c_ind: dict, p_rec: str, c_rec: str, pa: dict):
    score, reasons = 50, []
    rsi, stoch, macd, m_sig = p_ind.get("RSI"), p_ind.get("Stoch.K"), p_ind.get("MACD.macd"), p_ind.get("MACD.signal")
    close, bb_u, bb_l, e20, e50 = p_ind.get("close"), p_ind.get("BB.upper"), p_ind.get("BB.lower"), p_ind.get("EMA20"), p_ind.get("EMA50")
    if isinstance(rsi, (int, float)):
        if rsi < 30: score += 14; reasons.append(f"RSI {rsi:.1f} перепроданість")
        elif rsi > 70: score -= 14; reasons.append(f"RSI {rsi:.1f} перекупленість")
        else: reasons.append(f"RSI {rsi:.1f}")
    if isinstance(stoch, (int, float)):
        if stoch < 20: score += 9; reasons.append(f"Stoch {stoch:.1f} перепроданість")
        elif stoch > 80: score -= 9; reasons.append(f"Stoch {stoch:.1f} перекупленість")
    if isinstance(macd, (int, float)) and isinstance(m_sig, (int, float)):
        if macd > m_sig: score += 11; reasons.append("MACD вгору")
        elif macd < m_sig: score -= 11; reasons.append("MACD вниз")
    if isinstance(close, (int, float)):
        if isinstance(bb_l, (int, float)) and close < bb_l: score += 8; reasons.append("Нижче BB")
        elif isinstance(bb_u, (int, float)) and close > bb_u: score -= 8; reasons.append("Вище BB")
        if isinstance(e20, (int, float)) and isinstance(e50, (int, float)):
            if close > e20 > e50: score += 6; reasons.append("EMA висхідна")
            elif close < e20 < e50: score -= 6; reasons.append("EMA низхідна")
    pt, ct = _trend_bias(p_ind), _trend_bias(c_ind)
    if pt == "up" and ct == "up": score += 5; reasons.append("Тренд UP на обох ТФ")
    elif pt == "down" and ct == "down": score -= 5; reasons.append("Тренд DOWN на обох ТФ")
    elif pt != "flat" and ct != "flat" and pt != ct:
        score += 3 if pt == "up" else -3
        reasons.append("Можливий відкат проти старшого ТФ")
    if pa.get("support") is not None and pa.get("resistance") is not None:
        reasons.append(f"S={pa['support']:.5f}/R={pa['resistance']:.5f}")
    score += int(pa.get("score_delta") or 0)
    reasons.extend(pa.get("notes") or [])
    for rec, w, lbl in ((p_rec, 13, "ТФ1"), (c_rec, 7, "ТФ2")):
        if rec in ("STRONG_BUY", "BUY"): score += w
        elif rec in ("STRONG_SELL", "SELL"): score -= w
        reasons.append(f"{lbl}:{rec}")
    score = max(0, min(100, int(round(score))))
    if score >= 65: signal, direction = "🟢 КУПУВАТИ (CALL)", "CALL"
    elif score <= 35: signal, direction = "🔴 ПРОДАВАТИ (PUT)", "PUT"
    else: signal, direction = "🟡 НЕЙТРАЛЬНО / ОЧІКУВАННЯ", "NEUTRAL"
    s = abs(score - 50)
    quality = "Висока" if s >= 20 else ("Середня" if s >= 10 else "Низька")
    return signal, direction, score, quality, " · ".join(reasons) + "."

@app.route("/")
def index():
    return render_template("index.html", assets=ALLOWED_ASSETS)

@app.route("/api/signal", methods=["POST"])
def api_signal():
    data = request.get_json(silent=True) or {}
    uid = str(data.get("user_id") or "default_user").strip()
    asset = str(data.get("asset", "EURUSD")).upper().strip()
    expiry = str(data.get("expiry", "5 хв")).strip()
    if asset not in ALLOWED_ASSETS:
        return jsonify({"error": f"Актив {asset} не підтримується."}), 400
    risk_plan = calculate_position_size(asset, data.get("balance", 1000.0), data.get("risk_pct", 1.0), data.get("sl_pips", 15.0))
    tf_cfg = EXPIRIES.get(expiry, EXPIRIES["5 хв"])
    key, now = f"{asset}:{expiry}", time.time()
    if key in _SIGNAL_CACHE and (now - _SIGNAL_CACHE[key]["ts"]) < CACHE_TTL:
        payload = dict(_SIGNAL_CACHE[key]["payload"])
        payload["risk_plan"] = risk_plan
        _LAST_SIGNAL_BY_USER[uid] = payload
        return jsonify(payload)
    try:
        p_res, c_res = _tv_analysis(asset, tf_cfg["primary"]), _tv_analysis(asset, tf_cfg["confirm"])
    except Exception as exc:
        return jsonify({"error": f"TradingView помилка: {exc}"}), 503
    p_ind, c_ind = p_res.indicators or {}, c_res.indicators or {}
    price = round(p_ind["close"], 5) if isinstance(p_ind.get("close"), float) else p_ind.get("close")
    try:
        pa = _analyze_price_action_and_levels(_fetch_historical_candles(asset, 20), price)
    except Exception:
        pa = {"support": None, "resistance": None, "score_delta": 0, "notes": []}
    sig, direction, score, quality, details = _score_analysis(
        p_ind, c_ind, (p_res.summary or {}).get("RECOMMENDATION", "NEUTRAL"),
        (c_res.summary or {}).get("RECOMMENDATION", "NEUTRAL"), pa,
    )
    payload = {
        "asset": asset, "expiry": expiry, "timeframes": tf_cfg["label"], "signal": sig, "direction": direction,
        "price": price, "score": score, "quality": quality,
        "levels": {"support": pa.get("support"), "resistance": pa.get("resistance")},
        "risk_plan": risk_plan, "details": details,
        "note": f"Лот {risk_plan['lot_size']} (ризик ${risk_plan['risk_amount']} / {risk_plan['sl_pips']} п.).",
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    _SIGNAL_CACHE[key] = {"ts": now, "payload": payload}
    _LAST_SIGNAL_BY_USER[uid] = dict(payload)
    return jsonify(payload)

@app.route("/api/stats/get", methods=["POST"])
def api_stats_get():
    uid = str((request.get_json(silent=True) or {}).get("user_id") or "default_user").strip()
    return jsonify(get_user_stats(uid))

@app.route("/api/stats/update", methods=["POST"])
def api_stats_update():
    data = request.get_json(silent=True) or {}
    uid = str(data.get("user_id") or "default_user").strip()
    res = str(data.get("result") or "").lower().strip()
    if res not in ("win", "loss"):
        return jsonify({"error": "Очікується 'win' або 'loss'."}), 400
    get_user_stats(uid)
    col = "wins" if res == "win" else "losses"
    last = _LAST_SIGNAL_BY_USER.get(uid) or {}
    rp = last.get("risk_plan") or {}
    pnl_r = round(float(data.get("rr") or 1.5) if res == "win" else -1.0, 2)
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(f"UPDATE user_stats SET {col} = {col} + 1 WHERE user_id = ?", (uid,))
        conn.execute(
            """INSERT INTO trade_history (user_id, asset, expiry, direction, score, entry_price, lot_size, risk_amount, result, pnl_r, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (uid, str(data.get("asset") or last.get("asset") or "EURUSD").upper(),
             str(data.get("expiry") or last.get("expiry") or "5 хв"),
             str(data.get("direction") or last.get("direction") or "NEUTRAL"),
             int(data.get("score") if data.get("score") is not None else last.get("score", 50)),
             data.get("price") if data.get("price") is not None else last.get("price"),
             float(data.get("lot_size") or rp.get("lot_size") or 0.01),
             float(data.get("risk_amount") or rp.get("risk_amount") or 0.0),
             res, pnl_r, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()
    stats = get_user_stats(uid)
    stats["last_pnl_r"] = pnl_r
    return jsonify(stats)

@app.route("/api/stats/reset", methods=["POST"])
def api_stats_reset():
    uid = str((request.get_json(silent=True) or {}).get("user_id") or "default_user").strip()
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("INSERT OR REPLACE INTO user_stats (user_id, wins, losses) VALUES (?, 0, 0)", (uid,))
        conn.execute("DELETE FROM trade_history WHERE user_id = ?", (uid,))
        conn.commit()
    finally:
        conn.close()
    return jsonify(get_user_stats(uid))

@app.route("/api/backtest", methods=["GET", "POST"])
def api_backtest():
    data = request.get_json(silent=True) or {}
    uid = str(request.args.get("user_id") or data.get("user_id") or "default_user").strip()
    min_score = int(request.args.get("min_score") or data.get("min_score") or 0)
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            "SELECT id, asset, expiry, direction, score, entry_price, lot_size, risk_amount, result, pnl_r, created_at FROM trade_history WHERE user_id = ? AND score >= ? ORDER BY id ASC",
            (uid, min_score),
        ).fetchall()
    finally:
        conn.close()
    trades, equity, peak, dd, wins, losses = [], 0.0, 0.0, 0.0, 0, 0
    for r in rows:
        pnl = float(r[9] or 0.0)
        wins += int(r[8] == "win"); losses += int(r[8] == "loss")
        equity = round(equity + pnl, 2)
        peak = max(peak, equity)
        dd = max(dd, round(peak - equity, 2))
        trades.append({"id": r[0], "asset": r[1], "expiry": r[2], "direction": r[3], "score": r[4],
                       "entry_price": r[5], "lot_size": r[6], "risk_amount": r[7], "result": r[8],
                       "pnl_r": pnl, "equity_r": equity, "created_at": r[10]})
    total = wins + losses
    return jsonify({"user_id": uid, "min_score": min_score, "total_trades": total, "wins": wins, "losses": losses,
                    "win_rate": round((wins / total) * 100, 1) if total else 0.0, "net_r": equity, "max_drawdown_r": dd, "trades": trades[-25:]})

@app.route("/api/news", methods=["GET"])
def api_news():
    now = time.time()
    if _NEWS_CACHE["events"] and (now - _NEWS_CACHE["ts"]) < _NEWS_TTL:
        return jsonify({"events": _NEWS_CACHE["events"]})
    try:
        req = urllib.request.Request("https://nfs.faireconomy.media/ff_calendar_thisweek.json", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            raw = json.loads(r.read().decode("utf-8"))
        ev = [{"currency": i.get("country") or "ALL", "time": i.get("date") or "", "impact": i.get("impact") or "Low", "title": i.get("title") or "Подія"} for i in raw]
        if ev:
            _NEWS_CACHE["events"], _NEWS_CACHE["ts"] = ev[:30], now
            return jsonify({"events": _NEWS_CACHE["events"]})
    except Exception:
        pass
    return jsonify({"events": [
        {"currency": "USD", "time": "15:30", "impact": "High", "title": "Non-Farm Payrolls (NFP)"},
        {"currency": "EUR", "time": "12:00", "impact": "Medium", "title": "CPI YoY"},
        {"currency": "GBP", "time": "09:00", "impact": "Medium", "title": "GDP m/m"},
    ]})

init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
                           
