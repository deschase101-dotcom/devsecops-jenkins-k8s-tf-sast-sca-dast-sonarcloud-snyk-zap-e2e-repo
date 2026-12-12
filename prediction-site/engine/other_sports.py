"""
NBA, NHL and tennis analysis for ProScore (data: ESPN public scoreboard JSON, no key needed).

NBA   – offence/defence point ratings (time-weighted), margin ~ Normal(sd 12), total ~ Normal(sd 17.5).
        Markets: moneyline, point spread, total points.
NHL   – Poisson goal model on regulation scores (like soccer) + overtime handling.
        Markets: moneyline (incl. OT), puck line, total goals.
Tennis – Elo ratings from every ATP/WTA singles match of the last year.  Market: match winner.

When bookmaker odds exist, the model probability is blended with the market's no-vig probability
(60/40) so that thin-data team ratings don't produce fake "value".
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import random
import sys
import time
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

ESPN = "https://site.api.espn.com/apis/site/v2/sports/{path}/scoreboard?dates={d}&limit=500"
UA = "Mozilla/5.0 (compatible; ProScoreBot/1.0)"
MODEL_WEIGHT = 0.6
HORIZON_DAYS = 30  # predict NBA/NHL games up to this many days ahead

SPORTS = {
    "nba": {"path": "basketball/nba", "sport": "basketball", "name": "NBA", "country": "USA"},
    "nhl": {"path": "hockey/nhl", "sport": "hockey", "name": "NHL", "country": "USA / Canada"},
}
LAST_GAMES: dict[str, list[dict]] = {}  # finished games per sport, read by trends.py
TENNIS = {"atp": "tennis/atp", "wta": "tennis/wta"}


# --------------------------------------------------------------------------- fetching
def _fetch(path: str, day: dt.date, today: dt.date, cache_dir: str) -> dict:
    d = day.strftime("%Y%m%d")
    folder = os.path.join(cache_dir, "espn", path.replace("/", "_"))
    os.makedirs(folder, exist_ok=True)
    fp = os.path.join(folder, d + ".json")
    final = (today - day).days > 3  # older days never change -> cache forever
    if final and os.path.exists(fp):
        try:
            with open(fp, encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:  # noqa: BLE001
            pass
    data = None
    for attempt in range(5):
        try:
            req = urllib.request.Request(ESPN.format(path=path, d=d), headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.loads(r.read().decode("utf-8"))
            break
        except Exception as e:  # noqa: BLE001
            if attempt == 4:
                print(f"  ! espn {path} {d}: {e}", file=sys.stderr)
                return {}
            time.sleep(1.5 * 2 ** attempt + random.random())
    if final:
        with open(fp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
    return data


def fetch_days(path: str, days: list[dt.date], today: dt.date, cache_dir: str) -> dict[dt.date, dict]:
    with ThreadPoolExecutor(max_workers=3) as ex:
        res = list(ex.map(lambda d: _fetch(path, d, today, cache_dir), days))
    return dict(zip(days, res))


def american_to_decimal(s) -> float | None:
    try:
        v = float(str(s).replace("+", ""))
    except (TypeError, ValueError):
        return None
    if v == 0:
        return None
    return round(1 + (v / 100 if v > 0 else 100 / -v), 3)


def _f(x):
    try:
        return float(str(x).lstrip("ou"))
    except (TypeError, ValueError):
        return None


def parse_odds(comp: dict) -> dict:
    o = (comp.get("odds") or [None])[0]
    if not o:
        return {}
    ml = o.get("moneyline") or {}
    ps = o.get("pointSpread") or {}
    tot = o.get("total") or {}
    g = lambda d, side, k: ((d.get(side) or {}).get("close") or {}).get(k)  # noqa: E731
    out = {
        "provider": (o.get("provider") or {}).get("name"),
        "ml_h": american_to_decimal(g(ml, "home", "odds")),
        "ml_a": american_to_decimal(g(ml, "away", "odds")),
        "sp_h_line": _f(g(ps, "home", "line")),
        "sp_h": american_to_decimal(g(ps, "home", "odds")),
        "sp_a_line": _f(g(ps, "away", "line")),
        "sp_a": american_to_decimal(g(ps, "away", "odds")),
        "total": _f(o.get("overUnder")) or _f(g(tot, "over", "line")),
        "ov": american_to_decimal(g(tot, "over", "odds")),
        "un": american_to_decimal(g(tot, "under", "odds")),
    }
    return {k: v for k, v in out.items() if v is not None}


# --------------------------------------------------------------------------- NHL official API
NHL_WEEK = "https://api-web.nhle.com/v1/schedule/{d}"


def load_nhl(start: dt.date, today: dt.date, cache_dir: str) -> list[dict]:
    """Official NHL schedule: one request returns 7 days. Old weeks are cached forever."""
    folder = os.path.join(cache_dir, "nhl")
    os.makedirs(folder, exist_ok=True)
    weeks = []
    d = start
    while d <= today + dt.timedelta(days=HORIZON_DAYS + 1):
        weeks.append(d)
        d += dt.timedelta(days=7)

    def get(day: dt.date) -> dict:
        fp = os.path.join(folder, day.isoformat() + ".json")
        final = (today - day).days > 10
        if final and os.path.exists(fp):
            with open(fp, encoding="utf-8") as fh:
                return json.load(fh)
        for attempt in range(4):
            try:
                req = urllib.request.Request(NHL_WEEK.format(d=day.isoformat()), headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.loads(r.read().decode("utf-8"))
                if final:
                    with open(fp, "w", encoding="utf-8") as fh:
                        json.dump(data, fh)
                return data
            except Exception as e:  # noqa: BLE001
                if attempt == 3:
                    print(f"  ! nhl {day}: {e}", file=sys.stderr)
                    return {}
                time.sleep(2 ** attempt)
        return {}

    with ThreadPoolExecutor(max_workers=3) as ex:
        pages = list(ex.map(get, weeks))
    games, seen = [], set()
    for page in pages:
        for day in page.get("gameWeek", []) or []:
            date = dt.date.fromisoformat(day["date"])
            for g in day.get("games", []):
                if g.get("gameType") not in (2, 3) or g["id"] in seen:
                    continue
                seen.add(g["id"])
                h, a = g["homeTeam"], g["awayTeam"]
                name = lambda t: f'{t.get("placeName", {}).get("default", "")} {t.get("commonName", {}).get("default", "")}'.strip()  # noqa: E731
                state = g.get("gameState")
                x = {"id": str(g["id"]), "league": "nhl", "date": date, "kickoff": g.get("startTimeUTC", ""),
                     "home": name(h), "away": name(a), "home_abbr": h.get("abbrev", ""), "away_abbr": a.get("abbrev", ""),
                     "final": state in ("OFF", "FINAL"), "scheduled": state in ("FUT", "PRE", "LIVE", "CRIT"),
                     "live": state in ("LIVE", "CRIT"), "odds": {}}
                if x["final"] and "score" in h and "score" in a:
                    x["hs"], x["as"] = int(h["score"]), int(a["score"])
                    if (g.get("gameOutcome") or {}).get("lastPeriodType", "REG") == "REG":
                        x["hr"], x["ar"] = x["hs"], x["as"]
                    else:  # overtime / shootout: regulation ended level
                        x["hr"] = x["ar"] = min(x["hs"], x["as"])
                elif x["final"]:
                    continue
                dec = lambda t: [float(o["value"]) for o in t.get("odds", []) if o.get("providerId") in (3, 6)]  # noqa: E731
                oh, oa = dec(h), dec(a)
                if oh and oa:
                    x["odds"] = {"provider": "NHL.com feed", "ml_h": round(sum(oh) / len(oh), 3), "ml_a": round(sum(oa) / len(oa), 3)}
                games.append(x)
    games.sort(key=lambda g: g["kickoff"])
    return games


# --------------------------------------------------------------------------- NBA (basketball-reference.com)
BREF = "https://www.basketball-reference.com/leagues/NBA_{season}_games-{month}.html"
NBA_MONTHS = ["october", "november", "december", "january", "february", "march", "april", "may", "june"]
MONTH_NUM = {m: (10 + i - 1) % 12 + 1 for i, m in enumerate(NBA_MONTHS)}


def load_nba(today: dt.date, cache_dir: str) -> list[dict]:
    """Monthly schedule/results pages (allowed by robots.txt, crawl-delay 3s respected). Past months cached forever."""
    import html as htmllib
    import re
    folder = os.path.join(cache_dir, "nba")
    os.makedirs(folder, exist_ok=True)
    cur = today.year + 1 if today.month >= 9 else today.year
    pages = []
    for season in (cur - 1, cur):
        for mon in NBA_MONTHS:
            year = season - 1 if MONTH_NUM[mon] >= 9 else season
            first = dt.date(year, MONTH_NUM[mon], 1)
            if first > today + dt.timedelta(days=HORIZON_DAYS + 1):
                continue
            nxt = dt.date(year + (MONTH_NUM[mon] == 12), MONTH_NUM[mon] % 12 + 1, 1)
            pages.append((season, mon, nxt <= today - dt.timedelta(days=2)))
    games, last_fetch = [], 0.0
    for season, mon, done in pages:
        fp = os.path.join(folder, f"{season}-{mon}.html")
        if done and os.path.exists(fp):
            text = open(fp, encoding="utf-8").read()
        else:
            wait = 3.5 - (time.time() - last_fetch)
            if wait > 0:
                time.sleep(wait)
            last_fetch = time.time()
            try:
                # ask for a fresh copy: a CDN in front of the site can otherwise serve a page from hours ago
                url = BREF.format(season=season, month=mon) + f"?refresh={int(time.time()) // 600}"
                req = urllib.request.Request(url, headers={"User-Agent": UA, "Cache-Control": "no-cache", "Pragma": "no-cache"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    text = r.read().decode("utf-8", errors="replace")
            except Exception as e:  # noqa: BLE001  (404 = month without games)
                print(f"  ! nba {season} {mon}: {e}", file=sys.stderr)
                continue
            if done:
                with open(fp, "w", encoding="utf-8") as fh:
                    fh.write(text)
        for row in re.findall(r"<tr\s*>(.*?)</tr>", text, re.S):
            c = {k: htmllib.unescape(re.sub("<[^>]+>", "", v)).strip()
                 for k, v in re.findall(r'data-stat="(\w+)"[^>]*>(.*?)</t[hd]>', row, re.S)}
            if "home_team_name" not in c or c.get("date_game") in ("Date", ""):
                continue
            try:
                date = dt.datetime.strptime(c["date_game"], "%a, %b %d, %Y").date()
            except ValueError:
                continue
            box = re.search(r"/boxscores/(\w+)\.html", row)
            g = {"id": f'{date:%Y%m%d}{c["home_team_name"][:3].upper()}{c["visitor_team_name"][:3].upper()}',
                 "box": box.group(1) if box else None, "season": season,
                 "league": "nba", "date": date, "home": c["home_team_name"], "away": c["visitor_team_name"],
                 "home_abbr": "", "away_abbr": "", "odds": {}, "note": c.get("game_remarks", ""),
                 "time_local": (c.get("game_start_time", "").replace("p", " pm").replace("a", " am") + " ET").strip(),
                 "kickoff": f'{date.isoformat()}T{_et_to_utc(c.get("game_start_time", ""))}'}
            if c.get("home_pts", "").isdigit() and c.get("visitor_pts", "").isdigit():
                g.update(final=True, scheduled=False, hs=int(c["home_pts"]), **{"as": int(c["visitor_pts"])})
            else:
                g.update(final=False, scheduled=date >= today)
            games.append(g)
    games.sort(key=lambda g: (g["date"], g["kickoff"]))
    return games


def _et_to_utc(t: str) -> str:
    """'7:30p' Eastern -> 'HH:MMZ'-ish string (EST = UTC-5; good enough for display)."""
    import re
    m = re.match(r"(\d+):(\d+)([ap])", t or "")
    if not m:
        return "00:00"
    h = int(m.group(1)) % 12 + (12 if m.group(3) == "p" else 0)
    return f"{(h + 5) % 24:02d}:{m.group(2)}"


# --------------------------------------------------------------------------- team sports
def parse_team_games(days: dict[dt.date, dict], key: str) -> list[dict]:
    games = []
    seen = set()
    for day, data in days.items():
        for ev in data.get("events", []) or []:
            if ev.get("id") in seen:
                continue
            seen.add(ev.get("id"))
            comp = (ev.get("competitions") or [{}])[0]
            cs = {c.get("homeAway"): c for c in comp.get("competitors", [])}
            if "home" not in cs or "away" not in cs:
                continue
            st = ((comp.get("status") or {}).get("type") or {})
            g = {"id": ev["id"], "league": key, "date": day, "kickoff": ev.get("date", ""),
                 "home": cs["home"]["team"]["displayName"], "away": cs["away"]["team"]["displayName"],
                 "home_abbr": cs["home"]["team"].get("abbreviation", ""), "away_abbr": cs["away"]["team"].get("abbreviation", ""),
                 "final": st.get("name") == "STATUS_FINAL", "scheduled": st.get("state") == "pre",
                 "odds": parse_odds(comp)}
            if g["final"]:
                try:
                    g["hs"], g["as"] = int(cs["home"]["score"]), int(cs["away"]["score"])
                except (KeyError, ValueError):
                    continue
                # regulation score (first 3 periods) for hockey
                lh = [x.get("value", 0) for x in cs["home"].get("linescores", [])]
                la = [x.get("value", 0) for x in cs["away"].get("linescores", [])]
                if len(lh) >= 3 and len(la) >= 3:
                    g["hr"], g["ar"] = int(sum(lh[:3])), int(sum(la[:3]))
            games.append(g)
    games.sort(key=lambda g: g["kickoff"])
    return games


def current_share(games_per_team: float, half_season: float) -> float:
    """Weight of this season's games: ~50% at the start, rising to 95% by mid-season.
    Early on, a team's few games are too noisy to trust alone; as the sample grows (and new rosters
    settle), the current season takes over."""
    return min(0.95, 0.5 + 0.45 * games_per_team / half_season)


def season_weighted(weights: list[float], dates: list, cur_start: dt.date, share: float) -> list[float]:
    """Rescale earlier-season weights so they make up only (1 - share) of the total."""
    cur = sum(w for w, d in zip(weights, dates) if d >= cur_start)
    old = sum(w for w, d in zip(weights, dates) if d < cur_start)
    if cur <= 0 or old <= 0:
        return weights
    k = (1 - share) / share * cur / old
    return [w if d >= cur_start else w * k for w, d in zip(weights, dates)]


class Ratings:
    """Multiplicative attack/defence ratings fitted by weighted Poisson likelihood (works for goals or points)."""

    def __init__(self, games: list[dict], ref: dt.date, hk: str, ak: str, half_life: float):
        xi = math.log(2) / half_life
        self.games = [g for g in games if g["date"] < ref and hk in g]
        self.teams = sorted({g["home"] for g in self.games} | {g["away"] for g in self.games})
        self.n = defaultdict(int)
        for g in self.games:
            self.n[g["home"]] += 1
            self.n[g["away"]] += 1
        self.att = {t: 1.0 for t in self.teams}
        self.dfn = {t: 1.0 for t in self.teams}
        self.base, self.ha = 1.0, 1.0
        if len(self.games) < 40:
            self.ok = False
            return
        self.ok = True
        w = [math.exp(-xi * (ref - g["date"]).days) for g in self.games]
        cur_start = season_start(ref)
        cur_games = [g for g in self.games if g["date"] >= cur_start]
        cur_teams = {g["home"] for g in cur_games} | {g["away"] for g in cur_games}
        gpt = 2 * len(cur_games) / max(1, len(cur_teams))  # games played per team this season
        self.current_share = current_share(gpt, half_season=41)  # NBA/NHL: 82-game seasons
        w = season_weighted(w, [g["date"] for g in self.games], cur_start, self.current_share)
        sw = sum(w)
        H = sum(wi * g[hk] for wi, g in zip(w, self.games))
        A = sum(wi * g[ak] for wi, g in zip(w, self.games))
        self.base = (H + A) / (2 * sw)
        self.ha = math.sqrt(H / A)
        prior = self.base * 2  # shrink new teams towards average (≈ 2 games of average output)
        for _ in range(40):
            na, da = defaultdict(float), defaultdict(float)
            for wi, g in zip(w, self.games):
                h, a = g["home"], g["away"]
                na[h] += wi * g[hk]; da[h] += wi * self.base * self.ha * self.dfn[a]
                na[a] += wi * g[ak]; da[a] += wi * self.base / self.ha * self.dfn[h]
            for t in self.teams:
                self.att[t] = (na[t] + prior) / (da[t] + prior)
            nd, dd = defaultdict(float), defaultdict(float)
            for wi, g in zip(w, self.games):
                h, a = g["home"], g["away"]
                nd[a] += wi * g[hk]; dd[a] += wi * self.base * self.ha * self.att[h]
                nd[h] += wi * g[ak]; dd[h] += wi * self.base / self.ha * self.att[a]
            for t in self.teams:
                self.dfn[t] = (nd[t] + prior) / (dd[t] + prior)
            ma = sum(self.att.values()) / len(self.att)
            md = sum(self.dfn.values()) / len(self.dfn)
            for t in self.teams:
                self.att[t] /= ma
                self.dfn[t] /= md

    def can(self, h: str, a: str, min_games: int = 5) -> bool:
        return self.ok and self.n.get(h, 0) >= min_games and self.n.get(a, 0) >= min_games

    def expect(self, h: str, a: str) -> tuple[float, float]:
        return (self.base * self.ha * self.att[h] * self.dfn[a],
                self.base / self.ha * self.att[a] * self.dfn[h])


def phi(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def pois(k: int, lam: float) -> float:
    return math.exp(-lam) * lam ** k / math.factorial(k)


def no_vig(a: float | None, b: float | None) -> tuple[float, float] | None:
    if not a or not b:
        return None
    pa, pb = 1 / a, 1 / b
    s = pa + pb
    return pa / s, pb / s


def blend(model: float, market: float | None) -> float:
    return model if market is None else MODEL_WEIGHT * model + (1 - MODEL_WEIGHT) * market


def nba_markets(mh: float, ma: float, odds: dict) -> list[dict]:
    m, tot = mh - ma, mh + ma
    sd_m, sd_t = 12.0, 17.5
    out = []
    ph = phi(m / sd_m)
    mk = no_vig(odds.get("ml_h"), odds.get("ml_a"))
    out.append(_mkt("ML_H", None, ph, mk[0] if mk else None, odds.get("ml_h")))
    out.append(_mkt("ML_A", None, 1 - ph, mk[1] if mk else None, odds.get("ml_a")))
    L = odds.get("sp_h_line")
    if L is not None:
        p = phi((m + L) / sd_m)
        mk = no_vig(odds.get("sp_h"), odds.get("sp_a"))
        out.append(_mkt("SP_H", L, p, mk[0] if mk else None, odds.get("sp_h")))
        out.append(_mkt("SP_A", -L, 1 - p, mk[1] if mk else None, odds.get("sp_a")))
    T = odds.get("total")
    if T is not None:
        p = 1 - phi((T - tot) / sd_t)
        mk = no_vig(odds.get("ov"), odds.get("un"))
        out.append(_mkt("OV", T, p, mk[0] if mk else None, odds.get("ov")))
        out.append(_mkt("UN", T, 1 - p, mk[1] if mk else None, odds.get("un")))
    return out


TOTAL_LINES = (2.5, 3.5, 4.5, 5.5, 6.5)


def _logit(p: float) -> float:
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def _sigmoid(x: float) -> float:
    return 1 / (1 + math.exp(-x))


def nhl_calibration(games: list[dict], R: "Ratings", ref: dt.date) -> dict:
    """Calibrate the hockey goal model on this season's finished games (before `ref`):
      * scale  - multiplies expected goals so the model's average matches the real average
      * tie_k  - inflates 'tied after 60 min' cells (independent Poisson under-counts close games)
      * shift  - per totals line / tie: logit correction so model averages match this season's real rates
    Everything is shrunk towards 'no correction' when few games are available."""
    cal = {"scale": 1.0, "tie_k": 1.0, "shift": {}}
    cur = [g for g in games if g.get("final") and "hr" in g and season_start(ref) <= g["date"] < ref
           and R.can(g["home"], g["away"], 1)]
    if len(cur) < 40:
        return cal
    w = len(cur) / (len(cur) + 150)
    exp_tot = sum(sum(R.expect(g["home"], g["away"])) for g in cur) / len(cur)
    real_tot = sum(g["hr"] + g["ar"] for g in cur) / len(cur)
    cal["scale"] = round(1 + w * (real_tot / exp_tot - 1), 4)
    t_model = 0.0
    for g in cur:
        lh, la = (x * cal["scale"] for x in R.expect(g["home"], g["away"]))
        t_model += sum(pois(i, lh) * pois(i, la) for i in range(12))
    t_model /= len(cur)
    t_real = sum(1 for g in cur if g["hr"] == g["ar"]) / len(cur)
    k = t_real * (1 - t_model) / max(1e-6, t_model * (1 - t_real))
    cal["tie_k"] = round(1 + w * (k - 1), 4)
    # residual per-line correction
    sums = {L: 0.0 for L in TOTAL_LINES}
    hits = {L: 0 for L in TOTAL_LINES}
    tie_sum = 0.0
    for g in cur:
        mk, _ = nhl_markets(*R.expect(g["home"], g["away"]), {}, cal=dict(cal, shift={}))
        P = {(m["code"], m["line"]): m["model_prob"] for m in mk}
        tot = g["hs"] + g["as"]
        for L in TOTAL_LINES:
            sums[L] += P[("OV", L)]
            hits[L] += tot > L
        tie_sum += P[("RX", None)]
    n = len(cur)
    for L in TOTAL_LINES:
        real = (hits[L] + 0.5) / (n + 1)
        cal["shift"][L] = round(w * (_logit(real) - _logit(sums[L] / n)), 4)
    cal["shift"]["tie"] = round(w * (_logit((sum(1 for g in cur if g["hr"] == g["ar"]) + 0.5) / (n + 1)) - _logit(tie_sum / n)), 4)
    return cal


def nhl_markets(lh: float, la: float, odds: dict, cal: dict | None = None) -> tuple[list[dict], list[dict]]:
    cal = cal or {}
    shift = cal.get("shift", {})
    N = 12
    lh, la = lh * cal.get("scale", 1.0), la * cal.get("scale", 1.0)
    tie_k = cal.get("tie_k", 1.0)
    M = [[pois(i, lh) * pois(j, la) * (tie_k if i == j else 1.0) for j in range(N)] for i in range(N)]
    tot_m = sum(map(sum, M))
    M = [[x / tot_m for x in row] for row in M]
    p_reg_h = sum(M[i][j] for i in range(N) for j in range(N) if i > j)
    p_tie = sum(M[i][i] for i in range(N))
    if "tie" in shift:  # calibrated tie rate; the regulation-win split keeps its ratio
        new_tie = _sigmoid(_logit(p_tie) + shift["tie"])
        p_reg_h = p_reg_h * (1 - new_tie) / max(1e-9, 1 - p_tie)
        p_tie = new_tie
    ot_home = 0.52
    ph = p_reg_h + p_tie * ot_home
    out = []
    mk = no_vig(odds.get("ml_h"), odds.get("ml_a"))
    out.append(_mkt("ML_H", None, ph, mk[0] if mk else None, odds.get("ml_h")))
    out.append(_mkt("ML_A", None, 1 - ph, mk[1] if mk else None, odds.get("ml_a")))
    # final margin: regulation margin, ties become ±1 after OT/SO
    def p_final_margin_gt(x: float) -> float:  # P(home final - away final > x)
        s = sum(M[i][j] for i in range(N) for j in range(N) if i != j and i - j > x)
        s += p_tie * (ot_home if 1 > x else 0) + p_tie * ((1 - ot_home) if -1 > x else 0)
        return s
    L = odds.get("sp_h_line")
    if L is None:
        L = -1.5 if ph >= 0.5 else 1.5
    p = p_final_margin_gt(-L)
    mk = no_vig(odds.get("sp_h"), odds.get("sp_a"))
    out.append(_mkt("SP_H", L, p, mk[0] if mk else None, odds.get("sp_h")))
    out.append(_mkt("SP_A", -L, 1 - p, mk[1] if mk else None, odds.get("sp_a")))
    T = odds.get("total") or 6.5
    def over(L: float) -> float:
        po_ = sum(M[i][j] for i in range(N) for j in range(N) if (i + j + (1 if i == j else 0)) > L)
        return _sigmoid(_logit(po_) + shift[L]) if L in shift else po_
    p_over = over(T)
    mk = no_vig(odds.get("ov"), odds.get("un"))
    out.append(_mkt("OV", T, p_over, mk[0] if mk else None, odds.get("ov")))
    out.append(_mkt("UN", T, 1 - p_over, mk[1] if mk else None, odds.get("un")))
    # 60-minute (regulation) result and double chance: "X" = tied after 60 minutes (game goes to OT/SO)
    p_reg_a = max(0.0, 1 - p_reg_h - p_tie)
    for code, p in (("R1", p_reg_h), ("RX", p_tie), ("R2", p_reg_a), ("DC_1X", p_reg_h + p_tie),
                    ("DC_X2", p_tie + p_reg_a), ("DC_12", p_reg_h + p_reg_a)):
        out.append(_mkt(code, None, p, None, None))
    # more totals (final score, OT/shootout winner counts as one goal)
    for T2 in (2.5, 3.5, 4.5, 5.5):
        if T2 == T:
            continue
        po = over(T2)
        m_o = _mkt("OV", T2, po, None, None)
        if T2 == 2.5:
            m_o["minor"] = True  # ~97% of games: too obvious to be a tip, still shown
        out.append(m_o)
        if T2 >= 4.5:
            out.append(_mkt("UN", T2, 1 - po, None, None))
    scores = sorted(((M[i][j], f"{i}-{j}") for i in range(7) for j in range(7)), reverse=True)[:5]
    return out, [{"score": s, "prob": round(p, 4)} for p, s in scores]


def _mkt(code: str, line, model_p: float, market_p: float | None, odds: float | None) -> dict:
    p = blend(model_p, market_p)
    return {"code": code, "line": line, "prob": round(p, 4), "model_prob": round(model_p, 4),
            "market_prob": round(market_p, 4) if market_p is not None else None,
            "odds": odds, "fair_odds": round(1 / max(p, 1e-6), 2),
            "edge": round(p * odds - 1, 4) if odds else None}


def choose(markets: list[dict]) -> dict:
    """Value first (edge > 3% at a sensible probability), otherwise the most likely market."""
    value = [m for m in markets if m["edge"] is not None and m["edge"] > 0.03 and m["prob"] >= 0.45]
    if value:
        best = max(value, key=lambda m: m["edge"] * m["prob"])
    else:  # never tip a price the model says is clearly bad (edge below -3%)
        ok = [m for m in markets if (m["edge"] is None or m["edge"] >= -0.03) and not m.get("minor")] or markets
        best = max(ok, key=lambda m: (m["prob"], m["code"].startswith("ML")))
    conf = "high" if best["prob"] >= 0.72 else "medium" if best["prob"] >= 0.58 else "low"
    return {"market": best["code"], "line": best["line"], "prob": best["prob"],
            "fair_odds": best["fair_odds"], "book_odds": best["odds"], "edge": best["edge"],
            "value": bool(best["edge"] is not None and best["edge"] > 0.04), "confidence": conf}


def form(games: list[dict], team: str, before: dt.date, n: int = 5) -> list[str]:
    out = []
    for g in reversed(games):
        if g["date"] >= before or not g["final"] or team not in (g["home"], g["away"]):
            continue
        f, a = (g["hs"], g["as"]) if g["home"] == team else (g["as"], g["hs"])
        out.append("W" if f > a else "L")
        if len(out) == n:
            break
    return out


def team_stats(games: list[dict], team: str, before: dt.date, total_line: float | None, n: int = 10) -> dict:
    ms = [g for g in reversed(games) if g["final"] and g["date"] < before and team in (g["home"], g["away"])][:n]
    if not ms:
        return {}
    pf = sum(g["hs"] if g["home"] == team else g["as"] for g in ms) / len(ms)
    pa = sum(g["as"] if g["home"] == team else g["hs"] for g in ms) / len(ms)
    wins = sum((g["hs"] > g["as"]) == (g["home"] == team) for g in ms)
    out = {"games": len(ms), "pf": round(pf, 1), "pa": round(pa, 1), "win": round(wins / len(ms), 2)}
    if total_line:
        out["over"] = round(sum(g["hs"] + g["as"] > total_line for g in ms) / len(ms), 2)
    return out


def h2h(games: list[dict], h: str, a: str, before: dt.date, n: int = 5) -> list[dict]:
    ms = [g for g in reversed(games) if g["final"] and g["date"] < before and {g["home"], g["away"]} == {h, a}][:n]
    return [{"date": g["date"].isoformat(), "home": g["home"], "away": g["away"], "score": f'{g["hs"]}-{g["as"]}'} for g in ms]


def season_start(today: dt.date) -> dt.date:
    return dt.date(today.year if today.month >= 9 else today.year - 1, 10, 1)


def run_team_sport(key: str, today: dt.date, cache_dir: str) -> tuple:
    cfg = SPORTS[key]
    start = season_start(today) - dt.timedelta(days=365)  # current + previous season
    days = [start + dt.timedelta(days=i) for i in range((today - start).days + 3)]
    if key == "nhl":
        print(f"  NHL: fetching {len(days) // 7 + 1} weeks from the official NHL API")
        games = load_nhl(start, today, cache_dir)
    elif key == "nba":
        print("  NBA: loading monthly schedule/results pages")
        games = load_nba(today, cache_dir)
    else:
        print(f"  {cfg['name']}: fetching {len(days)} days")
        games = parse_team_games(fetch_days(cfg["path"], days, today, cache_dir), key)
    finals = [g for g in games if g["final"]]
    print(f"  {cfg['name']}: {len(finals)} results")
    LAST_GAMES[key] = [{**g, "league": key} for g in finals]
    if key == "nba":
        R = Ratings(games, today, "hs", "as", half_life=90)
    else:
        R = Ratings(games, today, "hr", "ar", half_life=150)
        nhl_cal = nhl_calibration(games, R, today)
        print(f"  NHL calibration: {nhl_cal}")
    preds = []
    for g in games:
        # today's games stay listed all day: upcoming, live, or finished (then shown with the result)
        if not (today <= g["date"] <= today + dt.timedelta(days=HORIZON_DAYS)):
            continue
        if not (g["scheduled"] or (g["final"] and g["date"] == today)):
            continue
        if not R.can(g["home"], g["away"]):
            continue
        eh, ea = R.expect(g["home"], g["away"])
        scores = []
        if key == "nba":
            mkts = nba_markets(eh, ea, g["odds"])
        else:
            mkts, scores = nhl_markets(eh, ea, g["odds"], cal=nhl_cal)
        tip = choose(mkts)
        tl = g["odds"].get("total")
        preds.append({
            "id": f"{key}|{g['id']}", "sport": cfg["sport"], "league": key.upper(), "country": cfg["country"],
            "league_name": cfg["name"], "date": g["date"].isoformat(), "time": g.get("time_local") or ((g["kickoff"][11:16] + " UTC") if g["kickoff"] else ""),
            "kickoff": g["kickoff"], "home": g["home"], "away": g["away"],
            "result": [g["hs"], g["as"]] if g["final"] else None, "live": bool(g.get("live")),
            "ot": bool(g["final"] and "hr" in g and g["hr"] == g["ar"]),
            "home_abbr": g["home_abbr"], "away_abbr": g["away_abbr"],
            "xg": [round(eh, 1 if key == "nba" else 2), round(ea, 1 if key == "nba" else 2)],
            "markets": mkts, "tip": tip, "odds": g["odds"], "correct_scores": scores,
            "form": {"home": form(games, g["home"], today), "away": form(games, g["away"], today)},
            "stats": {"home": team_stats(games, g["home"], today, tl), "away": team_stats(games, g["away"], today, tl)},
            "h2h": h2h(games, g["home"], g["away"], today),
            "strength": {"home_att": round(R.att[g["home"]], 2), "home_def": round(R.dfn[g["home"]], 2),
                         "away_att": round(R.att[g["away"]], 2), "away_def": round(R.dfn[g["away"]], 2)},
        })
    if key == "nba" and preds:
        try:
            import nba_props
            cur = max(g.get("season", 0) for g in games)
            cs = [g for g in games if g.get("season") == cur]
            boxes = nba_props.fetch_boxes(cs, cache_dir)
            logs, team_dates, names = nba_props.build_logs(cs, boxes)
            try:
                import nba_injuries
                injuries = nba_injuries.fetch(today)
            except Exception as e:  # noqa: BLE001
                print(f"  ! NBA injury report failed: {e}", file=sys.stderr)
                injuries = {}
            for m in preds:
                if dt.date.fromisoformat(m["date"]) > today + dt.timedelta(days=1):
                    # games further out: totals ladder only (lineups/props are only meaningful close to tip-off)
                    m["totals"] = nba_props.totals_ladder(*m["xg"])
                    continue
                hp = nba_props.project_team(m["home"], m["away"], logs, team_dates, names, R.dfn.get(m["away"], 1.0), injuries=injuries)
                ap = nba_props.project_team(m["away"], m["home"], logs, team_dates, names, R.dfn.get(m["home"], 1.0), injuries=injuries)
                m["players"] = {"home": hp, "away": ap}
                m["props"] = nba_props.best_props(hp + ap, m["home"], m["away"])
                # lineup adjustment: a team missing regular scorers loses ~30% of their points (capped at 8);
                # team-mates absorb the rest, and the ratings already include part of the absence
                mh = nba_props.missing_players(m["home"], logs, team_dates, names, injuries=injuries)
                ma = nba_props.missing_players(m["away"], logs, team_dates, names, injuries=injuries)
                eh, ea = m["xg"]
                eh_adj = eh - min(8.0, 0.3 * sum(x["pts"] * x["weight"] for x in mh))
                ea_adj = ea - min(8.0, 0.3 * sum(x["pts"] * x["weight"] for x in ma))
                m["missing"] = {"home": mh, "away": ma}
                m["xg_base"] = [eh, ea]
                m["xg"] = [round(eh_adj, 1), round(ea_adj, 1)]
                if mh or ma:
                    m["markets"] = nba_markets(eh_adj, ea_adj, m["odds"])
                    m["tip"] = choose(m["markets"])
                m["totals"] = nba_props.totals_ladder(eh_adj, ea_adj)
        except Exception as e:  # noqa: BLE001  props are optional
            print(f"  ! NBA player props failed: {e}", file=sys.stderr)
    # hockey: third value = 1 if the game was tied after 60 minutes (needed to grade 60-min / double-chance tips)
    finished = {f"{key}|{g['id']}": ((g["hs"], g["as"], int(g.get("hr") == g.get("ar")))
                                     if key == "nhl" and "hr" in g else (g["hs"], g["as"])) for g in finals}
    recent = [{"league": key.upper(), "league_name": cfg["name"], "sport": cfg["sport"], "date": g["date"].isoformat(),
               "home": g["home"], "away": g["away"], "score": f'{g["hs"]}-{g["as"]}'}
              for g in finals if (today - g["date"]).days <= 3]
    bt = backtest_team(games, key, today)
    return preds, finished, recent, len(finals), bt


def backtest_team(games: list[dict], key: str, today: dt.date) -> dict:
    """Refit weekly over the last 120 days, predict the following week (moneyline accuracy)."""
    hk, ak, hl = ("hs", "as", 90) if key == "nba" else ("hr", "ar", 150)
    n = c = 0
    brier = 0.0
    d = today - dt.timedelta(days=120)
    while d < today:
        R = Ratings(games, d, hk, ak, hl)
        for g in games:
            if g["final"] and d <= g["date"] < d + dt.timedelta(days=7) and R.can(g["home"], g["away"]):
                eh, ea = R.expect(g["home"], g["away"])
                if key == "nba":
                    ph = phi((eh - ea) / 12.0)
                else:
                    ph = nhl_markets(eh, ea, {}, cal=nhl_calibration(games, R, d))[0][0]["model_prob"]
                won = g["hs"] > g["as"]
                n += 1; c += (ph >= 0.5) == won
                brier += (ph - won) ** 2
        d += dt.timedelta(days=7)
    return {"matches": n, "acc": round(c / n, 4) if n else None, "brier": round(brier / n, 4) if n else None}


# --------------------------------------------------------------------------- tennis
def run_tennis(today: dt.date, cache_dir: str) -> tuple[list[dict], dict, list[dict], int, dict]:
    preds, finished, recent, total = [], {}, [], 0
    bt = {"matches": 0, "correct": 0, "brier": 0.0}
    for tour, path in TENNIS.items():
        # a scoreboard day returns every match of the tournaments running that day -> sample every 3 days
        days = [today - dt.timedelta(days=i) for i in range(0, 366, 3)] + [today + dt.timedelta(days=1)]
        print(f"  {tour.upper()}: fetching {len(days)} days")
        data = fetch_days(path, sorted(set(days)), today, cache_dir)
        matches, seen = [], set()
        for d in sorted(data):
            for ev in data[d].get("events", []) or []:
                for grp in ev.get("groupings", []) or []:
                    if "Singles" not in ((grp.get("grouping") or {}).get("displayName") or ""):
                        continue
                    for c in grp.get("competitions", []) or []:
                        if c.get("id") in seen:
                            continue
                        seen.add(c.get("id"))
                        ps = c.get("competitors", [])
                        if len(ps) != 2:
                            continue
                        names = [((p.get("athlete") or {}).get("displayName") or "").strip() for p in ps]
                        if not all(names) or any(n.upper() in ("TBD", "BYE") for n in names):
                            continue
                        st = ((c.get("status") or {}).get("type") or {})
                        sets = [sum(1 for a, b in zip(_ls(ps[i]), _ls(ps[1 - i])) if a > b) for i in (0, 1)]
                        matches.append({"id": c["id"], "tour": tour, "event": ev.get("name", ""),
                                        "round": (c.get("round") or {}).get("displayName", ""),
                                        "kickoff": c.get("date", ""), "p1": names[0], "p2": names[1],
                                        "winner": 0 if ps[0].get("winner") else 1 if ps[1].get("winner") else None,
                                        "final": st.get("name") == "STATUS_FINAL", "state": st.get("state"),
                                        "sets": sets, "odds": parse_odds(c)})
        matches.sort(key=lambda m: m["kickoff"])
        elo, cnt = defaultdict(lambda: 1500.0), defaultdict(int)
        for m in matches:
            if not (m["final"] and m["winner"] is not None):
                continue
            a, b = m["p1"], m["p2"]
            pa = 1 / (1 + 10 ** ((elo[b] - elo[a]) / 400))
            if cnt[a] >= 10 and cnt[b] >= 10 and m["kickoff"][:10] >= (today - dt.timedelta(days=120)).isoformat():
                bt["matches"] += 1
                bt["correct"] += (pa >= 0.5) == (m["winner"] == 0)
                bt["brier"] += (pa - (m["winner"] == 0)) ** 2
            s = 1.0 if m["winner"] == 0 else 0.0
            ka, kb = 250 / (cnt[a] + 5) ** 0.4, 250 / (cnt[b] + 5) ** 0.4
            elo[a] += ka * (s - pa); elo[b] -= kb * (s - pa)
            cnt[a] += 1; cnt[b] += 1
            total += 1
            mid = f"{tour}|{m['id']}"
            finished[mid] = tuple(m["sets"]) if sum(m["sets"]) else ((1, 0) if m["winner"] == 0 else (0, 1))
            if m["kickoff"][:10] >= (today - dt.timedelta(days=3)).isoformat():
                recent.append({"league": tour.upper(), "league_name": m["event"], "sport": "tennis",
                               "date": m["kickoff"][:10], "home": m["p1"], "away": m["p2"],
                               "score": "-".join(map(str, m["sets"]))})
        for m in matches:
            if m["state"] != "pre" or not m["kickoff"]:
                continue
            day = dt.date.fromisoformat(m["kickoff"][:10])
            if not (today <= day <= today + dt.timedelta(days=1)):
                continue
            a, b = m["p1"], m["p2"]
            if cnt[a] < 5 or cnt[b] < 5:
                continue
            p = 1 / (1 + 10 ** ((elo[b] - elo[a]) / 400))
            mk = no_vig(m["odds"].get("ml_h"), m["odds"].get("ml_a"))
            mkts = [_mkt("ML_H", None, p, mk[0] if mk else None, m["odds"].get("ml_h")),
                    _mkt("ML_A", None, 1 - p, mk[1] if mk else None, m["odds"].get("ml_a"))]
            preds.append({
                "id": f"{tour}|{m['id']}", "sport": "tennis", "league": tour.upper(), "country": tour.upper(),
                "league_name": m["event"], "round": m["round"], "date": day.isoformat(),
                "time": m["kickoff"][11:16] + " UTC", "kickoff": m["kickoff"], "home": a, "away": b,
                "elo": [round(elo[a]), round(elo[b])], "matches_played": [cnt[a], cnt[b]],
                "markets": mkts, "tip": choose(mkts), "odds": m["odds"],
                "form": {"home": _tform(matches, a), "away": _tform(matches, b)},
                "h2h": _th2h(matches, a, b),
            })
    btn = bt["matches"] or 1
    return preds, finished, recent, total, {"matches": bt["matches"], "acc": round(bt["correct"] / btn, 4),
                                            "brier": round(bt["brier"] / btn, 4)}


def _ls(p: dict) -> list[float]:
    return [x.get("value", 0) or 0 for x in p.get("linescores", [])]


def _tform(matches: list[dict], player: str, n: int = 5) -> list[str]:
    out = []
    for m in reversed(matches):
        if m["final"] and m["winner"] is not None and player in (m["p1"], m["p2"]):
            out.append("W" if (m["p1"] == player) == (m["winner"] == 0) else "L")
            if len(out) == n:
                break
    return out


def _th2h(matches: list[dict], a: str, b: str, n: int = 5) -> list[dict]:
    out = []
    for m in reversed(matches):
        if m["final"] and {m["p1"], m["p2"]} == {a, b}:
            out.append({"date": m["kickoff"][:10], "home": m["p1"], "away": m["p2"], "score": "-".join(map(str, m["sets"]))})
            if len(out) == n:
                break
    return out
