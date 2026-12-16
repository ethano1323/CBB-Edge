"""Data fetchers: Bart Torvik (ratings, players), ESPN (schedule, scores, box, lines), The Odds API."""
import csv
import io
import os
import re
import time

import numpy as np
import pandas as pd

from common import as_json, http_get, parse_iso, CT

TORVIK = "https://barttorvik.com"
ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball"
ODDS = "https://api.the-odds-api.com/v4/sports/basketball_ncaab/odds"

# team_results.json column layout (same layout in the daily time-machine files)
TR_IDX = dict(rank=0, team=1, conf=2, record=3, adjo=4, adjo_rk=5, adjd=6, adjd_rk=7,
              barthag=8, sos=15, wab=41, adjt=44)


class SourceError(Exception):
    pass


# ======================================================================= Torvik
def _plausible(vals, lo, hi):
    v = pd.to_numeric(pd.Series(vals), errors="coerce").dropna()
    return len(v) > 50 and lo <= v.median() <= hi


def parse_torvik_table(rows):
    """rows: list of lists (json) -> DataFrame[team, conf, adjo, adjd, adjt, barthag, sos, rank, adjo_rk, adjd_rk]."""
    if not rows or not isinstance(rows, list) or not isinstance(rows[0], (list, tuple)):
        raise SourceError("Torvik table: unexpected format")
    width = min(len(r) for r in rows)
    col = lambda i: [r[i] for r in rows] if i < width else []
    idx = dict(TR_IDX)
    # Validate the key columns; infer tempo if the layout moved.
    if not _plausible(col(idx["adjo"]), 90, 120) or not _plausible(col(idx["adjd"]), 90, 120):
        raise SourceError("Torvik table: AdjO/AdjD columns not where expected (layout changed)")
    if not _plausible(col(idx["adjt"]), 60, 76):
        idx["adjt"] = None
        for i in range(width - 1, 8, -1):
            v = pd.to_numeric(pd.Series(col(i)), errors="coerce")
            if v.notna().mean() > 0.95 and 60 <= v.median() <= 76 and 1.0 <= v.std() <= 6:
                idx["adjt"] = i
                break
        if idx["adjt"] is None:
            raise SourceError("Torvik table: tempo column not found")
    df = pd.DataFrame({
        "team": col(idx["team"]), "conf": col(idx["conf"]),
        "adjo": col(idx["adjo"]), "adjd": col(idx["adjd"]), "adjt": col(idx["adjt"]),
        "barthag": col(idx["barthag"]), "sos": col(idx["sos"]) if idx["sos"] < width else np.nan,
        "rank": col(idx["rank"]),
    })
    for c in ["adjo", "adjd", "adjt", "barthag", "sos", "rank"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    if not (df["sos"].between(0, 1).mean() > 0.9):  # SOS is display-only; drop if implausible
        df["sos"] = np.nan
    df = df.dropna(subset=["adjo", "adjd", "adjt"]).drop_duplicates("team")
    df["adjo_rk"] = df["adjo"].rank(ascending=False, method="min").astype(int)
    df["adjd_rk"] = df["adjd"].rank(ascending=True, method="min").astype(int)
    df["adjt_rk"] = df["adjt"].rank(ascending=False, method="min").astype(int)
    df["sos_rk"] = df["sos"].rank(ascending=False, method="min")
    df["rank"] = df["barthag"].rank(ascending=False, method="min").astype(int)
    return df.reset_index(drop=True)


def _is_html(resp):
    head = (resp.content[:300] or b"").lower()
    return b"<html" in head or b"<!doctype" in head


def torvik_current(season):
    """Current T-Rank table for a season (season = ending year)."""
    errs = []
    for path in (f"/{season}_team_results.json", f"/{season}_team_results.json.gz"):
        r = http_get(TORVIK + path)
        if r is not None and r.status == 200 and _is_html(r):
            errs.append(f"{path}: got an HTML page (bot check?)")
            continue
        js = as_json(r)
        if js:
            return parse_torvik_table(js)
        errs.append(f"{path}: HTTP {getattr(r, 'status', '?')}")
    # CSV fallback (has a header row)
    r = http_get(TORVIK + f"/{season}_team_results.csv")
    if r is not None and r.status == 200 and not _is_html(r):
        rows = list(csv.reader(io.StringIO(r.content.decode("utf-8", "ignore"))))
        if rows and not _plausible([x[4] for x in rows[:5] if len(x) > 4], 0, 1e9):
            rows = rows[1:]
        return parse_torvik_table(rows)
    errs.append(f"csv: HTTP {getattr(r, 'status', '?')}")
    raise SourceError("Torvik ratings unavailable: " + "; ".join(errs))


def torvik_on(date):
    """Ratings as they stood the morning of `date` (Torvik time machine). None if missing."""
    for lag in range(0, 3):
        d = date - pd.Timedelta(days=lag)
        r = http_get(f"{TORVIK}/timemachine/team_results/{d:%Y%m%d}_team_results.json.gz")
        js = as_json(r)
        if js:
            try:
                return parse_torvik_table(js)
            except SourceError:
                return None
        time.sleep(0.3)
    return None


PL_IDX = dict(name=0, team=1, g=3, min=4, porpag=28, year=31, dporpag=48, bpm=50)


def torvik_players(season):
    """Player value table: name, team, g, min (% of team minutes), off/def points over replacement per game."""
    r = http_get(f"{TORVIK}/getadvstats.php", params={"year": season, "csv": 1})
    if r is None or r.status != 200 or _is_html(r):
        raise SourceError(f"Torvik player stats: HTTP {getattr(r, 'status', '?')}")
    rows = [x for x in csv.reader(io.StringIO(r.content.decode("utf-8", "ignore"))) if len(x) > 50]
    if rows and not re.match(r"^-?\d", rows[0][4] or ""):
        rows = rows[1:]  # header
    if len(rows) < 500:
        raise SourceError("Torvik player stats: too few rows")
    g = lambda i: pd.to_numeric(pd.Series([x[i] for x in rows]), errors="coerce")
    df = pd.DataFrame({"name": [x[PL_IDX["name"]] for x in rows], "team": [x[PL_IDX["team"]] for x in rows],
                       "g": g(PL_IDX["g"]), "min": g(PL_IDX["min"]),
                       "o": g(PL_IDX["porpag"]), "d": g(PL_IDX["dporpag"])})
    ok = (df["min"].between(0, 100).mean() > 0.95 and -1.5 < df["o"].median() < 3
          and -1.5 < df["d"].median() < 3 and df["o"].max() < 15)
    if not ok:
        raise SourceError("Torvik player stats: columns not where expected (layout changed)")
    return df.dropna(subset=["min"])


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
    line = None
    for pc in js.get("pickcenter") or []:
        line = parse_espn_line(pc, home_abbr, away_abbr)
        if line and line.get("spread_home") is not None:
            break
    return {"box": box, "line": line}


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
