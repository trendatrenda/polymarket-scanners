"""
pm_bsl_test.py  --  #46 Turkish Basketbol Super Ligi (BSL) BACKTEST
==================================================================
No AI, no key, $0. Run with the "backtest" button:  pm_bsl_test.py
Writes: bsl_games.csv (all results), bsl_poly.csv (Polymarket games + pre-game price),
        bsl_bets.csv (every bet the rules would have made), bsl_test.txt (the report).

LOCKED RULES (set 19 Dec 2026, BEFORE seeing any result of this test)
  Results    every BSL game on Basketball-Reference, seasons 2020-21 to now.
  Ratings    one strength number per team + home advantage, from the point margin
             (weighted ridge: recent games count more, half-life 45 days, gently pulled
             to average). For a game on day D only games played on days BEFORE D are used.
  Confidence win chance = logistic curve of the expected margin, fitted ONLY on earlier
             games that were predicted before they were played (needs 150+, else no bet).
  Who        both teams must have 8+ games in the 365 days before.
  Price      Polymarket's last REAL trade in the 6 h before (tip-off - 1 h). No trade -> no bet.
             Cost = that price + 2 cents (spread + slippage) + the market's own fee.
  The bet    $20 on the team whose win chance beats its cost by 5+ points. One per game.
  Verdict    PROMISING (-> paper bot) only if ALL of:
               profit > 0 at +2c cost  AND  profit > 0 at +4c cost (stress)
               AND our win chances at least as accurate as the market's (Brier, all games)
             Otherwise FAIL. With few games the luck range is shown honestly, but a
             PROMISING here is never "proven" -- only a reason to paper test.
Bias guards: no look-ahead (earlier days only; calibration only on past predictions);
real traded prices, not final prices; costs added; luck test by game day; both halves.
"""
import csv
import html
import json
import math
import random
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pm_rewards_scanner as rs
import pm_trades_api as ta
import pm_hoops_download as H
from pm_euro_paper import fee_rate_of, logistic_fit, solve

HERE = Path(__file__).resolve().parent
OUT = HERE / "bsl_test.txt"
SEASON_YEARS = range(2021, 2028)          # Basketball-Reference names a season by its END year
BR = "https://www.basketball-reference.com/international/turkey-super-league/{y}-schedule.html"
SERIES = "11468"
HL, LAMBDA, MIN_GAMES, MIN_CAL, EDGE, STAKE = 45.0, 10.0, 8, 150, 0.05, 20.0
COST, STRESS, WINDOW = 0.02, 0.04, 6 * 3600
TR = timezone(timedelta(hours=3))         # Turkey time (game dates on Basketball-Reference)
EL_CLUBS = ("efes", "fenerbahce")         # EuroLeague clubs (may rest stars at home)
EXTRA_STOP = {"basketbol", "spor", "bld", "belediye", "belediyesi", "beko", "ulker", "sk", "bk", "gsk"}
LINES = []


def say(s=""):
    print(s, flush=True)
    LINES.append(str(s))


def get_text(url):
    for i in range(3):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read().decode("utf-8", errors="replace")
        except Exception as e:
            if "404" in str(e):
                return None
            time.sleep(8 * (i + 1))
    return None


# ---------------------------------------------------------------------------- 1. results
def core(name):
    w = [x for x in H.words(name) if x not in EXTRA_STOP]
    return w or H.words(name)


def parse_br(txt):
    out = []
    txt = txt.replace("<!--", "").replace("-->", "")        # some tables hide inside comments
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", txt, re.S):
        cell = {k: html.unescape(re.sub(r"<[^>]+>", "", v)).strip()
                for k, v in re.findall(r'data-stat="([a-z_]+)"[^>]*>(.*?)</t[dh]>', tr, re.S)}
        if not all(cell.get(k) for k in ("date_game", "home_team_name", "visitor_team_name", "home_pts", "visitor_pts")):
            continue
        try:
            d = datetime.strptime(cell["date_game"], "%a, %b %d, %Y").date()
            hp, ap = int(cell["home_pts"]), int(cell["visitor_pts"])
        except ValueError:
            continue
        out.append({"date": d.isoformat(), "home": cell["home_team_name"], "away": cell["visitor_team_name"],
                    "hp": hp, "ap": ap})
    return out


def download_results():
    rows, seen = [], set()
    for y in SEASON_YEARS:
        txt = get_text(BR.format(y=y))
        got = parse_br(txt) if txt else []
        new = 0
        for g in got:
            k = (g["date"], g["home"], g["away"])
            if k not in seen:
                seen.add(k)
                rows.append({**g, "season": y})
                new += 1
        say(f"  season {y - 1}-{str(y)[2:]}: {new} games" + ("" if txt else "  (page not found)"))
        time.sleep(4)                                         # be polite: Basketball-Reference rate limit
    canon, names = {}, []                                     # sponsor names change: one key per club
    for g in sorted(rows, key=lambda r: r["date"]):
        for side in ("home", "away"):
            n = g[side]
            if n in canon:
                continue
            c = set(core(n))
            hit = [m for m in names if c and (c <= set(core(m)) or set(core(m)) <= c)]
            canon[n] = canon[hit[-1]] if hit else n
            names.append(n)
    for g in rows:
        g["home"], g["away"] = canon[g["home"]], canon[g["away"]]
    merged = {}
    for n, c in canon.items():
        if n != c:
            merged.setdefault(c, []).append(n)
    say(f"  clubs: {len(set(canon.values()))}   names merged (sponsor changes): "
        + ("; ".join(f"{c} = {', '.join(v)}" for c, v in sorted(merged.items())) or "none"))
    with (HERE / "bsl_games.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["season", "date", "home", "away", "hp", "ap"])
        w.writeheader()
        w.writerows(sorted(rows, key=lambda r: r["date"]))
    return sorted(rows, key=lambda r: r["date"]), canon


# ---------------------------------------------------------------------------- 2. walk-forward model
def predictions(games):
    """For every game day D: fit on games before D, predict D's games. Returns
    {(date, home, away): (p_home or None, margin, why)} with calibration from past predictions only."""
    teams = sorted({g["home"] for g in games} | {g["away"] for g in games})
    ix = {t: i for i, t in enumerate(teams)}
    n = len(teams)
    k = n + 1                                                 # team strengths + home advantage
    S = [[0.0] * k for _ in range(k)]
    v = [0.0] * k
    t0 = datetime.fromisoformat(games[0]["date"])
    days = sorted({g["date"] for g in games})
    past, cal, out, j = [], [], {}, 0
    for d in days:
        while j < len(games) and games[j]["date"] < d:      # add every game of EARLIER days
            g = games[j]
            w = 2 ** ((datetime.fromisoformat(g["date"]) - t0).days / HL)
            cols = [(ix[g["home"]], 1.0), (ix[g["away"]], -1.0), (n, 1.0)]
            y = g["hp"] - g["ap"]
            for a, xa in cols:
                v[a] += w * xa * y
                for b, xb in cols:
                    S[a][b] += w * xa * xb
            past.append(g)
            j += 1
        if len(past) < 100:
            continue
        scale = 2 ** ((datetime.fromisoformat(d) - t0).days / HL)
        A = [r[:] for r in S]
        for i in range(n):
            A[i][i] += LAMBDA * scale
        A[n][n] += 1e-6 * scale
        b = solve(A, v)
        lo = (datetime.fromisoformat(d) - timedelta(days=365)).date().isoformat()
        cnt = {}
        for g in past[::-1]:
            if g["date"] < lo:
                break
            cnt[g["home"]] = cnt.get(g["home"], 0) + 1
            cnt[g["away"]] = cnt.get(g["away"], 0) + 1
        ab = logistic_fit(cal) if len(cal) >= MIN_CAL else None
        today = [g for g in games if g["date"] == d]
        for g in today:
            m = b[ix[g["home"]]] - b[ix[g["away"]]] + b[n]
            ok = cnt.get(g["home"], 0) >= MIN_GAMES and cnt.get(g["away"], 0) >= MIN_GAMES
            p = 1 / (1 + math.exp(-(ab[0] + ab[1] * m))) if ab and ok else None
            why = "ok" if p is not None else ("few games" if not ok else "calibrating")
            out[(d, g["home"], g["away"])] = (p, m, why)
        for g in today:                                       # only AFTER predicting: add to calibration
            m = out[(d, g["home"], g["away"])][1]
            if cnt.get(g["home"], 0) >= MIN_GAMES and cnt.get(g["away"], 0) >= MIN_GAMES:
                cal.append((m, 1.0 if g["hp"] > g["ap"] else 0.0))
    return out


# ---------------------------------------------------------------------------- 3. Polymarket
def price_before(r):
    """Team A's price at (tip-off - 1 h): last REAL trade in the 6 h before that moment."""
    t = int(r["ko"]) - 3600
    got = ta.trades_between(rs.get_json, r["cid"], t - WINDOW, t, log=lambda x: None, max_pages=300,
                            tokens=(r["tok_a"], r["tok_b"]))
    if got is None:
        return None, "unsure", ""
    if not got[0]:
        return None, "no trades", ""
    ts, fills, _, _ = max(got[0], key=lambda x: x[0])
    sz = sum(s for _, s in fills)
    return (sum(p * s for p, s in fills) / sz, "trade", t - ts) if sz > 0 else (None, "none", "")


def polymarket():
    H.SERIES = {"BSL": SERIES}
    H.SINCE = "2026-01-01"
    games = H.poly_games()
    with ThreadPoolExecutor(max_workers=4) as pool:
        priced = list(pool.map(price_before, games))
    rows = []
    for g, (p, src, age) in zip(games, priced):
        rows.append({**g, "price_a": "" if p is None else round(p, 4), "price_src": src, "age_s": age})
    with (HERE / "bsl_poly.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["cid"], extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    src = {}
    for r in rows:
        src[r["price_src"]] = src.get(r["price_src"], 0) + 1
    say(f"  Polymarket BSL games (finished, clean result): {len(rows)}   pre-game price: {src}")
    return rows


def best_match(pm, games_by_date, canon_names):
    d0 = datetime.fromtimestamp(int(pm["ko"]), TR).date()
    best, score = None, 0.0
    for dd in (d0, d0 - timedelta(days=1), d0 + timedelta(days=1)):
        for g in games_by_date.get(dd.isoformat(), []):
            for a_side, b_side in (("home", "away"), ("away", "home")):
                s = min(H.same_team(pm["team_a"], g[a_side]), H.same_team(pm["team_b"], g[b_side]))
                if s > score:
                    best, score = (g, a_side), s
    return (best, score) if score >= 0.6 else (None, score)


# ---------------------------------------------------------------------------- 4. score it
def luck_range(bets, cost_add):
    days = {}
    for b in bets:
        days.setdefault(b["day"], []).append(b)
    keys = list(days)
    rnd, tot = random.Random(46), []
    for _ in range(4000):
        s = 0.0
        for _ in keys:
            for b in days[rnd.choice(keys)]:
                s += pnl(b, cost_add)
        tot.append(s)
    tot.sort()
    return tot[int(0.05 * len(tot))], tot[int(0.95 * len(tot))]


def pnl(b, cost_add):
    c = min(0.99, b["price"] + cost_add + b["fee_rate"] * b["price"] * (1 - b["price"]))
    return STAKE / c - STAKE if b["won"] else -STAKE


def line(name, bets):
    if not bets:
        return f"  {name:<34} no bets"
    w = sum(b["won"] for b in bets)
    p2, p4 = sum(pnl(b, COST) for b in bets), sum(pnl(b, STRESS) for b in bets)
    avg = sum(b["price"] for b in bets) / len(bets)
    return (f"  {name:<34} bets {len(bets):>3}  won {w:>3} ({w / len(bets):.0%})  avg price {avg:.2f}  "
            f"profit +2c ${p2:>8.2f}  +4c ${p4:>8.2f}  per bet {p2 / len(bets) / STAKE:+.1%}")


def main():
    t_start = time.time()
    say(f"#46 BSL BACKTEST   {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC")
    say("=== 1. RESULTS (Basketball-Reference) ===")
    games, canon = download_results()
    if len(games) < 300:
        say("NOT ENOUGH RESULTS -- stopping (site blocked or layout changed).")
        OUT.write_text("\n".join(LINES) + "\n")
        return
    preds = predictions(games)
    by_date = {}
    for g in games:
        by_date.setdefault(g["date"], []).append(g)
    say("=== 2. POLYMARKET ===")
    pm = polymarket()
    say("=== 3. MATCH + BETS ===")
    matched, unmatched, brier_m, brier_k, bets, skip = 0, [], [], [], [], {}
    for r in pm:
        hit, sc = best_match(r, by_date, canon)
        if not hit:
            unmatched.append(f"{r['title']} ({sc:.2f})")
            continue
        matched += 1
        g, a_side = hit
        a_won_real = (g["hp"] > g["ap"]) == (a_side == "home")
        if int(r["a_won"]) != int(a_won_real):
            skip["result disagrees"] = skip.get("result disagrees", 0) + 1
            continue
        p_home, m, why = preds.get((g["date"], g["home"], g["away"]), (None, None, "no prediction"))
        if p_home is None:
            skip[why] = skip.get(why, 0) + 1
            continue
        if r["price_a"] == "":
            skip["no pre-game trade"] = skip.get("no pre-game trade", 0) + 1
            continue
        pa = float(r["price_a"])
        qa = p_home if a_side == "home" else 1 - p_home
        brier_m.append((qa - a_won_real) ** 2)
        brier_k.append((pa - a_won_real) ** 2)
        try:
            fee = fee_rate_of(json.loads(r.get("fee_raw") or "{}"))
        except ValueError:
            fee = 0.0
        best = None
        for q, price, won, team in ((qa, pa, a_won_real, r["team_a"]), (1 - qa, 1 - pa, not a_won_real, r["team_b"])):
            cost = price + COST + fee * price * (1 - price)
            if q - cost >= EDGE and 0.02 <= price <= 0.97 and (best is None or q - cost > best[0]):
                best = (q - cost, q, price, won, team)
        if best is None:
            skip["no edge"] = skip.get("no edge", 0) + 1
            continue
        _, q, price, won, team = best
        el = any(c in " ".join(H.words(r["title"])) for c in EL_CLUBS)
        bets.append({"day": g["date"], "game": r["title"], "team": team, "q": round(q, 3), "price": price,
                     "fee_rate": fee, "won": bool(won), "el": el, "volume": r.get("volume")})
    say(f"  matched to a result: {matched} of {len(pm)}   not matched: {len(unmatched)}"
        + (f"   e.g. {unmatched[:4]}" if unmatched else ""))
    say(f"  games not bet: {skip}")
    with (HERE / "bsl_bets.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["day", "game", "team", "q", "price", "fee_rate", "won", "el", "volume"])
        w.writeheader()
        w.writerows(bets)

    say("=== 4. ACCURACY (all games with both a prediction and a pre-game price) ===")
    if brier_m:
        bm, bk = sum(brier_m) / len(brier_m), sum(brier_k) / len(brier_k)
        say(f"  games: {len(brier_m)}   our Brier {bm:.4f}   market Brier {bk:.4f}   (lower = better)  -> "
            + ("we are AS GOOD OR BETTER" if bm <= bk else "the MARKET is better"))
    else:
        bm = bk = None
        say("  no games to compare")

    say("=== 5. BETS ===")
    say(line("ALL", bets))
    half = sorted(bets, key=lambda b: b["day"])
    mid = len(half) // 2
    say(line("first half (older)", half[:mid]))
    say(line("second half (newer)", half[mid:]))
    say(line("games with Efes / Fenerbahce", [b for b in bets if b["el"]]))
    say(line("other games", [b for b in bets if not b["el"]]))
    say(line("favourites (price >= 0.5)", [b for b in bets if b["price"] >= 0.5]))
    say(line("underdogs (price < 0.5)", [b for b in bets if b["price"] < 0.5]))
    if len(bets) >= 5:
        lo, hi = luck_range(bets, COST)
        say(f"  luck test (resampled by game day, 90% range of total profit at +2c): ${lo:.0f} to ${hi:.0f}"
            + ("   (range crosses 0 = could be luck)" if lo <= 0 else "   (above 0)"))

    say("=== 6. VERDICT (locked rules) ===")
    p2 = sum(pnl(b, COST) for b in bets)
    p4 = sum(pnl(b, STRESS) for b in bets)
    ok = bets and p2 > 0 and p4 > 0 and bm is not None and bm <= bk
    say(f"  profit +2c > 0: {'yes' if p2 > 0 else 'NO'}   profit +4c > 0: {'yes' if p4 > 0 else 'NO'}   "
        f"as accurate as market: {'yes' if bm is not None and bm <= bk else 'NO'}")
    say("  -> PROMISING: worth a paper bot (NOT proven: few games)" if ok else "  -> FAIL")
    say(f"  ({len(bets)} bets; run took {(time.time() - t_start) / 60:.1f} min)")
    OUT.write_text("\n".join(LINES) + "\n")


if __name__ == "__main__":
    main()
