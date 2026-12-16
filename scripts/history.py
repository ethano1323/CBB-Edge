"""Historical game table from ESPN: results, box scores, lines (and player box scores for the current season).
Teams are keyed by ESPN team id, so no name matching is needed."""
import os
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd

from common import HIST, load_json, save_json, season_dates
from sources import SourceError, espn_scoreboard, espn_summary

BOX = ["fgm", "fga", "tpm", "tpa", "ftm", "fta", "oreb", "dreb", "tov"]


def season_path(season, kind="games"):
    return os.path.join(HIST, f"{kind}_{season}.csv.gz")


def load_season(season, kind="games"):
    p = season_path(season, kind)
    if not os.path.exists(p):
        return pd.DataFrame()
    df = pd.read_csv(p, dtype={"id": str, "h_key": str, "a_key": str, "team": str})
    if kind == "games" and "h_key" not in df.columns:
        return pd.DataFrame()  # v1.0/v1.1 file layout: rebuild
    return df


def save_season(season, df, kind="games"):
    os.makedirs(HIST, exist_ok=True)
    df.sort_values([c for c in ("date", "id") if c in df.columns]).to_csv(
        season_path(season, kind), index=False, compression="gzip", float_format="%.4g")


def build_date(date, with_box=True, players=False, workers=6):
    """All completed games on `date` -> (game rows, player rows). Raises SourceError if ESPN fails."""
    games = [g for g in espn_scoreboard(date) if g["completed"]]
    if not games:
        return [], []
    summaries = {}
    todo = [g for g in games if with_box or g["line"] is None or g["line"].get("spread_home") is None]
    if todo:
        with ThreadPoolExecutor(workers) as ex:
            for g, s in zip(todo, ex.map(lambda g: espn_summary(g["id"], g["home"]["abbr"], g["away"]["abbr"]), todo)):
                summaries[g["id"]] = s
    rows, prow = [], []
    for g in games:
        h, a = g["home"], g["away"]
        if h["score"] is None or a["score"] is None or not h["id"] or not a["id"]:
            continue
        line = g["line"]
        s = summaries.get(g["id"]) or {}
        if (line is None or line.get("spread_home") is None) and s.get("line"):
            line = s["line"]
        row = {"id": g["id"], "date": g["date"], "start": g["start"], "neutral": int(g["neutral"]), "conf": int(g["conf"]),
               "h_key": h["id"], "a_key": a["id"], "h_loc": h["location"], "a_loc": a["location"],
               "h_name": h["displayName"], "a_name": a["displayName"], "hs": h["score"], "as": a["score"],
               "spread_home": (line or {}).get("spread_home"), "total": (line or {}).get("total"),
               "line_src": (line or {}).get("provider")}
        for side, tid in (("h", h["id"]), ("a", a["id"])):
            b = (s.get("box") or {}).get(tid)
            for k in BOX:
                row[f"{side}_{k}"] = b.get(k) if b else np.nan
        rows.append(row)
        if players:
            for p in s.get("players") or []:
                prow.append(dict(p, game=g["id"], date=g["date"]))
    return rows, prow


def update_season(season, through, with_box=True, players=False, log=print):
    """Fill in every date of `season` up to `through` (inclusive) that isn't stored yet."""
    df = load_season(season)
    pl = load_season(season, "players") if players else pd.DataFrame()
    done = set(df["date"]) if not df.empty else set()
    meta = load_json(os.path.join(HIST, "meta.json"), {})
    checked = set(meta.get(str(season), []))  # dates fetched with no games
    dates = [d for d in season_dates(season) if d <= through and d.isoformat() not in done
             and d.isoformat() not in checked]
    new_rows, new_pl, fails = [], [], 0
    for i, d in enumerate(dates):
        try:
            rows, prow = build_date(d, with_box=with_box, players=players)
        except SourceError as e:
            fails += 1
            log(f"  {d}: {e}")
            if fails >= 5:
                log("  too many ESPN failures, stopping this season")
                break
            continue
        if rows:
            new_rows += rows
            new_pl += prow
        else:
            checked.add(d.isoformat())
        if (i + 1) % 40 == 0:
            log(f"  {season}: {i + 1}/{len(dates)} dates, {len(new_rows)} new games")
            time.sleep(0.5)
    if new_rows:
        df = pd.concat([df, pd.DataFrame(new_rows)], ignore_index=True).drop_duplicates("id", keep="last")
        save_season(season, df)
    if new_pl:
        pl = pd.concat([pl, pd.DataFrame(new_pl)], ignore_index=True).drop_duplicates(["game", "pid"], keep="last")
        save_season(season, pl, "players")
    meta[str(season)] = sorted(checked)
    save_json(os.path.join(HIST, "meta.json"), meta, indent=0)
    return df


def add_rest(df):
    """Days since each team's previous game (all games in the table, line or not)."""
    if df.empty:
        return df
    long = pd.concat([df[["id", "date", "h_key"]].rename(columns={"h_key": "t"}),
                      df[["id", "date", "a_key"]].rename(columns={"a_key": "t"})])
    long["d"] = pd.to_datetime(long["date"])
    long = long.sort_values(["t", "d"])
    long["rest"] = long.groupby("t")["d"].diff().dt.days
    rest = long.set_index(["id", "t"])["rest"]
    df = df.copy()
    df["h_rest"] = [rest.get((i, t), np.nan) for i, t in zip(df["id"], df["h_key"])]
    df["a_rest"] = [rest.get((i, t), np.nan) for i, t in zip(df["id"], df["a_key"])]
    return df
