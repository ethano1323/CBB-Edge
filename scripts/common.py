"""Shared helpers: paths, time, HTTP, odds math, team-name matching."""
import datetime as dt
import difflib
import gzip
import json
import math
import os
import re
import time
import unicodedata
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
HIST = os.path.join(DATA, "hist")
CT = ZoneInfo("America/Chicago")
UTC = dt.timezone.utc


# ---------------------------------------------------------------- time
def now_utc():
    o = os.environ.get("CBB_NOW")  # tests only
    if o:
        return dt.datetime.fromisoformat(o).astimezone(UTC)
    return dt.datetime.now(UTC)


def now_ct():
    return now_utc().astimezone(CT)


def season_for(d):
    """Season label = the year it ends (2026-27 season -> 2027)."""
    return d.year + 1 if d.month >= 8 else d.year


def season_dates(season):
    d, end = dt.date(season - 1, 11, 1), dt.date(season, 4, 10)
    out = []
    while d <= end:
        out.append(d)
        d += dt.timedelta(days=1)
    return out


def parse_iso(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)


# ---------------------------------------------------------------- files
def load_json(path, default=None):
    try:
        if path.endswith(".gz"):
            with gzip.open(path, "rt") as f:
                return json.load(f)
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def save_json(path, obj, indent=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    if path.endswith(".gz"):
        with gzip.open(tmp, "wt") as f:
            json.dump(obj, f, separators=(",", ":"), default=_jdefault)
    else:
        with open(tmp, "w") as f:
            json.dump(obj, f, indent=indent, separators=None if indent else (",", ":"), default=_jdefault)
    os.replace(tmp, path)


def _jdefault(o):
    if hasattr(o, "item"):
        return o.item()
    if isinstance(o, (dt.date, dt.datetime)):
        return o.isoformat()
    raise TypeError(type(o))


def clean(x, nd=2):
    """Round floats and turn NaN into None for JSON."""
    if x is None:
        return None
    try:
        if isinstance(x, float) and math.isnan(x):
            return None
        if isinstance(x, float):
            return round(x, nd)
        if hasattr(x, "item"):
            return clean(x.item(), nd)
    except Exception:
        pass
    return x


# ---------------------------------------------------------------- HTTP
_S = None
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def http_get(url, params=None, timeout=30, retries=4, headers=None):
    """Returns SimpleNamespace(status, content, headers, url). Never raises on HTTP errors."""
    if os.environ.get("CBB_MOCK"):
        import sys
        sys.path.insert(0, os.path.join(ROOT, "tests"))
        from mock_world import mock_get
        return mock_get(url, params or {})
    global _S
    if _S is None:
        _S = requests.Session()
        _S.headers.update({"User-Agent": UA, "Accept": "*/*"})
    last = None
    for i in range(retries):
        try:
            r = _S.get(url, params=params, timeout=timeout, headers=headers)
            if r.status_code in (429, 500, 502, 503, 504):
                last = SimpleNamespace(status=r.status_code, content=r.content, headers=dict(r.headers), url=url)
                time.sleep(2 * (i + 1))
                continue
            return SimpleNamespace(status=r.status_code, content=r.content, headers=dict(r.headers), url=url)
        except requests.RequestException as e:
            last = SimpleNamespace(status=0, content=str(e).encode(), headers={}, url=url)
            time.sleep(2 * (i + 1))
    return last


def http_post(url, payload, timeout=30, retries=3):
    """POST JSON. Returns SimpleNamespace(status, content, headers, url). Never raises on HTTP errors."""
    if os.environ.get("CBB_MOCK"):
        import sys
        sys.path.insert(0, os.path.join(ROOT, "tests"))
        from mock_world import mock_post
        return mock_post(url, payload)
    global _S
    if _S is None:
        _S = requests.Session()
        _S.headers.update({"User-Agent": UA, "Accept": "*/*"})
    last = None
    for i in range(retries):
        try:
            r = _S.post(url, json=payload, timeout=timeout)
            last = SimpleNamespace(status=r.status_code, content=r.content, headers=dict(r.headers), url=url)
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(3 * (i + 1))
                continue
            return last
        except requests.RequestException as e:
            last = SimpleNamespace(status=0, content=str(e).encode(), headers={}, url=url)
            time.sleep(3 * (i + 1))
    return last


def as_json(resp):
    """Parse JSON from a response, transparently gunzipping .gz payloads."""
    if resp is None or resp.status != 200:
        return None
    raw = resp.content
    for attempt in (raw, None):
        try:
            if attempt is None:
                attempt = gzip.decompress(raw)
            return json.loads(attempt)
        except Exception:
            continue
    return None


# ---------------------------------------------------------------- odds math
def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def payout(american):
    """Profit per 1 unit risked."""
    a = float(american)
    return a / 100.0 if a > 0 else 100.0 / -a


def cover_probs(mu, sigma, threshold):
    """P(X > t), P(X == t), P(X < t) for an integer-valued outcome X ~ N(mu, sigma).

    Used for: home margin vs t = -home_spread, and game total vs t = total line.
    """
    if abs(threshold - round(threshold)) < 1e-9:
        t = round(threshold)
        win = 1 - norm_cdf((t + 0.5 - mu) / sigma)
        lose = norm_cdf((t - 0.5 - mu) / sigma)
        return win, 1 - win - lose, lose
    win = 1 - norm_cdf((threshold - mu) / sigma)
    return win, 0.0, 1 - win


def side_eval(market, side, line, price, mu, sigma):
    """Evaluate one bet. market 'spread' (line = that side's spread) or 'total' (line = total).

    mu is expected HOME margin (spread) or expected total. Returns (p_win, p_push, ev, gap_pts).
    """
    if market == "spread":
        if side == "home":
            w, p, l = cover_probs(mu, sigma, -line)
            gap = mu + line
        else:  # away line = -home line ; away covers when margin < line_away
            l, p, w = cover_probs(mu, sigma, line)
            gap = line - mu
    else:
        w, p, l = cover_probs(mu, sigma, line)
        gap = mu - line
        if side == "under":
            w, l = l, w
            gap = -gap
    ev = w * payout(price) - l
    return w, p, ev, gap


# ---------------------------------------------------------------- team names
def normalize(name):
    s = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ").replace("'", "").replace("’", "")
    s = re.sub(r"[().,\-/]", " ", s)
    words = []
    for w in s.split():
        if w in ("state", "st", "saint"):
            w = "st"
        if w in ("the", "university", "of", "u"):
            continue
        words.append(w)
    return " ".join(words)


# ESPN location / display names -> Torvik names (first one that exists in Torvik's list wins)
ALIASES = {
    "uconn": ["Connecticut"], "ole miss": ["Mississippi"], "nc st": ["N.C. State"],
    "ul monroe": ["Louisiana Monroe"], "louisiana": ["Louisiana Lafayette", "Louisiana"],
    "uic": ["Illinois Chicago"], "omaha": ["Nebraska Omaha", "Omaha"],
    "kansas city": ["UMKC", "Kansas City"], "ualbany": ["Albany"], "albany": ["Albany"],
    "florida international": ["FIU"], "fiu": ["FIU"], "pennsylvania": ["Penn"],
    "grambling": ["Grambling St."], "sam houston": ["Sam Houston St."], "mcneese": ["McNeese St.", "McNeese"],
    "nicholls": ["Nicholls St.", "Nicholls"], "ut martin": ["Tennessee Martin"],
    "east texas a and m": ["East Texas A&M", "Texas A&M Commerce"],
    "texas a and m commerce": ["Texas A&M Commerce", "East Texas A&M"],
    "texas a and m corpus christi": ["Texas A&M Corpus Chris", "Texas A&M Corpus Christi"],
    "seattle": ["Seattle"], "st thomas minnesota": ["St. Thomas"],
    "long island": ["LIU", "LIU Brooklyn"], "liu": ["LIU", "LIU Brooklyn"],
    "queens": ["Queens"], "st francis pa": ["Saint Francis", "St. Francis PA"],
    "st francis": ["Saint Francis", "St. Francis PA"],
    "california baptist": ["Cal Baptist"], "csu northridge": ["Cal St. Northridge", "CSUN"],
    "csun": ["Cal St. Northridge", "CSUN"], "csu bakersfield": ["Cal St. Bakersfield"],
    "csu fullerton": ["Cal St. Fullerton"], "loyola maryland": ["Loyola MD"],
    "lmu": ["Loyola Marymount"], "south carolina upstate": ["USC Upstate"],
    "se louisiana": ["Southeastern Louisiana"], "app st": ["Appalachian St."],
    "umass": ["Massachusetts"], "detroit mercy": ["Detroit", "Detroit Mercy"],
    "iu indianapolis": ["IU Indy", "IUPUI"], "iu indy": ["IU Indy", "IUPUI"],
    "purdue fort wayne": ["Purdue Fort Wayne", "Fort Wayne"], "miami": ["Miami FL"],
    "miami fl": ["Miami FL"], "miami oh": ["Miami OH"], "hawaii": ["Hawaii"],
    "southern miss": ["Southern Miss"], "southern mississippi": ["Southern Miss"],
    "etsu": ["East Tennessee St."], "sfa": ["Stephen F. Austin"], "utrgv": ["UT Rio Grande Valley"],
    "ut rio grande valley": ["UT Rio Grande Valley"], "siue": ["SIU Edwardsville"],
    "fgcu": ["Florida Gulf Coast"], "fau": ["Florida Atlantic"], "ucf": ["UCF"],
    "umes": ["Maryland Eastern Shore"], "unc wilmington": ["UNC Wilmington"],
    "charleston": ["Charleston", "College of Charleston"],
    "college charleston": ["Charleston", "College of Charleston"],
    "boston": ["Boston University"], "bu": ["Boston University"],
    "citadel": ["The Citadel"], "houston christian": ["Houston Christian", "Houston Baptist"],
    "tarleton": ["Tarleton St."], "southeast missouri": ["Southeast Missouri St."],
    "southeast missouri st": ["Southeast Missouri St."], "army": ["Army"],
    "mississippi valley st": ["Mississippi Valley St."], "gardner webb": ["Gardner Webb"],
    "little rock": ["Little Rock", "Arkansas Little Rock"], "ul lafayette": ["Louisiana Lafayette", "Louisiana"],
    "american": ["American"], "saint marys": ["Saint Mary's"], "st marys": ["Saint Mary's"],
    "st peters": ["Saint Peter's"], "st josephs": ["Saint Joseph's"], "st louis": ["Saint Louis"],
    "st bonaventure": ["St. Bonaventure"], "st johns": ["St. John's"], "mount st marys": ["Mount St. Mary's"],
    "green bay": ["Green Bay"], "milwaukee": ["Milwaukee"], "usc": ["USC"],
}


class TeamMatcher:
    """Map ESPN teams (by id) to Torvik team names, with a cache and user overrides."""

    def __init__(self, torvik_names, cache=None, overrides=None):
        self.names = list(torvik_names)
        self.by_norm = {normalize(n): n for n in self.names}
        self.cache = dict(cache or {})
        self.over = {normalize(k): v for k, v in (overrides or {}).items()}
        self.over_ids = {str(k): v for k, v in (overrides or {}).items()}
        self.unmatched = {}

    def _try(self, label):
        n = normalize(label)
        if not n:
            return None
        if n in self.over and self.over[n] in self.names:
            return self.over[n]
        for cand in ALIASES.get(n, []):
            if cand in self.names:
                return cand
        return self.by_norm.get(n)

    def match(self, team):
        """team: dict with id, location, displayName, shortDisplayName, name (nickname)."""
        tid = str(team.get("id", ""))
        if tid in self.over_ids and self.over_ids[tid] in self.names:
            return self.over_ids[tid]
        if tid and tid in self.cache and self.cache[tid] in self.names:
            return self.cache[tid]
        labels = [team.get("location"), team.get("shortDisplayName"), team.get("displayName")]
        disp, nick = team.get("displayName") or "", team.get("name") or ""
        if nick and disp.endswith(nick):
            labels.append(disp[: -len(nick)].strip())
        for lab in labels:
            if lab:
                hit = self._try(lab)
                if hit:
                    self.cache[tid] = hit
                    return hit
        # fuzzy, only when the best is clearly better than the runner-up
        base = normalize(team.get("location") or disp)
        scores = sorted(((difflib.SequenceMatcher(None, base, k).ratio(), v) for k, v in self.by_norm.items()),
                        reverse=True)
        if scores and scores[0][0] >= 0.88 and (len(scores) < 2 or scores[0][0] - scores[1][0] >= 0.06):
            self.cache[tid] = scores[0][1]
            return scores[0][1]
        self.unmatched[tid] = team.get("displayName") or team.get("location") or tid
        return None


def pair_similarity(a1, b1, a2, b2):
    f = lambda x, y: difflib.SequenceMatcher(None, normalize(x), normalize(y)).ratio()
    return (f(a1, a2) + f(b1, b2)) / 2
