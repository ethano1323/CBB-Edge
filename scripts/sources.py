"""Data fetchers: Torvik T-Rank via cbbdata (ratings, players), ESPN (schedule, scores, box, lines), The Odds API."""
import csv
import io
import os
import re
import time

import numpy as np
import pandas as pd

from common import as_json, http_get, http_post, parse_iso, CT

ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball"
ODDS = "https://api.the-odds-api.com/v4/sports/basketball_ncaab/odds"



class SourceError(Exception):
    pass


# ======================================================================= Torvik data via cbbdata
# barttorvik.com blocks GitHub's servers, so T-Rank comes from cbbdata.com, a free mirror of Torvik's data.
# Account: CBD_USER / CBD_PW secrets (CBD_EMAIL too, to create the account automatically on first run).
CBD = "https://www.cbbdata.com/api"
_KEY = None
_ARCH = {}


def _plausible(vals, lo, hi):
    v = pd.to_numeric(pd.Series(vals), errors="coerce").dropna()
    return len(v) > 50 and lo <= v.median() <= hi


def cbd_key():
    """Log in to cbbdata (registering first if CBD_EMAIL is set and the account doesn't exist yet)."""
    global _KEY
    if _KEY:
        return _KEY
    user, pw = os.environ.get("CBD_USER", "").strip(), os.environ.get("CBD_PW", "").strip()
    if not user or not pw:
        raise SourceError("cbbdata login: CBD_USER and CBD_PW secrets are missing (README step 3)")

    def login():
        r = http_post(CBD + "/auth/login", {"username": user, "password": pw})
        js = as_json(r)
        if r is not None and r.status == 200 and js:
            k = next(iter(js.values())) if isinstance(js, dict) else js[0] if isinstance(js, list) else js
            return str(k[0] if isinstance(k, list) else k)
        return None

    _KEY = login()
    if not _KEY and os.environ.get("CBD_EMAIL", "").strip():
        r = http_post(CBD + "/auth/register", {"username": user, "email": os.environ["CBD_EMAIL"].strip(),
                                                "password": pw, "confirm_password": pw})
        print(f"cbbdata: tried to create account '{user}' -> HTTP {getattr(r, 'status', '?')}", flush=True)
        _KEY = login()
    if not _KEY:
        raise SourceError("cbbdata login failed: check the CBD_USER / CBD_PW secrets (and CBD_EMAIL to auto-create)")
    return _KEY


def cbd_get(path, **params):
    """GET a cbbdata endpoint -> DataFrame (endpoints return Parquet files)."""
    params["key"] = cbd_key()
    r = http_get(CBD + path, params=params, timeout=120)
    if r is None or r.status != 200:
        raise SourceError(f"cbbdata {path} {params.get('year', '')}: HTTP {getattr(r, 'status', '?')} "
                          f"{(getattr(r, 'content', b'') or b'')[:120]!r}")
    try:
        import pyarrow.parquet as pq
        return pq.read_table(io.BytesIO(r.content)).to_pandas()
    except Exception:
        js = as_json(r)
        if isinstance(js, list) and js and isinstance(js[0], dict):
            return pd.DataFrame(js)
        raise SourceError(f"cbbdata {path}: response was not a data file ({r.content[:120]!r})")


def _pick(df, *names):
    for n in names:
        if n in df.columns:
            return df[n]
    return pd.Series(np.nan, index=df.index)


def normalize_ratings(raw):
    """cbbdata ratings (archive or current) -> DataFrame[team, conf, adjo, adjd, adjt, barthag, sos, rank, ...ranks]."""
    df = pd.DataFrame({
        "team": _pick(raw, "team"), "conf": _pick(raw, "conf"),
        "adjo": pd.to_numeric(_pick(raw, "adj_o", "adjoe", "adj_oe"), errors="coerce"),
        "adjd": pd.to_numeric(_pick(raw, "adj_d", "adjde", "adj_de"), errors="coerce"),
        "adjt": pd.to_numeric(_pick(raw, "adj_tempo", "adj_t", "adjt", "tempo"), errors="coerce"),
        "barthag": pd.to_numeric(_pick(raw, "barthag"), errors="coerce"),
        "sos": pd.to_numeric(_pick(raw, "sos", "ov_sos"), errors="coerce"),
    })
    if "date" in raw.columns:
        df["date"] = pd.to_datetime(raw["date"], errors="coerce").dt.normalize()
    if len(df) <= 50:
        raise SourceError(f"cbbdata ratings: only {len(df)} rows returned (season not in cbbdata)")
    if not _plausible(df["adjo"], 90, 120) or not _plausible(df["adjd"], 90, 120) or not _plausible(df["adjt"], 58, 78):
        raise SourceError(f"cbbdata ratings: values not as expected (median AdjO {df['adjo'].median()}, "
                          f"AdjD {df['adjd'].median()}, tempo {df['adjt'].median()}; columns {list(raw.columns)[:20]})")
    if not (df["sos"].between(0, 1).mean() > 0.9):
        df["sos"] = np.nan
    return df.dropna(subset=["team", "adjo", "adjd", "adjt"])


def _ranked(df):
    df = df.drop_duplicates("team").reset_index(drop=True)
    df["adjo_rk"] = df["adjo"].rank(ascending=False, method="min").astype(int)
    df["adjd_rk"] = df["adjd"].rank(ascending=True, method="min").astype(int)
    df["adjt_rk"] = df["adjt"].rank(ascending=False, method="min").astype(int)
    df["sos_rk"] = df["sos"].rank(ascending=False, method="min")
    key = df["barthag"] if df["barthag"].notna().mean() > 0.9 else df["adjo"] - df["adjd"]
    df["rank"] = key.rank(ascending=False, method="min").astype(int)
    return df


def torvik_archive(season):
    """Every daily T-Rank snapshot for a season (cached per run)."""
    if season not in _ARCH:
        df = normalize_ratings(cbd_get("/torvik/ratings/archive", year=season))
        if "date" not in df or df["date"].isna().all():
            raise SourceError("cbbdata archive: no date column")
        _ARCH[season] = df.dropna(subset=["date"])
    return _ARCH[season]


def torvik_on(date):
    """Ratings as they stood before `date` (latest snapshot dated before the game day). None if missing."""
    from common import season_for
    d = pd.Timestamp(date).normalize()
    arch = torvik_archive(season_for(d.date()))
    dates = arch["date"].drop_duplicates().sort_values()
    prior = dates[(dates < d) & (dates >= d - pd.Timedelta(days=4))]
    if prior.empty:
        first = dates[dates <= d]
        if first.empty or (d - first.iloc[0]).days > 4:
            return None
        pick = first.iloc[0]  # opening days: earliest (preseason) snapshot
    else:
        pick = prior.iloc[-1]
    return _ranked(arch[arch["date"] == pick].copy())


def torvik_current(season):
    """Latest T-Rank snapshot this season. Returns (DataFrame, as_of date string)."""
    try:
        arch = torvik_archive(season)
        last = arch["date"].max()
        return _ranked(arch[arch["date"] == last].copy()), last.date().isoformat()
    except SourceError:
        df = normalize_ratings(cbd_get("/torvik/ratings", year=season))
        return _ranked(df), "current"


def torvik_players(season):
    """Player value table: name, team, g, min (% of team minutes), off/def points over replacement per game."""
    raw = cbd_get("/torvik/player/season", year=season)
    df = pd.DataFrame({"name": _pick(raw, "player", "player_name", "name"), "team": _pick(raw, "team"),
                       "g": pd.to_numeric(_pick(raw, "g", "gp", "games"), errors="coerce"),
                       "min": pd.to_numeric(_pick(raw, "min", "min_per", "min_pct"), errors="coerce"),
                       "o": pd.to_numeric(_pick(raw, "porpag"), errors="coerce"),
                       "d": pd.to_numeric(_pick(raw, "dporpag"), errors="coerce")})
    if df["o"].isna().all() and "bpm" in raw.columns:  # fallback: box plus-minus -> points per game
        bpm = pd.to_numeric(raw["bpm"], errors="coerce")
        df["o"] = (bpm + 2).clip(lower=0) * df["min"] / 100 * 0.68 * 0.6
        df["d"] = (bpm + 2).clip(lower=0) * df["min"] / 100 * 0.68 * 0.4
    if df["min"].notna().mean() < 0.9 or not df["min"].between(0, 100).mean() > 0.95 or df["o"].isna().all():
        raise SourceError(f"cbbdata player stats: columns not as expected ({list(raw.columns)[:25]})")
    return df.dropna(subset=["name", "team", "min"])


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
