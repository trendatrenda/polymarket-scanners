"""
pm_europe_probe.py  --  #44 PROBE: where is there real money in European / Balkan markets?
=============================================================================================
No AI, $0, no bets. Scans Polymarket events (open now + finished in the last 180 days) and
sorts them into groups: politics per European / Balkan country, and European sports beyond the
big football leagues (domestic basketball leagues, EuroCup, handball, volleyball, smaller
football leagues). For every group it prints:
  * how many events and markets (open now / finished in 180 days -> how often they come up)
  * money traded (total, and the typical market)
  * for open markets: how many have a REAL order book (buy/sell gap of 6c or less)
Writes ep_results.txt and ep_markets.csv. Run with the backtest button: pm_europe_probe.py
"""
import csv
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import pm_rewards_scanner as rs

GAMMA = "https://gamma-api.polymarket.com"
LINES = []

SPORTS = [   # (group, pattern) -- checked first, in this order
    ("basketball: EuroLeague", r"euroleague"),
    ("basketball: EuroCup / Champions League", r"eurocup|basketball champions league|\bfiba europe"),
    ("basketball: Spain ACB", r"\bacb\b|liga endesa"),
    ("basketball: Turkey BSL", r"basketbol s[uü]per|\bbsl\b|turkish (basketball )?super league"),
    ("basketball: Greece", r"greek basket|basket league|\besake\b"),
    ("basketball: Italy", r"lega basket|serie a basket|\blba\b"),
    ("basketball: Germany / France", r"\bbbl\b|easycredit|betclic [eé]lite|lnb|pro a\b"),
    ("basketball: ABA / Balkans", r"\baba\b|adriatic|kls|prva liga|macedonia.*(basket|liga)"),
    ("handball", r"handball|\behf\b"),
    ("volleyball", r"volleyball|\bcev\b"),
    ("football: Netherlands / Portugal / Belgium", r"eredivisie|primeira liga|liga portugal|jupiler|belgian pro league"),
    ("football: Turkey / Greece", r"s[uü]per lig|super league greece|greek super league"),
    ("football: Scotland / Austria / Switzerland", r"scottish premiership|austrian bundesliga|swiss super league"),
    ("football: Poland / Czech / Nordics", r"ekstraklasa|czech (first )?league|chance liga|allsvenskan|eliteserien|danish superliga|veikkausliiga"),
    ("football: Balkans", r"serbian superliga|super liga srbije|\bhnl\b|supersport hnl|prvaliga|bulgarian (first|parva)|liga 1 romania|superliga romania"),
]
POLITICS = [  # (group, pattern) -- only if not sports
    ("politics: Serbia", r"serbia|vu[cč]i[cć]|belgrade"),
    ("politics: Croatia", r"croatia|zagreb|plenkovi"),
    ("politics: Bosnia / Montenegro / Kosovo / Albania / N. Macedonia",
     r"bosnia|montenegr|kosovo|albania|north macedonia|macedonia|mickoski"),
    ("politics: Slovenia", r"slovenia"),
    ("politics: Bulgaria", r"bulgaria"),
    ("politics: Romania / Moldova", r"romania|moldova"),
    ("politics: Greece / Cyprus", r"greece|greek|mitsotakis|cyprus"),
    ("politics: Hungary", r"hungary|orb[aá]n|magyar p[eé]ter|tisza"),
    ("politics: Poland / Czech / Slovakia", r"poland|polish|tusk|nawrocki|czech|babi[sš]|slovakia|fico"),
    ("politics: Germany / Austria", r"germany|german|merz|afd|bundestag|austria|austrian"),
    ("politics: France", r"france|french|macron|le pen|bardella|melenchon"),
    ("politics: Italy / Spain / Portugal", r"italy|italian|meloni|spain|spanish|s[aá]nchez|psoe|portugal|portuguese"),
    ("politics: Netherlands / Belgium / Nordics / Baltics / Ireland",
     r"netherlands|dutch|belgium|belgian|sweden|norway|denmark|finland|iceland|estonia|latvia|lithuania|ireland|irish"),
    ("politics: EU institutions", r"european union|\beu\b|european commission|von der leyen|european parliament|eurozone|\becb\b"),
]
SPORT_WORDS = re.compile(r"\bvs\.?\b|\bwin\b.*\b(match|game|cup|league|title)\b|\bfc\b|\bbc\b|\bkk\b", re.I)


def say(s=""):
    print(s, flush=True)
    LINES.append(s)


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def group_of(ev):
    tags = " ".join(str(t.get("label", "")) for t in (ev.get("tags") or []) if isinstance(t, dict))
    text = f"{ev.get('title', '')} {ev.get('slug', '')} {tags}".lower()
    for g, pat in SPORTS:
        if re.search(pat, text):
            return g
    if SPORT_WORDS.search(text) or re.search(r"\bsports?\b|soccer|football|basketball|nba|nfl|tennis", text):
        return None                                            # other sports: not our targets
    for g, pat in POLITICS:
        if re.search(pat, text):
            return g
    return None


def scan(closed, days_from, days_to, step, stop):
    now = datetime.now(timezone.utc)
    out, seen = [], set()
    for k in range(days_from, days_to, step):
        lo, hi = now + timedelta(days=k), now + timedelta(days=k + step)
        for page in range(42):
            if time.time() > stop:
                return out
            got = rs.get_json(f"{GAMMA}/events", {"closed": "true" if closed else "false",
                                                  **({} if closed else {"active": "true"}),
                                                  "limit": 50, "offset": page * 50,
                                                  "end_date_min": lo.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                                  "end_date_max": hi.strftime("%Y-%m-%dT%H:%M:%SZ")})
            if not isinstance(got, list) or not got:
                break
            for ev in got:
                if ev.get("id") in seen:
                    continue
                seen.add(ev.get("id"))
                g = group_of(ev)
                if g:
                    out.append((g, ev))
            if len(got) < 50:
                break
    return out


def main():
    t0 = time.time()
    rs.HARD_DEADLINE[0] = t0 + 100 * 60
    open_ev = scan(False, -2, 365, 5, t0 + 40 * 60)            # open now: ending in the next year
    done_ev = scan(True, -180, 0, 3, t0 + 90 * 60)             # finished in the last 180 days
    stats, rows = {}, []
    for kind, evs in (("open", open_ev), ("done", done_ev)):
        for g, ev in evs:
            s = stats.setdefault(g, {"open_ev": 0, "open_mk": 0, "open_vol": [], "real_book": 0, "done_ev": 0,
                                     "done_mk": 0, "done_vol": [], "examples": []})
            s[f"{kind}_ev"] += 1
            for m in ev.get("markets") or []:
                vol = f(m.get("volumeNum") or m.get("volume"))
                s[f"{kind}_mk"] += 1
                s[f"{kind}_vol"].append(vol)
                if kind == "open":
                    b, a = f(m.get("bestBid")), f(m.get("bestAsk"))
                    if 0 < b < a < 1 and a - b <= 0.06:
                        s["real_book"] += 1
                rows.append({"kind": kind, "group": g, "event": str(ev.get("title"))[:100],
                             "market": str(m.get("question"))[:120], "volume": round(vol),
                             "end": str(m.get("endDate"))[:10], "bid": m.get("bestBid"), "ask": m.get("bestAsk")})
            if len(s["examples"]) < 3:
                s["examples"].append(f"{str(ev.get('title'))[:60]} (${sum(f(m.get('volumeNum')) for m in ev.get('markets') or []):,.0f})")

    def med(v):
        v = sorted(v)
        return v[len(v) // 2] if v else 0

    say(f"#44 EUROPE / BALKAN PROBE   run {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC")
    say(f"events found: open now {len(open_ev)}, finished in the last 180 days {len(done_ev)}\n")
    say(f"{'group':58s} {'OPEN: events mkts  real-book  typical$':>40s}   {'LAST 180 DAYS: events mkts  total$  typical$':>48s}")
    for g, s in sorted(stats.items(), key=lambda kv: -(sum(kv[1]['done_vol']) + sum(kv[1]['open_vol']))):
        say(f"{g:58s} {s['open_ev']:6d} {s['open_mk']:5d} {s['real_book']:6d}   {med(s['open_vol']):10,.0f}"
            f"      {s['done_ev']:6d} {s['done_mk']:5d} {sum(s['done_vol']):12,.0f} {med(s['done_vol']):9,.0f}")
    say("\nexamples per group:")
    for g, s in sorted(stats.items()):
        say(f"  {g}: " + " | ".join(s["examples"]))
    with open("ep_markets.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["kind", "group", "event", "market", "volume", "end", "bid", "ask"])
        w.writeheader()
        w.writerows(rows)
    say(f"\nrequests: {rs.STATS}   time: {int(time.time() - t0)} s")
    open("ep_results.txt", "w").write("\n".join(LINES) + "\n")


if __name__ == "__main__":
    sys.exit(main())
