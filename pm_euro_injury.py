"""
pm_euro_injury.py  --  #37b: the EuroLeague paper bot + an injury check (runs right after #37)
===============================================================================================
#37 bets when its ratings say a team is underpriced. Its blind spot: it does not know who is
injured, so some "underpriced" teams are really just missing their star. #37b takes every bet
#37 places and does one extra step before agreeing to it:

  1. STATS  (free) -- from the official box scores (euro_players.csv), the team's 3 KEY players:
                      last 10 games, importance = average minutes x share of the team's
                      possessions used (shots + 0.44 x free throws + turnovers). A player who missed
                      the team's last 3 games is NOT counted -- the ratings already reflect that.
  2. NEWS   (AI, ~3-5c) -- Claude searches ONLY trusted basketball sites (BasketNews, Eurohoops,
                      Sportando, the official EuroLeague site) for both teams' key players:
                      OUT / DOUBTFUL / PLAYING / UNKNOWN, with the source link.
  3. DECISION (locked 24 Nov) -- skip the bet if ANY key player of the team we would bet on is OUT.
                      Otherwise #37b makes exactly #37's bet (same price, same $20).
The opponent's injuries are recorded too (no effect on the decision -- data for later).
VERDICT: compare #37b with #37 on the same games once #37 reaches 60 settled bets.
Cost cap: $3 a month (eb_cost.csv). Files: eb_bets.csv, eb_cost.csv.
"""
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pm_euro_boxes as boxes
from pm_hoops_download import same_team

HERE = Path(__file__).resolve().parent
PAPER, PLAYERS, GAMES = HERE / "euro_paper_bets.csv", HERE / "euro_players.csv", HERE / "euro_games.csv"
BETS, COST = HERE / "eb_bets.csv", HERE / "eb_cost.csv"
API = "https://api.anthropic.com/v1/messages"
MODEL, PRICE_IN, PRICE_OUT, SEARCH_USD = "claude-haiku-5-5", 0.10, 0.50, 0.01
MONTH_CAP = 3.0
SITES = ["basketnews.com", "eurohoops.net", "sportando.basketball", "euroleaguebasketball.net"]
B_FIELDS = ["placed", "ko", "game", "cid", "team", "el_team", "el_opp", "cost", "shares", "key_players",
            "opp_key_players", "statuses", "opp_statuses", "sources", "decision", "note", "status", "pnl", "check_usd"]


def now():
    return datetime.now(timezone.utc)


def read(p):
    if not p.exists():
        return []
    with p.open(newline="") as f:
        return list(csv.DictReader(f))


def write(p, fields, rows):
    tmp = p.with_suffix(".tmp")
    with tmp.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    tmp.replace(p)


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def nice(name):
    """'LARKIN, SHANE' -> 'Shane Larkin'"""
    if "," in str(name):
        last, first = [s.strip() for s in str(name).split(",", 1)]
        return f"{first.title()} {last.title()}"
    return str(name).title()


# ---------------------------------------------------------------------------- 1. STATS
def el_name(poly_team, names):
    best = max(names, key=lambda n: same_team(poly_team, n), default=None)
    return best if best and same_team(poly_team, best) >= 0.6 else None


def key_players(team, players, before_ko):
    rows = [r for r in players if r["team"] == team and int(f(r["ko"])) < before_ko]
    gids = sorted({(int(f(r["ko"])), r["gid"]) for r in rows})[-10:]
    if len(gids) < 3:
        return []
    last3 = {g for _, g in gids[-3:]}
    keep = {g for _, g in gids}
    use, mins, recent, name = {}, {}, {}, {}
    team_use = 0.0
    for r in rows:
        if r["gid"] not in keep:
            continue
        u = f(r["fga2"]) + f(r["fga3"]) + 0.44 * f(r["fta"]) + f(r["tov"])
        pid = r["player_id"] or r["player"]
        name[pid] = r["player"]
        mins[pid] = mins.get(pid, 0.0) + f(r["min"])
        use[pid] = use.get(pid, 0.0) + u
        team_use += u
        if r["gid"] in last3 and f(r["min"]) > 0:
            recent[pid] = True
    n = len(gids)
    score = {p: (mins[p] / n) * (use[p] / team_use if team_use else 0) for p in mins if recent.get(p)}
    top = sorted(score, key=lambda p: -score[p])[:3]
    return [(nice(name[p]), round(mins[p] / n, 1)) for p in top]


# ---------------------------------------------------------------------------- 2. NEWS
def month_cost(cost_file=COST):
    m = now().strftime("%Y-%m")
    return sum(f(r["usd"]) for r in read(cost_file) if str(r.get("time", "")).startswith(m))


def ask(key, prompt, sites=SITES, uses=2, tokens=2500):
    body = {"model": MODEL, "max_tokens": tokens, "messages": [{"role": "user", "content": prompt}],
            "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": uses, "allowed_domains": sites}]}
    msgs, text, usd, waited = body["messages"], "", 0.0, False
    dropped = []
    for _ in range(7):
        req = urllib.request.Request(API, data=json.dumps(body).encode(), method="POST", headers={
            "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                j = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code in (429, 529) and not waited:
                waited = True
                time.sleep(30)
                continue
            try:
                msg = json.loads(e.read().decode()).get("error", {}).get("message", "")
            except Exception:
                msg = ""
            if e.code == 400 and "not accessible" in msg:
                # 10 Dec fix: some news sites block AI search tools, and ONE such site makes the
                # whole search fail. Drop the sites the error names and try again at once.
                tool = body["tools"][0]
                bad = [d for d in re.findall(r"'([a-z0-9.\-]+\.[a-z]{2,})'", msg) if d in tool["allowed_domains"]]
                if bad:
                    tool["allowed_domains"] = [d for d in tool["allowed_domains"] if d not in bad]
                    dropped += bad
                    print(f"    (sites that block AI search, dropped: {', '.join(bad)})")
                    continue
            return text, usd, f"API error {e.code}: {msg[:150]}"
        except Exception as e:
            return text, usd, f"API error {type(e).__name__}: {str(e)[:80]}"
        u = j.get("usage") or {}
        usd += (int(u.get("input_tokens") or 0) * PRICE_IN + int(u.get("output_tokens") or 0) * PRICE_OUT) / 1e6
        usd += int((u.get("server_tool_use") or {}).get("web_search_requests") or 0) * SEARCH_USD
        text += "".join(c.get("text", "") for c in j.get("content", []) if c.get("type") == "text")
        if j.get("stop_reason") == "pause_turn":
            body["messages"] = msgs + [{"role": "assistant", "content": j.get("content", [])}]
            continue
        return text, usd, "" if text.strip() else "empty reply"
    return text, usd, "empty reply (kept pausing)"


PROMPT = """Today is {today} (UTC). Your training knowledge is older than today: trust dated news you find.
EuroLeague game: {team} vs {opp}, tip-off {tip} UTC.

Check the LATEST injury / availability news (last 3 days) for these players:
{team}: {mine}
{opp}: {theirs}

Search only basketball news (the search is limited to trusted sites). For EACH player write exactly
one line:  PLAYER NAME | STATUS | source link
STATUS must be one of: OUT (ruled out / injured / suspended for this game), DOUBTFUL, PLAYING
(no news of any problem, or confirmed fit), UNKNOWN (you found nothing either way).
Write nothing else after the lines."""


# #37c (added 6 Dec): the same 4 sites + LOCAL media of each club's country, up to 3 searches,
# and the question turned around: "who is MISSING tonight?" instead of "check these 3 players".
SITES_C = SITES + ["marca.com", "as.com", "mundodeportivo.com",            # Spain
                   "sdna.gr", "gazzetta.gr",                                 # Greece
                   "fanatik.com.tr", "basketfaul.com",                       # Turkey
                   "sportklub.rs", "mozzartsport.com",                       # Serbia
                   "basketnews.lt",                                          # Lithuania
                   "sport5.co.il",                                           # Israel
                   "gazzetta.it", "lequipe.fr", "kicker.de"]                 # Italy, France, Germany
PROMPT_C = """Today is {today} (UTC). Your training knowledge is older than today: trust dated news you find.
EuroLeague game: {team} vs {opp}, tip-off {tip} UTC.

Find out WHO IS MISSING tonight for BOTH teams: injured, ill, suspended, or rested. Search the latest
team news (last 3 days), including local-language sports media of each club's country.
Then answer in exactly this form, nothing else after it:
{team} key players -- one line each:  PLAYER NAME | STATUS | source link
{mine_lines}
{opp} key players -- one line each:  PLAYER NAME | STATUS | source link
{theirs_lines}
OTHER OUT: names of any other players ruled out (or "none")
STATUS must be one of: OUT, DOUBTFUL, PLAYING (no problem reported, or confirmed fit), UNKNOWN."""


def parse_status(text, names):
    out, src = {}, []
    for line in text.splitlines():
        parts = [p.strip(" *-`") for p in line.split("|")]
        if len(parts) < 2:
            continue
        st = parts[1].upper()
        st = next((s for s in ("OUT", "DOUBTFUL", "PLAYING", "UNKNOWN") if s in st), None)
        if not st:
            continue
        for n in names:
            last = n.split()[-1].lower()
            if last in parts[0].lower() and n not in out:
                out[n] = st
                if len(parts) > 2 and parts[2]:
                    src.append(parts[2][:120])
    return {n: out.get(n, "UNKNOWN") for n in names}, src


# ---------------------------------------------------------------------------- 3. DECISION + record
def settle(eb, paper):
    by = {(b["cid"], b["team"]): b for b in paper}
    for b in eb:
        p = by.get((b["cid"], b["team"]))
        if p and p["status"] in ("won", "lost") and b["status"] == "open":
            b["status"], b["pnl"] = p["status"], (p["pnl"] if b["decision"] == "BET" else "")
    return eb


def accuracy(eb, players):
    """After a game: compare what the check said with who actually played (official box score)."""
    by_team = {}
    for r in players:
        by_team.setdefault(r["team"], []).append(r)
    hit = miss = false_alarm = right_playing = 0
    for b in eb:
        if b["status"] not in ("won", "lost"):
            continue
        for team_col, st_col in (("el_team", "statuses"), ("el_opp", "opp_statuses")):
            rows = [r for r in by_team.get(b[team_col], []) if abs(f(r["ko"]) - f(b["ko"])) < 86400]
            if not rows or not b.get(st_col):
                continue
            played = {nice(r["player"]) for r in rows if f(r["min"]) > 0}
            for part in b[st_col].split("; "):
                if ": " not in part:
                    continue
                name, st = part.rsplit(": ", 1)
                did = name in played
                if st == "OUT":
                    hit, false_alarm = hit + (not did), false_alarm + did
                else:
                    miss, right_playing = miss + (not did), right_playing + did
    return hit, miss, false_alarm, right_playing


def report(eb, paper, label="#37b", cost_file=COST, players=()):
    done = [b for b in eb if b["status"] in ("won", "lost")]
    took = [b for b in done if b["decision"] == "BET"]
    skip = [b for b in done if b["decision"] != "BET"]
    by = {(b["cid"], b["team"]): b for b in paper}
    pnl37 = sum(f(by[(b["cid"], b["team"])]["pnl"]) for b in done if (b["cid"], b["team"]) in by)
    print(f"\n{label} INJURY CHECK{' (RETIRED 16 Dec)' if label in RETIRED else ''}   checked {len(eb)} of #37's bets   settled {len(done)}")
    if done:
        skip_pnl = sum(f(by[(b["cid"], b["team"])]["pnl"]) for b in skip if (b["cid"], b["team"]) in by)
        print(f"  same games: #37 ${pnl37:+.2f}   {label} ${sum(f(b['pnl']) for b in took):+.2f}")
        print(f"  bets {label} skipped: {len(skip)} -- {sum(b['status'] == 'won' for b in skip)} of them won; "
              f"they made ${skip_pnl:+.2f} for #37 (negative = skipping them helped)")
    hit, miss, fa, ok = accuracy(eb, players)
    if hit + miss + fa + ok:
        print(f"  ACCURACY vs box scores: absences caught {hit}, absences MISSED {miss}, false alarms {fa}, "
              f"correctly playing {ok}")
    print(f"  injury-check cost this month: ${month_cost(cost_file):.2f} (cap ${MONTH_CAP:.0f})")


RETIRED = {"#37c"}   # 16 Dec: 2 technical failures + a costly false alarm from a LAST-SEASON injury
                     # report (Jokubaitis "out", played 20 min; skipped a +$154 win). #37b kept.
VARIANTS = [  # label, bets file, cost file, sites, searches, prompt
    ("#37b", BETS, COST, SITES, 2, "B"),
    ("#37c", HERE / "ec_bets.csv", HERE / "ec_cost.csv", SITES_C, 3, "C"),
]


def run_variant(label, bets_file, cost_file, sites, uses, kind, paper, players, names, key):
    eb = settle(read(bets_file), paper)
    done = {(b["cid"], b["team"]) for b in eb}
    todo = [b for b in paper if (b["cid"], b["team"]) not in done and b["status"] == "open"
            and int(f(b["ko"])) > time.time()]
    if label in RETIRED:
        todo = []                          # retired: old checks still settle and report, no new ones
    for b in todo:
        home, away = [s.strip() for s in b["game"].split(" vs. ")] if " vs. " in b["game"] else (b["team"], "")
        opp_poly = away if same_team(b["team"], home) >= same_team(b["team"], away) else home
        me, opp = el_name(b["team"], names), el_name(opp_poly, names)
        mine = key_players(me, players, int(f(b["ko"]))) if me else []
        theirs = key_players(opp, players, int(f(b["ko"]))) if opp else []
        row = {"placed": now().isoformat(timespec="seconds"), "ko": b["ko"], "game": b["game"], "cid": b["cid"],
               "team": b["team"], "el_team": me or "?", "el_opp": opp or "?", "cost": b["cost"], "shares": b["shares"],
               "key_players": "; ".join(f"{n} ({m} min)" for n, m in mine),
               "opp_key_players": "; ".join(f"{n} ({m} min)" for n, m in theirs), "status": "open", "pnl": ""}
        if not mine:
            row.update(decision="BET", note="no player data -- same as #37", check_usd=0)
        elif not key:
            row.update(decision="BET", note="no API key -- same as #37", check_usd=0)
        elif month_cost(cost_file) >= MONTH_CAP:
            row.update(decision="BET", note="monthly cap reached -- same as #37", check_usd=0)
        else:
            tip = datetime.fromtimestamp(int(f(b["ko"])), timezone.utc).strftime("%Y-%m-%d %H:%M")
            args = dict(today=now().strftime("%Y-%m-%d"), team=me, opp=opp or opp_poly, tip=tip)
            if kind == "C":
                prompt = PROMPT_C.format(**args, mine_lines="\n".join(n for n, _ in mine),
                                         theirs_lines="\n".join(n for n, _ in theirs) or "(no data)")
            else:
                prompt = PROMPT.format(**args, mine=", ".join(n for n, _ in mine),
                                       theirs=", ".join(n for n, _ in theirs) or "(no data)")
            text, usd, err = ask(key, prompt, sites, uses, 4000 if kind == "C" else 2500)   # 11 Dec: #37c reads more, needs room
            with cost_file.open("a", newline="") as fh:
                w = csv.writer(fh)
                if fh.tell() == 0:
                    w.writerow(["time", "game", "usd"])
                w.writerow([now().isoformat(timespec="seconds"), b["game"], round(usd, 5)])
            st, src = parse_status(text, [n for n, _ in mine])
            ost, osrc = parse_status(text, [n for n, _ in theirs])
            other = next((l.split(":", 1)[1].strip() for l in text.splitlines() if l.upper().startswith("OTHER OUT")), "")
            out = [n for n, s in st.items() if s == "OUT"]
            row.update(statuses="; ".join(f"{n}: {s}" for n, s in st.items()),
                       opp_statuses="; ".join(f"{n}: {s}" for n, s in ost.items()),
                       sources=(" ".join(src + osrc) + (f" | other out: {other}" if other else ""))[:400],
                       check_usd=round(usd, 4), decision="SKIP" if out else "BET",
                       note=("key player OUT: " + ", ".join(out)) if out else
                       (f"check failed: {err[:80]} -- same as #37" if err else "no key player out"))
        eb.append(row)
        print(f"  {label} {b['game']}: #37 bets {b['team']} -> {row['decision']} ({row['note']})   "
              f"[{row.get('statuses') or row['key_players']}]")
    write(bets_file, B_FIELDS, settle(eb, paper))
    report(eb, paper, label, cost_file, players)


def main():
    boxes.RUN_SECONDS = 90                                 # top up new box scores (usually 0-4 games)
    try:
        boxes.main()
    except Exception as e:
        print(f"  box score top-up skipped: {type(e).__name__}")
    paper, players = read(PAPER), read(PLAYERS)
    names = sorted({r["team"] for r in players})
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()   # 25 Nov fix: the secret ends with a line break
    for v in VARIANTS:
        run_variant(*v, paper, players, names, key)


if __name__ == "__main__":
    sys.exit(main())
