#!/usr/bin/env python3
"""Selaras Trend Perps — live bot for make.fun predicted-perps-week-01.

Paper trading on predicted.gg crypto perpetuals only
(<BASE>-PERP.HYPERLIQUID, asset_class "crypto").  Apart from the
one-time bind order (placed separately, never fills) this bot never
sends a spot order, so out_of_class stays zero.

Strategy (cross-sectional momentum, risk-braked for MPPM gamma=10):
  * Universe: BTC, ETH, SOL, HYPE, XRP, NEAR, ZEC perps on Hyperliquid.
  * Signal per coin from Hyperliquid public 1h candles: 6h return,
    24h return and the EMA12/EMA48 gap, blended into one score.
  * Long the strongest positive scores, short the strongest negative
    ones, only when |score| clears a threshold; otherwise stay flat.
  * Gross exposure tiers by signal strength: 160% of equity when
    strong, 80% when moderate, 0 when weak.  One position is capped
    at 45% of equity notional and one order slice at 20% of equity
    (inside the venue's 25% single-order cap).  Effective leverage
    therefore stays under 2x, far from the 5x liquidation zone.
  * Daily (UTC split) risk brakes, because gamma=10 punishes variance
    and a single liquidation scores -100: flatten and stop for the
    day at -1.8% from start-of-day equity, lock in at +3%, and trail
    -1.4% from the day's peak once the day is up +1.8%.
  * Per-position stop: close a position whose unrealised loss reaches
    2.5% of its entry notional.
  * Funding guard: halve a target whose hourly funding rate is
    extreme against the position.
  * Rebalance every tick (cron ONCE=1 every 15 minutes): trade the
    difference between target and actual notional when it exceeds 4%
    of equity, in marketable-limit slices tagged mf1.<commit8>.<n>.

Environment:
  CT_API_KEY       predicted.gg agent key (required unless DRY_RUN
                   without account access is acceptable)
  RACE_COMMIT8     first 8 hex chars of the submitted commit
  PREDICTED_API_URL  default https://api.predicted.gg
  STATE_PATH       JSON state file (order counter + day brakes)
  ONCE=1           run one tick and exit (cron mode); else loop 15m
  DRY_RUN=1        compute signals/sizing and print the plan; never
                   sends an order and never writes state
"""

import http.client
import json
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

COINS = ["BTC", "ETH", "SOL", "HYPE", "XRP", "NEAR", "ZEC"]
HL_INFO = "https://api.hyperliquid.xyz/info"
API_URL = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
API_KEY = os.environ.get("CT_API_KEY") or os.environ.get("PREDICTED_API_KEY") or ""
COMMIT8 = os.environ.get("RACE_COMMIT8", "00000000")
DRY_RUN = os.environ.get("DRY_RUN") == "1"
ONCE = os.environ.get("ONCE") == "1"
STATE_PATH = os.environ.get(
    "STATE_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json"),
)
USER_AGENT = "selaras-trend-perps/1.0 (make.fun predicted-perps-week-01)"

# Signal / sizing constants.
SCORE_THRESHOLD = 0.004      # |score| must clear this to trade a coin
STRONG_AVG_SCORE = 0.010     # mean |score| of picks for the 160% tier
GROSS_STRONG = 1.60
GROSS_MODERATE = 0.80
MAX_POSITION_FRAC = 0.45     # per-position notional cap, fraction of equity
MAX_SLICE_FRAC = 0.20        # per-order slice cap (venue cap is 25%)
REBALANCE_BAND = 0.04        # ignore target-vs-actual gaps under 4% equity
MAX_PICKS_PER_SIDE = 4  # 4 x 45% cap can actually reach the 160% gross tier
FUNDING_EXTREME = 0.0005     # 0.05%/hour against us -> halve the target

# Daily risk brakes (fractions of start-of-day equity unless noted).
DAY_BRAKE = -0.018
DAY_PROFIT_LOCK = 0.03
TRAIL_ARM = 0.018            # trailing stop arms once day peak >= +1.8%
TRAIL_GIVEBACK = 0.014       # flatten if equity falls 1.4% below day peak
POSITION_STOP = -0.025       # unrealised PnL / entry notional


def log(msg):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {msg}", flush=True)


def _curl_json(url, payload, hdrs, timeout):
    """Fallback transport: curl survives proxy paths that break urllib."""
    cmd = ["curl", "-sS", "--max-time", str(timeout), "-H", "Accept: application/json"]
    for key, value in hdrs.items():
        cmd += ["-H", f"{key}: {value}"]
    if payload is not None:
        cmd += ["-X", "POST", "--data-binary", json.dumps(payload)]
    cmd.append(url)
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 10)
    if out.returncode != 0:
        raise RuntimeError(f"curl failed ({out.returncode}): {out.stderr.strip()[:200]}")
    return json.loads(out.stdout)


def http_json(url, payload=None, headers=None, timeout=20):
    data = None
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode()
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    # Reads (GETs and the Hyperliquid info POST) are idempotent: retry with
    # backoff, then fall back to curl. Order POSTs keep single-attempt here;
    # api_post_order owns their idempotent retry loop. Hyperliquid is the
    # exception: the shared egress IP is rate-limited (HTTP 429 seen
    # 2026-12-27), so HL reads get at most one extra attempt and never
    # retry a 429 -- callers degrade to cached data instead of hammering.
    is_hl = url == HL_INFO
    idempotent = payload is None or is_hl
    attempts = 2 if is_hl else (4 if idempotent else 1)
    last = None
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=data, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                try:
                    raw = resp.read()
                except http.client.IncompleteRead as err:
                    # Proxy sometimes drops the final chunk terminator after
                    # a complete body; partial bytes that parse are the answer.
                    raw = err.partial
                return json.loads(raw.decode())
        except urllib.error.HTTPError as exc:
            last = exc
            # A Hyperliquid 429 raises immediately: retrying it (the old
            # 5/10/20s backoff, ee7095c) still burned quota and skipped
            # ticks at 12:37/12:52 WIB 2026-12-27. Cached candles/mids
            # carry the tick instead. Other idempotent reads back off.
            if idempotent and not (is_hl and exc.code == 429) \
                    and exc.code in (429, 500, 502, 503, 504) \
                    and attempt + 1 < attempts:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    wait = min(float(retry_after), 60.0)
                except (TypeError, ValueError):
                    wait = 5.0 * (2 ** attempt)
                log(f"HTTP {exc.code} on read; backing off {wait:.0f}s "
                    f"(attempt {attempt + 1}/{attempts})")
                time.sleep(wait)
                continue
            raise
        except Exception as exc:
            last = exc
            if attempt + 1 < attempts:
                time.sleep(1.5 * (attempt + 1))
    if idempotent and not is_hl:
        return _curl_json(url, payload, hdrs, timeout)
    if is_hl and not isinstance(last, urllib.error.HTTPError):
        # Transport/parse breakage (proxy truncating the body mid-JSON,
        # remote closed -- seen on candleSnapshot 2026-12-27 13:07 WIB,
        # SOL/HYPE/NEAR) is not a rate limit: one curl attempt survives
        # the proxy path that breaks urllib. An HTTPError (429 above
        # all) never falls back, so this cannot hammer a limited IP.
        return _curl_json(url, payload, hdrs, timeout)
    raise last


HL_REQUESTS = 0


def hl(payload):
    global HL_REQUESTS
    HL_REQUESTS += 1
    return http_json(HL_INFO, payload)


def api_get(path):
    return http_json(API_URL + path, headers={"Authorization": f"Bearer {API_KEY}"})


def api_post_order(body):
    last = None
    for _ in range(4):
        try:
            return http_json(
                API_URL + "/v1/orders",
                body,
                headers={"Authorization": f"Bearer {API_KEY}"},
            )
        except urllib.error.HTTPError:
            raise
        except Exception as exc:  # same client_order_id: retry is idempotent
            last = exc
            time.sleep(1.5)
    raise last


# ---------------------------------------------------------------- state

def load_state():
    try:
        with open(STATE_PATH) as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}
    state.setdefault("counter", 0)
    state.setdefault("day", None)
    state.setdefault("day_start_equity", None)
    state.setdefault("day_peak_equity", None)
    state.setdefault("stopped_day", None)
    return state


def save_state(state):
    if DRY_RUN:
        return
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
    os.replace(tmp, STATE_PATH)


# ---------------------------------------------------------------- signal

def ema(values, span):
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


# Hyperliquid request budget per tick: the shared egress IP 429s under
# the old pattern (allMids + metaAndAssetCtxs + 7x candleSnapshot = 9
# requests, multiplied by retries). Now: allMids once (live mids for
# every coin), funding cached 50m (it is only a guard), and closed 1h
# candles cached per coin in the state file -- a coin refetches at most
# once per hour, at most 2 refreshes per tick, 1.2s apart. The signal
# is unchanged: closed closes plus the live mid as the in-progress
# candle's close, exactly what candleSnapshot returned before.
FUNDING_TTL_S = 50 * 60
CANDLE_REFRESH_PER_TICK = 2
CANDLE_MAX_STALE_S = 3 * 3600     # last closed candle older -> skip coin
MID_MAX_STALE_S = 45 * 60         # cached mids older -> skip tick
HL_GAP_S = 1.2                    # pause between Hyperliquid requests


def _closed_candles(candles, now_ms):
    """[[open_ms, close], ...] for fully closed 1h candles, oldest first."""
    out = []
    for c in candles or []:
        if not isinstance(c, dict):
            continue
        try:
            t, close = int(c["t"]), float(c["c"])
        except (KeyError, TypeError, ValueError):
            continue
        if close > 0 and t + 3600_000 <= now_ms:
            out.append([t, close])
    out.sort()
    return out[-72:]


def fetch_market(state):
    """Return {coin: {mid, score, ret6, ret24, ema_gap, funding}} or None."""
    global HL_REQUESTS
    HL_REQUESTS = 0
    now = time.time()
    now_ms = int(now * 1000)
    cache = state.setdefault("hl_cache", {})
    candle_cache = cache.setdefault("candles", {})
    stats = {"candle_cache_hits": 0, "stale": []}

    # Live mids for all coins in one request; on failure fall back to
    # last tick's mids while they are still reasonably fresh.
    mids, mids_stale_s = {}, None
    try:
        got = hl({"type": "allMids"})
        if isinstance(got, dict) and got:
            mids = {c: float(got[c]) for c in COINS if float(got.get(c) or 0) > 0}
    except Exception as exc:
        log(f"allMids fetch failed ({exc})")
    if mids:
        cache["mids"] = {"at": now, "values": mids}
    else:
        saved = cache.get("mids") or {}
        age = now - float(saved.get("at") or 0)
        if saved.get("values") and age <= MID_MAX_STALE_S:
            mids, mids_stale_s = saved["values"], age
            stats["stale"].append(f"mids{age / 60:.0f}m")
            log(f"using cached mids from {age / 60:.0f}m ago")
        else:
            log("allMids unavailable and cached mids too stale; skipping tick")
            return None

    # Funding guard data, cached: hourly funding moves slowly and the
    # guard only halves a target at extremes.
    funding = {}
    saved_funding = cache.get("funding") or {}
    if now - float(saved_funding.get("at") or 0) <= FUNDING_TTL_S \
            and saved_funding.get("values"):
        funding = saved_funding["values"]
    else:
        time.sleep(HL_GAP_S)
        try:
            meta_ctxs = hl({"type": "metaAndAssetCtxs"})
            if not (isinstance(meta_ctxs, list) and len(meta_ctxs) == 2):
                raise ValueError("unexpected metaAndAssetCtxs payload")
            meta, ctxs = meta_ctxs
            for asset, ctx in zip(meta.get("universe", []), ctxs or []):
                try:
                    funding[asset["name"]] = float(ctx.get("funding", 0.0))
                except (TypeError, ValueError):
                    pass
            if funding:
                cache["funding"] = {"at": now, "values": funding}
        except Exception as exc:  # funding is a guard, not a hard dependency
            age = now - float(saved_funding.get("at") or 0)
            if saved_funding.get("values") and age <= CANDLE_MAX_STALE_S:
                funding = saved_funding["values"]
                stats["stale"].append(f"funding{age / 60:.0f}m")
                log(f"funding fetch failed ({exc}); using cached funding "
                    f"from {age / 60:.0f}m ago")
            else:
                log(f"funding fetch failed ({exc}); continuing without it")

    # Which coins need a candle refetch? Only when a newer closed 1h
    # candle exists than the cache holds. Seed missing coins at once
    # (first tick after deploy), cap routine refreshes per tick,
    # oldest cache first, and stop fetching entirely on a 429.
    hour_start_ms = now_ms - (now_ms % 3600_000)
    due, seed = [], []
    for coin in COINS:
        entry = candle_cache.get(coin) or {}
        rows = entry.get("rows") or []
        if len(rows) < 48:
            seed.append(coin)
        elif rows[-1][0] < hour_start_ms - 3600_000:
            due.append((rows[-1][0], coin))
    # Catch-up: coins already past the staleness limit would be skipped
    # outright, so refresh all of them in one tick (missed ticks under
    # the scheduled-run budget left 5/7 coins stale on 2026-12-31 and
    # the 2-per-tick cap needed 3 ticks to recover). Routine hourly
    # refreshes stay capped at CANDLE_REFRESH_PER_TICK.
    stale_due = [c for last, c in sorted(due)
                 if now - (last + 3600_000) / 1000 > CANDLE_MAX_STALE_S]
    refresh = seed + [c for _, c in sorted(due)][
        :max(CANDLE_REFRESH_PER_TICK, len(stale_due))]
    for coin in refresh:
        time.sleep(HL_GAP_S)
        try:
            candles = hl({
                "type": "candleSnapshot",
                "req": {
                    "coin": coin,
                    "interval": "1h",
                    "startTime": now_ms - 72 * 3600 * 1000,
                    "endTime": now_ms,
                },
            })
        except Exception as exc:
            log(f"{coin}: candleSnapshot failed ({exc}); keeping cache")
            if getattr(exc, "code", None) == 429:
                log("rate limited; no more candle fetches this tick")
                break
            continue
        rows = _closed_candles(candles, now_ms)
        if len(rows) >= 48:
            candle_cache[coin] = {"at": now, "rows": rows}
        else:
            log(f"{coin}: only {len(rows)} closed hourly candles, keeping cache")

    market = {}
    for coin in COINS:
        entry = candle_cache.get(coin) or {}
        rows = entry.get("rows") or []
        if len(rows) < 48:
            log(f"{coin}: no usable candle cache, skipping coin")
            continue
        last_closed_age = now - (rows[-1][0] + 3600_000) / 1000
        if last_closed_age > CANDLE_MAX_STALE_S:
            log(f"{coin}: candle cache {last_closed_age / 3600:.1f}h stale, "
                f"skipping coin")
            continue
        if coin not in refresh:
            stats["candle_cache_hits"] += 1
        if last_closed_age > 3600:
            stats["stale"].append(f"{coin}candle{last_closed_age / 3600:.1f}h")
        mid = float(mids.get(coin) or rows[-1][1])
        closes = [r[1] for r in rows] + [mid]
        ret6 = closes[-1] / closes[-7] - 1.0
        ret24 = closes[-1] / closes[-25] - 1.0
        ema_gap = ema(closes, 12) / ema(closes, 48) - 1.0
        # Blend horizons; EMA gap is smoother so it carries more weight.
        score = 1.0 * ret6 + 0.7 * ret24 + 1.5 * ema_gap
        market[coin] = {
            "mid": mid,
            "ret6": ret6,
            "ret24": ret24,
            "ema_gap": ema_gap,
            "score": score,
            "funding": funding.get(coin, 0.0),
        }
    log(f"hl_requests={HL_REQUESTS} candle_cache_hits="
        f"{stats['candle_cache_hits']}/{len(COINS)} "
        f"stale={stats['stale'] or 'none'}")
    if len(market) < 5:
        # A thin partial universe would concentrate targets on the few
        # fetched coins while untouched positions stay on; skip instead.
        log(f"only {len(market)}/{len(COINS)} coins fetched; skipping tick")
        return None
    return market


def target_weights(market):
    """Signed target notional fractions of equity per coin."""
    ranked = sorted(market.items(), key=lambda kv: kv[1]["score"], reverse=True)
    longs = [(c, m) for c, m in ranked if m["score"] > SCORE_THRESHOLD]
    shorts = [(c, m) for c, m in ranked if m["score"] < -SCORE_THRESHOLD]
    picks = longs[:MAX_PICKS_PER_SIDE] + shorts[-MAX_PICKS_PER_SIDE:]
    if not picks:
        return {}, 0.0
    avg_strength = sum(abs(m["score"]) for _, m in picks) / len(picks)
    gross = GROSS_STRONG if avg_strength >= STRONG_AVG_SCORE else GROSS_MODERATE

    weights = {}
    total = sum(abs(m["score"]) for _, m in picks)
    for coin, m in picks:
        w = gross * abs(m["score"]) / total
        if m["score"] < 0:
            w = -w
        # Funding guard: extreme hourly funding against the position
        # (longs pay when funding > 0, shorts pay when funding < 0).
        if (w > 0 and m["funding"] > FUNDING_EXTREME) or (
            w < 0 and m["funding"] < -FUNDING_EXTREME
        ):
            log(f"{coin}: funding {m['funding']:.5f}/h against position, halving target")
            w *= 0.5
        weights[coin] = w

    # Enforce the per-position cap, then rescale to the gross tier.
    for _ in range(8):
        over = [c for c, w in weights.items() if abs(w) > MAX_POSITION_FRAC]
        if not over:
            break
        excess = 0.0
        for c in over:
            excess += abs(weights[c]) - MAX_POSITION_FRAC
            weights[c] = math.copysign(MAX_POSITION_FRAC, weights[c])
        room = [c for c, w in weights.items() if abs(w) < MAX_POSITION_FRAC]
        if not room or excess <= 0:
            break
        share = excess / len(room)
        for c in room:
            weights[c] += math.copysign(share, weights[c])
    gross_now = sum(abs(w) for w in weights.values())
    if gross_now > gross:
        scale = gross / gross_now
        weights = {c: w * scale for c, w in weights.items()}
    return weights, gross


# ---------------------------------------------------------------- orders

def fmt_num(x):
    # Plain decimal string, never scientific notation: the venue's
    # decimal parser refused qty "1e-05" (BTC dust close, HTTP 400
    # 2026-12-31). 8dp covers the finest qty increment (BTC 0.00001)
    # and every tick-rounded limit price.
    s = f"{x:.8f}".rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


QTY_INCREMENT = {"BTC": 0.00001, "ETH": 0.0001, "SOL": 0.01, "HYPE": 0.01,
                 "XRP": 1.0, "NEAR": 0.1, "ZEC": 0.01}


def floor_qty(coin, qty):
    inc = QTY_INCREMENT.get(coin, 0.01)
    # Epsilon: 0.00002 / 0.00001 is 1.999... in float and would floor
    # a full dust close down to half size.
    return round(math.floor(qty / inc + 1e-9) * inc, 8)


def round_tick(price):
    """Hyperliquid prices carry at most 5 significant figures."""
    if price <= 0:
        return price
    digits = 4 - math.floor(math.log10(price))
    return round(price, max(digits, 0))


def send_order(state, coin, side, notional_usd, mid, effect, plan):
    """One marketable-limit slice. Appends to plan in dry-run."""
    if notional_usd <= 0 or mid <= 0:
        return
    limit = round_tick(mid * 1.0015 if side == "buy" else mid * 0.9985)
    qty = floor_qty(coin, notional_usd / mid)
    if qty <= 0:
        return
    state["counter"] += 1
    body = {
        "client_order_id": f"mf1.{COMMIT8}.{state['counter']}",
        "symbol": f"{coin}-PERP.HYPERLIQUID",
        "asset_class": "crypto",
        "side": side,
        "type": "limit",
        "qty": fmt_num(qty),
        "limit_price": fmt_num(limit),
        "time_in_force": "gtc",
        "position_effect": effect,
    }
    if DRY_RUN:
        plan.append(body)
        log(f"DRY plan {body['client_order_id']} {side} {body['symbol']} "
            f"qty={body['qty']} limit={body['limit_price']} effect={effect} "
            f"(~${notional_usd:,.0f})")
        return
    try:
        resp = api_post_order(body)
        order = resp.get("order", resp)
        log(f"order {body['client_order_id']} {side} {body['symbol']} "
            f"qty={body['qty']} limit={body['limit_price']} effect={effect} "
            f"-> status={order.get('status')} id={order.get('id')}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        log(f"order {body['client_order_id']} refused HTTP {exc.code}: {detail}")
    except Exception as exc:
        log(f"order {body['client_order_id']} failed: {exc}")


def trade_delta(state, coin, delta_usd, current_usd, equity, mid, plan):
    """Trade signed delta notional, sliced, with correct position_effect."""
    if abs(delta_usd) < 1.0:
        return
    slice_cap = MAX_SLICE_FRAC * equity
    remaining = delta_usd
    # A flip is two legs: close the old position, then open the new one.
    if current_usd != 0 and (remaining > 0) != (current_usd > 0) \
            and abs(remaining) > abs(current_usd):
        close_usd = -current_usd
        trade_delta(state, coin, close_usd, current_usd, equity, mid, plan)
        remaining -= close_usd
        current_usd = 0.0
    side = "buy" if remaining > 0 else "sell"
    reducing = current_usd != 0 and (remaining > 0) != (current_usd > 0)
    effect = "close" if reducing else "open"
    left = abs(remaining)
    while left > 1.0:
        chunk = min(left, slice_cap)
        send_order(state, coin, side, chunk, mid, effect, plan)
        left -= chunk


# ---------------------------------------------------------------- tick

def current_positions():
    """{coin: signed notional USD} plus raw items, from /v1/positions."""
    data = api_get("/v1/positions")
    items = data.get("items", []) if isinstance(data, dict) else data
    notionals = {}
    for pos in items:
        symbol = pos.get("symbol", "")
        if not symbol.endswith("-PERP.HYPERLIQUID"):
            continue  # never touch anything that is not a perp here
        coin = symbol.split("-PERP.")[0]
        qty = float(pos.get("qty", 0))
        mark = pos.get("mark_price") or pos.get("avg_cost") or 0
        notionals[coin] = qty * float(mark)
    return notionals, items


def tick():
    state = load_state()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    try:
        market = fetch_market(state)
    except Exception as exc:
        log(f"price feed failed ({exc}); skipping tick")
        save_state(state)  # keep any candle/mid cache fetched this tick
        return
    if not market:
        log("price feed returned no usable coins; skipping tick")
        save_state(state)
        return
    for coin in COINS:
        m = market.get(coin)
        if m:
            log(f"{coin:5s} mid={m['mid']:.6g} ret6={m['ret6']:+.3%} "
                f"ret24={m['ret24']:+.3%} ema_gap={m['ema_gap']:+.3%} "
                f"funding={m['funding']:+.5f}/h score={m['score']:+.4f}")

    # Account + positions every tick (safety); dry-run may run keyless.
    equity = 100000.0
    notionals, raw_positions = {}, []
    if API_KEY:
        try:
            account = api_get("/v1/account")
            equity = float(account["equity"])
            notionals, raw_positions = current_positions()
        except Exception as exc:
            log(f"account/positions fetch failed ({exc}); skipping tick")
            return
    elif not DRY_RUN:
        log("CT_API_KEY not set; refusing to trade")
        return
    log(f"equity=${equity:,.2f} positions="
        f"{ {c: round(v) for c, v in notionals.items() if v} }")

    # Daily brake bookkeeping, keyed to the UTC split.
    if state["day"] != today:
        state["day"] = today
        state["day_start_equity"] = equity
        state["day_peak_equity"] = equity
        if state["stopped_day"] != today:
            state["stopped_day"] = None
    day_start = state["day_start_equity"] or equity
    state["day_peak_equity"] = max(state["day_peak_equity"] or equity, equity)
    day_peak = state["day_peak_equity"]
    day_ret = equity / day_start - 1.0
    log(f"day {today} start=${day_start:,.2f} peak=${day_peak:,.2f} "
        f"day_ret={day_ret:+.3%} stopped={state['stopped_day'] == today}")

    plan = []

    def flatten(reason):
        log(f"FLATTEN: {reason}")
        for coin, notional in sorted(notionals.items()):
            if abs(notional) < 1.0 or coin not in market:
                continue
            trade_delta(state, coin, -notional, notional, equity,
                        market[coin]["mid"], plan)

    brake = None
    if day_ret <= DAY_BRAKE:
        brake = f"day brake {day_ret:+.3%} <= {DAY_BRAKE:+.1%}"
    elif day_ret >= DAY_PROFIT_LOCK:
        brake = f"profit lock {day_ret:+.3%} >= {DAY_PROFIT_LOCK:+.1%}"
    elif day_peak / day_start - 1.0 >= TRAIL_ARM and \
            equity <= day_peak * (1.0 - TRAIL_GIVEBACK):
        brake = (f"trailing stop: equity ${equity:,.0f} is "
                 f"{equity / day_peak - 1.0:+.3%} below day peak")
    if brake:
        flatten(brake)
        state["stopped_day"] = today
        save_state(state)
        return
    if state["stopped_day"] == today:
        log("stopped for today by an earlier brake; holding flat")
        save_state(state)
        return

    # Per-position stops before rebalancing toward targets.
    stopped = set()
    for pos in raw_positions:
        symbol = pos.get("symbol", "")
        if not symbol.endswith("-PERP.HYPERLIQUID"):
            continue
        coin = symbol.split("-PERP.")[0]
        cost = abs(float(pos.get("cost_basis", 0) or 0))
        if cost < 25.0:
            continue  # dust: a stopped dust position must not block
            # rebalancing the coin toward a real target (BTC -$1 dust
            # blocked a 41%-of-equity target on 2026-12-31)
        upnl = pos.get("unrealized_pnl")
        if cost > 0 and upnl is not None and float(upnl) / cost <= POSITION_STOP:
            log(f"{coin}: position stop, unrealised {float(upnl):,.0f} "
                f"on ${cost:,.0f} entry notional")
            notional = notionals.get(coin, 0.0)
            if coin in market and abs(notional) >= 1.0:
                trade_delta(state, coin, -notional, notional, equity,
                            market[coin]["mid"], plan)
            stopped.add(coin)

    weights, gross = target_weights(market)
    log(f"target gross={gross:.0%} weights="
        f"{ {c: round(w, 4) for c, w in sorted(weights.items())} }")

    for coin in COINS:
        if coin in stopped or coin not in market:
            continue
        target_usd = weights.get(coin, 0.0) * equity
        current_usd = notionals.get(coin, 0.0)
        delta = target_usd - current_usd
        if abs(delta) <= REBALANCE_BAND * equity:
            continue
        log(f"{coin}: target=${target_usd:,.0f} current=${current_usd:,.0f} "
            f"delta=${delta:+,.0f}")
        trade_delta(state, coin, delta, current_usd, equity,
                    market[coin]["mid"], plan)

    if DRY_RUN:
        log(f"DRY_RUN: {len(plan)} planned order(s), nothing sent")
    save_state(state)


def main():
    if DRY_RUN:
        log("DRY_RUN=1: signals and sizing only, no orders will be sent")
    while True:
        try:
            tick()
        except Exception as exc:
            log(f"tick error: {exc!r}")
        if ONCE:
            return 0
        time.sleep(900)


if __name__ == "__main__":
    sys.exit(main())
