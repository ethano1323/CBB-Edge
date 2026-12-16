"""Historical game table: ESPN results + box scores + lines joined to Torvik ratings as of game morning."""
import datetime as dt
import os
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd

from common import HIST, DATA, TeamMatcher, load_json, save_json, season_dates
from sources import SourceError, espn_scoreboard, espn_summary, torvik_on

BOX = ["fgm", "fga", "tpm", "tpa", "ftm", "fta", "oreb", "dreb", "tov"]
RAT = ["adjo", "adjd", "adjt", "barthag"]


def season_path(season):
    return os.path.join(HIST, f"games_{season}.csv.gz")


def load_season(season):
    p = season_path(season)
    if not os.path.exists(p):
        return pd.DataFrame()
    return pd.read_csv(p, dtype={"id": str, "h_id": str, "a_id": str})


def save_season(season, df):
    os.makedirs(HIST, exist_ok=True)
    df.sort_values(["date", "id"]).to_csv(season_path(season), index=False, compression="gzip", float_format="%.4g")


def load_matcher(torvik_names):
    return TeamMatcher(torvik_names, cache=load_json(os.path.join(DATA, "team_map.json"), {}),
                       overrides=load_json(os.path.join(os.path.dirname(DATA), "team_aliases.json"), {}))


def save_matcher(m):
    save_json(os.path.join(DATA, "team_map.json"), dict(sorted(m.cache.items())), indent=0)


def build_date(date, with_box=True, workers=6):
    """All completed D1 games on `date` -> (rows list, unmatched dict). Raises SourceError on ESPN failure."""
    games = [g for g in espn_scoreboard(date) if g["completed"]]
    if not games:
        return [], {}
    tv = torvik_on(pd.Timestamp(date))
    if tv is None:
        return [], {"_torvik": f"no Torvik ratings for {date}"}
    m = load_matcher(tv["team"])
    rat = tv.set_index("team")
    avg_o, avg_t = tv["adjo"].mean(), tv["adjt"].mean()

    def need_summary(g):
        return with_box or g["line"] is None or g["line"].get("spread_home") is None

    summaries = {}
    todo = [g for g in games if need_summary(g)]
    if todo:
        with ThreadPoolExecutor(workers) as ex:
            for g, s in zip(todo, ex.map(lambda g: espn_summary(g["id"], g["home"]["abbr"], g["away"]["abbr"]), todo)):
                summaries[g["id"]] = s
    rows = []
    for g in games:
        h, a = g["home"], g["away"]
        ht, at = m.match(h), m.match(a)
        if not ht or not at or h["score"] is None or a["score"] is None:
            continue  # non-D1 opponent or unmatched name
        line = g["line"]
        s = summaries.get(g["id"]) or {}
        if (line is None or line.get("spread_home") is None) and s.get("line"):
            line = s["line"]
        row = {"id": g["id"], "date": g["date"], "start": g["start"], "neutral": int(g["neutral"]), "conf": int(g["conf"]),
               "h_id": h["id"], "a_id": a["id"], "h_name": h["displayName"], "a_name": a["displayName"],
               "h_torvik": ht, "a_torvik": at, "hs": h["score"], "as": a["score"],
               "spread_home": (line or {}).get("spread_home"), "total": (line or {}).get("total"),
               "line_src": (line or {}).get("provider"), "avg_o": avg_o, "avg_t": avg_t}
        for side, tn, tid in (("h", ht, h["id"]), ("a", at, a["id"])):
            for k in RAT:
                row[f"{side}_{k}"] = rat.at[tn, k]
            b = (s.get("box") or {}).get(tid)
            for k in BOX:
                row[f"{side}_{k}"] = b.get(k) if b else np.nan
        rows.append(row)
    save_matcher(m)
    return rows, m.unmatched


def update_season(season, through, with_box=True, log=print):
    """Fill in every date of `season` up to `through` (inclusive) that isn't stored yet."""
    df = load_season(season)
    done = set(df["date"]) if not df.empty else set()
    meta = load_json(os.path.join(HIST, "meta.json"), {})
    checked = set(meta.get(str(season), []))  # dates fetched with no games
    dates = [d for d in season_dates(season) if d <= through and d.isoformat() not in done
             and d.isoformat() not in checked]
    new_rows, unmatched, fails, misses = [], {}, 0, 0
    for i, d in enumerate(dates):
        if misses >= 10 and not new_rows:
            log(f"  {season}: no ratings for 10 game dates in a row; skipping this season")
            break
        try:
            rows, um = build_date(d, with_box=with_box)
        except SourceError as e:
            fails += 1
            log(f"  {d}: {e}")
            if fails >= 5:
                log("  too many ESPN failures, stopping this season")
                break
            continue
        if "_torvik" in um:
            misses += 1
            if misses <= 3:
                log(f"  {d}: {um['_torvik']}")
            continue
        misses = 0
        unmatched.update(um)
        if rows:
            new_rows += rows
        else:
            checked.add(d.isoformat())
        if (i + 1) % 20 == 0:
            log(f"  {season}: {i + 1}/{len(dates)} dates, {len(new_rows)} new games")
            time.sleep(0.5)
    if new_rows:
        df = pd.concat([df, pd.DataFrame(new_rows)], ignore_index=True).drop_duplicates("id", keep="last")
        save_season(season, df)
    meta[str(season)] = sorted(checked)
    save_json(os.path.join(HIST, "meta.json"), meta, indent=0)
    return df, unmatched


def add_rest(df):
    """Days since each team's previous game (all games in the table, line or not)."""
    if df.empty:
        return df
    long = pd.concat([df[["id", "date", "h_torvik"]].rename(columns={"h_torvik": "t"}),
                      df[["id", "date", "a_torvik"]].rename(columns={"a_torvik": "t"})])
    long["d"] = pd.to_datetime(long["date"])
    long = long.sort_values(["t", "d"])
    long["rest"] = long.groupby("t")["d"].diff().dt.days
    rest = long.set_index(["id", "t"])["rest"]
    df = df.copy()
    df["h_rest"] = [rest.get((i, t), np.nan) for i, t in zip(df["id"], df["h_torvik"])]
    df["a_rest"] = [rest.get((i, t), np.nan) for i, t in zip(df["id"], df["a_torvik"])]
    return df
