"""
pm_euro_lines_test.py  --  #48 EuroLeague SPREAD + TOTAL-POINTS backtest
========================================================================
No AI, no key, $0. Run with the "backtest" button:  pm_euro_lines_test.py
Writes euro_lines_markets.csv, euro_lines_bets.csv, euro_lines_test.txt.

Idea: the #37 ratings model already predicts each game's MARGIN and PACE, so it can
also price Polymarket's spread bets ("Team X -4.5") and total-points bets ("O/U 162.5").

LOCKED RULES (set 2 Jan 2027, BEFORE seeing any result of this test)
  Model      exactly #37's ratings (offense, defense, pace, home court, half-life 45 days),
             trained only on games that started 4+ h before the game (6-h blocks, as #37).
             Expected margin and expected total points per game.
  Chances    normal curve around the prediction. Its centre shift and width come ONLY from
             earlier games' prediction errors (last 400, at least 80, else no bet).
             P(team covers -4.5) = P(margin > 4.5); P(over 162.5) = P(total > 162.5).
  Who        both teams have 10+ games this season (as #37). Half-point lines only.
  Price      last REAL trade in the 6 h before (tip-off - 1 h). No trade -> no bet.
             Cost = price + 2 cents + the market's fee. Stress test: + 4 cents.
  The bet    $20 when our chance beats the cost by 5+ points. At most ONE spread bet and
             ONE total bet per game (the biggest edge), since lines of one game move together.
  Verdict    for spreads and totals SEPARATELY: PROMISING only if 30+ bets AND profit > 0
             at +2c AND at +4c AND our chances at least as accurate as the market's (Brier,
             all priced lines). Otherwise FAIL.
  Check      every market's result is re-computed from the final score; if fewer than 95%
             agree with Polymarket's result, the market reading is wrong -> UNRELIABLE.
"""
import csv
import json
import math
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

import pm_rewards_scanner as rs
import pm_trades_api as ta
import pm_euro_paper as E
from pm_hoops_download import same_team, ts_of

HERE = Path(__file__).resolve().parent
OUT = HERE / "euro_lines_test.txt"
GAMMA = "https://gamma-api.polymarket.com/events"
SERIES = "10371"
EDGE, STAKE, COST, STRESS, WINDOW, MIN_ERR = 0.05, 20.0, 0.02, 0.04, 6 * 3600, 80
RUN_SECONDS = 110 * 60
LINES = []


def say(s=""):
    print(s, flush=True)
    LINES.append(str(s))


def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


# ---------------------------------------------------------------------------- 1. walk-forward predictions
class R2(E.Ratings):
    def model2(self, at):
        scale = 2 ** ((at - self.t0) / 86400 / self.hl)
        n = self.n
        A = [r[:] for r in self.S]
        for k in range(1, 2 * n + 1):
            A[k][k] += E.LAMBDA * scale
        b = E.solve(A, self.v)
        Ap = [r[:] for r in self.Sp]
        for k in range(1, n + 1):
            Ap[k][k] += E.LAMBDA * scale
        avg = self.poss_sum / self.poss_n if self.poss_n else 72.0
        c = E.solve(Ap, self.vp) if self.poss_n else [avg] + [0.0] * n

        def pred(home, away, neutral):
            if home not in self.ix or away not in self.ix:
                return None
            i, j = self.ix[home], self.ix[away]
            h = 0 if neutral else b[-1]
            eh = b[0] + b[1 + i] + b[1 + n + j] + h
            ea = b[0] + b[1 + j] + b[1 + n + i] - h
            pace = c[0] + c[1 + i] + c[1 + j]
            return pace / 100 * (eh - ea), pace / 100 * (eh + ea)
        return pred


def predictions(rows):
    """{gid: (margin, total, mshift, msd, tshift, tsd) or None} -- each from the past only."""
    played = E.prepare(rows)
    teams = sorted({x["home"] for x in played} | {x["away"] for x in played})
    R = R2(teams, played[0]["ko"])
    have = [x["poss"] for x in played if x["poss"]]
    avg = sum(have) / len(have) if have else 72.0
    k, block, pred, cnt = 0, None, None, {}
    merr, terr, out = [], [], {}
    for g in played:
        cut = (g["ko"] - 3600 - 4 * 3600) // E.BLOCK * E.BLOCK
        while k < len(played) and played[k]["ko"] <= cut:
            x = played[k]
            R.add(x, avg)
            cnt[(x["season"], x["home"])] = cnt.get((x["season"], x["home"]), 0) + 1
            cnt[(x["season"], x["away"])] = cnt.get((x["season"], x["away"]), 0) + 1
            if x["gid"] in out and out[x["gid"]] is not None:        # its prediction is now a PAST error
                p = out[x["gid"]]
                merr.append((x["hp"] - x["ap"]) - p["m"])
                terr.append((x["hp"] + x["ap"]) - p["t"])
            k += 1
        if k < 50:
            out[g["gid"]] = None
            continue
        if block != cut:
            pred, block = R.model2(cut), cut
        ok = min(cnt.get((g["season"], g["home"]), 0), cnt.get((g["season"], g["away"]), 0)) >= E.MIN_GAMES
        p = pred(g["home"], g["away"], g["neutral"])
        if p is None:
            out[g["gid"]] = None
            continue
        me, te = merr[-400:], terr[-400:]
        rec = {"m": p[0], "t": p[1], "ok": ok and len(me) >= MIN_ERR}
        if rec["ok"]:
            ms, ts_ = sum(me) / len(me), sum(te) / len(te)
            rec.update(ms=ms, msd=math.sqrt(sum((e - ms) ** 2 for e in me) / len(me)),
                       ts=ts_, tsd=math.sqrt(sum((e - ts_) ** 2 for e in te) / len(te)))
        out[g["gid"]] = rec
    return {g["gid"]: g for g in played}, out


# ---------------------------------------------------------------------------- 2. Polymarket lines
def kind_of(m):
    t = str(m.get("sportsMarketType") or "").lower()
    q = str(m.get("question") or "")
    if "spread" in t or re.match(r"\s*spread", q, re.I):
        return "spread"
    if "total" in t or re.search(r"\bO/U\b|over/under", q, re.I):
        return "total"
    return None


def line_of(m):
    """Spread: the signed number in brackets in the question ("Spread: Real Madrid (-4.5)").
    Total: the number after O/U. Gamma's 'line' field only if the question has none."""
    q = str(m.get("question") or "")
    br = re.findall(r"\(([+-]?\d+(?:\.\d+)?)\)", q)
    ou = re.findall(r"O/U\s*(\d+(?:\.\d+)?)", q, re.I)
    if kind_of(m) == "spread" and br:
        return float(br[-1])
    if kind_of(m) == "total" and ou:
        return float(ou[-1])
    try:
        return float(m.get("line"))
    except (TypeError, ValueError):
        return None


def lines_markets():
    out, seen_kinds, samples = [], {}, []
    for page in range(60):
        ev = rs.get_json(GAMMA, {"series_id": SERIES, "closed": "true", "limit": 50, "offset": page * 50,
                                 "order": "startDate", "ascending": "false"})
        ev = [e for e in (ev if isinstance(ev, list) else []) if isinstance(e, dict)]
        if not ev:
            break
        for e in ev:
            title = str(e.get("title") or "")
            if " vs" not in title:
                continue
            a, b = [x.strip() for x in re.split(r"\s+vs\.?\s+", title, maxsplit=1)] if re.search(r"\s+vs\.?\s+", title) else (None, None)
            for m in e.get("markets") or []:
                if not isinstance(m, dict):
                    continue
                kd = kind_of(m)
                seen_kinds[str(m.get("sportsMarketType"))] = seen_kinds.get(str(m.get("sportsMarketType")), 0) + 1
                if not kd:
                    continue
                px = [str(p) for p in rs.as_list(m.get("outcomePrices"))]
                toks = [str(t) for t in rs.as_list(m.get("clobTokenIds"))]
                outs = [str(o) for o in rs.as_list(m.get("outcomes"))]
                if px not in (["0", "1"], ["1", "0"]) or len(toks) != 2 or len(outs) != 2:
                    continue
                if len(samples) < 6 and kd not in [s[0] for s in samples[-2:]]:
                    samples.append((kd, m.get("question"), outs, m.get("line"), m.get("sportsMarketType")))
                out.append({"kind": kd, "title": title, "team1": a, "team2": b, "q": str(m.get("question") or ""),
                            "line": line_of(m), "outs": outs, "toks": toks, "a_won": 1 if px[0] == "1" else 0,
                            "ko": ts_of(m.get("gameStartTime") or e.get("startTime")), "cid": m.get("conditionId"),
                            "vol": float(m.get("volume") or 0),
                            "fee": E.fee_rate_of(m)})
        time.sleep(0.1)
    say(f"  market types seen in EuroLeague events: {seen_kinds}")
    for s in samples:
        say(f"    e.g. {s}")
    return out


def price_before(r):
    t = int(r["ko"]) - 3600
    got = ta.trades_between(rs.get_json, r["cid"], t - WINDOW, t, log=lambda x: None, max_pages=200,
                            tokens=tuple(r["toks"]), deadline=STOP_AT)
    if got is None:
        return None
    if not got[0]:
        return ""
    ts, fills, _, _ = max(got[0], key=lambda x: x[0])
    sz = sum(s for _, s in fills)
    return round(sum(p * s for p, s in fills) / sz, 4) if sz > 0 else ""


# ---------------------------------------------------------------------------- 3. scoring helpers
def pnl(b, add):
    c = min(0.99, b["price"] + add + b["fee"] * b["price"] * (1 - b["price"]))
    return STAKE / c - STAKE if b["won"] else -STAKE


def luck(bets):
    days = {}
    for b in bets:
        days.setdefault(b["day"], []).append(b)
    keys, rnd, tot = list(days), random.Random(48), []
    for _ in range(4000):
        tot.append(sum(pnl(b, COST) for _ in keys for b in days[rnd.choice(keys)]))
    tot.sort()
    return tot[200], tot[3800]


def show(name, bets):
    if not bets:
        return f"  {name:<30} no bets"
    w = sum(b["won"] for b in bets)
    p2, p4 = sum(pnl(b, COST) for b in bets), sum(pnl(b, STRESS) for b in bets)
    return (f"  {name:<30} bets {len(bets):>3}  won {w:>3} ({w / len(bets):.0%})  avg price "
            f"{sum(b['price'] for b in bets) / len(bets):.2f}  profit +2c ${p2:>8.2f}  +4c ${p4:>8.2f}")


STOP_AT = time.time() + RUN_SECONDS


def main():
    t0 = time.time()
    say(f"#48 EUROLEAGUE SPREADS + TOTALS BACKTEST   {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC")
    rows = E.read(E.GAMES)
    games, preds = predictions(rows)
    say(f"  EuroLeague games with results: {len(games)}   with a usable prediction: "
        f"{sum(1 for p in preds.values() if p and p['ok'])}")
    say("=== 1. POLYMARKET SPREAD / TOTAL MARKETS ===")
    mk = lines_markets()
    for kd in ("spread", "total"):
        v = [m["vol"] for m in mk if m["kind"] == kd]
        say(f"  {kd}: {len(v)} finished markets   money traded: median ${median(v) if v else 0:,.0f}   "
            f"$1k+: {sum(1 for x in v if x >= 1000)}")
    # match each market to a game + check its result against the final score
    matched, agree, disagree, why = [], 0, 0, {}
    for m in mk:
        if m["line"] is None or not m["ko"] or m["team1"] is None:
            why["unreadable"] = why.get("unreadable", 0) + 1
            continue
        if abs(m["line"]) % 1 != 0.5:
            why["whole-number line"] = why.get("whole-number line", 0) + 1
            continue
        best, sc, home1 = None, 0, None
        for g in games.values():
            if abs(g["ko"] - m["ko"]) > 6 * 3600:
                continue
            for h1 in (True, False):
                s = min(same_team(m["team1"], g["home"] if h1 else g["away"]),
                        same_team(m["team2"], g["away"] if h1 else g["home"]))
                if s > sc:
                    best, sc, home1 = g, s, h1
        if not best or sc < 0.75:
            why["no game match"] = why.get("no game match", 0) + 1
            continue
        g = best
        if m["kind"] == "total":
            o0 = m["outs"][0].lower()
            if o0 not in ("over", "under"):
                why["unreadable"] = why.get("unreadable", 0) + 1
                continue
            real = (g["hp"] + g["ap"] > abs(m["line"])) == (o0 == "over")      # does outcome 0 win?
            m["o0_over"] = o0 == "over"
        else:
            # team named in the question carries the line; find which outcome it is
            qteam = re.split(r"\(", m["q"].split(":", 1)[-1])[0].strip()
            s0, s1 = same_team(qteam, m["outs"][0]), same_team(qteam, m["outs"][1])
            if max(s0, s1) < 0.6 or s0 == s1:
                why["unreadable"] = why.get("unreadable", 0) + 1
                continue
            lt = 0 if s0 > s1 else 1                                           # outcome with the line
            t_is_home = same_team(m["outs"][lt], g["home"]) > same_team(m["outs"][lt], g["away"])
            margin_t = (g["hp"] - g["ap"]) if t_is_home else (g["ap"] - g["hp"])
            cover = margin_t + m["line"] > 0
            real = cover if lt == 0 else not cover
            m.update(lt=lt, t_is_home=t_is_home)
        if int(real) == m["a_won"]:
            agree += 1
            m["game"] = g
            matched.append(m)
        else:
            disagree += 1
    rate = agree / max(1, agree + disagree)
    say(f"  matched to a game: {agree + disagree}   result check agrees: {rate:.1%} ({disagree} disagree)   "
        f"skipped: {why}")

    say("=== 2. PRE-GAME PRICES (real trades) ===")
    usable = [m for m in matched if preds.get(m["game"]["gid"]) and preds[m["game"]["gid"]]["ok"]]
    with ThreadPoolExecutor(max_workers=4) as pool:
        prices = list(pool.map(price_before, usable))
    src = {"trade": 0, "no trade": 0, "unsure/out of time": 0}
    for m, p in zip(usable, prices):
        m["p0"] = p
        src["trade" if isinstance(p, float) else "no trade" if p == "" else "unsure/out of time"] += 1
    say(f"  lines with a usable prediction: {len(usable)}   price: {src}")

    bets, brier, allrows = {"spread": [], "total": []}, {"spread": ([], []), "total": ([], [])}, []
    cand = {}
    for m in usable:
        if not isinstance(m.get("p0"), float):
            continue
        g, p = m["game"], preds[m["game"]["gid"]]
        if m["kind"] == "total":
            p_over = 1 - ncdf((abs(m["line"]) - (p["t"] + p["ts"])) / p["tsd"])
            q0 = p_over if m["o0_over"] else 1 - p_over
        else:
            exp_t = (p["m"] + p["ms"]) * (1 if m["t_is_home"] else -1)
            p_cov = 1 - ncdf((-m["line"] - exp_t) / p["msd"])
            q0 = p_cov if m["lt"] == 0 else 1 - p_cov
        p0, won0 = m["p0"], m["a_won"]
        brier[m["kind"]][0].append((q0 - won0) ** 2)
        brier[m["kind"]][1].append((p0 - won0) ** 2)
        allrows.append({"kind": m["kind"], "game": m["title"], "q": m["q"], "line": m["line"], "out0": m["outs"][0],
                        "our0": round(q0, 3), "price0": p0, "won0": won0, "vol": round(m["vol"])})
        for q, price, won, pick in ((q0, p0, won0, m["outs"][0]), (1 - q0, 1 - p0, 1 - won0, m["outs"][1])):
            c = price + COST + m["fee"] * price * (1 - price)
            if 0.03 <= price <= 0.97 and q - c >= EDGE:
                k = (g["gid"], m["kind"])
                if k not in cand or q - c > cand[k][0]:
                    cand[k] = (q - c, {"kind": m["kind"], "day": datetime.fromtimestamp(g["ko"], timezone.utc).date().isoformat(),
                                       "game": m["title"], "market": m["q"], "pick": pick, "q": round(q, 3),
                                       "price": price, "fee": m["fee"], "won": bool(won), "vol": round(m["vol"])})
    for _, b in cand.values():
        bets[b["kind"]].append(b)
    with (HERE / "euro_lines_markets.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["kind", "game", "q", "line", "out0", "our0", "price0", "won0", "vol"])
        w.writeheader()
        w.writerows(allrows)
    with (HERE / "euro_lines_bets.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["kind", "day", "game", "market", "pick", "q", "price", "fee", "won", "vol"])
        w.writeheader()
        w.writerows(sorted(bets["spread"] + bets["total"], key=lambda b: b["day"]))

    say("=== 3. RESULTS ===")
    for kd in ("spread", "total"):
        ours, mkt = brier[kd]
        bs = sorted(bets[kd], key=lambda b: b["day"])
        say(f"  {kd.upper()}S")
        if ours:
            bo, bm = sum(ours) / len(ours), sum(mkt) / len(mkt)
            say(f"    accuracy on {len(ours)} priced lines: ours {bo:.4f}   market {bm:.4f}  (lower = better) -> "
                + ("we are AS GOOD OR BETTER" if bo <= bm else "the MARKET is better"))
        else:
            bo = bm = None
        say("  " + show("all bets", bs))
        say("  " + show("first half (older)", bs[:len(bs) // 2]))
        say("  " + show("second half (newer)", bs[len(bs) // 2:]))
        if len(bs) >= 5:
            lo, hi = luck(bs)
            say(f"    luck test (by game day, 90% range at +2c): ${lo:.0f} to ${hi:.0f}"
                + ("  (crosses 0 = could be luck)" if lo <= 0 else "  (above 0)"))
        p2, p4 = sum(pnl(b, COST) for b in bs), sum(pnl(b, STRESS) for b in bs)
        ok = len(bs) >= 30 and p2 > 0 and p4 > 0 and bo is not None and bo <= bm
        verdict = "UNRELIABLE (market reading wrong)" if rate < 0.95 else ("PROMISING -> paper test" if ok else "FAIL")
        say(f"    VERDICT {kd}s: {verdict}   (30+ bets: {'yes' if len(bs) >= 30 else 'NO'}, +2c profit: "
            f"{'yes' if p2 > 0 else 'NO'}, +4c profit: {'yes' if p4 > 0 else 'NO'}, accuracy: "
            f"{'yes' if bo is not None and bo <= bm else 'NO'})")
    say(f"  (took {(time.time() - t0) / 60:.1f} min)")
    OUT.write_text("\n".join(LINES) + "\n")


if __name__ == "__main__":
    main()
