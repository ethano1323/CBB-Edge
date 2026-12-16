"""Data fetchers: ESPN (schedule, scores, team + player box scores, lines) and The Odds API."""
import csv
import io
import os
import re
import time

import numpy as np
import pandas as pd

from common import as_json, http_get, parse_iso, CT

ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball"
ODDS = "https://api.the-odds-api.com/v4/sports/basketball_ncaab/odds"



class SourceError(Exception):
    pass


def _plausible(vals, lo, hi):
    v = pd.to_numeric(pd.Series(vals), errors="coerce").dropna()
    return len(v) > 50 and lo <= v.median() <= hi


# ======================================================================= ESPN
def _team(c):
    t = c.get("team", {})
    return {"id": str(t.get("id", "")), "location": t.get("location"), "displayName": t.get("displayName"),
            "shortDisplayName": t.get("shortDisplayName"), "name": t.get("name"),
            "abbr": t.get("abbreviation"), "score": _num(c.get("score"))}


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def parse_espn_line(o, home_abbr, away_abbr):
    """ESPN odds object -> (home_spread, total, provider)."""
    if not o:
        return None
    total = _num(o.get("overUnder"))
    hs = None
    det = (o.get("details") or "").strip()
    if det.upper() in ("EVEN", "PK", "PICK", "PICK'EM"):
        hs = 0.0
    else:
        m = re.match(r"^(.*\S)\s+([+-]?\d+(?:\.\d+)?)$", det)
        if m:
            abbr, val = m.group(1).strip(), float(m.group(2))
            if abbr == home_abbr:
                hs = -abs(val)
            elif abbr == away_abbr:
                hs = abs(val)
    if hs is None and _num(o.get("spread")) is not None:
        hs = _num(o.get("spread"))  # ESPN 'spread' is from the home side
    if hs is None and total is None:
        return None
    return {"spread_home": hs, "total": total, "provider": (o.get("provider") or {}).get("name")}


def espn_scoreboard(date):
    r = http_get(ESPN + "/scoreboard", params={"dates": f"{date:%Y%m%d}", "groups": 50, "limit": 500})
    js = as_json(r)
    if js is None:
        raise SourceError(f"ESPN scoreboard {date}: HTTP {getattr(r, 'status', '?')}")
    out = []
    for ev in js.get("events", []):
        comp = (ev.get("competitions") or [{}])[0]
        cs = comp.get("competitors", [])
        h = next((c for c in cs if c.get("homeAway") == "home"), None)
        a = next((c for c in cs if c.get("homeAway") == "away"), None)
        if not h or not a:
            continue
        st = (comp.get("status") or ev.get("status") or {}).get("type", {})
        home, away = _team(h), _team(a)
        line = parse_espn_line((comp.get("odds") or [None])[0], home["abbr"], away["abbr"])
        start = parse_iso(ev.get("date"))
        out.append({
            "id": str(ev.get("id")), "start": start.isoformat(), "date": start.astimezone(CT).date().isoformat(),
            "state": st.get("state", "pre"), "completed": bool(st.get("completed")),
            "neutral": bool(comp.get("neutralSite")), "conf": bool(comp.get("conferenceCompetition")),
            "home": home, "away": away, "line": line,
        })
    return out


BOX_KEYS = {
    "fg": ["fieldgoalsmade-fieldgoalsattempted", "fg"], "tp": ["threepointfieldgoalsmade-threepointfieldgoalsattempted", "3pt"],
    "ft": ["freethrowsmade-freethrowsattempted", "ft"], "oreb": ["offensiverebounds"], "dreb": ["defensiverebounds"],
    "tov": ["turnovers", "totalturnovers"],
}


def parse_box(team_stats):
    d = {}
    for s in team_stats:
        for key in ((s.get("name") or "").lower(), (s.get("abbreviation") or "").lower(), (s.get("label") or "").lower()):
            if key:
                d.setdefault(key.replace(" ", ""), s.get("displayValue"))
    out = {}
    for k, names in BOX_KEYS.items():
        v = next((d[n] for n in names if n in d and d[n] not in (None, "")), None)
        if v is None:
            return None
        if k in ("fg", "tp", "ft"):
            m = re.match(r"^(\d+)-(\d+)$", str(v))
            if not m:
                return None
            out[k + "m"], out[k + "a"] = int(m.group(1)), int(m.group(2))
        else:
            n = _num(v)
            if n is None:
                return None
            out[k] = n
    return out


def espn_summary(event_id, home_abbr=None, away_abbr=None):
    r = http_get(ESPN + "/summary", params={"event": event_id})
    js = as_json(r)
    if js is None:
        return None
    box = {}
    for t in (js.get("boxscore") or {}).get("teams", []):
        b = parse_box(t.get("statistics") or [])
        if b:
            box[str((t.get("team") or {}).get("id"))] = b
    players = parse_players(js)
    line = None
    for pc in js.get("pickcenter") or []:
        line = parse_espn_line(pc, home_abbr, away_abbr)
        if line and line.get("spread_home") is not None:
            break
    return {"box": box, "line": line, "players": players}


PL_LABELS = {"MIN": "min", "FG": "fg", "3PT": "tp", "FT": "ft", "OREB": "oreb", "DREB": "dreb", "AST": "ast",
             "STL": "stl", "BLK": "blk", "TO": "tov", "PF": "pf", "PTS": "pts"}
PL_KEYS = {"minutes": "min", "fieldgoalsmade-fieldgoalsattempted": "fg", "threepointfieldgoalsmade-threepointfieldgoalsattempted": "tp",
           "freethrowsmade-freethrowsattempted": "ft", "offensiverebounds": "oreb", "defensiverebounds": "dreb",
           "assists": "ast", "steals": "stl", "blocks": "blk", "turnovers": "tov", "fouls": "pf", "points": "pts"}


def parse_players(js):
    """ESPN summary -> one dict per player who played: pid, name, team, min, pts, fgm, fga, ftm, fta, oreb, dreb, ast, stl, blk, tov, pf."""
    out = []
    for team in (js.get("boxscore") or {}).get("players", []) or []:
        tid = str((team.get("team") or {}).get("id"))
        for blk in team.get("statistics", []) or []:
            labels = [PL_LABELS.get(str(x).upper()) for x in (blk.get("labels") or [])]
            if not any(labels):
                labels = [PL_KEYS.get(str(x).lower()) for x in (blk.get("keys") or blk.get("names") or [])]
            for ath in blk.get("athletes", []) or []:
                st = ath.get("stats") or []
                if ath.get("didNotPlay") or len(st) != len(labels):
                    continue
                d = {k: v for k, v in zip(labels, st) if k}
                a = ath.get("athlete") or {}
                row = {"pid": str(a.get("id", "")), "name": a.get("displayName") or a.get("shortName"), "team": tid}
                try:
                    row["min"] = float(d.get("min") or 0)
                    for k in ("fg", "ft"):
                        m, n = str(d.get(k, "0-0")).split("-")
                        row[k + "m"], row[k + "a"] = float(m), float(n)
                    for k in ("oreb", "dreb", "ast", "stl", "blk", "tov", "pf", "pts"):
                        row[k] = float(d.get(k) or 0)
                except (ValueError, TypeError):
                    continue
                if row["min"] > 0 and row["pid"]:
                    out.append(row)
    return out


# ======================================================================= The Odds API
def odds_pull(api_key):
    """Current NCAAB spreads + totals from US books. Returns (events, remaining, used). Costs 2 credits."""
    r = http_get(ODDS, params={"apiKey": api_key, "regions": "us", "markets": "spreads,totals",
                               "oddsFormat": "american", "dateFormat": "iso"}, retries=2)
    if r is None or r.status != 200:
        raise SourceError(f"Odds API: HTTP {getattr(r, 'status', '?')} {getattr(r, 'content', b'')[:200]!r}")
    hdr = {k.lower(): v for k, v in r.headers.items()}
    rem = hdr.get("x-requests-remaining")
    return as_json(r) or [], (int(float(rem)) if rem else None), hdr.get("x-requests-used")


def parse_odds_event(ev):
    """-> dict(home, away, start, books=[{book,title,sh,shp,sa,sap,t,op,up,ts}])"""
    books = []
    for bk in ev.get("bookmakers", []):
        row = {"book": bk.get("key"), "title": bk.get("title"), "ts": bk.get("last_update")}
        for m in bk.get("markets", []):
            oc = m.get("outcomes", [])
            if m.get("key") == "spreads":
                for o in oc:
                    if o.get("name") == ev.get("home_team"):
                        row["sh"], row["shp"] = o.get("point"), o.get("price")
                    elif o.get("name") == ev.get("away_team"):
                        row["sa"], row["sap"] = o.get("point"), o.get("price")
            elif m.get("key") == "totals":
                for o in oc:
                    if o.get("name") == "Over":
                        row["t"], row["op"] = o.get("point"), o.get("price")
                    elif o.get("name") == "Under":
                        row["tu"], row["up"] = o.get("point"), o.get("price")
        if row.get("tu") is not None and row.get("t") is not None and row["tu"] != row["t"]:
            row.pop("tu"); row.pop("up", None)  # mismatched alt total; keep over side only
        row.pop("tu", None)
        if "sh" in row or "t" in row:
            books.append(row)
    return {"odds_id": ev.get("id"), "home": ev.get("home_team"), "away": ev.get("away_team"),
            "start": ev.get("commence_time"), "books": books}
