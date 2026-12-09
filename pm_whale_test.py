"""
pm_whale_test.py  --  #43: do whales (or small traders) know the outcome before it happens?
===========================================================================================
No AI, $0. Finished non-sports Yes/No markets of the last 12 months. For each one we read its
trade history (every TAKER trade = someone who chose to buy/sell right now) and sort trades by
size:  small < $100 | medium $100-1k | big $1k-10k | whale $10k-100k | mega $100k+
At a moment T before the scheduled end we add up which side each group was BUYING in the
7 days before T (net $ towards YES), and then follow (or fade) that group at the price at T.

THE RULE (locked before seeing any result):
  * T = 7 days before the scheduled end; signal = whales + mega ($10k+ trades), net YES money
    in the 7 days before T must be at least $10k one way
  * follow them: buy the side they bought, at the market price at T + 2c gap + fees, $20, hold
PASS only if ALL of: 150+ bets, profit > 0, luck range above 0 (by event), both halves of the
year profitable, still profitable with a 4c gap.
EXPLORATION ONLY: other groups, T = 1 day / 30 days, fading small traders, by topic, mega only.
RUN 2 (9 Dec, rule locked before running): run 1 found only 11 whale signals, because big traders
split orders into many small trades. Now trades are ADDED UP PER WALLET over the 7 days: a wallet
whose net buying is $10k+ is a whale, however it split its orders. Groups = wallet totals:
small < $100 | medium $100-1k | big $1k-10k | whale $10k-100k | mega $100k+. 1,500 markets.
RUN 3 (9 Dec, rule locked before running): run 2's most consistent pattern was that FOLLOWING
mid-sized wallets ($100-10k) lost at every moment. Run 3 tests FADING them, on the YEAR BEFORE
(markets runs 1-2 never saw): medium+big wallets net $5k+ one way in the 7 days before ->
bet the OTHER side, 7 days before the end. Same PASS checks.
Writes wt_results.txt and wt_bets.csv. Run with the backtest button: pm_whale_test.py
"""
import csv
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import pm_rewards_scanner as rs
import pm_longshot_test as L

GAMMA, TRADES = L.GAMMA, "https://data-api.polymarket.com/v2/trades"
DAYS_FROM, DAYS_BACK, WINDOW = 365, 730, 7 * 86400   # run 3: the year before
MOMENTS = {"1 day": 1, "7 days": 7, "30 days": 30}
GROUPS = [("small", 0, 100), ("medium", 100, 1_000), ("big", 1_000, 10_000), ("whale", 10_000, 100_000),
          ("mega", 100_000, 1e12)]
MIN_VOL, MAX_VOL, SAMPLE = 50_000, 3_000_000, 1500
GAP, GAP2, MIN_BETS, WHALE_MIN = 0.02, 0.04, 150, 10_000
RUN_SECONDS = 115 * 60
DIAG = []


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def markets(stop):
    """Closed, cleanly resolved, non-sports Yes/No markets with $50k-3M volume, 10-day slices."""
    now = datetime.now(timezone.utc)
    out, why, seen = [], {}, set()
    for k in range(DAYS_FROM // 10, DAYS_BACK // 10 + 1):
        hi, lo = now - timedelta(days=10 * k), now - timedelta(days=10 * (k + 1))
        for page in range(21):
            if time.time() > stop:
                break
            got = rs.get_json(f"{GAMMA}/markets", {"closed": "true", "limit": 100, "offset": page * 100,
                                                   "volume_num_min": MIN_VOL, "volume_num_max": MAX_VOL,
                                                   "end_date_min": lo.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                                   "end_date_max": hi.strftime("%Y-%m-%dT%H:%M:%SZ")})
            if not isinstance(got, list) or not got:
                break
            for m in got:
                if m.get("id") in seen:
                    continue
                seen.add(m.get("id"))
                outs = [str(x).lower() for x in rs.as_list(m.get("outcomes"))]
                px = [str(x) for x in rs.as_list(m.get("outcomePrices"))]
                toks = [str(x) for x in rs.as_list(m.get("clobTokenIds"))]
                vol = f(m.get("volumeNum")) or 0
                end, start = L.ts(m.get("endDate")), L.ts(m.get("startDate") or m.get("createdAt"))
                if outs != ["yes", "no"] or len(toks) != 2:
                    r = "not yes/no"
                elif L.is_sport(m):
                    r = "sports"
                elif px not in (["1", "0"], ["0", "1"]):
                    r = "not cleanly resolved"
                elif not MIN_VOL <= vol <= MAX_VOL:
                    r = "volume outside $50k-3M"
                elif not end or not start or end - start < 9 * 86400:
                    r = "too short"
                else:
                    r = "ok"
                    out.append({"id": m.get("id"), "cid": m.get("conditionId"), "q": str(m.get("question"))[:120],
                                "event": str((m.get("events") or [{}])[0].get("id") or m.get("id")),
                                "end": end, "closed": L.ts(m.get("closedTime")), "yes_won": 1 if px[0] == "1" else 0,
                                "tokens": toks, "fee": L.fee_rate(m), "cat": L.cat_of(str(m.get("question"))),
                                "vol": vol})
                why[r] = why.get(r, 0) + 1
            if len(got) < 100:
                break
    return out, why


def taker_trades(m, oldest, deadline):
    """Taker trades newer than `oldest`: list of (time, yes_dollars). yes_dollars > 0 = money
    pushing towards YES (buy YES or sell NO). None if the read failed."""
    out, cursor = [], None
    for page in range(40):
        if time.time() > deadline:
            return None
        p = {"condition": m["cid"], "limit": 1000, "taker_only": "true"}
        if cursor:
            p["cursor"] = cursor
        d = rs.get_json(TRADES, p)
        items = (d.get("data") if isinstance(d, dict) else d) if d is not None else None
        if not isinstance(items, list):
            return None
        if len(DIAG) < 2 and items:
            DIAG.append(sorted(items[0].keys()))
        done = False
        for t in items:
            ts = t.get("timestamp") or t.get("time") or t.get("match_time")
            try:
                ts = int(float(ts))
                ts = ts // 1000 if ts > 10 ** 12 else ts
                price, size = float(t["price"]), float(t.get("size") or t.get("shares"))
            except (TypeError, ValueError, KeyError):
                continue
            if ts < oldest:
                done = True
                continue
            tok = str(t.get("asset") or t.get("token_id") or "")
            oi = 0 if tok == m["tokens"][0] else 1 if tok == m["tokens"][1] else t.get("outcome_index", t.get("outcomeIndex"))
            side = str(t.get("side") or "").upper()
            if oi not in (0, 1, "0", "1") or side not in ("BUY", "SELL"):
                continue
            usd = price * size
            towards_yes = (int(oi) == 0) == (side == "BUY")
            wallet = str(t.get("proxy_wallet") or t.get("proxyWallet") or t.get("transaction_hash") or "?")
            out.append((ts, usd if towards_yes else -usd, wallet))
        pag = d.get("pagination", {}) if isinstance(d, dict) else {}
        cursor = pag.get("next_cursor") or (d.get("next_cursor") if isinstance(d, dict) else None)
        if done or not items or not cursor or pag.get("has_more") is False:
            return out
    return out                                            # 40 pages: very old trades left out


def flows(trades, t):
    """Net YES money per group in the 7 days before moment t. Each WALLET's trades are added up
    first; the wallet's total decides its group (a whale who split orders is still a whale)."""
    per_wallet = {}
    for ts, usd, w in trades:
        if t - WINDOW < ts <= t:
            per_wallet[w] = per_wallet.get(w, 0.0) + usd
    net = {g: 0.0 for g, _, _ in GROUPS}
    for w, usd in per_wallet.items():
        for g, lo, hi in GROUPS:
            if lo <= abs(usd) < hi:
                net[g] += usd
    return net


def bet(side_yes, yes_px, yes_won, fee, gap):
    p = yes_px if side_yes else 1 - yes_px
    cost = min(0.999, p + gap + fee * p * (1 - p))
    won = (yes_won == 1) == side_yes
    return (20 / cost - 20) if won else -20


def main():
    t0 = time.time()
    stop = t0 + RUN_SECONDS
    rs.HARD_DEADLINE[0] = stop + 60
    mk, why = markets(t0 + 20 * 60)
    random.Random(43).shuffle(mk)
    mk = mk[:SAMPLE]
    L.say(f"#43 WHALE TEST, RUN 3 (fade mid-sized wallets, the year before)   run {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC")
    L.say(f"finished markets found: {sum(why.values())}   usable: {why.get('ok', 0)}   "
          f"tested (random sample): {len(mk)}   (why not: {why})")
    rows, unread = [], 0
    for i, m in enumerate(mk):
        if time.time() > stop:
            L.say(f"(out of time after {i} markets)")
            break
        oldest = m["end"] - 37 * 86400
        tr = taker_trades(m, oldest, stop)
        if tr is None:
            unread += 1
            continue
        for name, days in MOMENTS.items():
            t = m["end"] - days * 86400
            if m["closed"] and m["closed"] <= t:
                continue                                  # already over at that moment
            y = L.price_at(m["tokens"][0], t)
            if y is None or not 0.03 <= y <= 0.97:
                continue
            net = flows(tr, t)
            rows.append({**{k: m[k] for k in ("id", "event", "cat", "q", "end", "yes_won", "fee")},
                         "moment": name, "yes_px": y, **{f"net_{g}": round(v) for g, v in net.items()}})
        if i % 50 == 0:
            print(f"  ... {i} markets read ({int(time.time() - t0)} s)", flush=True)
    L.say(f"markets whose trades could not be read: {unread}   (trade fields seen: {DIAG[:1]})")
    with open("wt_bets.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else ["id"])
        w.writeheader()
        w.writerows(rows)

    def strat(rs_, groups, min_net, follow=True, gap=GAP):
        out = []
        for r in rs_:
            net = sum(r[f"net_{g}"] for g in groups)
            if abs(net) < min_net:
                continue
            side_yes = (net > 0) == follow
            out.append(dict(r, pnl=bet(side_yes, r["yes_px"], r["yes_won"], r["fee"], gap)))
        return out

    wk = [r for r in rows if r["moment"] == "7 days"]
    main_rows = strat(wk, ["medium", "big"], 5_000, follow=False)
    main4 = strat(wk, ["medium", "big"], 5_000, follow=False, gap=GAP2)
    for a, b in zip(main_rows, main4):
        a["pnl2"] = b["pnl"]
    mid = sorted(r["end"] for r in main_rows)[len(main_rows) // 2] if main_rows else 0
    old, new = [r for r in main_rows if r["end"] < mid], [r for r in main_rows if r["end"] >= mid]
    L.say("")
    L.say("=== MAIN TEST (locked): FADE medium+big WALLETS ($100-10k wallets, $5k+ net), 7 days before the end ===")
    L.line("all", main_rows)
    L.line("same bets with a 4c gap", main_rows, "pnl2")
    L.line("older half", old)
    L.line("newer half", new)
    v = [r["pnl"] for r in main_rows]
    lo, _ = L.boot(main_rows) if main_rows else (None, None)
    checks = [(f"at least {MIN_BETS} bets", len(v) >= MIN_BETS), ("profit > 0", bool(v) and sum(v) > 0),
              ("luck range above 0", lo is not None and lo > 0),
              ("both halves profitable", bool(old) and bool(new) and sum(r["pnl"] for r in old) > 0
               and sum(r["pnl"] for r in new) > 0),
              ("still profitable at 4c gap", bool(v) and sum(r["pnl2"] for r in main_rows) > 0)]
    for name, ok in checks:
        L.say(f"  [{'ok ' if ok else 'NO '}] {name}")
    L.say(f"VERDICT: {'PASS -- worth a forward paper test' if all(ok for _, ok in checks) else 'FAIL'}")

    L.say("")
    L.say("=== EXPLORATION ONLY (many slices = some look good by luck) ===")
    for name in MOMENTS:
        rr = [r for r in rows if r["moment"] == name]
        L.say(f"-- moment: {name} before the end ({len(rr)} market-moments) --")
        L.line("  follow whales+mega ($10k+ net)", strat(rr, ["whale", "mega"], WHALE_MIN))
        L.line("  follow mega only ($100k+ net)", strat(rr, ["mega"], 100_000))
        L.line("  follow big ($1k-10k, $5k+ net)", strat(rr, ["big"], 5_000))
        L.line("  follow medium ($100-1k, $2k+ net)", strat(rr, ["medium"], 2_000))
        L.line("  FADE medium+big ($5k+ net)", strat(rr, ["medium", "big"], 5_000, follow=False))
        L.line("  FADE small (<$100, $500+ net)", strat(rr, ["small"], 500, follow=False))
        L.line("  follow small (<$100, $500+ net)", strat(rr, ["small"], 500))
    for c in ("politics", "economy", "world", "crypto", "other"):
        L.line(f"main rule, topic {c}", [r for r in main_rows if r["cat"] == c])
    L.say(f"\nrequests: {rs.STATS}   time: {int(time.time() - t0)} s")
    open("wt_results.txt", "w").write("\n".join(L.LINES) + "\n")


if __name__ == "__main__":
    sys.exit(main())
