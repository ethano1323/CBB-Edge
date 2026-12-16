"""Opponent-adjusted efficiency ratings built from ESPN box scores (KenPom/Torvik-style).

For every game:  points per 100 possessions = avg + offense(team) - defense(opponent) + home edge
                 possessions                = avg tempo + tempo(team) + tempo(opponent)
Solved by weighted least squares with a ridge prior pulling each team toward last season's final rating
(regressed toward average). The prior matters early in the season and fades as games are played.

AdjO = points scored per 100 possessions vs an average defense on a neutral floor (higher = better)
AdjD = points allowed per 100 possessions vs an average offense (lower = better)
AdjT = possessions per 40 minutes vs an average-tempo opponent
"""
import numpy as np
import pandas as pd

HALF_LIFE = 120.0   # days; recent games count a little more
LAM = 5.0           # prior strength, in games
PRIOR_REG = 0.65    # carry 65% of last season's offense/defense edge into the new season
TEMPO_REG = 0.80    # tempo is stickier
H_PRIOR, H_LAM = 1.4, 50.0
NON_D1 = "NOND1"


def possessions(df):
    ph = df["h_fga"] - df["h_oreb"] + df["h_tov"] + 0.475 * df["h_fta"]
    pa = df["a_fga"] - df["a_oreb"] + df["a_tov"] + 0.475 * df["a_fta"]
    return (ph + pa) / 2


def d1_keys(df, prior=None):
    """Teams with a real schedule this season (plus last season's teams). Everyone else is lumped as non-D1."""
    n = pd.concat([df["h_key"], df["a_key"]]).value_counts()
    cut = max(3, 0.3 * n.median()) if len(n) else 3
    keys = set(n[n >= cut].index)
    if prior is not None:
        keys |= set(prior.index) & set(n.index)
    return keys


def _prep(df, keys):
    g = df.copy()
    g["poss"] = possessions(g)
    g = g[(g["poss"] > 40) & (g["poss"] < 110)]
    g["hk"] = np.where(g["h_key"].isin(keys), g["h_key"], NON_D1)
    g["ak"] = np.where(g["a_key"].isin(keys), g["a_key"], NON_D1)
    g = g[(g["hk"] != NON_D1) | (g["ak"] != NON_D1)]
    g["d"] = pd.to_datetime(g["date"])
    return g


def _solve(g, idx, n, asof, prior):
    """Fit on games in g (already restricted to before `asof`). Returns (mu, h, o, d, muT, t)."""
    hi = g["hk"].map(idx).to_numpy()
    ai = g["ak"].map(idx).to_numpy()
    loc = np.where(g["neutral"].to_numpy() == 1, 0.0, 1.0)
    age = (asof - g["d"]).dt.days.to_numpy()
    w = 0.5 ** (age / HALF_LIFE)
    poss = g["poss"].to_numpy()
    e_h = 100 * g["hs"].to_numpy() / poss
    e_a = 100 * g["as"].to_numpy() / poss
    po, pdf, pt = prior

    # efficiency: params [mu, h, o(n), d(n)]
    P = 2 + 2 * n
    A = np.zeros((P, P))
    b = np.zeros(P)
    for off, de, sgn, e in ((hi, ai, 1.0, e_h), (ai, hi, -1.0, e_a)):
        I = np.stack([np.zeros_like(off), np.ones_like(off), 2 + off, 2 + n + de], 1)
        V = np.stack([np.ones_like(loc), sgn * loc, np.ones_like(loc), -np.ones_like(loc)], 1)
        np.add.at(A, (I[:, :, None], I[:, None, :]), w[:, None, None] * V[:, :, None] * V[:, None, :])
        np.add.at(b, I, (w * e)[:, None] * V)
    A[0, 0] += 1e-3; b[0] += 1e-3 * 104.0
    A[1, 1] += H_LAM; b[1] += H_LAM * H_PRIOR
    di = np.arange(n)
    A[2 + di, 2 + di] += LAM; b[2 + di] += LAM * po
    A[2 + n + di, 2 + n + di] += LAM; b[2 + n + di] += LAM * pdf
    x = np.linalg.solve(A, b)
    mu, h, o, d = x[0], x[1], x[2:2 + n], x[2 + n:]

    # tempo: params [muT, t(n)]
    T = np.zeros((n + 1, n + 1))
    c = np.zeros(n + 1)
    I = np.stack([np.zeros_like(hi), 1 + hi, 1 + ai], 1)
    np.add.at(T, (I[:, :, None], I[:, None, :]), np.broadcast_to(w[:, None, None], (len(w), 3, 3)))
    np.add.at(c, I, np.broadcast_to((w * poss)[:, None], (len(w), 3)))
    T[0, 0] += 1e-3; c[0] += 1e-3 * 68.0
    T[1 + di, 1 + di] += LAM; c[1 + di] += LAM * pt
    y = np.linalg.solve(T, c)
    return mu, h, o, d, y[0], y[1:]


def _table(keys, mu, o, d, muT, t):
    adjo, adjd = mu + o, mu - d
    out = pd.DataFrame({"key": keys, "adjo": adjo, "adjd": adjd, "adjt": muT + t})
    out["barthag"] = adjo ** 11.5 / (adjo ** 11.5 + adjd ** 11.5)
    out["avg_o"], out["avg_t"] = mu, muT
    return out


def _prior_arrays(keys, prior):
    if prior is None or prior.empty:
        z = np.zeros(len(keys))
        return z, z, z
    p = prior.set_index("key") if "key" in prior.columns else prior
    mu, muT = p["avg_o"].iloc[0], p["avg_t"].iloc[0]
    po = np.array([PRIOR_REG * (p.at[k, "adjo"] - mu) if k in p.index else 0.0 for k in keys])
    pdf = np.array([PRIOR_REG * (mu - p.at[k, "adjd"]) if k in p.index else 0.0 for k in keys])
    pt = np.array([TEMPO_REG * (p.at[k, "adjt"] - muT) if k in p.index else 0.0 for k in keys])
    return po, pdf, pt


def final(df, prior=None):
    """Ratings using every game in df (end of season, or 'now' for the current season)."""
    if df is None or df.empty:
        return pd.DataFrame()
    pidx = prior.set_index("key") if prior is not None and not prior.empty else None
    g = _prep(df, d1_keys(df, pidx))
    if g.empty:
        return pd.DataFrame()
    keys = sorted(set(g["hk"]) | set(g["ak"]))
    idx = {k: i for i, k in enumerate(keys)}
    asof = g["d"].max() + pd.Timedelta(days=1)
    mu, h, o, d, muT, t = _solve(g, idx, len(keys), asof, _prior_arrays(keys, prior))
    out = _table(keys, mu, o, d, muT, t)
    out["games"] = out["key"].map(pd.concat([g["hk"], g["ak"]]).value_counts()).fillna(0).astype(int)
    out.attrs["hca_per100"] = h
    return out[out["key"] != NON_D1].reset_index(drop=True)


def season_asof(df, prior=None, log=None):
    """Ratings as of each game date (using only earlier games) -> long DataFrame[date, key, adjo, adjd, adjt, barthag, avg_o, avg_t]."""
    if df is None or df.empty:
        return pd.DataFrame()
    pidx = prior.set_index("key") if prior is not None and not prior.empty else None
    g = _prep(df, d1_keys(df, pidx))
    keys = sorted(set(g["hk"]) | set(g["ak"]))
    idx = {k: i for i, k in enumerate(keys)}
    pr = _prior_arrays(keys, prior)
    parts = []
    for ds in sorted(df["date"].unique()):
        D = pd.Timestamp(ds)
        past = g[g["d"] < D]
        if len(past) < 20:  # opening days: prior only
            mu0 = prior["avg_o"].iloc[0] if prior is not None and not prior.empty else 104.0
            mt0 = prior["avg_t"].iloc[0] if prior is not None and not prior.empty else 68.0
            tab = _table(keys, mu0, pr[0], pr[1], mt0, pr[2])
        else:
            mu, h, o, d, muT, t = _solve(past, idx, len(keys), D, pr)
            tab = _table(keys, mu, o, d, muT, t)
        tab["date"] = ds
        parts.append(tab)
    out = pd.concat(parts, ignore_index=True)
    return out[out["key"] != NON_D1]


def attach(df, asof):
    """Merge as-of ratings onto games (h_/a_ adjo, adjd, adjt, barthag; avg_o, avg_t)."""
    if asof is None or asof.empty:
        return df
    cols = ["adjo", "adjd", "adjt", "barthag"]
    for side in "ha":
        m = asof[["date", "key"] + cols].rename(columns={"key": f"{side}_key", **{c: f"{side}_{c}" for c in cols}})
        df = df.merge(m, on=["date", f"{side}_key"], how="left")
    avg = asof.groupby("date")[["avg_o", "avg_t"]].first().reset_index()
    return df.merge(avg, on="date", how="left")


def with_ranks(tab):
    t = tab.copy()
    t["net"] = t["adjo"] - t["adjd"]
    t["rank"] = t["net"].rank(ascending=False, method="min").astype(int)
    t["adjo_rk"] = t["adjo"].rank(ascending=False, method="min").astype(int)
    t["adjd_rk"] = t["adjd"].rank(ascending=True, method="min").astype(int)
    t["adjt_rk"] = t["adjt"].rank(ascending=False, method="min").astype(int)
    return t
