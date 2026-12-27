#!/usr/bin/env python3
"""Nusantara Forecast Desk II - paper prediction-market bot for predicted.gg.

Strategy (MPPM gamma=10: steady returns, variance punished hard):
buy liquid favourites priced 0.78-0.975, mostly resolving on/before the
race deadline, $350-800 per position, at most 12 positions, $8,000
deployed cap, cluster caps so one news story cannot sink the book.
Entries scale in over three tranches spaced >=6h apart, each conditional
on the ask not having run away from entry; one capital-recycle top-up
tranche is allowed per position after partial exits free capital, and
legacy positions above the $800 cap are trimmed back to it into
strength. Exits run in two clips: 40% at +2% versus entry (or a 0.97 bid
above entry), the rest at a 0.986 bid, +5%, or a pre-resolution lock
that eliminates binary tail risk; cut everything at -12%. Resolved or
expired slots rotate into the next liquid favourite (January-dated
names included; long-dated names only at a deep discount, ask <=0.85).
Every order is a real trade intent sized >=~$100 notional: no dummy,
wash, or self-cross orders.

Prices come from the public Polymarket gamma API (predicted.gg serves no
market data); instruments and orders go through api.predicted.gg. All
transport is curl subprocesses, which proved far more reliable than
urllib on this VM. Paper only: no deposits, no real money anywhere.
"""
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timezone

API = "https://api.predicted.gg"
GAMMA = "https://gamma-api.polymarket.com"
CRED_PATH = os.path.expanduser(
    "~/.config/predicted/predicted-predictions-week-01-v2.json")
STATE_PATH = os.environ.get(
    "PRED_STATE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "..", "predictions-week-v2-state.json"))
COMMIT8 = os.environ.get("RACE_COMMIT8", "devlocal")
CYCLE_SECONDS = int(os.environ.get("PRED_CYCLE", "600"))
MAX_POSITIONS = 12
MAX_BUYS_PER_CYCLE = 6
MAX_DEPLOYED = 8000.0
POSITION_CAP = 800.0                    # max $ cost per position
PRICE_LO, PRICE_HI = 0.78, 0.975
MIN_LIQUIDITY = 30000.0
MAX_SPREAD = 0.02
END_CUTOFF = "2027-02-01T12:00:00Z"     # rotation names may end in Jan
LONG_END_CUTOFF = "2027-08-01T12:00:00Z"  # long-dated only if ask<=0.85
NO_NEW_BUYS_AFTER = "2027-01-02T12:00:00Z"
STOP_AFTER = "2027-01-03T06:00:00Z"
ROTATE_AFTER = "2026-12-30T00:00:00Z"
TRANCHE_SPACING_H = 6.0                 # min hours between scale-ins
SELL_SPACING_H = 6.0                    # min hours between trim/clip1
CLUSTER_CAPS = {"caribbean": 3, "middle-east": 3}
DEFAULT_CLUSTER_CAP = 2


def log(msg):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] {msg}", flush=True)


def curl_json(url, method="GET", payload=None, auth=False, timeout=40):
    """One HTTP call via curl. Returns (status, parsed_json_or_None, raw)."""
    cmd = ["curl", "-sS", "-m", str(timeout), "-w", "\n%{http_code}",
           "-X", method, url]
    if auth:
        cmd += ["-H", f"Authorization: Bearer {API_KEY}"]
    if payload is not None:
        cmd += ["-H", "Content-Type: application/json",
                "-d", json.dumps(payload)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout + 15)
    except Exception as exc:                       # curl itself died
        return 0, None, str(exc)
    body, _, code = r.stdout.rpartition("\n")
    try:
        return int(code), json.loads(body), body
    except Exception:
        return int(code or 0), None, body


def get_json(url, auth=False, tries=3):
    for attempt in range(tries):
        status, data, raw = curl_json(url, auth=auth)
        if status == 200 and data is not None:
            return data
        log(f"GET {url.split('?')[0]} -> {status} (try {attempt + 1})")
        time.sleep(3 * (attempt + 1))
    return None


with open(CRED_PATH) as fh:
    _cred = json.load(fh)
API_KEY = _cred["api_key"]
HANDLE = _cred["handle"]


# ---------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE_PATH) as fh:
            return json.load(fh)
    except Exception:
        return {"counter": 1, "fills": 0, "positions": {},
                "slug_cache": {}, "history": []}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=1)
    os.replace(tmp, STATE_PATH)


# ---------------------------------------------------------------- venue
def fetch_instruments():
    items, cursor = [], None
    for _ in range(10):
        url = f"{API}/v1/instruments?asset_class=prediction"
        if cursor:
            url += f"&cursor={urllib.parse.quote(cursor)}"
        data = get_json(url, auth=True)
        if not data:
            break
        items += data.get("items", [])
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
    return [i for i in items
            if i.get("tradable") and i.get("resolution_status") == "open"
            and not i.get("close_only")]


def fetch_positions():
    data = get_json(f"{API}/v1/positions", auth=True)
    if data is None:
        return None
    rows = data.get("positions") or data.get("items") or data
    out = {}
    if isinstance(rows, list):
        for row in rows:
            sym = row.get("symbol")
            qty = float(row.get("qty") or row.get("quantity") or 0)
            if sym and qty > 0:
                out[sym] = {"qty": qty, "raw": row}
    return out


def fetch_account():
    return get_json(f"{API}/v1/account", auth=True)


def place_order(state, symbol, side, qty):
    """Market order with a persistent, never-reset client_order_id."""
    n = state["counter"]
    state["counter"] = n + 1
    save_state(state)                      # persist before sending
    cid = f"mf1.{COMMIT8}.{n}"
    payload = {"client_order_id": cid, "symbol": symbol,
               "asset_class": "prediction", "side": side,
               "qty": f"{qty:.2f}", "type": "market",
               "time_in_force": "gtc"}
    status, data, raw = curl_json(f"{API}/v1/orders", "POST", payload,
                                  auth=True)
    # The venue answers 202/accepted and fills asynchronously (~1s), so
    # poll by client_order_id until the order reaches a terminal state
    # instead of trusting filled_qty on the intake response.
    order = {}
    if isinstance(data, dict):
        order = data.get("order") or {}
    for _ in range(30):
        if order.get("status") in ("filled", "cancelled", "rejected",
                                   "expired", "partially_filled"):
            break
        if status not in (0, 200, 201, 202) and status < 500:
            break
        time.sleep(3)
        found = get_json(
            f"{API}/v1/orders?client_order_id={urllib.parse.quote(cid)}",
            auth=True)
        items = (found or {}).get("items") if isinstance(found, dict) \
            else None
        if items:
            order = items[0]
            status = 200
    filled = float(order.get("filled_qty") or 0)
    avg = order.get("avg_fill_price") or order.get("average_price") \
        or order.get("fill_price") or order.get("price")
    log(f"order {cid} {side} {qty:.2f} {symbol} status={status} "
        f"order_status={order.get('status')} filled_qty={filled} "
        f"avg={avg} reason={order.get('reason') or order.get('reject_reason')}")
    if status not in (200, 201, 202):
        log(f"  error body: {raw[:300]}")
    if filled > 0:
        state["fills"] += 1
    state["history"].append(
        {"cid": cid, "symbol": symbol, "side": side, "qty": qty,
         "filled_qty": filled, "avg": avg, "status": status,
         "order_status": order.get("status"),
         "ts": datetime.now(timezone.utc).isoformat()})
    save_state(state)
    return filled, (float(avg) if avg else None)


# ---------------------------------------------------------------- gamma
def gamma_search(name):
    url = f"{GAMMA}/public-search?q={urllib.parse.quote(name)}"
    data = get_json(url, tries=2)
    if not data:
        return name, None
    for event in data.get("events", []):
        for market in event.get("markets", []):
            if market.get("question") == name:
                return name, market
    return name, None


def gamma_by_slug(slug):
    data = get_json(f"{GAMMA}/markets?slug={urllib.parse.quote(slug)}",
                    tries=2)
    if isinstance(data, list) and data:
        return data[0]
    return None


def quote_from_market(market, outcome_side):
    """Favourite-side bid/ask/mid from a gamma market dict, or None."""
    if not market or market.get("closed"):
        return None
    try:
        prices = market["outcomePrices"]
        if isinstance(prices, str):
            prices = json.loads(prices)
        yes_mid = float(prices[0])
        yes_bid = market.get("bestBid")
        yes_ask = market.get("bestAsk")
        yes_bid = float(yes_bid) if yes_bid is not None else yes_mid - 0.005
        yes_ask = float(yes_ask) if yes_ask is not None else yes_mid + 0.005
        liquidity = float(market.get("liquidity") or 0)
    except Exception:
        return None
    if outcome_side == "yes":
        bid, ask, mid = yes_bid, yes_ask, yes_mid
    else:
        bid, ask, mid = 1 - yes_ask, 1 - yes_bid, 1 - yes_mid
    return {"bid": round(bid, 4), "ask": round(ask, 4),
            "mid": round(mid, 4), "liquidity": liquidity,
            "end": market.get("endDate") or "",
            "slug": market.get("slug") or "",
            "spread": round(yes_ask - yes_bid, 4)}


def cluster_of(name, event_id):
    text = (name + " " + event_id).lower()
    if any(k in text for k in ("cuba", "diaz", "díaz", "miguel",
                               "maduro", "venezuela")):
        return "caribbean"
    if any(k in text for k in ("iran", "israel", "houthi")):
        return "middle-east"
    if "bitcoin" in text:
        return "bitcoin"
    if any(k in text for k in ("trump", "putin", "xi jinping",
                               "hegseth", "jensen")):
        return "leader-exit"
    return event_id


def target_notional(ask):
    """Size tier by favourite price: $350-800, smaller at both tails."""
    if ask < 0.82:
        return 350.0
    if ask < 0.88:
        return 500.0
    if ask < 0.93:
        return 650.0
    if ask < 0.96:
        return 750.0
    return 550.0


def cluster_cap(cluster):
    return CLUSTER_CAPS.get(cluster, DEFAULT_CLUSTER_CAP)


def parse_ts(text):
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc)
    except Exception:
        try:
            return datetime.fromisoformat(
                text.replace("Z", "+00:00"))
        except Exception:
            return None


def hours_since(text, now_dt):
    ts = parse_ts(text or "")
    if ts is None:
        return 1e9
    return (now_dt - ts).total_seconds() / 3600.0


def hours_until(text, now_dt):
    ts = parse_ts(text or "")
    if ts is None:
        return None
    return (ts - now_dt).total_seconds() / 3600.0


def exit_decision(pos, quote, now_dt, now_text):
    """Return (reason, fraction_of_qty) for a sell, or None.

    Priority: risk cut, final lock (clip 2), partial take-profit
    (clip 1), legacy size-cap trim. Fractions: 1.0 = sell all.
    """
    bid = quote["bid"]
    entry = pos.get("entry") or 0
    qty = pos.get("qty") or 0
    if qty <= 0 or not entry:
        return None
    if bid / entry - 1 <= -0.12:
        return "cut-12%", 1.0
    hrs_end = hours_until(quote.get("end"), now_dt)
    if bid >= 0.986:
        return "lock>=0.986", 1.0
    if bid / entry - 1 >= 0.05:
        return "take-profit+5%", 1.0
    if hrs_end is not None and hrs_end <= 36 and bid >= 0.978:
        return "pre-resolution-lock-36h", 1.0
    if hrs_end is not None and hrs_end <= 12 and bid >= 0.965:
        return "pre-resolution-lock-12h", 1.0
    if now_text > ROTATE_AFTER and bid >= 0.98:
        return "rotate-near-certain", 1.0
    if hours_since(pos.get("last_sell_ts"), now_dt) < SELL_SPACING_H:
        return None                     # space trim/clip1 sells out
    if not pos.get("clips_done"):
        if bid / entry - 1 >= 0.02 or (bid >= 0.97
                                       and bid >= entry * 1.005):
            return "partial-take-profit-clip1", 0.4
    deployed = qty * entry
    if (not pos.get("trimmed") and deployed - POSITION_CAP >= 120
            and bid >= entry * 0.99):
        excess_qty = (deployed - POSITION_CAP) / bid
        return "trim-to-size-cap", min(0.5, excess_qty / qty)
    return None


def event_end_date(event_id):
    m = re.search(r"_(\d{4}-\d{2}-\d{2})$", event_id)
    return m.group(1) if m else "9999-12-31"


# ---------------------------------------------------------------- cycle
def reconcile(state, venue_positions, instruments=()):
    held = state["positions"]
    by_symbol = {i["symbol"]: i for i in instruments}
    for sym in list(held):
        if sym not in venue_positions:
            log(f"reconcile: {sym} no longer held (sold/resolved)")
            del held[sym]
        else:
            held[sym]["qty"] = venue_positions[sym]["qty"]
    for sym, pos in venue_positions.items():
        if sym not in held:
            raw = pos["raw"]
            entry = float(raw.get("avg_cost") or raw.get("avg_price")
                          or raw.get("average_price") or 0)
            inst = by_symbol.get(sym, {})
            name = inst.get("name", sym)
            held[sym] = {
                "qty": pos["qty"], "entry": entry, "name": name,
                "slug": state["slug_cache"].get(name, ""),
                "side": inst.get("outcome_side",
                                 raw.get("outcome_side", "yes")),
                "end": "", "cluster": cluster_of(
                    name, inst.get("event_id", sym)),
                "tranches": 1,
                "clips_done": 0, "trimmed": False, "topped_up": False,
                "last_buy_ts": "", "last_sell_ts": "",
                "target": min(POSITION_CAP,
                              target_notional(entry)) if entry else 0}
            log(f"reconcile: adopted holding {sym} qty={pos['qty']} "
                f"entry={entry}")


def refresh_quotes(state, instruments):
    """Quotes for held symbols plus near-deadline candidates."""
    by_name = {}
    for inst in instruments:
        by_name.setdefault(inst["name"], []).append(inst)
    wanted = {}
    for name, insts in by_name.items():
        near = event_end_date(insts[0]["event_id"]) <= LONG_END_CUTOFF[:10]
        held_name = any(p.get("name") == name
                        for p in state["positions"].values())
        if near or held_name:
            wanted[name] = insts
    markets = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        for name, market in pool.map(gamma_search, list(wanted)):
            if market:
                markets[name] = market
                state["slug_cache"][name] = market.get("slug", "")
    quotes = {}
    for name, insts in wanted.items():
        market = markets.get(name)
        if not market and state["slug_cache"].get(name):
            market = gamma_by_slug(state["slug_cache"][name])
        if not market:
            continue
        for inst in insts:
            q = quote_from_market(market, inst["outcome_side"])
            if q:
                q["inst"] = inst
                quotes[inst["symbol"]] = q
    return quotes


def run_cycle(state):
    now_dt = datetime.now(timezone.utc)
    now = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    account = fetch_account()
    venue_positions = fetch_positions()
    if venue_positions is None:
        log("positions fetch failed; skipping cycle")
        return
    instruments = fetch_instruments()
    reconcile(state, venue_positions, instruments)
    quotes = refresh_quotes(state, instruments)
    if account:
        log(f"equity={account.get('equity')} cash={account.get('cash')} "
            f"positions={len(state['positions'])} fills={state['fills']} "
            f"counter_next={state['counter']}")

    # ---- migrate legacy position fields (counter/state never reset)
    for pos in state["positions"].values():
        pos.setdefault("clips_done", 0)
        pos.setdefault("trimmed", False)
        pos.setdefault("topped_up", False)
        pos.setdefault("last_buy_ts", "")
        pos.setdefault("last_sell_ts", "")
        if pos.get("target"):
            pos["target"] = min(pos["target"], POSITION_CAP)

    # ---- exits first: cut / final lock / partial clip / size trim
    for sym in list(state["positions"]):
        pos = state["positions"][sym]
        q = quotes.get(sym)
        if not q or pos["qty"] <= 0:
            continue
        decision = exit_decision(pos, q, now_dt, now)
        if not decision:
            continue
        reason, fraction = decision
        sell_qty = float(int(pos["qty"] * fraction))
        if sell_qty < 50:               # avoid dust clips: sell all
            sell_qty = pos["qty"]
        log(f"exit {sym} bid={q['bid']} entry={pos.get('entry')} "
            f"reason={reason} sell_qty={sell_qty}/{pos['qty']}")
        filled, _ = place_order(state, sym, "sell", sell_qty)
        if filled > 0:
            pos["qty"] = max(0.0, pos["qty"] - filled)
            pos["last_sell_ts"] = now
            if reason == "partial-take-profit-clip1":
                pos["clips_done"] = 1
            if reason == "trim-to-size-cap":
                pos["trimmed"] = True
            if pos["qty"] < 0.01:
                del state["positions"][sym]
        save_state(state)

    if now > NO_NEW_BUYS_AFTER:
        log("past no-new-buys cutoff; exits only")
        save_state(state)
        return

    # ---- candidate ranking: favourites, liquid, tight, near resolution
    held_clusters = {}
    deployed = 0.0
    for pos in state["positions"].values():
        held_clusters[pos["cluster"]] = \
            held_clusters.get(pos["cluster"], 0) + 1
        deployed += pos["qty"] * (pos.get("entry") or 0.9)
    candidates = []
    for sym, q in quotes.items():
        inst = q["inst"]
        if not (PRICE_LO <= q["ask"] <= PRICE_HI):
            continue
        if q["liquidity"] < MIN_LIQUIDITY or q["spread"] > MAX_SPREAD:
            continue
        if q["end"] and q["end"] > LONG_END_CUTOFF:
            continue
        if q["end"] and q["end"] > END_CUTOFF and q["ask"] > 0.85:
            continue            # long-dated only at a deep discount
        # score: mid-band price, capped liquidity, sooner resolution
        if not q["end"] or q["end"] <= "2027-01-03T12:00:00Z":
            end_factor = 1.0
        elif q["end"] <= END_CUTOFF:
            end_factor = 0.30   # January rotation names
        else:
            end_factor = 0.15   # long-dated deep-discount names
        score = (min(q["liquidity"], 150000.0) ** 0.5) \
            * (1 - abs(q["ask"] - 0.92)) * end_factor
        candidates.append((score, sym, q))
    candidates.sort(key=lambda x: -x[0])
    log(f"deployed={deployed:.0f} top candidates: " + "; ".join(
        f"{s} ask={q['ask']} liq={q['liquidity']:.0f} end={q['end'][:10]}"
        for _, s, q in candidates[:10]))

    buys = 0
    for _, sym, q in candidates:
        if buys >= MAX_BUYS_PER_CYCLE:
            break
        inst = q["inst"]
        cluster = cluster_of(inst["name"], inst["event_id"])
        pos = state["positions"].get(sym)
        if pos is None:
            if len(state["positions"]) >= MAX_POSITIONS:
                continue
            if held_clusters.get(cluster, 0) >= cluster_cap(cluster):
                continue
            target = target_notional(q["ask"])
            if deployed > 4500:
                # book already heavy: start smaller, top up later
                # from recycled capital instead of breaching the cap
                target = min(target, 425.0)
            notional = target / 3.0     # tranche 1 of 3
            if deployed + notional > MAX_DEPLOYED:
                continue
            qty = int(notional / q["ask"])
            tranche = 1
            if qty < 50:
                continue
            filled, avg = place_order(state, sym, "buy", float(qty))
            buys += 1
            if filled > 0:
                state["positions"][sym] = {
                    "qty": filled, "entry": avg or q["ask"],
                    "name": inst["name"], "slug": q["slug"],
                    "side": inst["outcome_side"], "end": q["end"],
                    "cluster": cluster, "tranches": tranche,
                    "clips_done": 0, "trimmed": False,
                    "topped_up": False, "last_buy_ts": now,
                    "last_sell_ts": "", "target": target}
                held_clusters[cluster] = held_clusters.get(cluster, 0) + 1
                deployed += filled * (avg or q["ask"])
                log(f"opened {sym} tranche={tranche}/3 target={target:.0f}")
            save_state(state)
            continue

        # ---- existing position: scale-in tranches, then one top-up
        if pos.get("clips_done"):
            continue            # clipped positions only exit from here
        entry = pos.get("entry") or q["ask"]
        if q["ask"] > entry + 0.025:
            continue                    # price ran away: do not chase
        if q["ask"] < entry - 0.08:
            continue                    # adverse move: wait, cut guards
        if hours_since(pos.get("last_buy_ts"), now_dt) \
                < TRANCHE_SPACING_H:
            continue
        pos_cost = pos["qty"] * entry
        tranches = pos.get("tranches", 3)
        if tranches < 3 and pos.get("target"):
            remaining = pos["target"] - pos_cost
            if remaining < 100:
                pos["tranches"] = 3
                continue
            notional = remaining / (3 - tranches)
            notional = min(notional, MAX_DEPLOYED - deployed)
            if notional < 100:
                continue                # deployed cap: retry later
            qty = int(notional / q["ask"])
            if qty < 50:
                continue
            filled, avg = place_order(state, sym, "buy", float(qty))
            buys += 1
            if filled > 0:
                old_qty = pos["qty"]
                pos["qty"] = old_qty + filled
                pos["entry"] = (old_qty * entry
                                + filled * (avg or q["ask"])) / pos["qty"]
                pos["tranches"] = tranches + 1
                pos["last_buy_ts"] = now
                deployed += filled * (avg or q["ask"])
                log(f"scale-in {sym} tranche={pos['tranches']}/3 "
                    f"target={pos['target']:.0f}")
            save_state(state)
        elif tranches >= 3 and not pos.get("topped_up"):
            # one capital-recycle top-up toward the size tier, only
            # with time left to resolution and cap headroom
            hrs_end = hours_until(q.get("end"), now_dt)
            if hrs_end is not None and hrs_end < 36:
                continue
            tier = min(POSITION_CAP, target_notional(q["ask"]))
            if tier - pos_cost < 120:
                continue
            notional = min(tier - pos_cost, 300.0,
                           MAX_DEPLOYED - deployed)
            if notional < 100:
                continue
            qty = int(notional / q["ask"])
            if qty < 50:
                continue
            filled, avg = place_order(state, sym, "buy", float(qty))
            buys += 1
            if filled > 0:
                old_qty = pos["qty"]
                pos["qty"] = old_qty + filled
                pos["entry"] = (old_qty * entry
                                + filled * (avg or q["ask"])) / pos["qty"]
                pos["target"] = tier
                pos["topped_up"] = True
                pos["last_buy_ts"] = now
                deployed += filled * (avg or q["ask"])
                log(f"top-up {sym} target={tier:.0f}")
            save_state(state)
    save_state(state)

def main():
    log(f"start handle={HANDLE} commit8={COMMIT8} state={STATE_PATH}")
    state = load_state()
    once = "--once" in sys.argv
    while True:
        try:
            run_cycle(state)
        except Exception as exc:
            log(f"cycle error (continuing): {exc!r}")
        if once:
            break
        if datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ") > STOP_AFTER:
            log("past stop time; exiting")
            break
        time.sleep(CYCLE_SECONDS)


if __name__ == "__main__":
    main()
