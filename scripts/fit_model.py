"""Backfill history, fit the model, choose edge rules, and backtest.

Usage: python scripts/fit_model.py [--seasons 2016-2027] [--no-backfill] [--no-box]
Writes data/fits.json and data/backtest.json.
"""
import argparse
import datetime as dt
import json
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(__file__))
from common import DATA, HIST, cover_probs, load_json, now_ct, now_utc, payout, save_json, season_for
from history import add_rest, load_season, update_season
from model import (DEFAULT_RULES, MARGIN_CANDIDATES, TOTAL_CANDIDATES, attach_ff, features, ff_asof,
                   team_game_long)

SKIP_SEASONS = {2021}  # COVID season: few or no fans, home court distorted
CHOOSE = lambda s: s <= 2022
VALIDATE = lambda s: 2023 <= s <= 2026
PRICE = -110
MIN_BETS = 300


def log(*a):
    print(*a, flush=True)


def parse_seasons(s):
    out = set()
    for part in s.split(","):
        if "-" in part:
            a, b = part.split("-")
            out.update(range(int(a), int(b) + 1))
        else:
            out.add(int(part))
    return sorted(out)


# ------------------------------------------------------------------ data
def preflight(seasons):
    """Fail in seconds, with one clear message, if the ratings source isn't reachable."""
    from sources import SourceError, cbd_key, torvik_archive
    try:
        cbd_key()
        for s in (seasons[0], seasons[-1]):
            a = torvik_archive(s)
            log(f"T-Rank archive {s}: {a['date'].min().date()} to {a['date'].max().date()}, {a['team'].nunique()} teams")
    except SourceError as e:
        raise SystemExit(f"STOPPED before backfilling: {e}")


def check_sources(current):
    """Coverage report for every season: never stops, prints one line per source."""
    from sources import SourceError, cbd_get, cbd_key, normalize_ratings
    try:
        cbd_key()
        log("cbbdata login: OK")
    except SourceError as e:
        log(f"cbbdata login: FAILED - {e}")
        return
    for s in range(2016, current + 1):
        for path in ("/torvik/ratings/archive", "/torvik/ratings"):
            try:
                raw = cbd_get(path, year=s)
                msg = f"{len(raw)} rows"
                if "date" in raw.columns and len(raw):
                    d = pd.to_datetime(raw["date"], errors="coerce")
                    msg += f", dates {d.min().date()} to {d.max().date()} ({d.nunique()} days)"
                if len(raw):
                    col = next((c for c in ("adj_o", "adjoe") if c in raw.columns), None)
                    if col:
                        msg += f", median AdjO {pd.to_numeric(raw[col], errors='coerce').median():.1f}"
            except SourceError as e:
                msg = f"ERROR {e}"
            log(f"{s} {path}: {msg}")
    try:
        raw = cbd_get("/torvik/player/season", year=current)
        log(f"{current} /torvik/player/season: {len(raw)} rows; columns {list(raw.columns)[:40]}")
    except SourceError as e:
        log(f"{current} /torvik/player/season: ERROR {e}")


def backfill(seasons, with_box):
    preflight(seasons)
    today = now_ct().date()
    meta = load_json(os.path.join(HIST, "meta.json"), {})
    complete = set(meta.get("complete", []))
    for s in seasons:
        if s in complete:
            continue
        through = min(dt.date(s, 4, 10), today - dt.timedelta(days=1))
        if through < dt.date(s - 1, 11, 1):
            continue
        log(f"Backfilling {s} through {through} ...")
        df, um = update_season(s, through, with_box=with_box, log=log)
        log(f"  {s}: {len(df)} games stored" + (f"; unmatched names: {list(um.values())[:8]}" if um else ""))
        if through == dt.date(s, 4, 10):
            meta = load_json(os.path.join(HIST, "meta.json"), {})
            meta["complete"] = sorted(set(meta.get("complete", [])) | {s})
            save_json(os.path.join(HIST, "meta.json"), meta, indent=0)


def dataset(seasons):
    parts = []
    for s in seasons:
        df = load_season(s)
        if df.empty:
            continue
        df["season"] = s
        df = add_rest(df)
        df = attach_ff(df, ff_asof(team_game_long(df)))
        parts.append(df)
    if not parts:
        raise SystemExit("No history found. Run without --no-backfill first.")
    df = pd.concat(parts, ignore_index=True)
    df = df.dropna(subset=["h_adjo", "a_adjo", "hs", "as"]).reset_index(drop=True)
    df["margin"] = df["hs"] - df["as"]
    df["points"] = df["hs"] + df["as"]
    F = features(df)
    return df, F


# ------------------------------------------------------------------ fitting
def ridge(X, y, lam=1.0, intercept=True):
    if intercept:
        xm, ym = X.mean(0), y.mean()
        Xc, yc = X - xm, y - ym
    else:
        xm, ym, Xc, yc = np.zeros(X.shape[1]), 0.0, X, y
    beta = np.linalg.solve(Xc.T @ Xc + lam * np.eye(X.shape[1]), Xc.T @ yc)
    return beta, (ym - xm @ beta) if intercept else 0.0


def cv_predict(F, y, seasons, feats, intercept, train_mask):
    """Leave-one-season-out predictions for every row (training uses rows in train_mask only)."""
    pred = np.full(len(y), np.nan)
    X = F[feats].to_numpy(float)
    for s in np.unique(seasons):
        tr = train_mask & (seasons != s)
        te = seasons == s
        if tr.sum() < 200:
            continue
        b, c = ridge(X[tr], y[tr], intercept=intercept)
        pred[te] = X[te] @ b + c
    return pred


def rmse(a, b):
    m = ~(np.isnan(a) | np.isnan(b))
    return float(np.sqrt(np.mean((a[m] - b[m]) ** 2))) if m.any() else float("nan")


def forward_select(F, y, seasons, base, candidates, intercept, mask, min_gain=0.02):
    chosen, log_rows = list(base), []
    best = rmse(cv_predict(F, y, seasons, chosen, intercept, mask)[mask], y[mask])
    log_rows.append({"step": "base", "features": list(chosen), "rmse": round(best, 3)})
    remaining = list(candidates)
    while remaining:
        trials = [(rmse(cv_predict(F, y, seasons, chosen + [c], intercept, mask)[mask], y[mask]), c) for c in remaining]
        trials = [t for t in trials if not np.isnan(t[0])]
        if not trials:
            break
        r, c = min(trials)
        if np.isnan(best) or best - r < min_gain:
            break
        chosen.append(c)
        remaining.remove(c)
        best = r
        log_rows.append({"step": f"+{c}", "features": list(chosen), "rmse": round(r, 3)})
    return chosen, log_rows


def fit_w(market, pure, actual):
    d, a = pure - market, actual - market
    m = ~(np.isnan(d) | np.isnan(a))
    return float(np.clip((d[m] * a[m]).sum() / max((d[m] ** 2).sum(), 1e-9), 0, 1))


# ------------------------------------------------------------------ backtest
def candidates_frame(df, pm, pt, sig):
    """Every side of every lined game with pure gap/EV, anchored EV and result (at -110)."""
    rows = []
    pay = payout(PRICE)
    for i in np.where(df["spread_home"].notna().to_numpy())[0]:
        r = df.iloc[i]
        L, mu_p, mu_a = r["spread_home"], pm["pure"][i], pm["anch"][i]
        for side in ("home", "away"):
            line = L if side == "home" else -L
            out = []
            for mu, s in ((mu_p, sig["margin_pure"]), (mu_a, sig["margin_anch"])):
                if side == "home":
                    w, p, l = cover_probs(mu, s, -line)
                else:
                    l, p, w = cover_probs(mu, s, line)
                out.append(w * pay - l)
            gap = (mu_p + line) if side == "home" else (line - mu_p)
            m = r["margin"] if side == "home" else -r["margin"]
            res = np.sign(m + line)
            rows.append((r["season"], "spread", gap, out[0], out[1], res))
    for i in np.where(df["total"].notna().to_numpy())[0]:
        r = df.iloc[i]
        T, mu_p, mu_a = r["total"], pt["pure"][i], pt["anch"][i]
        evs = []
        for mu, s in ((mu_p, sig["total_pure"]), (mu_a, sig["total_anch"])):
            w, p, l = cover_probs(mu, s, T)
            evs.append((w * pay - l, l * pay - w))
        for k, side in enumerate(("over", "under")):
            gap = (mu_p - T) * (1 if side == "over" else -1)
            res = np.sign((r["points"] - T) * (1 if side == "over" else -1))
            rows.append((r["season"], "total", gap, evs[0][k], evs[1][k], res))
    c = pd.DataFrame(rows, columns=["season", "market", "gap", "ev_pure", "ev_anch", "res"])
    return c.dropna(subset=["gap", "ev_pure", "ev_anch"])


def apply_rules(c, rule, units):
    pure_ok = rule["pure_on"] & (c["gap"] >= rule["pure_min"]) & (c["gap"] < rule["pure_max"]) & (c["ev_pure"] > 0)
    anch_ok = rule["anch_on"] & (c["ev_anch"] >= rule["anch_ev"]) & (c["gap"] > 0)
    sel = pure_ok | anch_ok
    u = np.where((pure_ok & anch_ok) | (anch_ok & (c["ev_anch"] >= units["big_anch_ev"])), units["big"], units["base"])
    out = c[sel].copy()
    out["units"] = u[sel.to_numpy()]
    out["legs"] = np.where(pure_ok[sel] & anch_ok[sel], "both", np.where(pure_ok[sel], "pure", "anchored"))
    out["profit"] = np.where(out["res"] > 0, out["units"] * payout(PRICE), np.where(out["res"] < 0, -out["units"], 0.0))
    return out


def summarize(b):
    if b.empty:
        return {"bets": 0, "w": 0, "l": 0, "p": 0, "units": 0, "profit": 0, "roi": None}
    return {"bets": int(len(b)), "w": int((b["res"] > 0).sum()), "l": int((b["res"] < 0).sum()),
            "p": int((b["res"] == 0).sum()), "units": round(float(b["units"].sum()), 1),
            "profit": round(float(b["profit"].sum()), 2), "roi": round(float(b["profit"].sum() / b["units"].sum()), 4)}


RULE_GRID_PURE = [None, (3, 6), (3, 8), (4, 8), (4, 10), (5, 10), (6, 12)]
RULE_GRID_ANCH = [None, 0.03, 0.05, 0.08]


def choose_rules(c, market, units):
    cm = c[c["market"] == market]
    results = []
    for pg in RULE_GRID_PURE:
        for ae in RULE_GRID_ANCH:
            if pg is None and ae is None:
                continue
            rule = {"pure_on": pg is not None, "pure_min": float(pg[0]) if pg else 4.0,
                    "pure_max": float(pg[1]) if pg else 8.0, "anch_on": ae is not None, "anch_ev": ae if ae else 0.05}
            ch = summarize(apply_rules(cm[cm["season"].map(CHOOSE)], rule, units))
            va = summarize(apply_rules(cm[cm["season"].map(VALIDATE)], rule, units))
            results.append({"rule": rule, "choose": ch, "validate": va})
    ok = [r for r in results if r["choose"]["bets"] >= MIN_BETS and r["choose"]["roi"] is not None]
    ok.sort(key=lambda r: (r["choose"]["roi"], r["choose"]["bets"]), reverse=True)
    best = ok[0] if ok else None
    if best is None or best["choose"]["roi"] <= 0:
        rule = dict(DEFAULT_RULES[market], pure_on=False, anch_on=False)
        return rule, results, ok[:10], False
    return best["rule"], results, ok[:10], True


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seasons", default=os.environ.get("FIT_SEASONS") or "")
    ap.add_argument("--no-backfill", action="store_true")
    ap.add_argument("--no-box", action="store_true")
    ap.add_argument("--check", action="store_true", help="report data-source coverage and exit")
    a = ap.parse_args()
    current = season_for(now_ct().date())
    if a.check:
        check_sources(current)
        return
    seasons = [s for s in parse_seasons(a.seasons or f"2016-{current}") if s <= current and s not in SKIP_SEASONS]
    if not a.no_backfill:
        backfill(seasons, with_box=not a.no_box)

    df, F = dataset(seasons)
    seasons_arr = df["season"].to_numpy()
    hist_mask = np.ones(len(df), bool)  # fit on completed seasons + current season to date
    choose_mask = df["season"].map(CHOOSE).to_numpy()
    y_m, y_t = df["margin"].to_numpy(float), df["points"].to_numpy(float)
    log(f"Dataset: {len(df)} games, {int(df['spread_home'].notna().sum())} with a spread, seasons {sorted(set(seasons_arr))}")
    ff_cov = float(df["h_ff_g"].notna().mean()) if "h_ff_g" in df else 0.0
    m_cands = MARGIN_CANDIDATES if ff_cov > 0.5 else [c for c in MARGIN_CANDIDATES if not c.startswith("m_")]
    t_cands = TOTAL_CANDIDATES if ff_cov > 0.5 else [c for c in TOTAL_CANDIDATES if not c.startswith("t_")]

    sel_mask = choose_mask if len(set(seasons_arr[choose_mask])) >= 3 else hist_mask
    m_feats, m_log = forward_select(F, y_m, seasons_arr, ["base_margin", "home"], m_cands, False, sel_mask)
    t_feats, t_log = forward_select(F, y_t, seasons_arr, ["base_total"], t_cands, True, sel_mask)
    log("Margin features:", m_feats)
    log("Total features:", t_feats)

    pm = cv_predict(F, y_m, seasons_arr, m_feats, False, hist_mask)
    pt = cv_predict(F, y_t, seasons_arr, t_feats, True, hist_mask)
    mk_m = -df["spread_home"].to_numpy(float)
    mk_t = df["total"].to_numpy(float)
    lm = ~np.isnan(mk_m) & choose_mask
    lt = ~np.isnan(mk_t) & choose_mask
    w_s_bt = fit_w(mk_m[lm], pm[lm], y_m[lm]) if lm.sum() > 300 else 0.2
    w_t_bt = fit_w(mk_t[lt], pt[lt], y_t[lt]) if lt.sum() > 300 else 0.2
    am = np.where(np.isnan(mk_m), np.nan, mk_m + w_s_bt * (pm - mk_m))
    at = np.where(np.isnan(mk_t), np.nan, mk_t + w_t_bt * (pt - mk_t))
    sig = {"margin_pure": rmse(pm, y_m), "total_pure": rmse(pt, y_t),
           "margin_anch": rmse(am[lm], y_m[lm]) if lm.any() else 10.3,
           "total_anch": rmse(at[lt], y_t[lt]) if lt.any() else 10.6}

    # accuracy table (lined games)
    acc = {}
    for name, mask in (("choose", choose_mask), ("validate", df["season"].map(VALIDATE).to_numpy()),
                       ("current", seasons_arr == current)):
        mm, mt = mask & ~np.isnan(mk_m), mask & ~np.isnan(mk_t)
        acc[name] = {"games": int(mm.sum()),
                     "margin": {"pure": rmse(pm[mm], y_m[mm]), "anchored": rmse(am[mm], y_m[mm]), "line": rmse(mk_m[mm], y_m[mm])},
                     "total": {"pure": rmse(pt[mt], y_t[mt]), "anchored": rmse(at[mt], y_t[mt]), "line": rmse(mk_t[mt], y_t[mt])}}

    # rules + backtest
    units = DEFAULT_RULES["units"]
    cand = candidates_frame(df, {"pure": pm, "anch": am}, {"pure": pt, "anch": at}, sig)
    rules = json.loads(json.dumps(DEFAULT_RULES))
    grid_report, enabled = {}, {}
    for market in ("spread", "total"):
        rule, allres, top, on = choose_rules(cand, market, units)
        rules[market] = rule
        enabled[market] = on
        grid_report[market] = {"top": top, "tested": len(allres)}
    bets = pd.concat([apply_rules(cand[cand["market"] == mk], rules[mk], units) for mk in ("spread", "total")])
    per = []
    for s in sorted(bets["season"].unique()) if not bets.empty else []:
        b = bets[bets["season"] == s]
        per.append({"season": int(s), "period": "choose" if CHOOSE(s) else "validate" if VALIDATE(s) else "live",
                    **summarize(b), "spread": summarize(b[b["market"] == "spread"]),
                    "total": summarize(b[b["market"] == "total"])})
    groups = {}
    for name, f in (("choose", bets["season"].map(CHOOSE)), ("validate", bets["season"].map(VALIDATE)),
                    ("current", bets["season"] == current)):
        b = bets[f.to_numpy()] if len(bets) else bets
        groups[name] = {"all": summarize(b), **{f"market_{k}": summarize(b[b["market"] == k]) for k in ("spread", "total")},
                        **{f"legs_{k}": summarize(b[b["legs"] == k]) for k in ("pure", "anchored", "both")},
                        **{f"units_{k}": summarize(b[b["units"] == k]) for k in (1.0, 1.5)}}

    # final live fit on every season
    Xm, Xt = F[m_feats].to_numpy(float), F[t_feats].to_numpy(float)
    bm, _ = ridge(Xm, y_m, intercept=False)
    bt, ct = ridge(Xt, y_t, intercept=True)
    pm_in, pt_in = Xm @ bm, Xt @ bt + ct
    la, lb = ~np.isnan(mk_m), ~np.isnan(mk_t)
    w_s = fit_w(mk_m[la], pm[la], y_m[la]) if la.sum() > 300 else w_s_bt
    w_t = fit_w(mk_t[lb], pt[lb], y_t[lb]) if lb.sum() > 300 else w_t_bt

    fits = {
        "version": now_utc().strftime("%Y-%m-%d"), "seasons": sorted(set(int(s) for s in seasons_arr)),
        "margin": {"features": m_feats, "coef": [round(float(x), 4) for x in bm], "intercept": 0.0},
        "total": {"features": t_feats, "coef": [round(float(x), 4) for x in bt], "intercept": round(float(ct), 3)},
        "sigma": {k: round(float(v), 3) for k, v in sig.items()},
        "w": {"spread": round(w_s, 3), "total": round(w_t, 3)}, "w_backtest": {"spread": round(w_s_bt, 3), "total": round(w_t_bt, 3)},
        "rules": rules, "markets_enabled": enabled,
    }
    bt_out = {
        "updated": now_utc().isoformat(), "price": PRICE, "min_bets": MIN_BETS,
        "periods": {"choose": "2016-2022 (excl. 2021)", "validate": "2023-2026", "current": f"{current} to date"},
        "games": int(len(df)), "lined_games": int(la.sum()), "four_factor_coverage": round(ff_cov, 3),
        "selection": {"margin": m_log, "total": t_log}, "accuracy": acc, "rules": rules, "markets_enabled": enabled,
        "summary": groups, "per_season": per, "grid": grid_report,
        "line_sources": df["line_src"].value_counts().head(6).to_dict() if "line_src" in df else {},
    }
    save_json(os.path.join(DATA, "fits.json"), fits, indent=1)
    save_json(os.path.join(DATA, "backtest.json"), bt_out, indent=1)
    log("Rules:", json.dumps(rules))
    log("Choose:", groups["choose"]["all"], "Validate:", groups["validate"]["all"])


if __name__ == "__main__":
    main()
