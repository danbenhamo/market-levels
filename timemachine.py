"""Time Machine for ES and NQ: replay real past sessions from today's price to see how often a level is reached.

Idea adapted from the open-source "Day Trader skill" (github.com/Jakeschincariol/day-trader-skill, MIT), rebuilt for
CME index futures and Databento data.

  python timemachine.py build --days 130          # one time: 1-minute bars -> 5-minute session paths (≈ $1.3)
  python timemachine.py update                     # daily: add the sessions that are missing (≈ $0.01)
  python timemachine.py run --symbol ES --price 7150 --start 09:30 --levels 7019,7119,7200,7419
  python timemachine.py stats                      # opening-range statistics (15 and 60 minutes) -> printed

Files: tm_paths.json.gz (every cash session 09:30-16:00 ET as 78 five-minute bars, in % of the session open, with that
day's 20-day ATR %), tm_orb.json (opening-range statistics).

run:
  replay   every stored session, started at the same time of day, scaled by today's volatility / that day's volatility,
           applied to today's price: for each level, how often it was touched before the close, and for the nearest level
           above and below, which was touched first.
  montecarlo 10,000 sessions built by drawing each 5-minute bar from a random past session at the same time of day.
History, not a forecast: the future can do what these sessions never did (news, events).
"""
import argparse, gzip, json, random, datetime as dt
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd

NY = ZoneInfo("America/New_York")
SYMS = {"ES": "ES.c.0", "NQ": "NQ.c.0"}
PATHS, ORB = "tm_paths.json.gz", "tm_orb.json"
SLOTS = 78  # 09:30-16:00 in 5-minute bars


def client():
    import databento
    return databento.Historical(key="db-" + "x" * 29)


def fetch(start, end=None):
    c = client()
    rng_end = pd.Timestamp(c.metadata.get_dataset_range(dataset="GLBX.MDP3")["end"])
    end = min(pd.Timestamp(end, tz="UTC") if end else rng_end, rng_end)
    import os
    cache = f"tm_cache_{start}.parquet"            # keep the paid download if a later step fails
    if os.path.exists(cache):
        m = pd.read_parquet(cache)
    else:
        m = c.timeseries.get_range(dataset="GLBX.MDP3", symbols=list(SYMS.values()), stype_in="continuous",
                                   schema="ohlcv-1m", start=start, end=end).to_df()
        m.to_parquet(cache)
    d = c.timeseries.get_range(dataset="GLBX.MDP3", symbols=list(SYMS.values()), stype_in="continuous",
                               schema="ohlcv-1d", start=(pd.Timestamp(start) - pd.Timedelta(days=60)).strftime("%Y-%m-%d"),
                               end=end.normalize()).to_df()
    return m, d


def sessions(m, d, sym):
    b = m[m.symbol == sym].copy()
    ny = b.index.tz_convert(NY)
    b["day"] = ny.date
    b["mins"] = ny.hour * 60 + ny.minute
    b = b[(b.mins >= 570) & (b.mins < 960)]
    dd = d[d.symbol == sym]
    atr = ((dd.high - dd.low) / dd.close).rolling(20).mean() * 100
    atr.index = atr.index.tz_convert(NY).date
    out = {}
    for day, g in b.groupby("day"):
        if len(g) < 380: continue                      # skip half days and gaps
        o = float(g.open.iloc[0])
        g = g.assign(slot=((g.mins - 570) // 5).astype(int))
        agg = g.groupby("slot").agg(o=("open", "first"), h=("high", "max"), l=("low", "min"), c=("close", "last"))
        if len(agg) != SLOTS: continue
        prev = [k for k in atr.index if k < day]
        a = float(atr.loc[prev[-1]]) if prev and not np.isnan(atr.loc[prev[-1]]) else None
        out[str(day)] = {"atr_pct": a, "bars": [[round((x / o - 1) * 100, 4) for x in r] for r in agg[["o", "h", "l", "c"]].values]}
    return out


def save(paths):
    with gzip.open(PATHS, "wt") as f: json.dump(paths, f, separators=(",", ":"))


def load():
    with gzip.open(PATHS, "rt") as f: return json.load(f)


def orb_stats(paths):
    res = {}
    for name, days in paths.items():
        r = {}
        for mins, n in (("15m", 3), ("60m", 12)):
            up = dn = both = none = cont_up = cont_dn = 0
            for d in days.values():
                bars = np.array(d["bars"])
                hi, lo = bars[:n, 1].max(), bars[:n, 2].min()
                rest = bars[n:]
                bu, bd = (rest[:, 1] > hi), (rest[:, 2] < lo)
                fu = int(np.argmax(bu)) if bu.any() else 999
                fd = int(np.argmax(bd)) if bd.any() else 999
                close = bars[-1, 3]
                if bu.any() and bd.any(): both += 1
                if fu < fd:
                    up += 1; cont_up += close > hi
                elif fd < fu:
                    dn += 1; cont_dn += close < lo
                else: none += 1
            N = len(days)
            r[mins] = {"sessions": N, "first_break_up_pct": round(100 * up / N), "first_break_down_pct": round(100 * dn / N),
                       "no_break_pct": round(100 * none / N), "both_sides_pct": round(100 * both / N),
                       "close_beyond_after_up_break_pct": round(100 * cont_up / up) if up else None,
                       "close_beyond_after_down_break_pct": round(100 * cont_dn / dn) if dn else None}
        res[name] = r
    return res


def run(paths, name, price, start, levels, atr_now=None, sims=10000, seed=7):
    days = paths[name]
    slot = max(0, min(SLOTS - 1, (start.hour * 60 + start.minute - 570) // 5))
    levels = sorted(levels)
    up = [l for l in levels if l > price]; dn = [l for l in levels if l < price]
    nu, nd = (up[0] if up else None), (dn[-1] if dn else None)

    def scale(d):
        return (atr_now / d["atr_pct"]) if atr_now and d.get("atr_pct") else 1.0

    def walk(rel_bars):
        """rel_bars: list of (h, l, c) in % moves from the price at the start slot."""
        touched = {l: False for l in levels}; first = None; close = None
        for h, l, c in rel_bars:
            hi, lo = price * (1 + h / 100), price * (1 + l / 100)
            for lv in levels:
                if not touched[lv] and lo <= lv <= hi: touched[lv] = True
            if first is None:
                a, b = (nu is not None and hi >= nu), (nd is not None and lo <= nd)
                if a and b: first = "same bar"
                elif a: first = "up"
                elif b: first = "down"
            close = price * (1 + c / 100)
        return touched, first, close

    def rel(d, k):
        bars = d["bars"]; base = bars[slot][0]; s = scale(d)
        return [((b[1] - base) * s, (b[2] - base) * s, (b[3] - base) * s) for b in bars[slot:]]

    def summarise(results):
        n = len(results)
        out = {"sessions": n, "touch_pct": {str(l): round(100 * sum(r[0][l] for r in results) / n) for l in levels}}
        if nu is not None and nd is not None:
            out["first_of"] = {"up": nu, "down": nd,
                               "up_first_pct": round(100 * sum(r[1] == "up" for r in results) / n),
                               "down_first_pct": round(100 * sum(r[1] == "down" for r in results) / n),
                               "neither_pct": round(100 * sum(r[1] is None for r in results) / n)}
        closes = np.array([r[2] for r in results])
        out["close_above_start_pct"] = round(100 * (closes > price).mean())
        out["close_p10_p50_p90"] = [round(float(np.percentile(closes, q)), 2) for q in (10, 50, 90)]
        return out

    replay = [walk(rel(d, slot)) for d in days.values()]
    rnd = random.Random(seed); vals = list(days.values())
    mc = []
    for _ in range(sims):
        acc, path, base_shift = 0.0, [], 0.0
        for k in range(slot, SLOTS):
            d = rnd.choice(vals); b = d["bars"][k]; s = scale(d)
            o = b[0]
            path.append((acc + (b[1] - o) * s, acc + (b[2] - o) * s, acc + (b[3] - o) * s))
            acc += (b[3] - o) * s
        mc.append(walk(path))
    return {"symbol": name, "price": price, "start_et": start.strftime("%H:%M"), "levels": levels,
            "atr_now_pct": atr_now, "replay": summarise(replay), "montecarlo": summarise(mc)}


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build"); b.add_argument("--days", type=int, default=130)
    sub.add_parser("update")
    sub.add_parser("stats")
    r = sub.add_parser("run")
    r.add_argument("--symbol", required=True); r.add_argument("--price", type=float, required=True)
    r.add_argument("--start", default="09:30"); r.add_argument("--levels", required=True)
    r.add_argument("--atr-pct", type=float, help="today's ATR in % of price (default: from the latest stored days)")
    r.add_argument("--out")
    a = ap.parse_args()
    if a.cmd in ("build", "update"):
        if a.cmd == "build":
            start = (pd.Timestamp.utcnow() - pd.Timedelta(days=int(a.days * 7 / 5) + 5)).strftime("%Y-%m-%d"); paths = {}
        else:
            paths = load(); last = max(max(v) for v in paths.values())
            start = (pd.Timestamp(last) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        m, d = fetch(start)
        for name, sym in SYMS.items():
            paths.setdefault(name, {}).update(sessions(m, d, sym))
            keep = sorted(paths[name])[-260:]                      # about a year at most
            paths[name] = {k: paths[name][k] for k in keep}
        save(paths)
        json.dump(orb_stats(paths), open(ORB, "w"), indent=1)
        print({k: len(v) for k, v in paths.items()}, "sessions stored; last", max(max(v) for v in paths.values()))
    elif a.cmd == "stats":
        print(json.dumps(orb_stats(load()), indent=1))
    else:
        paths = load(); name = a.symbol.upper()
        atr = a.atr_pct
        if atr is None:
            last = [v["atr_pct"] for k, v in sorted(paths[name].items())[-3:] if v.get("atr_pct")]
            atr = last[-1] if last else None
        hh, mm = map(int, a.start.split(":"))
        res = run(paths, name, a.price, dt.time(hh, mm), [float(x) for x in a.levels.split(",")], atr)
        js = json.dumps(res, indent=1)
        if a.out: open(a.out, "w").write(js)
        print(js)


if __name__ == "__main__":
    main()
