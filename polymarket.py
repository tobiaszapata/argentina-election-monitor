"""Polymarket: 'Argentina Presidential Election Winner' market (public APIs, no key needed).

Each candidate is a Yes/No market; the Yes price (0-1 USD) reads as a probability.
Prices across candidates add up to slightly more than 100%, so the app shows them
normalized to sum 100% and reports the raw sum.
"""
import json
import time

import pandas as pd
import requests

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
EVENT_SLUG = "argentina-presidential-election-winner"
EVENT_URL = f"https://polymarket.com/event/{EVENT_SLUG}"
TIMEOUT = 15

# Used only for default groupings in the matchup builder (matched by surname).
PERONIST_SURNAMES = ["kicillof", "massa", "grabois", "kirchner", "quintela", "jaldo",
                     "mayans", "guillermo moreno", "uñac", "zamora", "kicilof"]


def _json_field(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return []
    return v or []


def _name(m: dict) -> str:
    if m.get("groupItemTitle"):
        return m["groupItemTitle"].strip()
    q = m.get("question", "")
    if q.lower().startswith("will ") and " win" in q:
        return q[5:q.index(" win")].strip()
    return q


def fetch_current() -> pd.DataFrame:
    """One row per candidate with price, bid/ask, volume, liquidity and the Yes token id."""
    r = requests.get(f"{GAMMA}/events", params={"slug": EVENT_SLUG}, timeout=TIMEOUT)
    r.raise_for_status()
    events = r.json()
    if not events:
        raise RuntimeError(f"Event '{EVENT_SLUG}' not found on Polymarket.")
    rows = []
    for m in events[0].get("markets", []):
        if m.get("closed"):
            continue
        prices = [float(p) for p in _json_field(m.get("outcomePrices"))] or [None]
        tokens = _json_field(m.get("clobTokenIds"))
        bid, ask = m.get("bestBid"), m.get("bestAsk")
        last = m.get("lastTradePrice")
        if bid is not None and ask is not None and 0 < float(ask) - float(bid) <= 0.10:
            price = (float(bid) + float(ask)) / 2
        elif last not in (None, 0):
            price = float(last)
        else:
            price = prices[0]
        rows.append({
            "candidate": _name(m),
            "price": price,
            "best_bid": float(bid) if bid is not None else None,
            "best_ask": float(ask) if ask is not None else None,
            "volume_usd": float(m.get("volumeNum") or m.get("volume") or 0),
            "volume_24h_usd": float(m.get("volume24hr") or 0),
            "token_yes": tokens[0] if tokens else None,
            "start_date": m.get("startDate") or m.get("createdAt") or (events[0].get("startDate")),
        })
    df = pd.DataFrame(rows).dropna(subset=["price"])
    total = df["price"].sum()
    df["probability"] = df["price"] / total * 100 if total else None
    df.attrs["raw_sum"] = total
    df.attrs["fetched_at"] = pd.Timestamp.now(tz="UTC")
    return df.sort_values("probability", ascending=False).reset_index(drop=True)


DATA_API = "https://data-api.polymarket.com"


def _get_json(url: str, params: dict, tries: int = 3):
    """GET with a short wait and retry when Polymarket asks to slow down (429/503)."""
    for i in range(tries):
        r = requests.get(url, params=params, timeout=TIMEOUT)
        if r.status_code in (429, 503) and i < tries - 1:
            try:
                wait = float(r.headers.get("Retry-After", 1))
            except ValueError:
                wait = 1.0
            time.sleep(min(max(wait, 0.5), 5))
            continue
        if not r.ok:  # keep the server's reason, e.g. which parameter it rejected
            raise requests.HTTPError(f"{r.status_code} {r.text[:160]}")
        return r.json()


def _v2(params: dict, max_pages: int = 20) -> list:
    """Data API price history (GET /v2/prices-history), following the pages: [(seconds, price)]."""
    out, q = [], dict(params)
    for _ in range(max_pages):
        try:
            data = _get_json(f"{DATA_API}/v2/prices-history", q) or {}
        except requests.HTTPError:
            if "cursor" in q and len(q) > 2:  # some servers want only the token and the cursor
                q = {"token_id": params["token_id"], "cursor": q["cursor"]}
                data = _get_json(f"{DATA_API}/v2/prices-history", q) or {}
            else:
                raise
        out += [(int(x["timestamp"]), float(x["price"])) for x in data.get("data", [])
                if x.get("timestamp") is not None and x.get("price") is not None]
        nxt = (data.get("pagination") or {}).get("next_cursor")
        if not nxt:
            break
        q = dict(params, cursor=nxt)
    return out


def _to_series(points: list) -> pd.Series:
    """[(seconds, price)] -> hourly series (UTC). Each observation is stamped one second
    earlier, so a price taken exactly at midnight counts as the previous day's close."""
    if not points:
        return pd.Series(dtype=float)
    h = pd.DataFrame(points, columns=["t", "p"]).drop_duplicates("t").sort_values("t")
    h = h[(h["p"] > 0) & (h["p"] < 1.0001)]
    h["time"] = pd.to_datetime(h["t"] - 1, unit="s", utc=True).dt.floor("h")
    return h.groupby("time")["p"].last()


def _history_one(token: str, start_date=None) -> tuple:
    """Prices over the whole life of the market from the Data API, every 3 hours (Polymarket keeps
    that grain permanently; finer grains only cover recent weeks). If the 3-hour series comes back
    empty, the 12-hour one is used. Returns (series, note on what answered)."""
    notes = []
    for width in (10800, 43200):
        try:
            pts = _v2({"token_id": token, "interval": "max", "bucket_seconds": width})
            if pts:
                return _to_series(pts), f"data-api {width // 3600}h"
            notes.append(f"{width // 3600}h: no points")
        except Exception as e:
            notes.append(f"{width // 3600}h: {str(e)[:90]}")
    return pd.Series(dtype=float), "data-api " + "; ".join(notes)


def fetch_history(current: pd.DataFrame) -> tuple:
    """Price history, wide: one column per candidate (raw price), UTC hourly index, forward-filled.
    `current` only needs the columns candidate and token_yes.
    Returns (wide table, {candidate: which source answered or why it failed})."""
    from concurrent.futures import ThreadPoolExecutor

    rows = [r for _, r in current.iterrows() if r["token_yes"]]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda r: _history_one(r["token_yes"], r.get("start_date")), rows))
    series = {r["candidate"]: s for r, (s, _) in zip(rows, results) if not s.empty}
    status = {r["candidate"]: note for r, (_, note) in zip(rows, results)}
    if not series:
        return pd.DataFrame(), status
    wide = pd.DataFrame(series).sort_index()
    wide = wide.reindex(pd.date_range(wide.index.min(), wide.index.max(), freq="h")).ffill()
    wide.index.name = "time"
    return wide, status


def fetch_intraday(current: pd.DataFrame, start_ts: int) -> pd.DataFrame:
    """Prices since `start_ts` (Unix seconds) every 5 minutes, wide: one column per candidate
    (raw price), exact UTC times, forward-filled."""
    from concurrent.futures import ThreadPoolExecutor

    end = int(time.time())

    def one(token):
        try:
            return _v2({"token_id": token, "start": start_ts, "end": end, "bucket_seconds": 300})
        except Exception:
            return []

    rows = [r for _, r in current.iterrows() if r["token_yes"]]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda r: one(r["token_yes"]), rows))
    series = {}
    for r, pts in zip(rows, results):
        if pts:
            h = pd.DataFrame(pts, columns=["t", "p"])
            series[r["candidate"]] = h.groupby(pd.to_datetime(h["t"], unit="s", utc=True))["p"].last()
    if not series:
        return pd.DataFrame()
    wide = pd.DataFrame(series).sort_index().ffill()
    wide.index.name = "time"
    return wide


def depth_from_book(bids: list, asks: list, band: float = 0.05) -> dict:
    """bids/asks: [(price, size in shares)], each share pays 1 USD. Returns best prices and the USD
    resting within `band` (5 cents) of the mid-point on each side, plus the whole book."""
    bids = sorted(((float(p), float(q)) for p, q in bids if float(q) > 0 and 0 < float(p) < 1), reverse=True)
    asks = sorted((float(p), float(q)) for p, q in asks if float(q) > 0 and 0 < float(p) < 1)
    bb, ba = (bids[0][0] if bids else None), (asks[0][0] if asks else None)
    mid = (bb + ba) / 2 if bb is not None and ba is not None else (bb if ba is None else ba)
    out = {"best_bid": bb, "best_ask": ba, "spread": (ba - bb) if bb is not None and ba is not None else None}
    if mid is None:
        return out | {"bid_depth_5c_usd": 0.0, "ask_depth_5c_usd": 0.0, "book_bids_usd": 0.0, "book_asks_usd": 0.0}
    out["bid_depth_5c_usd"] = sum(p * q for p, q in bids if p >= mid - band - 1e-9)
    out["ask_depth_5c_usd"] = sum(p * q for p, q in asks if p <= mid + band + 1e-9)
    out["book_bids_usd"] = sum(p * q for p, q in bids)
    out["book_asks_usd"] = sum(p * q for p, q in asks)
    return out


def fetch_depth(current: pd.DataFrame) -> pd.DataFrame:
    """Order book of each candidate's Yes token (CLOB /book): best bid/ask and USD within 5 cents."""
    from concurrent.futures import ThreadPoolExecutor

    def one(token):
        try:
            b = _get_json(f"{CLOB}/book", {"token_id": token}) or {}
            return depth_from_book([(x["price"], x["size"]) for x in b.get("bids", [])],
                                   [(x["price"], x["size"]) for x in b.get("asks", [])])
        except Exception:
            return {}

    rows = [r for _, r in current.iterrows() if r["token_yes"]]
    with ThreadPoolExecutor(max_workers=4) as pool:
        books = list(pool.map(lambda r: one(r["token_yes"]), rows))
    return pd.DataFrame([{"candidate": r["candidate"], **b} for r, b in zip(rows, books)])


def normalize(wide: pd.DataFrame) -> pd.DataFrame:
    """Rescale each row (hour or day) so candidates sum to 100%."""
    total = wide.sum(axis=1, min_count=1)
    return wide.div(total, axis=0) * 100


def default_peronists(candidates: list) -> list:
    return [c for c in candidates if any(s in c.lower() for s in PERONIST_SURNAMES)]
