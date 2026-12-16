"""Model core: features, four factors, projections, edge rules. Mirrored in index.html (keep in sync)."""
import math

import numpy as np
import pandas as pd

from common import normalize, side_eval

# Home courts at roughly 3,700 ft or higher (ESPN location names, normalized)
ALTITUDE = {normalize(x) for x in ("Air Force", "Wyoming", "Northern Arizona", "Colorado", "Denver", "Colorado State",
            "Northern Colorado", "Utah", "Utah State", "BYU", "Weber State", "Utah Valley", "Southern Utah", "New Mexico",
            "Montana State", "Idaho State", "Nevada", "UTEP", "New Mexico State")}

MARGIN_CANDIDATES = ["rest_diff", "alt", "home_conf", "m_efg", "m_tov", "m_orb", "m_ftr"]
TOTAL_CANDIDATES = ["early", "neutral", "alt", "conf", "t_3par", "t_ftr", "t_orb", "t_tov"]

DEFAULT_RULES = {
    "spread": {"pure_on": True, "pure_min": 4.0, "pure_max": 8.0, "anch_on": True, "anch_ev": 0.05},
    "total": {"pure_on": True, "pure_min": 4.0, "pure_max": 9.0, "anch_on": True, "anch_ev": 0.05},
    "units": {"base": 1.0, "big": 1.5, "big_anch_ev": 0.08},
    "flag_gap": {"spread": 8.0, "total": 10.0},
}

# Used until the first refit replaces them (data/fits.json)
DEFAULT_FITS = {
    "version": "prior", "margin": {"features": ["base_margin", "home"], "coef": [1.0, 3.0], "intercept": 0.0},
    "total": {"features": ["base_total"], "coef": [1.0], "intercept": 0.0},
    "sigma": {"margin_pure": 11.0, "total_pure": 11.5, "margin_anch": 10.3, "total_anch": 10.6},
    "w": {"spread": 0.2, "total": 0.2}, "rules": DEFAULT_RULES,
}

FF_STATS = ["efg", "tov", "orb", "ftr", "3par"]
FF_PRIOR = {"efg": 0.50, "tov": 0.180, "orb": 0.29, "ftr": 0.32, "3par": 0.38}
FF_K = 5.0  # shrink four factors toward league average with 5 games of prior weight


# ----------------------------------------------------------------- four factors (as-of each date)
def team_game_long(games):
    """games: one row per game with h_/a_ box columns -> long table, one row per team-game with own+opp box."""
    box = ["fgm", "fga", "tpm", "tpa", "ftm", "fta", "oreb", "dreb", "tov"]
    need = [f"{s}_{b}" for s in "ha" for b in box]
    g = games.dropna(subset=need)
    if g.empty:
        return pd.DataFrame()
    rows = []
    for me, op in (("h", "a"), ("a", "h")):
        d = pd.DataFrame({"date": g["date"], "team": g[f"{me}_key"]})
        for b in box:
            d[b] = g[f"{me}_{b}"].values
            d["o_" + b] = g[f"{op}_{b}"].values
        rows.append(d)
    return pd.concat(rows, ignore_index=True).sort_values(["team", "date"])


def ff_from_sums(s):
    poss = s["fga"] - s["oreb"] + s["tov"] + 0.475 * s["fta"]
    oposs = s["o_fga"] - s["o_oreb"] + s["o_tov"] + 0.475 * s["o_fta"]
    return {
        "efg": (s["fgm"] + 0.5 * s["tpm"]) / s["fga"], "efgd": (s["o_fgm"] + 0.5 * s["o_tpm"]) / s["o_fga"],
        "tov": s["tov"] / poss, "tovd": s["o_tov"] / oposs,
        "orb": s["oreb"] / (s["oreb"] + s["o_dreb"]), "orbd": s["o_oreb"] / (s["o_oreb"] + s["dreb"]),
        "ftr": s["fta"] / s["fga"], "ftrd": s["o_fta"] / s["o_fga"],
        "3par": s["tpa"] / s["fga"], "3pard": s["o_tpa"] / s["o_fga"],
    }


def ff_asof(long):
    """Season-to-date four factors BEFORE each team-game (shift by one game), shrunk to league average."""
    if long.empty:
        return pd.DataFrame()
    cols = [c for c in long.columns if c not in ("date", "team")]
    cum = long.groupby("team")[cols].cumsum() - long[cols]
    cum["g"] = long.groupby("team").cumcount()
    ff = pd.DataFrame(ff_from_sums(cum))
    for k in list(ff.columns):
        base = k[:-1] if k.endswith("d") and k[:-1] in FF_PRIOR else k
        prior = FF_PRIOR[base]
        ff[k] = (cum["g"] * ff[k].fillna(prior) + FF_K * prior) / (cum["g"] + FF_K)
    ff["g"] = cum["g"]
    ff["date"], ff["team"] = long["date"].values, long["team"].values
    return ff


def ff_current(long):
    """Latest season-to-date four factors per team (for upcoming games)."""
    if long.empty:
        return {}
    cols = [c for c in long.columns if c not in ("date", "team")]
    s = long.groupby("team")[cols].sum()
    g = long.groupby("team").size()
    ff = pd.DataFrame(ff_from_sums(s))
    for k in list(ff.columns):
        base = k[:-1] if k.endswith("d") and k[:-1] in FF_PRIOR else k
        prior = FF_PRIOR[base]
        ff[k] = (g * ff[k].fillna(prior) + FF_K * prior) / (g + FF_K)
    ff["g"] = g
    return ff.to_dict("index")


def attach_ff(games, ff):
    """Merge as-of four factors onto games (h_ and a_ prefixes)."""
    if ff is None or len(ff) == 0:
        return games
    for side in "ha":
        f = ff.add_prefix(side + "_ff_").rename(columns={f"{side}_ff_date": "date", f"{side}_ff_team": f"{side}_key"})
        games = games.merge(f, on=["date", f"{side}_key"], how="left")
    return games


# ----------------------------------------------------------------- features
def features(df):
    """df needs h_/a_ adjo, adjd, adjt, avg_o, avg_t, neutral, conf, h_loc, h_rest, a_rest, date;
    optional h_ff_*/a_ff_* four factors. Returns a DataFrame of model features (same index)."""
    f = pd.DataFrame(index=df.index)
    poss = df["h_adjt"] * df["a_adjt"] / df["avg_t"]
    eff_h = df["h_adjo"] * df["a_adjd"] / df["avg_o"]
    eff_a = df["a_adjo"] * df["h_adjd"] / df["avg_o"]
    f["poss"] = poss
    f["base_margin"] = (eff_h - eff_a) * poss / 100
    f["base_total"] = (eff_h + eff_a) * poss / 100
    neutral = df["neutral"].astype(float)
    f["home"] = 1 - neutral
    f["neutral"] = neutral
    f["conf"] = df["conf"].astype(float)
    f["home_conf"] = f["home"] * f["conf"]
    hr = df["h_rest"].fillna(7).clip(0, 7)
    ar = df["a_rest"].fillna(7).clip(0, 7)
    f["rest_diff"] = (hr - ar).clip(-4, 4)
    f["alt"] = f["home"] * df["h_loc"].fillna("").map(normalize).isin(ALTITUDE).astype(float)
    d = pd.to_datetime(df["date"])
    nov1 = pd.to_datetime((d.dt.year - (d.dt.month < 8).astype(int)).astype(str) + "-11-01")
    f["early"] = ((d - nov1).dt.days < 21).astype(float)

    def ff(side, k):
        c = f"{side}_ff_{k}"
        base = k[:-1] if k.endswith("d") and k[:-1] in FF_PRIOR else k
        return df[c].fillna(FF_PRIOR[base]) if c in df else pd.Series(FF_PRIOR[base], index=df.index)

    f["m_efg"] = 100 * (ff("h", "efg") + ff("a", "efgd") - ff("a", "efg") - ff("h", "efgd"))
    f["m_tov"] = 100 * (ff("a", "tov") + ff("h", "tovd") - ff("h", "tov") - ff("a", "tovd"))
    f["m_orb"] = 100 * (ff("h", "orb") + ff("a", "orbd") - ff("a", "orb") - ff("h", "orbd"))
    f["m_ftr"] = 100 * (ff("h", "ftr") + ff("a", "ftrd") - ff("a", "ftr") - ff("h", "ftrd"))
    f["t_3par"] = 100 * (ff("h", "3par") + ff("a", "3pard") + ff("a", "3par") + ff("h", "3pard") - 4 * FF_PRIOR["3par"])
    f["t_ftr"] = 100 * (ff("h", "ftr") + ff("a", "ftrd") + ff("a", "ftr") + ff("h", "ftrd") - 4 * FF_PRIOR["ftr"])
    f["t_orb"] = 100 * (ff("h", "orb") + ff("a", "orbd") + ff("a", "orb") + ff("h", "orbd") - 4 * FF_PRIOR["orb"])
    f["t_tov"] = 100 * (ff("h", "tov") + ff("a", "tovd") + ff("a", "tov") + ff("h", "tovd") - 4 * FF_PRIOR["tov"])
    return f


def predict(fit_part, F):
    X = F[fit_part["features"]].to_numpy(float)
    return X @ np.array(fit_part["coef"]) + fit_part.get("intercept", 0.0)


# ----------------------------------------------------------------- plays (Python mirror of the site's logic)
def best_side(game, market, side, mu, sigma):
    """Best book for one side -> dict or None."""
    best = None
    for b in game["books"]:
        if market == "spread":
            line, price = (b.get("sh"), b.get("shp")) if side == "home" else (b.get("sa"), b.get("sap"))
        else:
            line, price = b.get("t"), (b.get("op") if side == "over" else b.get("up"))
        if line is None or price is None:
            continue
        w, p, ev, gap = side_eval(market, side, line, price, mu, sigma)
        if best is None or ev > best["ev"]:
            best = {"book": b.get("title") or b.get("book"), "line": line, "price": price, "ev": ev, "gap": gap,
                    "p": w}
    return best


def evaluate_game(game, fits, rules=None):
    """game: dict with pure{margin,total}, anch{margin,total}, books[]. Returns list of plays."""
    rules = rules or fits.get("rules") or DEFAULT_RULES
    sg = fits["sigma"]
    plays = []
    for market, sides, key in (("spread", ("home", "away"), "margin"), ("total", ("over", "under"), "total")):
        r = rules[market]
        for side in sides:
            # best price by the market-anchored view, then judge both legs at that same book/line/price
            anch = best_side(game, market, side, game["anch"][key], sg[f"{key}_anch"])
            if not anch:
                continue
            _, _, ev_p, gap_p = side_eval(market, side, anch["line"], anch["price"], game["pure"][key], sg[f"{key}_pure"])
            pure = {"ev": ev_p, "gap": gap_p}
            pure_ok = r["pure_on"] and r["pure_min"] <= gap_p < r["pure_max"] and ev_p > 0
            anch_ok = r["anch_on"] and anch["ev"] >= r["anch_ev"] and gap_p > 0  # pure model must agree on the side
            if not (pure_ok or anch_ok):
                continue
            u = rules["units"]
            units = u["big"] if (pure_ok and anch_ok) or (anch_ok and anch["ev"] >= u["big_anch_ev"]) else u["base"]
            pick = anch
            plays.append({
                "game": game["id"], "market": market, "side": side, "book": pick["book"], "line": pick["line"],
                "price": pick["price"], "gap": round(pure["gap"], 2), "ev_pure": round(pure["ev"], 4),
                "ev_anch": round(anch["ev"], 4), "legs": ("both" if pure_ok and anch_ok else "pure" if pure_ok else "anchored"),
                "units": units, "flag": abs(pure["gap"]) > rules["flag_gap"][market],
            })
    return plays


def grade(market, side, line, hs, as_):
    """1 win, 0 push, -1 loss."""
    if market == "spread":
        m = (hs - as_) if side == "home" else (as_ - hs)
        v = m + line
    else:
        v = (hs + as_ - line) * (1 if side == "over" else -1)
    return 1 if v > 0 else (0 if v == 0 else -1)
