"""Team trends: patterns that keep repeating this season, computed from real results.

Everything here is a plain count ("9 of the last 10 away games had over 2.5 goals"), never a promise:
a trend is only what already happened, and the page says so.
"""
from __future__ import annotations

import datetime as dt

MIN_GAMES = 6      # a pattern needs at least this many games behind it
STRONG = 0.80      # and has to hit at least this often
MAX_PER_TEAM = 8

# key -> (label, test(gf, ga, game) -> bool). Labels are i18n keys in the site ("tr_<key>").
SOCCER = {
    "win": lambda f, a, g: f > a,
    "no_loss": lambda f, a, g: f >= a,
    "no_win": lambda f, a, g: f <= a,
    "o15": lambda f, a, g: f + a > 1,
    "o25": lambda f, a, g: f + a > 2,
    "u25": lambda f, a, g: f + a < 3,
    "u35": lambda f, a, g: f + a < 4,
    "u45": lambda f, a, g: f + a < 5,
    "u55": lambda f, a, g: f + a < 6,
    "btts": lambda f, a, g: f > 0 and a > 0,
    "no_btts": lambda f, a, g: f == 0 or a == 0,
    "scored": lambda f, a, g: f > 0,
    "conceded": lambda f, a, g: a > 0,
    "no_lose3": lambda f, a, g: a - f < 3,
    "no_win3": lambda f, a, g: f - a < 3,
    "ht_goal": lambda f, a, g: g.get("ht") is not None and sum(g["ht"]) > 0,
}
HOCKEY = {
    "win": lambda f, a, g: f > a,
    "o35": lambda f, a, g: f + a > 3,
    "o45": lambda f, a, g: f + a > 4,
    "o55": lambda f, a, g: f + a > 5,
    "u65": lambda f, a, g: f + a < 7,
    "u75": lambda f, a, g: f + a < 8,
    "scored2": lambda f, a, g: f >= 2,
    "scored3": lambda f, a, g: f >= 3,
    "allowed2": lambda f, a, g: a >= 2,
    "no_lose2": lambda f, a, g: a - f < 2,
    "no_win2": lambda f, a, g: f - a < 2,
    "reg_decided": lambda f, a, g: not g.get("ot"),
}
BASKETBALL = {
    "win": lambda f, a, g: f > a,
    "o210": lambda f, a, g: f + a > 210,
    "o220": lambda f, a, g: f + a > 220,
    "u230": lambda f, a, g: f + a < 230,
    "u240": lambda f, a, g: f + a < 240,
    "pts105": lambda f, a, g: f >= 105,
    "pts115": lambda f, a, g: f >= 115,
    "allowed105": lambda f, a, g: a >= 105,
    "no_lose10": lambda f, a, g: a - f < 10,
    "no_win10": lambda f, a, g: f - a < 10,
}
CHECKS = {"soccer": SOCCER, "hockey": HOCKEY, "basketball": BASKETBALL}
# trend key -> how the same market is named in predictions.json, to show the model's view next to the trend
SOCCER_MKT = {"o15": "O1.5", "o25": "O2.5", "u25": "U2.5", "u35": "U3.5", "btts": "BTTS", "no_btts": "NO_BTTS"}
LINE_MKT = {"o35": ("OV", 3.5), "o45": ("OV", 4.5), "o55": ("OV", 5.5), "u65": ("UN", 6.5)}


def _team_games(games: list[dict]) -> dict[str, list[dict]]:
    """games: {date, home, away, hg, ag, [ht], [ot], league} -> per team, oldest first."""
    out: dict[str, list[dict]] = {}
    for g in sorted(games, key=lambda g: g["date"]):
        for team, opp, venue, f, a in ((g["home"], g["away"], "home", g["hg"], g["ag"]),
                                       (g["away"], g["home"], "away", g["ag"], g["hg"])):
            out.setdefault(team, []).append({"date": g["date"], "opp": opp, "venue": venue, "f": f, "a": a,
                                             "ht": g.get("ht"), "ot": g.get("ot"), "league": g["league"]})
    return out


def _count(rows: list[dict], test) -> tuple[int, int]:
    rows = [r for r in rows if test is not SOCCER["ht_goal"] or r.get("ht") is not None]
    return sum(1 for r in rows if test(r["f"], r["a"], r)), len(rows)


def _base_rates(per_team: dict[str, list[dict]], checks: dict) -> dict[str, float]:
    rows = [r for rs in per_team.values() for r in rs]
    out = {}
    for k, test in checks.items():
        hit, n = _count(rows, test)
        out[k] = round(hit / n, 3) if n else 0
    return out


def _team_block(sport: str, league: str, team: str, rows: list[dict], checks: dict, base: dict) -> dict:
    scopes = {"all": rows, "home": [r for r in rows if r["venue"] == "home"],
              "away": [r for r in rows if r["venue"] == "away"], "last10": rows[-10:]}
    w = sum(r["f"] > r["a"] for r in rows)
    d = sum(r["f"] == r["a"] for r in rows) if sport == "soccer" else 0
    summary = {"games": len(rows), "w": w, "d": d, "l": len(rows) - w - d,
               "gf": round(sum(r["f"] for r in rows) / len(rows), 2),
               "ga": round(sum(r["a"] for r in rows) / len(rows), 2),
               "form": ["W" if r["f"] > r["a"] else "D" if r["f"] == r["a"] else "L" for r in rows[-5:]][::-1]}
    pats = []
    for k, test in checks.items():
        for scope, rs in scopes.items():
            hit, n = _count(rs, test)
            if n < MIN_GAMES or hit / n < STRONG:
                continue
            rate = hit / n
            # rank by how unusual the pattern is for this league (a 100% "no 3-goal defeat" is common; 90% over 2.5 is not)
            pats.append({"key": k, "scope": scope, "hit": hit, "n": n, "rate": round(rate, 3),
                         "base": base.get(k, 0), "_s": rate - base.get(k, 0) + n / 200})
    best: dict[str, dict] = {}
    for p in sorted(pats, key=lambda p: -p["_s"]):
        best.setdefault(p["key"], p)  # one scope per trend key: the most telling one
    patterns = [{k: v for k, v in p.items() if k != "_s"} for p in sorted(best.values(), key=lambda p: -p["_s"])[:MAX_PER_TEAM]]
    lost_big = [{"date": r["date"].isoformat(), "opp": r["opp"], "venue": r["venue"], "score": f'{r["f"]}-{r["a"]}'}
                for r in rows if r["a"] - r["f"] >= (3 if sport == "soccer" else 2 if sport == "hockey" else 15)]
    return {"sport": sport, "league": league, "team": team, "summary": summary, "patterns": patterns,
            "big_losses": lost_big[-6:],
            "last": [{"date": r["date"].isoformat(), "opp": r["opp"], "venue": r["venue"],
                      "score": f'{r["f"]}-{r["a"]}', "ot": bool(r.get("ot"))} for r in rows[-8:]][::-1]}


def _model_prob(m: dict, key: str) -> float | None:
    if m.get("sport") == "soccer":
        return (m.get("probs") or {}).get(SOCCER_MKT.get(key, ""))
    code = LINE_MKT.get(key)
    if code and m.get("sport") == "hockey":
        for x in m.get("markets") or []:
            if x.get("code") == code[0] and x.get("line") == code[1]:
                return x.get("prob")
    return None


def spotlight(per_team_rows: dict[str, dict[str, list[dict]]], preds: list[dict], today: dt.date,
              bases: dict[str, dict], days: int = 3, limit: int = 80) -> list[dict]:
    """Upcoming matches where the home side's home record AND the away side's away record agree on the same trend."""
    out = []
    for m in preds:
        if m.get("result") is not None or m.get("live"):
            continue
        d = dt.date.fromisoformat(m["date"])
        if not (today <= d <= today + dt.timedelta(days=days)):
            continue
        sport = m.get("sport", "soccer")
        checks = CHECKS.get(sport)
        rows = per_team_rows.get(sport, {})
        if not checks or m["home"] not in rows or m["away"] not in rows:
            continue
        hr = [r for r in rows[m["home"]] if r["venue"] == "home"]
        ar = [r for r in rows[m["away"]] if r["venue"] == "away"]
        if len(hr) < 4 or len(ar) < 4:
            continue
        found = []
        base = bases.get(f'{sport}|{m.get("league")}', {})
        for k, test in checks.items():
            h_hit, h_n = _count(hr, test)
            if k in ("win", "no_loss", "no_win", "no_lose3", "no_win3", "no_lose2", "no_win2", "no_lose10", "no_win10",
                     "scored", "conceded", "scored2", "scored3", "allowed2", "pts105", "pts115", "allowed105"):
                # the away team's matching record is the mirror image (home win = away loss)
                a_hit, a_n = _count(ar, lambda f, a, g, t=test: t(a, f, g))
            else:
                a_hit, a_n = _count(ar, test)
            if not h_n or not a_n:
                continue
            hr_, ar_ = h_hit / h_n, a_hit / a_n
            if min(hr_, ar_) >= 0.75 and h_n >= 4 and a_n >= 4:
                rate = (h_hit + a_hit) / (h_n + a_n)
                found.append({"key": k, "home": [h_hit, h_n], "away": [a_hit, a_n], "rate": round(rate, 3),
                              "base": base.get(k), "lift": round(rate - base.get(k, rate), 3),
                              "model": _model_prob(m, k)})
        if found:
            # most unusual first: "always over 2.5" says more than "never lost by 3+", which almost every team does
            found.sort(key=lambda x: (-x["lift"], -x["rate"]))
            out.append({"id": m["id"], "sport": sport, "league": m.get("league"), "league_name": m.get("league_name"),
                        "date": m["date"], "time": m.get("time", ""), "home": m["home"], "away": m["away"],
                        "trends": found[:5]})
    out.sort(key=lambda s: -max(x["lift"] for x in s["trends"]))
    out = out[:limit]
    out.sort(key=lambda s: (s["date"], s.get("time") or "", -s["trends"][0]["lift"]))
    return out


def build(soccer: dict[str, list[dict]], other: dict[str, list[dict]], preds: list[dict], today: dt.date,
          league_names: dict[str, str]) -> dict:
    """soccer: league code -> results (date, home, away, hg, ag, [hthg, htag]);
    other: sport -> finished games (date, home, away, hs, as, [hr, ar], league)."""
    soccer_start = dt.date(today.year if today.month >= 7 else today.year - 1, 7, 1)
    us_start = dt.date(today.year if today.month >= 9 else today.year - 1, 10, 1)
    teams: dict[str, dict] = {}
    per_rows: dict[str, dict[str, list[dict]]] = {"soccer": {}, "hockey": {}, "basketball": {}}
    bases: dict[str, dict] = {}
    for code, ms in soccer.items():
        gs = [{"date": m["date"], "home": m["home"], "away": m["away"], "hg": m["hg"], "ag": m["ag"], "league": code,
               "ht": (m["hthg"], m["htag"]) if m.get("hthg") is not None else None}
              for m in ms if "hg" in m and soccer_start <= m["date"] < today + dt.timedelta(days=1)]
        if not gs:
            continue
        pt = _team_games(gs)
        base = _base_rates(pt, SOCCER)
        bases[f"soccer|{code}"] = base
        for team, rows in pt.items():
            per_rows["soccer"][team] = rows
            if len(rows) >= MIN_GAMES:
                teams[f"soccer|{team}"] = {**_team_block("soccer", code, team, rows, SOCCER, base),
                                           "league_name": league_names.get(code, code)}
    for sport, games in other.items():
        checks = CHECKS.get(sport)
        if not checks:
            continue
        gs = [{"date": g["date"], "home": g["home"], "away": g["away"], "hg": g["hs"], "ag": g["as"],
               "league": g.get("league", "").upper(),
               "ot": ("hr" in g and g["hr"] == g["ar"]) if sport == "hockey" else None}
              for g in games if g.get("final") and "hs" in g and us_start <= g["date"] <= today]
        if not gs:
            continue
        pt = _team_games(gs)
        base = _base_rates(pt, checks)
        lg = gs[0]["league"]
        bases[f"{sport}|{lg}"] = base
        for team, rows in pt.items():
            per_rows[sport][team] = rows
            if len(rows) >= MIN_GAMES:
                teams[f"{sport}|{team}"] = {**_team_block(sport, lg, team, rows, checks, base), "league_name": lg}
    return {"generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "min_games": MIN_GAMES, "strong": STRONG, "teams": teams, "bases": bases,
            "spotlight": spotlight(per_rows, preds, today, bases)}
