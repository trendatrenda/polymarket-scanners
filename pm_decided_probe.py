"""
pm_decided_probe.py  --  #47 "already decided" markets PROBE (no bets, no AI, $0)
=================================================================================
Question: after a basketball game is surely over, does the WINNER still trade below $1
before Polymarket settles the market -- and who takes it?
  * game surely over  = tip-off + 3 hours (covers overtime)
  * settled           = the market's closedTime on Polymarket
For every trade in between (taker rows from the public trade list), the price is turned
into the WINNER's price w (buying the loser at 3c = selling the winner at 97c):
  * "seller dumped"  = someone SOLD the winner at w  -> a resting buy order of ours
                       could have been filled there (our opportunity)
  * "someone grabbed" = someone BOUGHT the winner at w -> another trader/bot took it
Also counts "late surprises": a trade with w < 0.90 after tip-off + 3 h (game not really
over, e.g. delayed) -- those are the danger.
Run with the backtest button:  pm_decided_probe.py   -> decided_probe.txt
"""
import time
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

import pm_rewards_scanner as rs
import pm_trades_api as ta
from pm_hoops_download import is_game_winner, ts_of

HERE = Path(__file__).resolve().parent
OUT = HERE / "decided_probe.txt"
GAMMA = "https://gamma-api.polymarket.com/events"
SERIES = {"NBA": "10345", "EuroLeague": "10371", "Turkey BSL": "11468"}
PER_LEAGUE, DAYS, OVER = 120, 45, 3 * 3600
BUCKETS = [(0.0, 0.95, "below 95c"), (0.95, 0.97, "95-97c"), (0.97, 0.98, "97-98c"),
           (0.98, 0.99, "98-99c"), (0.99, 0.996, "99-99.5c"), (0.996, 1.01, "99.6c+")]
LINES = []


def say(s=""):
    print(s, flush=True)
    LINES.append(str(s))


def games(league, sid, since):
    out = []
    for page in range(20):
        ev = rs.get_json(GAMMA, {"series_id": sid, "closed": "true", "limit": 50, "offset": page * 50,
                                 "order": "startDate", "ascending": "false"})
        ev = [e for e in (ev if isinstance(ev, list) else []) if isinstance(e, dict)]
        if not ev:
            break
        for e in ev:
            title = str(e.get("title") or "").strip()
            c = [m for m in (e.get("markets") or []) if isinstance(m, dict) and is_game_winner(m)
                 and [str(p) for p in rs.as_list(m.get("outcomePrices"))] in (["0", "1"], ["1", "0"])
                 and len(rs.as_list(m.get("clobTokenIds"))) == 2]
            main = [m for m in c if str(m.get("question") or "").strip() == title] or c
            if not main:
                continue
            m = max(main, key=lambda x: float(x.get("volume") or 0))
            ko = ts_of(m.get("gameStartTime") or e.get("startTime"))
            closed = ts_of(m.get("closedTime") or m.get("umaEndDate"))
            if not ko or not closed or ko < since:
                continue
            toks = [str(t) for t in rs.as_list(m.get("clobTokenIds"))]
            win = toks[0] if str(rs.as_list(m.get("outcomePrices"))[0]) == "1" else toks[1]
            out.append({"league": league, "title": title, "cid": m.get("conditionId"), "ko": ko,
                        "closed": closed, "win": win, "toks": toks, "vol": float(m.get("volume") or 0)})
        if ev and ts_of(ev[-1].get("startDate")) and ts_of(ev[-1].get("startDate")) < since:
            break
        time.sleep(0.1)
    return out[:PER_LEAGUE]


def after_trades(g):
    """Taker rows between tip-off+3h and settlement. None = could not read."""
    start, end = g["ko"] + OVER, g["closed"]
    rows, cursor = [], None
    for page in range(30):
        p = {"condition": g["cid"], "limit": 1000, "taker_only": "true"}
        if cursor:
            p["cursor"] = cursor
        got = ta.unpack(rs.get_json(ta.TRADES, p))
        if got is None:
            return None
        items, cursor, more = got
        if not items:
            break
        oldest = None
        for t in items:
            ts = ta.trade_time(t)
            if ts is None:
                continue
            oldest = ts if oldest is None else min(oldest, ts)
            if not start < ts <= end + 600:
                continue
            tok = str(t.get("token_id") or t.get("asset") or "")
            side = str(t.get("side") or "").upper()
            try:
                pr, sh = float(t["price"]), float(t.get("size") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            if tok not in g["toks"] or side not in ("BUY", "SELL"):
                continue
            is_win = tok == g["win"]
            w = pr if is_win else 1 - pr
            dumped = (side == "SELL") == is_win            # winner sold (or loser bought)
            rows.append((ts, w, sh, dumped))
        if oldest is not None and oldest <= start or not cursor or more is False:
            break
        time.sleep(0.1)
    return rows


def main():
    t0 = time.time()
    since = int(t0) - DAYS * 86400
    say(f"#47 ALREADY-DECIDED PROBE   {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC   "
        f"(games of the last {DAYS} days; 'over' = tip-off + 3 h)")
    allg = []
    for lg, sid in SERIES.items():
        g = games(lg, sid, since)
        say(f"  {lg}: {len(g)} finished games")
        allg += g
    bucket = {b[2]: [0.0, 0.0] for b in BUCKETS}           # [$ dumped, $ grabbed]
    per_game, waits, surprises, failed, n_ok = [], [], [], 0, 0
    by_lg = {}
    for i, g in enumerate(allg, 1):
        rows = after_trades(g)
        if rows is None:
            failed += 1
            continue
        n_ok += 1
        waits.append((g["closed"] - g["ko"] - OVER) / 3600)
        cheap = 0.0
        for ts, w, sh, dumped in rows:
            usd = w * sh
            for lo, hi, name in BUCKETS:
                if lo <= w < hi:
                    bucket[name][0 if dumped else 1] += usd
            if dumped and 0.90 <= w <= 0.98:
                cheap += usd
        low = [w for ts, w, sh, d in rows if w < 0.90 and sh * w >= 5]
        if low:
            surprises.append(f"{g['league']}: {g['title']} (lowest winner price {min(low):.2f})")
        per_game.append(cheap)
        by_lg.setdefault(g["league"], []).append(cheap)
        if i % 50 == 0:
            say(f"    {i}/{len(allg)} read")
    say("=== RESULTS ===")
    say(f"  games read: {n_ok}   could not read: {failed}")
    if waits:
        say(f"  hours from 'surely over' to settlement: median {median(waits):.1f}   "
            f"quarter of games over {sorted(waits)[int(.75 * len(waits))]:.1f}   max {max(waits):.1f}")
    say("  money traded on the WINNER after the game was over (by winner price):")
    say(f"    {'price':<12}{'seller dumped (we could catch)':>32}{'someone grabbed (bots)':>26}")
    for lo, hi, name in BUCKETS:
        d, gr = bucket[name]
        say(f"    {name:<12}{'$' + format(d, ',.0f'):>32}{'$' + format(gr, ',.0f'):>26}")
    if per_game:
        has = [x for x in per_game if x >= 20]
        say(f"  per game, $ dumped at 90-98c: median ${median(per_game):,.0f}   games with $20+: {len(has)} of {len(per_game)}"
            f"   total ${sum(per_game):,.0f}")
        for lg, v in by_lg.items():
            say(f"    {lg:<12} median ${median(v):,.0f}   games with $20+: {sum(1 for x in v if x >= 20)} of {len(v)}")
    say(f"  LATE SURPRISES (winner traded below 90c after tip-off + 3 h = danger): {len(surprises)}")
    for s in surprises[:10]:
        say(f"    {s}")
    say("  How to read it: if the dumped money is mostly at 99c+, bots already pay almost $1 -> no edge.")
    say("  Dumps at 95-98c with real money = maybe an edge (a resting buy order there would fill).")
    say(f"  (took {(time.time() - t0) / 60:.1f} min)")
    OUT.write_text("\n".join(LINES) + "\n")


if __name__ == "__main__":
    main()
