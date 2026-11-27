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
            "liquidity_usd": float(m.get("liquidityNum") or m.get("liquidity") or 0),
            "token_yes": tokens[0] if tokens else None,
            "start_date": m.get("startDate") or m.get("createdAt") or (events[0].get("startDate")),
        })
    df = pd.DataFrame(rows).dropna(subset=["price"])
    total = df["price"].sum()
    df["probability"] = df["price"] / total * 100 if total else None
    df.attrs["raw_sum"] = total
    df.attrs["fetched_at"] = pd.Timestamp.now(tz="UTC")
    return df.sort_values("probability", ascending=False).reset_index(drop=True)


def _prices(params: dict) -> list:
    r = requests.get(f"{CLOB}/prices-history", params=params, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json().get("history", [])


CHUNK_DAYS = 15  # Polymarket serves hourly prices in windows of a few weeks at most


def _chunk(token: str, start: int, end: int) -> list:
    try:
        return _prices({"market": token, "startTs": start, "endTs": end, "fidelity": 60})
    except Exception:
        return []


def _history_one(token: str, start_date=None) -> pd.Series:
    """Hourly prices since the market opened, indexed by UTC hour (last price within each hour).

    Polymarket's 'interval=max' answer only covers about the last month at hourly detail, so the
    history is requested in 15-day windows from the market's start date until today. Each
    snapshot is stamped one second earlier, so a price taken exactly at midnight counts as the
    previous day's close."""
    from concurrent.futures import ThreadPoolExecutor

    end = int(time.time())
    try:
        start = int(pd.Timestamp(start_date).timestamp()) if start_date else None
    except (ValueError, TypeError):
        start = None
    if start is None:  # unknown start: go back up to ~2.5 years
        start = end - 60 * CHUNK_DAYS * 86400
    edges = list(range(start, end, CHUNK_DAYS * 86400)) + [end]
    with ThreadPoolExecutor(max_workers=8) as pool:
        chunks = list(pool.map(lambda w: _chunk(token, w[0], w[1]), zip(edges[:-1], edges[1:])))
    hist = [h for c in chunks for h in c]
    if not hist:  # last resort: whatever the default answer covers
        try:
            hist = _prices({"market": token, "interval": "max", "fidelity": 60})
        except Exception:
            hist = []
    if not hist:
        return pd.Series(dtype=float)
    h = pd.DataFrame(hist).drop_duplicates("t").sort_values("t")
    h["time"] = pd.to_datetime(h["t"] - 1, unit="s", utc=True).dt.floor("h")
    return h.groupby("time")["p"].last()


def fetch_intraday(current: pd.DataFrame, start_ts: int) -> pd.DataFrame:
    """Prices since `start_ts` (Unix seconds) at the finest step Polymarket keeps (about every
    10 minutes), wide: one column per candidate (raw price), exact UTC times, forward-filled."""
    end = int(time.time())
    series = {}
    for _, row in current.iterrows():
        if not row["token_yes"]:
            continue
        try:
            hist = _prices({"market": row["token_yes"], "startTs": start_ts, "endTs": end, "fidelity": 10})
        except Exception:
            continue
        if hist:
            h = pd.DataFrame(hist)
            series[row["candidate"]] = h.groupby(pd.to_datetime(h["t"], unit="s", utc=True))["p"].last()
    if not series:
        return pd.DataFrame()
    wide = pd.DataFrame(series).sort_index().ffill()
    wide.index.name = "time"
    return wide


def fetch_history(current: pd.DataFrame) -> pd.DataFrame:
    """Hourly history, wide: one column per candidate (raw price), UTC hourly index, forward-filled.
    `current` only needs the columns candidate, token_yes and start_date."""
    series = {}
    for _, row in current.iterrows():
        if row["token_yes"]:
            s = _history_one(row["token_yes"], row.get("start_date"))
            if not s.empty:
                series[row["candidate"]] = s
    if not series:
        return pd.DataFrame()
    wide = pd.DataFrame(series).sort_index()
    wide = wide.reindex(pd.date_range(wide.index.min(), wide.index.max(), freq="h")).ffill()
    wide.index.name = "time"
    return wide


def normalize(wide: pd.DataFrame) -> pd.DataFrame:
    """Rescale each row (hour or day) so candidates sum to 100%."""
    total = wide.sum(axis=1, min_count=1)
    return wide.div(total, axis=0) * 100


def default_peronists(candidates: list) -> list:
    return [c for c in candidates if any(s in c.lower() for s in PERONIST_SURNAMES)]
