"""Read ProScore's predictions.json and match its games to Kalshi events."""
from __future__ import annotations

import datetime as dt
import difflib
import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger(__name__)

UTC = dt.timezone.utc
LONDON = ZoneInfo("Europe/London")
NEW_YORK = ZoneInfo("America/New_York")


@dataclass
class Game:
    sport: str
    league: str
    home: str
    away: str
    kickoff: dt.datetime | None   # aware, UTC
    p_home: float
    p_away: float
    p_draw: float | None           # None for 2-way sports (winner incl. OT)
    id: str

    def prob(self, outcome: str) -> float | None:
        return {"home": self.p_home, "away": self.p_away, "draw": self.p_draw}[outcome]


# ------------------------------------------------------------------ loading
def load_predictions(source: str, timeout: float = 20) -> dict:
    if source.startswith(("http://", "https://")):
        resp = requests.get(source, timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    with open(source, encoding="utf-8") as fh:
        return json.load(fh)


def predictions_age_hours(data: dict, now: dt.datetime | None = None) -> float:
    now = now or dt.datetime.now(UTC)
    try:
        gen = dt.datetime.fromisoformat(data["meta"]["generated_at"])
    except (KeyError, ValueError, TypeError):
        return float("inf")
    if gen.tzinfo is None:
        gen = gen.replace(tzinfo=UTC)
    return (now - gen).total_seconds() / 3600


def parse_kickoff(m: dict) -> dt.datetime | None:
    k = m.get("kickoff") or ""
    if isinstance(k, str) and (k.endswith("Z") or "+" in k[10:]):
        try:
            return dt.datetime.fromisoformat(k.replace("Z", "+00:00")).astimezone(UTC)
        except ValueError:
            pass
    date_s, time_s = m.get("date"), (m.get("time") or "").strip()
    if not date_s:
        return None
    try:
        day = dt.date.fromisoformat(date_s)
    except ValueError:
        return None
    t = time_s.lower()
    tz = LONDON
    if t.endswith(" et"):
        tz, t = NEW_YORK, t[:-3].strip()
    elif t.endswith(" utc"):
        tz, t = UTC, t[:-4].strip()
    for fmt in ("%H:%M", "%I:%M %p", "%I %p"):
        try:
            clock = dt.datetime.strptime(t, fmt).time()
            return dt.datetime.combine(day, clock, tz).astimezone(UTC)
        except ValueError:
            continue
    return None  # unknown time -> caller treats as "can't verify it hasn't started"


def games_from_predictions(data: dict) -> list[Game]:
    games = []
    for m in data.get("matches") or []:
        if m.get("result") not in (None, "") or m.get("live"):
            continue
        sport = m.get("sport", "soccer")
        p_home = p_away = p_draw = None
        probs = m.get("probs") or {}
        if "1" in probs and "2" in probs:
            p_home, p_away, p_draw = probs.get("1"), probs.get("2"), probs.get("X")
        for mk in m.get("markets") or []:
            if mk.get("code") == "ML_H":
                p_home = mk.get("model_prob", mk.get("prob"))
            elif mk.get("code") == "ML_A":
                p_away = mk.get("model_prob", mk.get("prob"))
        if p_home is None or p_away is None:
            continue
        if sport != "soccer":
            p_draw = None
        games.append(Game(sport, m.get("league", ""), m["home"], m["away"], parse_kickoff(m),
                          float(p_home), float(p_away), None if p_draw is None else float(p_draw),
                          m.get("id", f'{m["home"]}|{m["away"]}')))
    return games


# ----------------------------------------------------------- team matching
ALIASES = {
    "man city": "manchester city", "man united": "manchester united", "man utd": "manchester united",
    "spurs": "tottenham", "tottenham hotspur": "tottenham", "wolves": "wolverhampton",
    "nott m forest": "nottingham forest", "nottm forest": "nottingham forest", "newcastle utd": "newcastle",
    "sheffield utd": "sheffield united", "west ham united": "west ham", "brighton hove albion": "brighton",
    "barca": "barcelona", "bayern munchen": "bayern munich", "bayern": "bayern munich",
    "psg": "paris saint germain", "paris sg": "paris saint germain", "inter": "inter milan",
    "internazionale": "inter milan", "milan": "ac milan", "ath bilbao": "athletic bilbao",
    "ath madrid": "atletico madrid", "atletico": "atletico madrid", "betis": "real betis",
    "sociedad": "real sociedad", "vallecano": "rayo vallecano", "m gladbach": "monchengladbach",
    "borussia monchengladbach": "monchengladbach", "dortmund": "borussia dortmund",
    "leverkusen": "bayer leverkusen", "ein frankfurt": "eintracht frankfurt", "fc koln": "koln",
    "sporting lisbon": "sporting cp", "sp lisbon": "sporting cp", "la clippers": "los angeles clippers",
    "la lakers": "los angeles lakers",
}
STOPWORDS = {"fc", "cf", "afc", "sc", "ac", "the", "club", "de", "cd", "ud", "sv", "fk", "vs", "v", "at"}


def norm(name: str) -> str:
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = " ".join(s.split())
    s = ALIASES.get(s, s)
    toks = [t for t in s.split() if t not in STOPWORDS]
    return " ".join(toks) or s


def name_score(a: str, b: str) -> float:
    """0..1 similarity between two team names."""
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ta, tb = set(na.split()), set(nb.split())
    # "Celtics" vs "Boston Celtics", "Hawks" vs "Atlanta Hawks"
    if ta <= tb or tb <= ta:
        return 0.9
    jacc = len(ta & tb) / len(ta | tb)
    ratio = difflib.SequenceMatcher(None, na, nb).ratio()
    return max(jacc, ratio if ratio >= 0.75 else 0.0)


DRAW_WORDS = {"tie", "draw", "drawn"}


def is_draw_label(label: str) -> bool:
    return norm(label) in DRAW_WORDS


def match_game(teams: list[str], when: dt.datetime | None, sport: str, games: list[Game],
               max_days: float = 2.0, threshold: float = 0.75) -> Game | None:
    """Find the single prediction whose two teams match ``teams`` (Kalshi labels)."""
    if len(teams) != 2:
        return None
    best, best_score, runner_up = None, 0.0, 0.0
    for g in games:
        if g.sport != sport:
            continue
        if when and g.kickoff and abs((when - g.kickoff).total_seconds()) > max_days * 86400:
            continue
        s1 = min(name_score(teams[0], g.home), name_score(teams[1], g.away))
        s2 = min(name_score(teams[0], g.away), name_score(teams[1], g.home))
        s = max(s1, s2)
        if s > best_score:
            best, best_score, runner_up = g, s, best_score
        elif s > runner_up:
            runner_up = s
    if best is None or best_score < threshold or runner_up >= best_score:
        return None  # no match, or ambiguous
    return best


def outcome_for_label(label: str, game: Game) -> str | None:
    if is_draw_label(label):
        return "draw" if game.p_draw is not None else None
    h, a = name_score(label, game.home), name_score(label, game.away)
    if max(h, a) < 0.75 or h == a:
        return None
    return "home" if h > a else "away"
