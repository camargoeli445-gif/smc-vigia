import os
import math
import html
import json
from datetime import datetime, timezone, timedelta
import requests

# ==================== CONFIGURACIÓN (SECRETS DE GITHUB ACTIONS) ====================
TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
IS_MANUAL = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"

# Monedas a vigilar (puedes agregar o quitar pares USDT)
WATCHLIST = ["BTCUSDT", "ETHUSDT", "THETAUSDT", "RENDERUSDT", "SOLUSDT", "XRPUSDT"]

# Umbrales de disparo de alerta
MIN_SNIPER_SCORE = 68       # Radar detallado: alerta si Sniper Score >= 68%
MAX_DIST_TO_POI_PCT = 1.6   # Radar detallado: precio cerca (<= 1.6%) del POI o dentro
MIN_READY_SCORE = 76        # Disparo limpio "ES HORA DE ENTRAR": Score >= 76% + todo alineado


# ==================== UTILIDADES DE FORMATO Y RED ====================
def fmt_price(val):
    if val is None or not math.isfinite(val):
        return "--"
    av = abs(val)
    if av >= 1000:
        dec = 1
    elif av >= 10:
        dec = 2
    elif av >= 1:
        dec = 3
    elif av >= 0.05:
        dec = 4
    elif av >= 0.005:
        dec = 5
    else:
        dec = 6
    return f"{val:.{dec}f}"


def send_telegram(msg):
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    try:
        requests.post(
            url,
            json={"chat_id": CHAT_ID, "text": msg, "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=15,
        )
    except Exception as e:
        print(f"Error enviando Telegram: {e}")


def fetch_klines(symbol, interval, limit=180):
    """Intenta Binance Futures primero; si recibe bloqueo regional (HTTP 451), usa data-api Spot."""
    urls = [
        f"https://fapi.binance.com/fapi/v1/klines?symbol={symbol}&interval={interval}&limit={limit}",
        f"https://data-api.binance.vision/api/v3/klines?symbol={symbol}&interval={interval}&limit={limit}",
    ]
    for url in urls:
        try:
            r = requests.get(url, timeout=12)
            if r.status_code == 200:
                raw = r.json()
                src = "FUTURES" if "fapi." in url else "SPOT-FALLBACK"
                candles = [
                    {
                        "t": int(k[0]),
                        "o": float(k[1]),
                        "h": float(k[2]),
                        "l": float(k[3]),
                        "c": float(k[4]),
                        "v": float(k[5]),
                        "tbv": float(k[9]),
                    }
                    for k in raw
                ]
                return candles, src
        except Exception:
            continue
    return [], "ERROR"


# ==================== INDICADORES Y MOTOR SMC (PARIDAD SMC ANALYZER v1.6) ====================
def calc_ema(closes, period):
    n = len(closes)
    out = [None] * n
    if n < period:
        return out
    k = 2.0 / (period + 1)
    ema = sum(closes[:period]) / period
    out[period - 1] = ema
    for i in range(period, n):
        ema = closes[i] * k + ema * (1.0 - k)
        out[i] = ema
    return out


def calc_rsi(closes, period=14):
    n = len(closes)
    out = [None] * n
    if n <= period:
        return out
    gains, losses = 0.0, 0.0
    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        if diff >= 0:
            gains += diff
        else:
            losses -= diff
    avg_g = gains / period
    avg_l = losses / period
    out[period] = 100.0 if avg_l == 0 else 100.0 - (100.0 / (1.0 + avg_g / avg_l))
    for i in range(period + 1, n):
        diff = closes[i] - closes[i - 1]
        g = diff if diff > 0 else 0.0
        l = -diff if diff < 0 else 0.0
        avg_g = (avg_g * (period - 1) + g) / period
        avg_l = (avg_l * (period - 1) + l) / period
        out[i] = 100.0 if avg_l == 0 else 100.0 - (100.0 / (1.0 + avg_g / avg_l))
    return out


def calc_atr(klines, period=14):
    if len(klines) < period + 1:
        return klines[-1]["c"] * 0.005 if klines else 0.0
    start = max(1, len(klines) - period)
    tr_sum = 0.0
    for i in range(start, len(klines)):
        cur, prev = klines[i], klines[i - 1]
        tr = max(cur["h"] - cur["l"], abs(cur["h"] - prev["c"]), abs(cur["l"] - prev["c"]))
        tr_sum += tr
    return (tr_sum / (len(klines) - start)) or (klines[-1]["c"] * 0.005)


def calc_order_flow_delta(klines, window=12):
    if len(klines) < window + 2:
        return None
    sl = klines[-window:]
    buy_vol, sell_vol, total_vol = 0.0, 0.0, 0.0
    first_half, second_half = 0.0, 0.0
    half = window // 2
    for idx, k in enumerate(sl):
        v = max(0.0, k["v"])
        tb = max(0.0, min(v, k["tbv"]))
        ts = max(0.0, v - tb)
        delta = tb - ts
        buy_vol += tb
        sell_vol += ts
        total_vol += v
        if idx < half:
            first_half += delta
        else:
            second_half += delta
    net_delta_pct = ((buy_vol - sell_vol) / total_vol) * 100.0 if total_vol > 0 else 0.0
    price_chg = ((sl[-1]["c"] - sl[0]["o"]) / sl[0]["o"]) * 100.0 if sl[0]["o"] > 0 else 0.0
    div = None
    if price_chg <= -0.35 and net_delta_pct >= 4.0 and second_half > first_half:
        div = "ABSORCIÓN ALCISTA"
    elif price_chg >= 0.35 and net_delta_pct <= -4.0 and second_half < first_half:
        div = "DISTRIBUCIÓN BAJISTA"
    return {
        "buy_pct": (buy_vol / total_vol) * 100.0 if total_vol > 0 else 50.0,
        "net_delta_pct": net_delta_pct,
        "divergence": div,
    }


def calc_volume_profile(klines, num_bins=36):
    """Perfil de Volumen Horizontal (VPVR): calcula POC, VAH, VAL (70% Área de Valor) y LVN."""
    if len(klines) < 10:
        return None
    min_p = min(k["l"] for k in klines)
    max_p = max(k["h"] for k in klines)
    span = max_p - min_p
    if span <= 0:
        return None

    bin_size = span / num_bins
    bins = [
        {
            "idx": i,
            "low": min_p + i * bin_size,
            "high": min_p + (i + 1) * bin_size,
            "mid": min_p + (i + 0.5) * bin_size,
            "buy_vol": 0.0,
            "sell_vol": 0.0,
            "total_vol": 0.0,
        }
        for i in range(num_bins)
    ]

    total_vol_all = 0.0
    for k in klines:
        v = max(0.0, k["v"])
        if v <= 0:
            continue
        tb = max(0.0, min(v, k["tbv"] if k["tbv"] > 0 else (v * 0.6 if k["c"] >= k["o"] else v * 0.4)))
        ts = max(0.0, v - tb)
        total_vol_all += v

        lo_i = max(0, min(num_bins - 1, int((k["l"] - min_p) / bin_size)))
        hi_i = max(0, min(num_bins - 1, int((k["h"] - min_p) / bin_size)))
        if lo_i == hi_i or k["h"] <= k["l"]:
            bins[lo_i]["buy_vol"] += tb
            bins[lo_i]["sell_vol"] += ts
            bins[lo_i]["total_vol"] += v
        else:
            c_span = k["h"] - k["l"]
            for b in range(lo_i, hi_i + 1):
                ov_lo = max(k["l"], bins[b]["low"])
                ov_hi = min(k["h"], bins[b]["high"])
                frac = max(0.0, ov_hi - ov_lo) / c_span
                bins[b]["buy_vol"] += tb * frac
                bins[b]["sell_vol"] += ts * frac
                bins[b]["total_vol"] += v * frac

    if total_vol_all <= 0:
        return None

    poc_idx = max(range(num_bins), key=lambda i: bins[i]["total_vol"])
    max_bin_vol = bins[poc_idx]["total_vol"]

    target_va = total_vol_all * 0.70
    acc_vol = bins[poc_idx]["total_vol"]
    va_lo, va_hi = poc_idx, poc_idx
    while acc_vol < target_va and (va_lo > 0 or va_hi < num_bins - 1):
        up_vol = bins[va_hi + 1]["total_vol"] if va_hi < num_bins - 1 else -1.0
        dn_vol = bins[va_lo - 1]["total_vol"] if va_lo > 0 else -1.0
        if up_vol >= dn_vol and va_hi < num_bins - 1:
            va_hi += 1
            acc_vol += bins[va_hi]["total_vol"]
        elif va_lo > 0:
            va_lo -= 1
            acc_vol += bins[va_lo]["total_vol"]
        else:
            break

    poc = bins[poc_idx]["mid"]
    vah = bins[va_hi]["high"]
    val = bins[va_lo]["low"]
    last_c = klines[-1]["c"]

    lvn_cands = [
        bins[i]["mid"]
        for i in range(3, num_bins - 3)
        if bins[i]["total_vol"] <= max_bin_vol * 0.30
        and bins[i]["total_vol"] < bins[i - 1]["total_vol"]
        and bins[i]["total_vol"] < bins[i + 1]["total_vol"]
    ]
    nearest_lvn = min(lvn_cands, key=lambda x: abs(x - last_c)) if lvn_cands else None

    if abs((last_c - poc) / poc) <= 0.0025:
        pos = "En POC"
    elif last_c > vah:
        pos = "Sobre VAH (Premium Vol.)"
    elif last_c < val:
        pos = "Bajo VAL (Descuento Vol.)"
    else:
        pos = "Dentro Área Valor (VAL–VAH)"

    return {"poc": poc, "vah": vah, "val": val, "nearest_lvn": nearest_lvn, "position": pos}


def detect_swings(klines, lookback=3):
    highs, lows = [], []
    n = len(klines)
    for i in range(lookback, n - lookback):
        h, l = klines[i]["h"], klines[i]["l"]
        is_sh = all(klines[j]["h"] < h for j in range(i - lookback, i + lookback + 1) if j != i)
        is_sl = all(klines[j]["l"] > l for j in range(i - lookback, i + lookback + 1) if j != i)
        if is_sh:
            highs.append({"idx": i, "price": h})
        if is_sl:
            lows.append({"idx": i, "price": l})
    return {"highs": highs, "lows": lows}


def detect_structure_events(klines, swings):
    trend = None
    active_sh = None
    active_sl = None
    sh_ptr, sl_ptr = 0, 0
    events = []
    highs, lows = swings["highs"], swings["lows"]

    for i, k in enumerate(klines):
        while sh_ptr < len(highs) and highs[sh_ptr]["idx"] <= i - 3:
            active_sh = highs[sh_ptr]
            sh_ptr += 1
        while sl_ptr < len(lows) and lows[sl_ptr]["idx"] <= i - 3:
            active_sl = lows[sl_ptr]
            sl_ptr += 1

        c = k["c"]
        if active_sh and c > active_sh["price"]:
            ev_type = "CHoCH" if trend == "BAJISTA" else "BOS"
            events.append({"type": ev_type, "dir": "ALCISTA", "level": active_sh["price"], "break_idx": i})
            trend = "ALCISTA"
            active_sh = None
        elif active_sl and c < active_sl["price"]:
            ev_type = "CHoCH" if trend == "ALCISTA" else "BOS"
            events.append({"type": ev_type, "dir": "BAJISTA", "level": active_sl["price"], "break_idx": i})
            trend = "BAJISTA"
            active_sl = None

    return {
        "trend": trend,
        "events": events[-6:],
        "last_event": events[-1] if events else None,
    }


def detect_order_blocks_and_breakers(klines, atr, struct_events):
    n = len(klines)
    cur_p = klines[-1]["c"]
    bull_obs, bear_obs = [], []
    bull_brks, bear_brks = [], []
    start_scan = max(4, n - 120)

    for i in range(start_scan, n - 2):
        c, n1, n2 = klines[i], klines[i + 1], klines[i + 2]
        disp_up = (n1["c"] - n1["o"]) > atr * 0.85 or (n2["c"] - c["h"]) > atr * 1.3
        disp_dn = (n1["o"] - n1["c"]) > atr * 0.85 or (c["l"] - n2["c"]) > atr * 1.3
        has_bull_fvg = n2["l"] > c["h"]
        has_bear_fvg = n2["h"] < c["l"]

        # OB Alcista o Breaker Bajista si fue roto a la baja
        if c["c"] < c["o"] and (disp_up or has_bull_fvg) and n1["c"] > c["h"]:
            broken_idx, touched = -1, False
            for j in range(i + 2, n):
                if klines[j]["c"] < c["l"]:
                    broken_idx = j
                    break
                if klines[j]["l"] <= c["h"]:
                    touched = True
            if broken_idx == -1 and c["h"] <= cur_p * 1.012:
                has_bos = any(e["dir"] == "ALCISTA" and i <= e["break_idx"] <= i + 12 for e in struct_events)
                bull_obs.append({
                    "low": c["l"], "high": c["h"], "mid": (c["l"] + c["h"]) / 2.0,
                    "mitigated": touched, "has_fvg": has_bull_fvg, "has_bos": has_bos,
                    "score": (1 if touched else 3) + (2 if has_bull_fvg else 0) + (2 if has_bos else 0),
                })
            elif broken_idx >= n - 50 and c["l"] >= cur_p * 0.998:
                if all(klines[j]["c"] <= c["h"] for j in range(broken_idx + 1, n)):
                    bear_brks.append({"low": c["l"], "high": c["h"], "mid": (c["l"] + c["h"]) / 2.0})

        # OB Bajista o Breaker Alcista si fue roto al alza
        if c["c"] > c["o"] and (disp_dn or has_bear_fvg) and n1["c"] < c["l"]:
            broken_idx, touched = -1, False
            for j in range(i + 2, n):
                if klines[j]["c"] > c["h"]:
                    broken_idx = j
                    break
                if klines[j]["h"] >= c["l"]:
                    touched = True
            if broken_idx == -1 and c["l"] >= cur_p * 0.988:
                has_bos = any(e["dir"] == "BAJISTA" and i <= e["break_idx"] <= i + 12 for e in struct_events)
                bear_obs.append({
                    "low": c["l"], "high": c["h"], "mid": (c["l"] + c["h"]) / 2.0,
                    "mitigated": touched, "has_fvg": has_bear_fvg, "has_bos": has_bos,
                    "score": (1 if touched else 3) + (2 if has_bear_fvg else 0) + (2 if has_bos else 0),
                })
            elif broken_idx >= n - 50 and c["h"] <= cur_p * 1.002:
                if all(klines[j]["c"] >= c["l"] for j in range(broken_idx + 1, n)):
                    bull_brks.append({"low": c["l"], "high": c["h"], "mid": (c["l"] + c["h"]) / 2.0})

    def pick_best(arr):
        if not arr:
            return None
        return sorted(arr, key=lambda x: (-x["score"], abs(x["mid"] - cur_p)))[0]

    def pick_closest(arr):
        return min(arr, key=lambda x: abs(x["mid"] - cur_p)) if arr else None

    return {
        "bull_ob": pick_best(bull_obs),
        "bear_ob": pick_best(bear_obs),
        "bull_breaker": pick_closest(bull_brks),
        "bear_breaker": pick_closest(bear_brks),
    }


def detect_unmitigated_fvgs(klines):
    n = len(klines)
    bull_fvg, bear_fvg = None, None
    for i in range(n - 2, max(1, n - 75), -1):
        c0, c2 = klines[i - 2], klines[i]
        if not bull_fvg and c2["l"] > c0["h"]:
            if not any(klines[j]["l"] <= c0["h"] for j in range(i + 1, n)):
                bull_fvg = {"low": c0["h"], "high": c2["l"], "mid": (c0["h"] + c2["l"]) / 2.0}
        if not bear_fvg and c2["h"] < c0["l"]:
            if not any(klines[j]["h"] >= c0["l"] for j in range(i + 1, n)):
                bear_fvg = {"low": c2["h"], "high": c0["l"], "mid": (c2["h"] + c0["l"]) / 2.0}
        if bull_fvg and bear_fvg:
            break
    return {"bull_fvg": bull_fvg, "bear_fvg": bear_fvg}


def detect_equal_liquidity(swings, cur_p, atr):
    tol = max(cur_p * 0.0028, atr * 0.35)

    def find_cluster(points, is_high):
        recent = points[-12:]
        best = None
        for i, base in enumerate(recent):
            matches = [base] + [recent[j] for j in range(i + 1, len(recent)) if abs(recent[j]["price"] - base["price"]) <= tol]
            if len(matches) >= 2:
                avg = sum(p["price"] for p in matches) / len(matches)
                valid_side = avg > cur_p * 0.998 if is_high else avg < cur_p * 1.002
                if valid_side:
                    if (
                        best is None
                        or len(matches) > best["touches"]
                        or abs(avg - cur_p) < abs(best["price"] - cur_p)
                    ):
                        best = {"price": avg, "touches": len(matches)}
        return best

    return {
        "eqh": find_cluster(swings["highs"], True),
        "eql": find_cluster(swings["lows"], False),
    }


def detect_liquidity_sweeps(klines, swings):
    n = len(klines)
    avg_vol = sum(k["v"] for k in klines[-30:]) / max(1, min(30, n))
    bull_sweep, bear_sweep = None, None
    for i in range(n - 1, max(9, n - 40), -1):
        k = klines[i]
        rng = max(k["h"] - k["l"], 1e-9)
        up_w = (k["h"] - max(k["o"], k["c"])) / rng
        lo_w = (min(k["o"], k["c"]) - k["l"]) / rng
        vol_x = k["v"] / max(avg_vol, 1e-9)

        if not bear_sweep and up_w >= 0.40:
            swept = next((s for s in swings["highs"] if i - 50 < s["idx"] < i - 1 and k["h"] > s["price"] > k["c"]), None)
            if swept:
                bear_sweep = {"wick": k["h"], "level": swept["price"], "vol_x": vol_x}
        if not bull_sweep and lo_w >= 0.40:
            swept = next((s for s in swings["lows"] if i - 50 < s["idx"] < i - 1 and k["l"] < s["price"] < k["c"]), None)
            if swept:
                bull_sweep = {"wick": k["l"], "level": swept["price"], "vol_x": vol_x}
        if bull_sweep and bear_sweep:
            break
    return {"bull_sweep": bull_sweep, "bear_sweep": bear_sweep}


def analyze_tf(klines):
    if len(klines) < 55:
        return None
    closes = [k["c"] for k in klines]
    last = klines[-1]

    e20 = calc_ema(closes, 20)[-1]
    e55 = calc_ema(closes, 55)[-1]
    e200 = calc_ema(closes, 200)[-1]
    r14 = calc_rsi(closes, 14)[-1]
    atr = calc_atr(klines, 14)

    swings = detect_swings(klines, 3)
    struct = detect_structure_events(klines, swings)
    obs = detect_order_blocks_and_breakers(klines, atr, struct["events"])
    fvgs = detect_unmitigated_fvgs(klines)
    eq_liq = detect_equal_liquidity(swings, last["c"], atr)
    sweeps = detect_liquidity_sweeps(klines, swings)
    vp = calc_volume_profile(klines[-100:], 36)
    of = calc_order_flow_delta(klines, 12)

    recent_sh = swings["highs"][-4:]
    recent_sl = swings["lows"][-4:]
    swing_high = max(s["price"] for s in recent_sh) if recent_sh else max(k["h"] for k in klines[-48:])
    swing_low = min(s["price"] for s in recent_sl) if recent_sl else min(k["l"] for k in klines[-48:])
    span = max(swing_high - swing_low, atr * 2)
    eq = (swing_high + swing_low) / 2.0
    rng_pos = ((last["c"] - swing_low) / span) * 100.0

    bias_pts = 0
    if struct["trend"] == "ALCISTA":
        bias_pts += 2
    elif struct["trend"] == "BAJISTA":
        bias_pts -= 2
    if e20 and e55:
        bias_pts += 1 if (last["c"] > e20 > e55) else (-1 if (last["c"] < e20 < e55) else 0)
    if e200:
        bias_pts += 1 if last["c"] > e200 else -1

    if bias_pts >= 3:
        bias = "ALCISTA"
    elif bias_pts <= -3:
        bias = "BAJISTA"
    elif bias_pts >= 1:
        bias = "ALCISTA MODERADO"
    elif bias_pts <= -1:
        bias = "BAJISTA MODERADO"
    else:
        bias = "NEUTRAL"

    return {
        "price": last["c"], "atr": atr, "rsi14": r14,
        "bias": bias, "structure": struct, "vp": vp, "order_flow": of,
        "bull_ob": obs["bull_ob"], "bear_ob": obs["bear_ob"],
        "bull_breaker": obs["bull_breaker"], "bear_breaker": obs["bear_breaker"],
        "bull_fvg": fvgs["bull_fvg"], "bear_fvg": fvgs["bear_fvg"],
        "eqh": eq_liq["eqh"], "eql": eq_liq["eql"], "sweeps": sweeps,
        "swing_high": swing_high, "swing_low": swing_low, "eq": eq, "range_pos": rng_pos,
        "ote_bear": {"low": swing_low + span * 0.618, "high": swing_low + span * 0.786},
        "ote_bull": {"low": swing_high - span * 0.786, "high": swing_high - span * 0.618},
    }


def refine_poi_5m(side, poi, m5):
    if not m5:
        return {**poi, "refined_5m": False}
    cand = (m5["bear_ob"] or m5["bear_fvg"] or m5["bear_breaker"]) if side == "SHORT" else (m5["bull_ob"] or m5["bull_fvg"] or m5["bull_breaker"])
    if cand and cand["low"] <= poi["high"] * 1.003 and cand["high"] >= poi["low"] * 0.997:
        return {
            "low": max(poi["low"], cand["low"]),
            "high": min(poi["high"], cand["high"]),
            "tag": f"{poi['tag']} + Refinado 5m",
            "refined_5m": True,
        }
    return {**poi, "refined_5m": False}


def ask_gemini_brief(summary_text):
    if not GEMINI_KEY:
        return ""
    models = ["gemini-4-helium", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-2.5-flash"]
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_KEY}"
        prompt = (
            "Eres un trader institucional SMC. En máximo 2 líneas directas en español, "
            "valida la confluencia OB + VPVR + EQH/EQL de esta alerta y advierte si hay alguna trampa:\n"
            + summary_text
        )
        try:
            r = requests.post(
                url,
                json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.15}},
                timeout=25,
            )
            if r.status_code == 200:
                parts = r.json()["candidates"][0]["content"]["parts"]
                txt = next((p["text"] for p in reversed(parts) if p.get("text") and not p.get("thought")), "")
                if txt:
                    return txt.replace("**", "").strip()
        except Exception:
            continue
    return ""


def get_btc_macro_dir():
    k4h, _ = fetch_klines("BTCUSDT", "4h", 140)
    k1h, _ = fetch_klines("BTCUSDT", "1h", 140)
    h4, h1 = analyze_tf(k4h), analyze_tf(k1h)
    if not h4 or not h1:
        return "NEUTRAL"
    if "ALCISTA" in h4["bias"] and "ALCISTA" in h1["bias"]:
        return "ALCISTA"
    if "BAJISTA" in h4["bias"] and "BAJISTA" in h1["bias"]:
        return "BAJISTA"
    return "NEUTRAL"


def evaluate_symbol(sym, btc_dir):
    k4h, src = fetch_klines(sym, "4h", 160)
    k1h, _ = fetch_klines(sym, "1h", 160)
    k15, _ = fetch_klines(sym, "15m", 160)
    k5, _ = fetch_klines(sym, "5m", 120)

    h4, h1, m15, m5 = analyze_tf(k4h), analyze_tf(k1h), analyze_tf(k15), analyze_tf(k5)
    if not (h4 and h1 and m15):
        return None, src

    # Sesgo Macro HTF (4H + 1H + filtro BTC)
    macro_pts = 0.0
    for tf_b, w in [(h4["bias"], 2.5), (h1["bias"], 1.5)]:
        if "ALCISTA" in tf_b:
            macro_pts += w
        elif "BAJISTA" in tf_b:
            macro_pts -= w
    if sym != "BTCUSDT":
        macro_pts += 1.0 if btc_dir == "ALCISTA" else (-1.0 if btc_dir == "BAJISTA" else 0.0)

    if macro_pts >= 2.0:
        side, macro_bias = "LONG", "ALCISTA"
    elif macro_pts <= -2.0:
        side, macro_bias = "SHORT", "BAJISTA"
    else:
        return None, src  # Sin tendencia macro clara -> no molestar con ruido

    p = m15["price"]
    atr = max(m15["atr"], p * 0.0022)
    is_long = side == "LONG"

    # Selección de POI (OB -> Breaker -> FVG -> OTE) + Refinamiento 5m
    if is_long:
        if m15["bull_ob"]:
            raw_poi = {
                "low": m15["bull_ob"]["low"], "high": m15["bull_ob"]["high"],
                "tag": f"OB Alcista 15m {'mitigado' if m15['bull_ob']['mitigated'] else 'sin mitigar'}",
            }
        elif m15["bull_breaker"]:
            raw_poi = {"low": m15["bull_breaker"]["low"], "high": m15["bull_breaker"]["high"], "tag": "Breaker Alcista 15m"}
        elif m15["bull_fvg"]:
            raw_poi = {"low": m15["bull_fvg"]["low"], "high": m15["bull_fvg"]["high"], "tag": "FVG Alcista 15m"}
        else:
            raw_poi = {"low": m15["ote_bull"]["low"], "high": m15["ote_bull"]["high"], "tag": "OTE Descuento"}
    else:
        if m15["bear_ob"]:
            raw_poi = {
                "low": m15["bear_ob"]["low"], "high": m15["bear_ob"]["high"],
                "tag": f"OB Bajista 15m {'mitigado' if m15['bear_ob']['mitigated'] else 'sin mitigar'}",
            }
        elif m15["bear_breaker"]:
            raw_poi = {"low": m15["bear_breaker"]["low"], "high": m15["bear_breaker"]["high"], "tag": "Breaker Bajista 15m"}
        elif m15["bear_fvg"]:
            raw_poi = {"low": m15["bear_fvg"]["low"], "high": m15["bear_fvg"]["high"], "tag": "FVG Bajista 15m"}
        else:
            raw_poi = {"low": m15["ote_bear"]["low"], "high": m15["ote_bear"]["high"], "tag": "OTE Premium"}

    poi = refine_poi_5m(side, raw_poi, m5)
    entry = (poi["low"] + poi["high"]) / 2.0

    if is_long:
        prot_low = min(poi["low"], m15["eql"]["price"] if m15["eql"] else poi["low"], m15["swing_low"] * 1.001)
        sl = max(prot_low - atr * 0.42, entry * 0.92)
        risk = max(entry - sl, atr * 0.75)
        tp1 = max(entry + risk * 1.4, m15["eq"] if m15["eq"] > entry else entry + risk * 1.45)
        liq_target = m15["eqh"]["price"] if (m15["eqh"] and m15["eqh"]["price"] > tp1) else (m15["swing_high"] if m15["swing_high"] > tp1 else entry + risk * 2.4)
        tp2 = max(tp1 + atr * 0.4, liq_target)
    else:
        prot_high = max(poi["high"], m15["eqh"]["price"] if m15["eqh"] else poi["high"], m15["swing_high"] * 0.999)
        sl = prot_high + atr * 0.42
        risk = max(sl - entry, atr * 0.75)
        tp1 = min(entry - risk * 1.4, m15["eq"] if m15["eq"] < entry else entry - risk * 1.45)
        liq_target = m15["eql"]["price"] if (m15["eql"] and m15["eql"]["price"] < tp1) else (m15["swing_low"] if m15["swing_low"] < tp1 else entry - risk * 2.4)
        tp2 = min(tp1 - atr * 0.4, liq_target)

    # Sniper Score (paridad con los factores de SMC Analyzer)
    score = 20  # Macro HTF a favor
    reasons = ["HTF a favor"]

    m15_ok = ("ALCISTA" in m15["bias"]) if is_long else ("BAJISTA" in m15["bias"])
    m5_ok = bool(m5 and (("ALCISTA" in m5["bias"]) if is_long else ("BAJISTA" in m5["bias"])))
    score += 15 if (m15_ok and m5_ok) else (9 if (m15_ok or m5_ok) else 3)

    if sym == "BTCUSDT" or (is_long and btc_dir == "ALCISTA") or (not is_long and btc_dir == "BAJISTA"):
        score += 15
        reasons.append("BTC a favor")
    elif btc_dir == "NEUTRAL":
        score += 8
    else:
        score += 2

    # Calidad POI + Confluencia VPVR (POC / VAH / VAL)
    poi_l = poi["tag"].lower()
    poi_pts = 4 + (5 if ("ob" in poi_l or "breaker" in poi_l) else 0) + (3 if ("fvg" in poi_l or "5m" in poi_l) else 0) + (2 if "sin mitigar" in poi_l else 0)
    vp = m15["vp"]
    if vp:
        near_vp = any(abs((entry - lvl) / entry) <= 0.0065 for lvl in [vp["poc"], vp["vah"], vp["val"]])
        if near_vp:
            poi_pts += 3
            reasons.append("Confluencia VPVR")
    score += min(15, poi_pts)

    # Order Flow CVD 15m
    of_pts = 5
    if m15["order_flow"]:
        d_pct = m15["order_flow"]["net_delta_pct"]
        if (is_long and d_pct >= 3) or (not is_long and d_pct <= -3):
            of_pts += 3
        elif (is_long and d_pct <= -6) or (not is_long and d_pct >= 6):
            of_pts -= 2
        if m15["order_flow"]["divergence"]:
            if (is_long and "ALCISTA" in m15["order_flow"]["divergence"]) or (not is_long and "BAJISTA" in m15["order_flow"]["divergence"]):
                of_pts += 2
                reasons.append(m15["order_flow"]["divergence"])
    score += max(1, min(10, of_pts))

    # Liquidez EQH/EQL + Barrido
    liq_pts = 4
    has_sweep = bool(m15["sweeps"]["bull_sweep"] if is_long else m15["sweeps"]["bear_sweep"])
    if has_sweep:
        liq_pts += 4
        reasons.append("Barrido liquidez")
    if (is_long and m15["eqh"]) or (not is_long and m15["eql"]):
        liq_pts += 2
        reasons.append("Objetivo EQH" if is_long else "Objetivo EQL")
    score += min(10, liq_pts)

    # R:R a TP2
    rr2 = abs(tp2 - entry) / max(abs(entry - sl), 1e-9)
    score += 10 if rr2 >= 2.2 else (7 if rr2 >= 1.7 else (5 if rr2 >= 1.3 else 2))

    # Proximidad al POI
    dist_pct = abs((p - entry) / p) * 100.0
    in_poi = poi["low"] <= p <= poi["high"]
    if (is_long and p <= sl) or (not is_long and p >= sl):
        return None, src
    score += 5 if (in_poi or dist_pct <= 1.8) else (3 if dist_pct <= 4.0 else 1)
    score = max(12, min(96, int(round(score))))

    if score < MIN_SNIPER_SCORE or (not in_poi and dist_pct > MAX_DIST_TO_POI_PCT):
        return None, src

    ready_info = check_ready_to_enter(
        sym=sym, side=side, p=p, entry=entry, poi=poi, in_poi=in_poi,
        sl=sl, tp1=tp1, tp2=tp2, score=score, btc_dir=btc_dir,
        m15=m15, m5=m5, k5=k5,
    )

    return {
        "sym": sym, "side": side, "macro_bias": macro_bias, "src": src,
        "price": p, "score": score, "reasons": reasons[:4], "in_poi": in_poi, "dist_pct": dist_pct,
        "poi": poi, "entry": entry, "sl": sl, "tp1": tp1, "tp2": tp2, "rr2": rr2,
        "vp": vp, "eqh": m15["eqh"], "eql": m15["eql"], "of": m15["order_flow"],
        "rsi15": m15["rsi14"], "range_pos": m15["range_pos"], "btc_dir": btc_dir,
        "ready_to_enter": ready_info["ready"],
        "ready_sl_pct": ready_info["sl_pct"],
        "ready_rr2": ready_info["live_rr2"],
        "ready_tag": ready_info["tag"],
    }, src


def check_ready_to_enter(sym, side, p, entry, poi, in_poi, sl, tp1, tp2, score, btc_dir, m15, m5, k5):
    """Evalúa si TODOS los factores se alinean para disparar la alerta limpia de entrada."""
    is_long = side == "LONG"
    live_risk = (p - sl) if is_long else (sl - p)
    live_reward2 = (tp2 - p) if is_long else (p - tp2)
    sl_pct = (live_risk / p) * 100.0 if (p > 0 and live_risk > 0) else 0.0
    live_rr2 = (live_reward2 / live_risk) if (live_risk > 0 and live_reward2 > 0) else 0.0

    fail = {"ready": False, "sl_pct": sl_pct, "live_rr2": live_rr2, "tag": ""}

    # 1. Score alto y BTC estrictamente a favor
    btc_ok = (sym == "BTCUSDT") or (btc_dir == ("ALCISTA" if is_long else "BAJISTA"))
    if score < MIN_READY_SCORE or not btc_ok:
        return fail

    # 2. Precio dentro del POI o recién mitigado en las últimas 4 velas de 5m (sin llegar tarde)
    if not m5 or len(k5) < 6:
        return fail
    touched_recent = in_poi or any(
        k["l"] <= poi["high"] * 1.0015 and k["h"] >= poi["low"] * 0.9985
        for k in k5[-4:]
    )
    dist_ok = in_poi or (abs((p - entry) / p) * 100.0 <= 0.70)
    valid_tp1 = (p < tp1) if is_long else (p > tp1)
    span_tp1 = abs(tp1 - entry)
    progress = ((p - entry) / span_tp1) if (is_long and span_tp1 > 0) else (((entry - p) / span_tp1) if (not is_long and span_tp1 > 0) else 0.0)
    if not (touched_recent and dist_ok and valid_tp1 and progress <= 0.35):
        return fail

    # 3. Confirmación estructural en 5m (CHoCH/BOS reciente o sesgo 5m + vela cerrada con cuerpo a favor)
    last_closed = k5[-2]
    body_ok = (last_closed["c"] > last_closed["o"]) if is_long else (last_closed["c"] < last_closed["o"])
    ev5 = m5["structure"]["last_event"]
    dir_str = "ALCISTA" if is_long else "BAJISTA"
    recent_break = bool(ev5 and ev5["dir"] == dir_str and ev5["break_idx"] >= len(k5) - 6)
    bias5_ok = (dir_str in m5["bias"]) and body_ok
    if not (recent_break or bias5_ok):
        return fail

    # 4. Order Flow (CVD) alineado en 15m y 5m (evita entrar contra flujo fuerte)
    of15 = m15.get("order_flow")
    of5 = m5.get("order_flow")
    of15_ok = bool(of15 and (of15["net_delta_pct"] >= 0.0 if is_long else of15["net_delta_pct"] <= 0.0))
    of5_ok = bool(of5 and (of5["net_delta_pct"] >= 2.0 if is_long else of5["net_delta_pct"] <= -2.0))
    if not (of15_ok and of5_ok):
        return fail

    # 5. R:R real mínimo saludable desde el precio actual
    if live_rr2 < 1.8:
        return fail

    tag = f"{ev5['type']} 5m" if recent_break else "5m alineado"
    return {"ready": True, "sl_pct": sl_pct, "live_rr2": live_rr2, "tag": tag}


SEP = "────────────────────"


def format_ready_alert_html(a):
    arrow = "▲" if a["side"] == "LONG" else "▼"
    return (
        f"<b>EJECUCIÓN · {a['sym']} · {arrow} {a['side']}</b>\n"
        f"{SEP}\n"
        f"<b>Entrada:</b> <code>{fmt_price(a['price'])}</code>\n"
        f"<b>SL:</b> <code>{fmt_price(a['sl'])}</code> (<code>{a['ready_sl_pct']:.2f}%</code>)\n"
        f"<b>TP1:</b> <code>{fmt_price(a['tp1'])}</code>\n"
        f"<b>TP2:</b> <code>{fmt_price(a['tp2'])}</code> (<code>R:R 1:{a['ready_rr2']:.1f}</code>)\n"
        f"{SEP}\n"
        f"<i>Confirmado · Score {a['score']}% · BTC + {a['ready_tag']} + CVD</i>"
    )


def format_alert_html(a):
    arrow = "▲" if a["side"] == "LONG" else "▼"
    status_txt = "DENTRO DEL POI" if a["in_poi"] else f"A {a['dist_pct']:.2f}% del POI"

    vp = a["vp"]
    vp_line = (
        f"POC <code>{fmt_price(vp['poc'])}</code> · VAH <code>{fmt_price(vp['vah'])}</code> · VAL <code>{fmt_price(vp['val'])}</code>"
        if vp else "N/A"
    )
    eqh_txt = f"EQH <code>{fmt_price(a['eqh']['price'])}</code> ({a['eqh']['touches']}x)" if a["eqh"] else "Sin EQH"
    eql_txt = f"EQL <code>{fmt_price(a['eql']['price'])}</code> ({a['eql']['touches']}x)" if a["eql"] else "Sin EQL"
    of_txt = f"CVD <code>{a['of']['net_delta_pct']:+.1f}%</code> (Buy {a['of']['buy_pct']:.0f}%)" if a["of"] else "N/A"
    sl_pct = abs(a["sl"] - a["entry"]) / a["entry"] * 100.0 if a["entry"] else 0.0
    confs = " · ".join(r for r in a["reasons"] if r != "BTC a favor")

    return (
        f"<b>{a['sym']} · {arrow} {a['side']}</b>  <code>Score {a['score']}%</code>\n"
        f"<code>{status_txt}</code> · Precio <code>{fmt_price(a['price'])}</code>\n"
        f"{SEP}\n"
        f"<b>POI</b> · {a['poi']['tag']}\n"
        f"<code>{fmt_price(a['poi']['low'])}</code> – <code>{fmt_price(a['poi']['high'])}</code>\n\n"
        f"<b>VPVR</b> · {vp_line}\n"
        f"<b>LIQ</b> · {eqh_txt} · {eql_txt}\n"
        f"<b>FLOW</b> · {of_txt} · RSI <code>{a['rsi15']:.1f}</code>\n"
        f"<b>MACRO</b> · BTC {a['btc_dir']} · {confs}\n"
        f"{SEP}\n"
        f"<b>PLAN</b>  <code>R:R 1:{a['rr2']:.1f}</code>\n"
        f"<b>Entrada:</b> <code>{fmt_price(a['entry'])}</code> · <b>SL:</b> <code>{fmt_price(a['sl'])}</code> (<code>{sl_pct:.2f}%</code>)\n"
        f"<b>TP1:</b> <code>{fmt_price(a['tp1'])}</code> · <b>TP2:</b> <code>{fmt_price(a['tp2'])}</code>"
    )


def main():
    btc_dir = get_btc_macro_dir()
    alerts = []
    sources_used = set()

    for sym in WATCHLIST:
        hit, src = evaluate_symbol(sym, btc_dir)
        sources_used.add(src)
        if hit:
            alerts.append(hit)

    for a in alerts:
        if a.get("ready_to_enter"):
            # Alerta limpia de ejecución directa
            send_telegram(format_ready_alert_html(a))
        else:
            # Alerta radar institucional detallada
            msg = format_alert_html(a)
            ai_note = ask_gemini_brief(msg)
            if ai_note:
                msg += f"\n\n<blockquote><b>Filtro IA:</b> {html.escape(ai_note)}</blockquote>"
            msg += "\n\n<i>Confirmar CHoCH con cuerpo (1m/5m) en SMC Analyzer.</i>"
            send_telegram(msg)

    if IS_MANUAL and not alerts:
        send_telegram(
            f"<b>SMC VIGÍA · ESCANEO OK</b>\n"
            f"{SEP}\n"
            f"<b>Pares:</b> {len(WATCHLIST)} · <b>BTC Macro:</b> {btc_dir}\n"
            f"<b>Fuente:</b> {', '.join(sorted(sources_used))}\n"
            f"<i>Sin setups con Score ≥ {MIN_SNIPER_SCORE}% cerca de POI.</i>"
        )

    save_estado_vigia(btc_dir, alerts, sources_used)


def save_estado_vigia(btc_dir, alerts, sources_used):
    """Guarda el estado y alertas activas en estado_vigia.json para la campanita de SMC Analyzer."""
    vet = timezone(timedelta(hours=-4))
    now_str = datetime.now(vet).strftime("%d/%m %H:%M VET")
    payload = {
        "updated_at": now_str,
        "btc_dir": btc_dir,
        "watchlist": WATCHLIST,
        "sources": sorted(sources_used),
        "alerts": [
            {
                "sym": a["sym"],
                "side": a["side"],
                "score": a["score"],
                "price": a["price"],
                "entry": a["entry"],
                "sl": a["sl"],
                "tp1": a["tp1"],
                "tp2": a["tp2"],
                "rr2": round(a["rr2"], 2),
                "in_poi": bool(a["in_poi"]),
                "dist_pct": round(a["dist_pct"], 2),
                "poi_tag": a["poi"]["tag"] if a.get("poi") else "",
                "ready_to_enter": bool(a.get("ready_to_enter")),
                "ready_tag": a.get("ready_tag", ""),
            }
            for a in alerts
        ],
    }
    with open("estado_vigia.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
