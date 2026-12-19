"""
pm_bsl_probe.py  --  #46 step 1: Turkish basketball league (BSL) -- is there enough data?
==========================================================================================
No AI, $0, no bets. Answers two questions before anything is built:
 1. POLYMARKET: how far back do BSL game markets go, how many, how much money, and are old
    prices available (needed for an honest backtest)?
 2. RESULTS: which public website gives us BSL game results (scores) for past seasons?
Writes bsl_probe.txt. Run with the backtest button: pm_bsl_probe.py
"""
import re
import sys
import time
import urllib.request
from collections import Counter
from datetime import datetime, timezone

import pm_rewards_scanner as rs

GAMMA, CLOB = "https://gamma-api.polymarket.com", "https://clob.polymarket.com"
LINES = []
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36", "Accept-Language": "en,tr;q=0.8"}


def say(s=""):
    print(s, flush=True)
    LINES.append(s)


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def get_text(url):
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=25) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception as e:
        return type(e).__name__, ""


def polymarket():
    say("=== 1. POLYMARKET ===")
    sports = rs.get_json(f"{GAMMA}/sports") or []
    hits = [s for s in sports if isinstance(s, dict) and re.search(r"bsl|turk|tur\b|super lig|basketbol",
                                                                    " ".join(str(v) for v in s.values()), re.I)]
    say(f"sports list entries: {len(sports)}   matching Turkey/BSL: {len(hits)}")
    for s in hits[:6]:
        say(f"   {s}")
    series = [str(s.get("series")) for s in hits if s.get("series") and str(s.get("sport")) == "bkbsl"]
    say(f"using ONLY the basketball series: {series}   (run 1 also counted Turkish football by mistake)")
    events = []
    for sid in series:
        for closed in ("true", "false"):
            for page in range(42):
                got = rs.get_json(f"{GAMMA}/events", {"series_id": sid, "closed": closed, "limit": 50,
                                                      "offset": page * 50})
                if not isinstance(got, list) or not got:
                    break
                events += [(closed, e) for e in got]
                if len(got) < 50:
                    break
    games = [(c, e) for c, e in events if " vs" in str(e.get("title", "")).lower()]
    say(f"events in those series: {len(events)}   game events ('A vs. B'): {len(games)}")
    if not games:
        return
    months = Counter(str(e.get("startDate") or e.get("endDate"))[:7] for _, e in games)
    say("games per month: " + ", ".join(f"{m}: {n}" for m, n in sorted(months.items())))
    vols = []
    for c, e in games:
        mk = e.get("markets") or []
        main = next((m for m in mk if " vs" in str(m.get("question", "")).lower()), mk[0] if mk else {})
        vols.append(f(main.get("volumeNum")))
    v = sorted(vols)
    say(f"money traded on the main game market: median ${v[len(v) // 2]:,.0f}   "
        f"top quarter ${v[3 * len(v) // 4]:,.0f}   games with $5k+: {sum(x >= 5000 for x in v)} of {len(v)}")
    # old prices available? check 3 finished games, 3 hours before their end
    done = [e for c, e in games if c == "true"]
    for e in done[:2] + done[len(done) // 2:len(done) // 2 + 2] + done[-2:]:
        mk = (e.get("markets") or [{}])[0]
        tok = [str(x) for x in rs.as_list(mk.get("clobTokenIds"))]
        t = None
        for raw in (mk.get("gameStartTime"), e.get("startTime"), mk.get("endDate"), e.get("endDate")):
            txt = str(raw or "").strip().replace(" ", "T").replace("Z", "+00:00")
            txt = re.sub(r"\+00$", "+00:00", txt)
            try:
                t = int(datetime.fromisoformat(txt).timestamp())
                break
            except ValueError:
                continue
        h = rs.get_json(f"{CLOB}/prices-history", {"market": tok[0], "startTs": t - 6 * 3600, "endTs": t,
                                                   "fidelity": 60}) if tok and t else None
        n = len((h or {}).get("history") or []) if isinstance(h, dict) else 0
        say(f"   old prices for '{e.get('title')}' ({str(e.get('startDate'))[:10]}): {n} hourly points in the 6 h before tip-off")


def results():
    say("\n=== 2. RESULTS WEBSITES ===")
    score = re.compile(r"\b(\d{2,3})\s*[-–:]\s*(\d{2,3})\b")
    cands = [
        "https://beinsports.com.tr/lig/basketbol-super-ligi/fikstur",
        "https://beinsports.com.tr/lig/basketbol-super-ligi/fikstur/2025-2026",
        "https://beinsports.com.tr/lig/basketbol-super-ligi/puan-durumu",
        "https://beinsports.com.tr/lig/basketbol-super-ligi/ozet/2025-2026/12",
        "https://www.basketball-reference.com/international/turkey-super-league/2026-schedule.html",
        "https://www.basketball-reference.com/international/turkey-super-league/2025-schedule.html",
        "https://www.eurobasket.com/Turkey/basketball-League-BSL-Games.aspx",
        "https://www.tbf.org.tr/ligler/bsl-2025-2026/fikstur",
        "https://www.tbf.org.tr/ligler/bsl-2026-2027/fikstur",
        "https://www.proballers.com/basketball/league/86/turkey-bsl/schedule",
    ]
    for u in ("https://www.basketball-reference.com/international/turkey-super-league/2026-schedule.html",):
        st, txt = get_text(u)
        rows = re.findall(r'data-stat="(?:visitor_pts|home_pts|pts|opp_pts)"[^>]*>(\d{2,3})<', txt)
        say(f"basketball-reference score cells found: {len(rows)}   sample: {rows[:8]}")
        tbl = re.search(r'<table[^>]*id="([^"]+)"', txt)
        say(f"   first table id: {tbl.group(1) if tbl else None}   'data-stat' names seen: "
            f"{sorted(set(re.findall(r'data-stat="([a-z_]+)"', txt)))[:25]}")
    for u in cands:
        st, txt = get_text(u)
        n = len([m for m in score.finditer(txt) if 50 <= int(m.group(1)) <= 140 and 50 <= int(m.group(2)) <= 140])
        teams = len(re.findall(r"Fenerbah|Anadolu Efes|Galatasaray|Be[sş]ikta[sş]|Karşıyaka|Karsiyaka|Tofa[sş]", txt))
        say(f"{str(st):>4}  {len(txt):>8,} chars  score-like {n:4d}  team names {teams:4d}  {u}")
        time.sleep(1)


def main():
    rs.HARD_DEADLINE[0] = time.time() + 20 * 60
    say(f"#46 BSL PROBE   {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC")
    polymarket()
    results()
    say(f"\nrequests: {rs.STATS}")
    open("bsl_probe.txt", "w").write("\n".join(LINES) + "\n")


if __name__ == "__main__":
    sys.exit(main())
