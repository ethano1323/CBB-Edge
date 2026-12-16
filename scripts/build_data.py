"""Daily pipeline: ratings, schedule, odds, projections, plays, play tracker, Discord alerts -> data/*.json

Usage: python scripts/build_data.py [--mode auto|force|no-odds]
  auto    : scheduled run; pulls odds only inside an odds slot (8:15, 11:45, 14:15, 17:45 CT), else exits
  force   : pull odds now (Refresh button / manual run)
  no-odds : rebuild with the last odds pulled
"""
import argparse
import datetime as dt
import json
import os
import statistics
import sys

import numpy as np
import pandas as pd
import requests

sys.path.insert(0, os.path.dirname(__file__))
from common import (CT, DATA, clean, load_json, now_ct, now_utc, pair_similarity, parse_iso, save_json, season_for)
import ratings as rt
from history import load_season, update_season
from model import DEFAULT_FITS, evaluate_game, features, ff_current, grade, predict, team_game_long
from sources import SourceError, espn_scoreboard, odds_pull, parse_odds_event

SLOTS = [(8, 15), (11, 45), (14, 15), (17, 45)]  # Central time
P = lambda name: os.path.join(DATA, name)


def log(*a):
    print(*a, flush=True)


def in_slot(t):
    for h, m in SLOTS:
        target = t.replace(hour=h, minute=m, second=0, microsecond=0)
        if -10 <= (t - target).total_seconds() / 60 <= 55:
            return f"{h}:{m:02d}"
    return None


# ------------------------------------------------------------------ odds matching
def match_odds(events, games):
    """Map Odds API events onto ESPN games. Returns {espn_id: event-with-books-in-ESPN-orientation}, unmatched."""
    scored = []
    for ei, ev in enumerate(events):
        st = parse_iso(ev["start"])
        for g in games:
            if abs((parse_iso(g["start"]) - st).total_seconds()) > 6 * 3600:
                continue
            hn, an = g["home"]["displayName"] or "", g["away"]["displayName"] or ""
            s1 = pair_similarity(ev["home"], ev["away"], hn, an)
            s2 = pair_similarity(ev["home"], ev["away"], an, hn)
            scored.append((max(s1, s2), s2 > s1, ei, g["id"]))
    scored.sort(reverse=True)
    used_e, used_g, out = set(), set(), {}
    for sc, swapped, ei, gid in scored:
        if sc < 0.72 or ei in used_e or gid in used_g:
            continue
        used_e.add(ei); used_g.add(gid)
        ev = dict(events[ei])
        if swapped:
            ev["books"] = [dict(b, sh=b.get("sa"), shp=b.get("sap"), sa=b.get("sh"), sap=b.get("shp")) for b in ev["books"]]
        out[gid] = ev
    unmatched = [f'{e["away"]} @ {e["home"]}' for i, e in enumerate(events) if i not in used_e]
    return out, unmatched


def consensus(books):
    sh = [b["sh"] for b in books if b.get("sh") is not None]
    t = [b["t"] for b in books if b.get("t") is not None]
    return {"spread": statistics.median(sh) if sh else None, "total": statistics.median(t) if t else None,
            "nbooks": len(books)}


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", default="auto", choices=["auto", "force", "no-odds"])
    a = ap.parse_args()
    t0 = now_ct()
    slot = in_slot(t0)
    if a.mode == "auto" and not slot:
        log(f"{t0:%H:%M} CT is outside the odds slots; nothing to do.")
        return
    today = t0.date()
    season = season_for(today)
    diag = {"sources": {}, "unmatched_teams": {}, "unmatched_odds": [], "no_projection": []}
    fits = load_json(P("fits.json")) or DEFAULT_FITS
    if not fits.get("rules"):
        fits["rules"] = DEFAULT_FITS["rules"]

    # 1) This season's results (adds yesterday's games with team + player box scores)
    try:
        hist = update_season(season, today - dt.timedelta(days=1), players=True, log=log)
        diag["sources"]["espn_history"] = {"ok": True, "games": int(len(hist))}
    except Exception as e:  # keep going with what is stored
        hist = load_season(season)
        diag["sources"]["espn_history"] = {"ok": False, "error": str(e)}

    # 2) Adjusted ratings: last season's final ratings as the prior, updated with this season's games
    prior = rt.final(load_season(season - 1))
    tv = rt.final(hist, prior) if not hist.empty else prior
    if tv is None or tv.empty:
        raise SystemExit("No ratings yet: run the workflow once with 'Refit model' ticked (it downloads the history).")
    tv = rt.with_ranks(tv)
    rat = tv.set_index("key")
    avg_o, avg_t = float(tv["avg_o"].iloc[0]), float(tv["avg_t"].iloc[0])
    diag["sources"]["ratings"] = {"ok": not hist.empty, "teams": int(len(tv)), "games_this_season": int(len(hist)),
                                  **({} if not prior.empty else {"error": "no last-season history; early ratings are unanchored"})}
    save_json(P("ratings_latest.json"), {"ts": now_utc().isoformat(), "rows": tv.to_dict("records")})

    ff = ff_current(team_game_long(hist)) if not hist.empty else {}
    # SOS = average adjusted net rating (AdjO - AdjD) of opponents faced so far
    rat["sos"], rat["sos_rk"] = np.nan, np.nan
    if not hist.empty:
        opp = pd.concat([hist[["h_key", "a_key"]].rename(columns={"h_key": "t", "a_key": "o"}),
                         hist[["a_key", "h_key"]].rename(columns={"a_key": "t", "h_key": "o"})])
        opp["net"] = opp["o"].map(rat["net"])
        rat["sos"] = rat.index.map(opp.groupby("t")["net"].mean())
        rat["sos_rk"] = rat["sos"].rank(ascending=False, method="min")
    last_game = {}
    if not hist.empty:
        for side in ("h", "a"):
            for tn, d in hist.groupby(f"{side}_key")["date"].max().items():
                last_game[tn] = max(last_game.get(tn, ""), d)

    # 3) ESPN schedule: today + tomorrow
    games = []
    for d in (today, today + dt.timedelta(days=1)):
        try:
            games += espn_scoreboard(d)
            diag["sources"]["espn_schedule"] = {"ok": True}
        except SourceError as e:
            diag["sources"]["espn_schedule"] = {"ok": False, "error": str(e)}
    games = list({g["id"]: g for g in games}.values())

    # 4) Odds
    odds_cache = load_json(P("odds_latest.json"), {})
    key = os.environ.get("ODDS_API_KEY", "").strip()
    min_rem = int(os.environ.get("ODDS_MIN_REMAINING") or 40)
    pulled = False
    if a.mode == "no-odds":
        diag["sources"]["odds"] = {"ok": True, "skipped": "no-odds run"}
    elif not key:
        diag["sources"]["odds"] = {"ok": False, "error": "ODDS_API_KEY secret missing"}
    elif a.mode == "auto" and odds_cache.get("remaining") is not None and odds_cache["remaining"] < min_rem:
        diag["sources"]["odds"] = {"ok": False, "error": f"only {odds_cache['remaining']} credits left (< {min_rem}); skipped to protect your NFL model"}
    else:
        try:
            events, rem, used = odds_pull(key)
            odds_cache = {"pulled": now_utc().isoformat(), "remaining": rem, "used": used,
                          "events": [parse_odds_event(e) for e in events]}
            save_json(P("odds_latest.json"), odds_cache)
            pulled = True
            diag["sources"]["odds"] = {"ok": True, "events": len(events), "remaining": rem}
        except SourceError as e:
            diag["sources"]["odds"] = {"ok": False, "error": str(e)}
    matched, diag["unmatched_odds"] = match_odds(odds_cache.get("events", []), games)

    # line history (first-seen consensus for line movement)
    lh = load_json(P("odds_history.json"), {})
    for gid, ev in matched.items():
        c = consensus(ev["books"])
        ent = lh.setdefault(gid, {"first": dict(c, ts=odds_cache.get("pulled"))})
        if pulled:
            ent["last"] = dict(c, ts=odds_cache.get("pulled"))
    cutoff = (today - dt.timedelta(days=7)).isoformat()
    lh = {k: v for k, v in lh.items() if (v["first"].get("ts") or "9") >= cutoff}
    save_json(P("odds_history.json"), lh)

    # 5) Player values for injury ticks, from this season's ESPN player box scores
    teams_pl = player_values(load_season(season, "players"))
    diag["sources"]["players"] = {"ok": bool(teams_pl), "teams": len(teams_pl),
                                  **({} if teams_pl else {"error": "no player box scores yet (filled in by daily runs)"})}

    # 6) Projections
    rows, meta = [], []
    for g in games:
        if g["id"] not in matched:
            continue
        ht, at = g["home"]["id"], g["away"]["id"]
        if ht not in rat.index or at not in rat.index:
            diag["no_projection"].append(f'{g["away"]["displayName"]} @ {g["home"]["displayName"]}: not a rated D1 team')
            continue
        r = {"id": g["id"], "date": g["date"], "neutral": int(g["neutral"]), "conf": int(g["conf"]),
             "h_key": ht, "a_key": at, "h_loc": g["home"]["location"], "avg_o": avg_o, "avg_t": avg_t}
        for side, tn in (("h", ht), ("a", at)):
            for k in ("adjo", "adjd", "adjt"):
                r[f"{side}_{k}"] = float(rat.at[tn, k])
            lg = last_game.get(tn)
            r[f"{side}_rest"] = (dt.date.fromisoformat(g["date"]) - dt.date.fromisoformat(lg)).days if lg else np.nan
            for k, v in (ff.get(tn) or {}).items():
                r[f"{side}_ff_{k}"] = v
        rows.append(r)
        meta.append((g, ht, at))

    out_games, plays = [], []
    if rows:
        df = pd.DataFrame(rows)
        F = features(df)
        pm = predict(fits["margin"], F)
        pt = predict(fits["total"], F)
        for i, (g, ht, at) in enumerate(meta):
            ev = matched[g["id"]]
            cons = consensus(ev["books"])
            ws, wt = fits["w"]["spread"], fits["w"]["total"]
            mk_m = -cons["spread"] if cons["spread"] is not None else None
            mk_t = cons["total"]
            pure = {"margin": round(float(pm[i]), 2), "total": round(float(pt[i]), 2)}
            anch = {"margin": mk_m + ws * (pure["margin"] - mk_m) if mk_m is not None else pure["margin"],
                    "total": mk_t + wt * (pure["total"] - mk_t) if mk_t is not None else pure["total"]}

            def team(side, tn, eg):
                rr = rat.loc[tn]
                f = ff.get(tn) or {}
                return {"name": eg["displayName"], "short": eg["location"] or eg["displayName"], "abbr": eg["abbr"],
                        "rank": clean(rr.get("rank"), 0), "net": clean(rr.get("net"), 1), "adjo": clean(rr["adjo"], 1),
                        "adjo_rk": clean(rr.get("adjo_rk"), 0), "adjd": clean(rr["adjd"], 1),
                        "adjd_rk": clean(rr.get("adjd_rk"), 0), "adjt": clean(rr["adjt"], 1),
                        "adjt_rk": clean(rr.get("adjt_rk"), 0), "sos": clean(rr.get("sos"), 1),
                        "sos_rk": clean(rr.get("sos_rk"), 0), "barthag": clean(rr.get("barthag"), 3),
                        "rest": clean(df.at[i, f"{side}_rest"], 0),
                        "ff": {k: clean(v * 100, 1) for k, v in f.items() if k != "g"} if f else None,
                        "players": teams_pl.get(tn, [])}

            game = {"id": g["id"], "start": g["start"], "date": g["date"], "state": g["state"],
                    "neutral": g["neutral"], "conf": g["conf"],
                    "home": team("h", ht, g["home"]), "away": team("a", at, g["away"]),
                    "pure": {k: round(v, 2) for k, v in pure.items()},
                    "anch": anch,
                    "feat": {k: clean(float(F.at[i, k]), 2) for k in ("base_margin", "base_total", "poss", "rest_diff",
                                                                     "m_efg", "m_tov", "m_orb", "m_ftr", "t_3par", "t_ftr")},
                    "cons": cons, "move": lh.get(g["id"]), "books": ev["books"]}
            out_games.append(game)
            if g["state"] == "pre":
                for p in evaluate_game(game, fits):
                    p.update({"date": g["date"], "start": g["start"],
                              "matchup": f'{game["away"]["short"]} @ {game["home"]["short"]}',
                              "label": label(p, game)})
                    plays.append(p)
    out_games.sort(key=lambda x: x["start"])

    # 7) Results (season) + play tracker + alerts
    results = {}
    if not hist.empty:
        results = {str(i): [d, hn, an, int(hs), int(as_)] for i, d, hn, an, hs, as_ in
                   zip(hist["id"], hist["date"], hist["h_name"], hist["a_name"], hist["hs"], hist["as"])}
    for g in games:
        if g["completed"] and g["home"]["score"] is not None:
            results[g["id"]] = [g["date"], g["home"]["displayName"], g["away"]["displayName"],
                                int(g["home"]["score"]), int(g["away"]["score"])]
    save_json(P("results.json"), {"season": season, "games": results})
    tracker = update_tracker(plays, results, out_games)
    sent = send_alerts(plays, out_games) if pulled else 0

    data = {"updated": now_utc().isoformat(), "updated_ct": now_ct().strftime("%a %b %-d, %-I:%M %p CT"),
            "season": season, "slot": slot or a.mode, "odds_pulled": odds_cache.get("pulled"),
            "credits_remaining": odds_cache.get("remaining"), "fits": {k: fits[k] for k in ("version", "sigma", "w", "rules")},
            "games": out_games, "plays": plays, "diag": diag, "alerts_sent": sent,
            "tracker_summary": tracker}
    save_json(P("data.json"), data)
    log(f"Done: {len(out_games)} games with lines, {len(plays)} plays, {sent} alerts.")


REPL_PER_MIN, IMPACT = 0.15, 0.4  # replacement-level Game Score per minute; share of the gap that shows up in the margin


def player_values(pl):
    """Season-to-date value per player (points per game vs. a replacement), top 9 by minutes per team.
    Game Score (Hollinger) per minute above replacement x minutes per game x 0.4: a 30-mpg star comes out ~4-6 pts."""
    if pl is None or pl.empty:
        return {}
    pl = pl.copy()
    pl["gmsc"] = (pl["pts"] + 0.4 * pl["fgm"] - 0.7 * pl["fga"] - 0.4 * (pl["fta"] - pl["ftm"]) + 0.7 * pl["oreb"]
                  + 0.3 * pl["dreb"] + pl["stl"] + 0.7 * pl["ast"] + 0.7 * pl["blk"] - 0.4 * pl["pf"] - pl["tov"])
    tg = pl.groupby("team")["game"].nunique()
    agg = pl.groupby(["team", "pid"]).agg(name=("name", "last"), g=("game", "nunique"), mins=("min", "sum"),
                                         gmsc=("gmsc", "sum")).reset_index()
    agg["mpg"] = agg["mins"] / agg["team"].map(tg)  # per team game, so missed games pull it down
    val = ((agg["gmsc"] / agg["mins"].clip(lower=1) - REPL_PER_MIN).clip(lower=0) * agg["mpg"] * IMPACT)
    agg["o"], agg["d"] = 0.7 * val, 0.3 * val
    out = {}
    for t, g in agg.sort_values("mpg", ascending=False).groupby("team"):
        out[str(t)] = [{"n": r["name"], "min": clean(100 * r["mpg"] / 40, 0), "o": clean(r["o"], 2), "d": clean(r["d"], 2)}
                       for _, r in g.head(9).iterrows()]
    return out


def label(p, game):
    if p["market"] == "spread":
        t = game["home"] if p["side"] == "home" else game["away"]
        ln = p["line"]
        return f'{t["short"]} {"+" if ln > 0 else ""}{ln:g}' if ln != 0 else f'{t["short"]} PK'
    return f'{"Over" if p["side"] == "over" else "Under"} {p["line"]:g}'


def update_tracker(plays, results, games):
    path = P("plays_log.json")
    log_ = load_json(path, {"plays": {}})
    started = {g["id"]: parse_iso(g["start"]) <= now_utc() for g in games}
    ts = now_utc().isoformat()
    for p in plays:
        k = f'{p["game"]}|{p["market"]}|{p["side"]}'
        snap = {kk: p[kk] for kk in ("line", "price", "book", "units", "legs", "gap", "ev_pure", "ev_anch")}
        snap["ts"] = ts
        e = log_["plays"].get(k)
        if e is None:
            log_["plays"][k] = {"game": p["game"], "date": p["date"], "start": p["start"], "matchup": p["matchup"],
                                "market": p["market"], "side": p["side"], "label": p["label"], "first": snap, "last": snap}
        elif not started.get(p["game"], False):
            e["last"] = snap
            e["label_last"] = p["label"]
    for k, e in log_["plays"].items():
        r = results.get(e["game"])
        if r and "result" not in e:
            e["final"] = [r[3], r[4]]
            e["result"] = {w: grade(e["market"], e["side"], e[w]["line"], r[3], r[4]) for w in ("first", "last")}
    save_json(path, log_)
    # summary at last-seen price
    rows = [e for e in log_["plays"].values() if "result" in e]
    def summ(sel):
        u = sum(e["last"]["units"] for e in sel)
        prof = sum(_profit(e["result"]["last"], e["last"]["units"], e["last"]["price"]) for e in sel)
        return {"bets": len(sel), "w": sum(e["result"]["last"] > 0 for e in sel), "l": sum(e["result"]["last"] < 0 for e in sel),
                "units": round(u, 1), "profit": round(prof, 2), "roi": round(prof / u, 4) if u else None}
    return {"all": summ(rows), "spread": summ([e for e in rows if e["market"] == "spread"]),
            "total": summ([e for e in rows if e["market"] == "total"])}


def _profit(res, units, price):
    from common import payout
    return units * payout(price) if res > 0 else (-units if res < 0 else 0.0)


def send_alerts(plays, games):
    url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not url:
        return 0
    modes = set((os.environ.get("ALERT_MODES") or "pure,anchored").replace(" ", "").split(","))
    min_u = float(os.environ.get("ALERT_MIN_UNITS") or 1)
    site = os.environ.get("SITE_URL", "")
    state = load_json(P("alerts_state.json"), {})
    gmap = {g["id"]: g for g in games}
    lines = []
    for p in plays:
        if p["units"] < min_u or not (p["legs"] == "both" or p["legs"] in modes):
            continue
        k = f'{p["game"]}|{p["market"]}|{p["side"]}'
        if state.get(k, 0) >= p["units"]:
            continue
        g = gmap[p["game"]]
        tip = parse_iso(p["start"]).astimezone(CT).strftime("%a %-I:%M %p CT")
        mv = g.get("move") or {}
        mvtxt = ""
        f, l = mv.get("first") or {}, mv.get("last") or {}
        key = "spread" if p["market"] == "spread" else "total"
        if f.get(key) is not None and l.get(key) is not None and f[key] != l[key]:
            mvtxt = f" · line {f[key]:g}→{l[key]:g}"
        icon = "🟢" if p["units"] >= 1.5 else "🔵"
        flag = " ⚠ check injuries/inputs" if p["flag"] else ""
        model = f'{g["home"]["short"]} {-g["pure"]["margin"]:+.1f} / {g["pure"]["total"]:.1f}'
        lines.append(f'{icon} {p["units"]:g}u · {p["label"]} ({p["price"]:+d}) @ {p["book"]} · {p["matchup"]}, {tip}{flag}\n'
                     f'   Model {model} · gap {p["gap"]:+.1f} pts · EV pure {p["ev_pure"]:+.1%} / anchored {p["ev_anch"]:+.1%} · {p["legs"]}{mvtxt}')
        state[k] = p["units"]
    if not lines:
        return 0
    if site:
        lines.append(site)
    chunk, sent = "", 0
    for ln in lines + [None]:
        if ln is None or len(chunk) + len(ln) > 1900:
            if chunk:
                try:
                    requests.post(url, json={"content": chunk}, timeout=15)
                    sent += 1
                except requests.RequestException as e:
                    log("Discord error", e)
            chunk = ""
        if ln:
            chunk += ln + "\n"
    save_json(P("alerts_state.json"), {k: v for k, v in state.items()})
    return len(lines) - (1 if site else 0)


if __name__ == "__main__":
    main()
