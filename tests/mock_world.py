"""Simulated Torvik / ESPN / Odds API responses for offline end-to-end tests (CBB_MOCK=1)."""
import csv
import datetime as dt
import gzip
import hashlib
import io
import json
import os
import re
from types import SimpleNamespace
from urllib.parse import urlparse

import numpy as np

# (Torvik name, ESPN location, ESPN nickname)
NAMES = [("Connecticut", "UConn", "Huskies"), ("Miami FL", "Miami", "Hurricanes"), ("Miami OH", "Miami (OH)", "RedHawks"),
         ("N.C. State", "NC State", "Wolfpack"), ("Michigan St.", "Michigan State", "Spartans"),
         ("Mississippi", "Ole Miss", "Rebels"), ("Saint Mary's", "Saint Mary's", "Gaels"), ("St. John's", "St. John's", "Red Storm"),
         ("Louisiana Monroe", "UL Monroe", "Warhawks"), ("Illinois Chicago", "UIC", "Flames"), ("BYU", "BYU", "Cougars"),
         ("Air Force", "Air Force", "Falcons"), ("Colorado", "Colorado", "Buffaloes"), ("Utah St.", "Utah State", "Aggies"),
         ("San Jose St.", "San José State", "Spartans"), ("Hawaii", "Hawai'i", "Rainbow Warriors"),
         ("Texas A&M Corpus Chris", "Texas A&M-Corpus Christi", "Islanders"), ("Cal St. Fullerton", "Cal State Fullerton", "Titans"),
         ("Appalachian St.", "App State", "Mountaineers"), ("Penn", "Pennsylvania", "Quakers")]
for i in range(100):
    NAMES.append((f"Team{i:02d} St.", f"Team{i:02d} State", f"Mascots{i:02d}"))
N = len(NAMES)
NON_D1 = ("Div2 College", "Div2 College", "Bears")
CONF = [f"C{i % 10}" for i in range(N)]


def rng(*key):
    h = int(hashlib.md5("|".join(map(str, key)).encode()).hexdigest()[:8], 16)
    return np.random.default_rng(h)


def truth(season):
    r = rng("truth", season)
    o = 105 + r.normal(0, 7, N)
    d = 105 + r.normal(0, 7, N)
    t = 68 + r.normal(0, 3, N)
    return o, d, t


def now():
    return dt.datetime.fromisoformat(os.environ["CBB_NOW"]).astimezone(dt.timezone.utc)


def season_of(d):
    return d.year + 1 if d.month >= 8 else d.year


def schedule(date):
    """Deterministic games for a date: list of (gid, hi, ai, neutral, conf). -1 = non-D1 opponent."""
    s = season_of(date)
    start, end = dt.date(s - 1, 11, 4), dt.date(s, 3, 15)
    if not (start <= date <= end):
        return []
    r = rng("sched", date)
    perm = r.permutation(N)
    k = int(r.integers(14, 30))
    out = []
    for j in range(k):
        hi, ai = int(perm[2 * j]), int(perm[2 * j + 1])
        if j == 0 and date.month == 11:
            ai = -1
        gid = f"{date:%Y%m%d}{j:03d}"
        out.append((gid, hi, ai, bool(r.random() < 0.08), bool(date.month in (1, 2, 3) and r.random() < 0.8)))
    return out


def expected(season, hi, ai, neutral, date):
    o, d, t = truth(season)
    poss = t[hi] * t[ai] / 68
    eh, ea = o[hi] * d[ai] / 105, o[ai] * d[hi] / 105
    hca = 0 if neutral else 3.2 + (1.5 if NAMES[hi][0] in ("Air Force", "Colorado", "BYU", "Utah St.") else 0)
    early = 4 if (date - dt.date(season - 1, 11, 1)).days < 21 else 0
    return (eh - ea) * poss / 100 + hca, (eh + ea) * poss / 100 + early


def result(season, gid, hi, ai, neutral, date):
    m, t = expected(season, hi, ai, neutral, date)
    r = rng("res", gid)
    margin = round(m + r.normal(0, 10))
    total = round(t + r.normal(0, 10))
    hs = max(40, (total + margin) // 2)
    as_ = max(35, total - hs)
    return int(hs), int(as_)


def team_json(i, score=None):
    if i < 0:
        tn, loc, nick = NON_D1
        tid = "99999"
    else:
        tn, loc, nick = NAMES[i]
        tid = str(1000 + i)
    abbr = re.sub(r"[^A-Z]", "", loc.upper())[:4] or "TM"
    return {"homeAway": None, "score": None if score is None else str(score),
            "team": {"id": tid, "location": loc, "name": nick, "displayName": f"{loc} {nick}",
                     "shortDisplayName": loc, "abbreviation": abbr + str(i)}}


def resp(obj, status=200, headers=None, raw=None):
    content = raw if raw is not None else json.dumps(obj).encode()
    return SimpleNamespace(status=status, content=content, headers=headers or {}, url="")


def torvik_table(date):
    s = season_of(date)
    o, d, t = truth(s)
    days = max(0, (date - dt.date(s - 1, 11, 1)).days)
    noise = 6 / (1 + days / 25)
    r = rng("tv", date)
    eo, ed, et = o + r.normal(0, noise, N), d + r.normal(0, noise, N), t + r.normal(0, noise / 3, N)
    rows = []
    for i in range(N):
        row = [0] * 45
        row[0], row[1], row[2], row[3] = i + 1, NAMES[i][0], CONF[i], "5-2"
        row[4], row[5], row[6], row[7] = round(eo[i], 2), 0, round(ed[i], 2), 0
        row[8] = round(1 / (1 + np.exp(-(eo[i] - ed[i]) / 8)), 4)
        row[15] = round(float(r.uniform(0.3, 0.8)), 4)
        row[44] = round(et[i], 2)
        rows.append(row)
    return rows


def scoreboard(date):
    n = now()
    evs = []
    for gid, hi, ai, neu, conf in schedule(date):
        s = season_of(date)
        start = dt.datetime.combine(date, dt.time(23, 0), tzinfo=dt.timezone.utc) + dt.timedelta(minutes=int(gid[-3:]) * 7)
        done = start + dt.timedelta(hours=2) < n
        hs, as_ = result(s, gid, hi, ai, neu, date) if ai >= 0 else (80, 60)
        h, a = team_json(hi, hs if done else None), team_json(ai, as_ if done else None)
        h["homeAway"], a["homeAway"] = "home", "away"
        m, t = expected(s, hi, ai, neu, date) if ai >= 0 else (20, 140)
        r = rng("line", gid)
        line = round((m + r.normal(0, 2.0)) * 2) / 2
        tot = round((t + r.normal(0, 2.0)) * 2) / 2
        fav = h if line > 0 else a
        odds = [{"provider": {"name": "ESPN BET"}, "details": f'{fav["team"]["abbreviation"]} -{abs(line):g}' if line else "EVEN",
                 "overUnder": tot, "spread": -line}] if r.random() < 0.85 else []
        evs.append({"id": gid, "date": start.isoformat().replace("+00:00", "Z"),
                    "competitions": [{"neutralSite": neu, "conferenceCompetition": conf, "competitors": [h, a], "odds": odds,
                                      "status": {"type": {"state": "post" if done else "pre", "completed": done}}}]})
    return {"events": evs}


def summary(gid):
    date = dt.datetime.strptime(gid[:8], "%Y%m%d").date()
    g = next((x for x in schedule(date) if x[0] == gid), None)
    if not g:
        return None
    _, hi, ai, neu, _ = g
    s = season_of(date)
    hs, as_ = result(s, gid, hi, ai, neu, date) if ai >= 0 else (80, 60)
    teams = []
    for i, pts in ((hi, hs), (ai, as_)):
        r = rng("box", gid, i)
        fta = int(r.integers(12, 30)); ftm = int(fta * 0.7)
        tpa = int(r.integers(15, 30)); tpm = int(tpa * r.uniform(0.25, 0.42))
        fgm2 = max(5, (pts - ftm - 3 * tpm) // 2)
        fga = fgm2 + tpm + int(r.integers(25, 35))
        stats = [{"name": "fieldGoalsMade-fieldGoalsAttempted", "displayValue": f"{fgm2 + tpm}-{fga}"},
                 {"name": "threePointFieldGoalsMade-threePointFieldGoalsAttempted", "displayValue": f"{tpm}-{tpa}"},
                 {"name": "freeThrowsMade-freeThrowsAttempted", "displayValue": f"{ftm}-{fta}"},
                 {"name": "offensiveRebounds", "displayValue": str(int(r.integers(5, 15)))},
                 {"name": "defensiveRebounds", "displayValue": str(int(r.integers(18, 30)))},
                 {"name": "turnovers", "displayValue": str(int(r.integers(8, 18)))}]
        teams.append({"team": team_json(i)["team"], "statistics": stats})
    players = []
    for i, pts in ((hi, hs), (ai, as_)):
        r = rng("pl", gid, i)
        ath = []
        for j in range(9):
            mins = max(4, 34 - 3.5 * j + r.normal(0, 3))
            p = max(0, round(pts * (0.24 - 0.022 * j) + r.normal(0, 3)))
            fga = max(1, round(p / 1.1 + r.normal(0, 1))); fgm = min(fga, round(p / 2.3))
            ath.append({"athlete": {"id": f"{1000 + i}{j}", "displayName": f"Player {i}-{j}"},
                        "stats": [f"{mins:.0f}", f"{fgm}-{fga}", "1-3", "2-3", "1", "3", "4", "2", "1", "0", "2", "2", str(p)]})
        players.append({"team": team_json(i)["team"], "statistics": [{"labels": ["MIN", "FG", "3PT", "FT", "OREB", "DREB", "REB", "AST", "STL", "BLK", "TO", "PF", "PTS"], "athletes": ath}]})
    return {"boxscore": {"teams": teams, "players": players}, "pickcenter": []}


def players_csv():
    out = io.StringIO()
    w = csv.writer(out)
    r = rng("players")
    for i in range(N):
        for j in range(10):
            row = [""] * 66
            row[0], row[1], row[2], row[3] = f"Player {i}-{j}", NAMES[i][0], CONF[i], 10
            row[4] = round(float(max(5, 80 - j * 8 + r.normal(0, 5))), 1)
            row[28] = round(float(max(-0.5, 4 - j * 0.5 + r.normal(0, 0.6))), 2)
            row[31] = 2027
            row[48] = round(float(max(-0.5, 1.5 - j * 0.2 + r.normal(0, 0.3))), 2)
            row[50] = round(float(r.normal(0, 4)), 2)
            w.writerow(row)
    return out.getvalue().encode()


def odds_events():
    n = now()
    today = n.astimezone(dt.timezone(dt.timedelta(hours=-6))).date()
    out = []
    for d in (today, today + dt.timedelta(days=1)):
        for ev in scoreboard(d)["events"]:
            c = ev["competitions"][0]
            if c["status"]["type"]["completed"]:
                continue
            h = next(x for x in c["competitors"] if x["homeAway"] == "home")
            a = next(x for x in c["competitors"] if x["homeAway"] == "away")
            if a["team"]["id"] == "99999":
                continue
            r = rng("odds", ev["id"])
            gid = ev["id"]
            date = d
            hi, ai = int(h["team"]["id"]) - 1000, int(a["team"]["id"]) - 1000
            m, t = expected(season_of(d), hi, ai, c["neutralSite"], d)
            books = []
            base_s, base_t = r.normal(0, 2.0), r.normal(0, 2.0)
            for bk in ("draftkings", "fanduel", "betmgm"):
                sp = round((m + base_s + r.normal(0, 0.6)) * 2) / 2
                tt = round((t + base_t + r.normal(0, 0.6)) * 2) / 2
                books.append({"key": bk, "title": bk.title(), "last_update": n.isoformat(), "markets": [
                    {"key": "spreads", "outcomes": [{"name": h["team"]["displayName"], "point": -sp, "price": int(r.choice([-115, -110, -105]))},
                                                    {"name": a["team"]["displayName"], "point": sp, "price": int(r.choice([-115, -110, -105]))}]},
                    {"key": "totals", "outcomes": [{"name": "Over", "point": tt, "price": -110}, {"name": "Under", "point": tt, "price": -110}]}]})
            out.append({"id": "odds" + gid, "commence_time": ev["date"], "home_team": h["team"]["displayName"],
                        "away_team": a["team"]["displayName"], "bookmakers": books})
    return out


def _parquet(rows):
    import pandas as pd
    buf = io.BytesIO()
    pd.DataFrame(rows).to_parquet(buf, index=False)
    return buf.getvalue()


CBD_COLS = ["rank", "team", "conf", "record", "barthag", "adj_o", "adj_o_rk", "adj_d", "adj_d_rk", "adj_tempo"]


def cbd_rows(date):
    out = []
    for r in torvik_table(date):
        out.append({"rank": r[0], "team": r[1], "conf": r[2], "record": r[3], "barthag": r[8], "adj_o": r[4],
                    "adj_o_rk": 0, "adj_d": r[6], "adj_d_rk": 0, "adj_tempo": r[44], "date": date.isoformat(),
                    "year": season_of(date)})
    return out


def mock_post(url, payload):
    if os.environ.get("CBB_MOCK_CBD_DOWN"):
        return resp({"error": "invalid"}, status=401)
    if url.endswith("/auth/login"):
        return resp({"api_key": "mockkey"})
    if url.endswith("/auth/register"):
        return resp({"ok": True}, status=201)
    return resp(None, status=404, raw=b"")


def mock_get(url, params):
    u = urlparse(url)
    path = u.path
    if "cbbdata.com" in u.netloc:
        season = int(params.get("year"))
        if path.endswith("/torvik/ratings/archive"):
            today = now().astimezone(dt.timezone(dt.timedelta(hours=-6))).date()
            d, rows = dt.date(season - 1, 11, 1), []
            while d <= min(dt.date(season, 4, 10), today):
                rows += cbd_rows(d)
                d += dt.timedelta(days=1)
            return resp(None, raw=_parquet(rows))
        if path.endswith("/torvik/player/season"):
            import csv as _csv
            rows = [{"player": r[0], "team": r[1], "g": float(r[3]), "min": float(r[4]), "porpag": float(r[28]),
                     "dporpag": float(r[48])} for r in _csv.reader(io.StringIO(players_csv().decode()))]
            return resp(None, raw=_parquet(rows))
        return resp(None, status=404, raw=b"")
    if "barttorvik.com" in u.netloc:
        m = re.search(r"/timemachine/team_results/(\d{8})_team_results\.json\.gz", path)
        if m:
            d = dt.datetime.strptime(m.group(1), "%Y%m%d").date()
            return resp(None, raw=gzip.compress(json.dumps(torvik_table(d)).encode()))
        m = re.search(r"/(\d{4})_team_results\.json$", path)
        if m:
            return resp(torvik_table(now().astimezone(dt.timezone(dt.timedelta(hours=-6))).date()))
        if "getadvstats" in path:
            return resp(None, raw=players_csv())
        return resp(None, status=404, raw=b"")
    if "espn.com" in u.netloc:
        if path.endswith("/scoreboard"):
            return resp(scoreboard(dt.datetime.strptime(params["dates"], "%Y%m%d").date()))
        if path.endswith("/summary"):
            s = summary(params["event"])
            return resp(s) if s else resp(None, status=404, raw=b"")
    if "the-odds-api.com" in u.netloc:
        return resp(odds_events(), headers={"x-requests-remaining": "311", "x-requests-used": "189"})
    return resp(None, status=404, raw=b"")
