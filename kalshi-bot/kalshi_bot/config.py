"""All settings come from environment variables (or a .env file)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .client import BASE_URLS

DEFAULT_SERIES = (
    # soccer: 3-way (home / tie / away) game markets
    "soccer:KXEPLGAME,soccer:KXUCLGAME,soccer:KXLALIGAGAME,soccer:KXSERIEAGAME,"
    "soccer:KXBUNDESLIGAGAME,soccer:KXLIGUE1GAME,"
    # US sports: 2-way game winner markets
    "basketball:KXNBAGAME,hockey:KXNHLGAME"
)

REPO_PREDICTIONS = Path(__file__).resolve().parents[2] / "prediction-site" / "site" / "data" / "predictions.json"
# Refreshed every ~2h by the "Daily predictions" workflow on main.
PREDICTIONS_URL = ("https://raw.githubusercontent.com/deschase101-dotcom/"
                   "devsecops-jenkins-k8s-tf-sast-sca-dast-sonarcloud-snyk-zap-e2e-repo/main/"
                   "prediction-site/site/data/predictions.json")


def load_dotenv(path: str | os.PathLike = ".env") -> None:
    p = Path(path)
    if not p.is_file():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if v[:1] in ('"', "'") and v[:1] in v[1:]:
            v = v[1:v.index(v[0], 1)]          # quoted value: keep everything inside the quotes
        else:
            v = re.split(r"\s+#", v, maxsplit=1)[0].strip()   # drop trailing "  # comment"
        os.environ.setdefault(k.strip(), v)


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _f(name: str, default: float) -> float:
    return float(_env(name, str(default)))


def _i(name: str, default: int) -> int:
    return int(float(_env(name, str(default))))


def _dollars_to_cents(name: str, default: float) -> int:
    return int(round(_f(name, default) * 100))


@dataclass
class Config:
    env: str = "demo"                 # demo | prod
    mode: str = "paper"               # paper | live
    confirm_live: bool = False
    api_key_id: str = ""
    private_key_path: str = ""
    private_key_pem: str = ""
    base_url: str = ""

    predictions_source: str = str(REPO_PREDICTIONS)
    max_predictions_age_h: float = 36.0
    series: list[tuple[str, str]] = field(default_factory=list)  # (sport, series_ticker)

    poll_seconds: int = 300
    min_edge: float = 0.06            # model prob minus all-in price, per contract
    min_prob: float = 0.08
    max_price_cents: int = 92
    min_price_cents: int = 5
    kelly_fraction: float = 0.15
    min_minutes_before_start: int = 30
    fee_rate: float = 0.07
    time_in_force: str = "immediate_or_cancel"

    paper_bankroll_cents: int = 100_00
    max_order_cents: int = 5_00
    max_event_exposure_cents: int = 10_00
    max_total_exposure_cents: int = 50_00
    max_open_events: int = 15
    daily_loss_limit_cents: int = 25_00
    min_cash_cents: int = 5_00

    data_dir: str = "data"
    dashboard_port: int = 8765
    kill_switch_file: str = "data/STOP"

    @property
    def db_path(self) -> str:
        return str(Path(self.data_dir) / f"ledger-{self.mode}-{self.env}.sqlite")

    @classmethod
    def from_env(cls) -> "Config":
        load_dotenv(_env("KALSHI_DOTENV", ".env"))
        env = _env("KALSHI_ENV", "demo").lower()
        if env not in BASE_URLS:
            raise ValueError("KALSHI_ENV must be 'demo' or 'prod'")
        mode = _env("BOT_MODE", "paper").lower()
        if mode not in ("paper", "live"):
            raise ValueError("BOT_MODE must be 'paper' or 'live'")
        series = []
        for item in _env("KALSHI_SERIES", DEFAULT_SERIES).split(","):
            item = item.strip()
            if item:
                sport, _, ticker = item.rpartition(":")
                series.append((sport or "soccer", ticker))
        data_dir = _env("BOT_DATA_DIR", "data")
        return cls(
            env=env,
            mode=mode,
            confirm_live=_env("BOT_CONFIRM_LIVE").lower() == "yes",
            api_key_id=_env("KALSHI_API_KEY_ID"),
            private_key_path=_env("KALSHI_PRIVATE_KEY_PATH"),
            private_key_pem=_env("KALSHI_PRIVATE_KEY"),
            base_url=_env("KALSHI_BASE_URL", BASE_URLS[env]),
            predictions_source=_env("PREDICTIONS_SOURCE", PREDICTIONS_URL),
            max_predictions_age_h=_f("MAX_PREDICTIONS_AGE_H", 36),
            series=series,
            poll_seconds=_i("POLL_SECONDS", 300),
            min_edge=_f("MIN_EDGE", 0.06),
            min_prob=_f("MIN_PROB", 0.08),
            max_price_cents=_i("MAX_PRICE_CENTS", 92),
            min_price_cents=_i("MIN_PRICE_CENTS", 5),
            kelly_fraction=_f("KELLY_FRACTION", 0.15),
            min_minutes_before_start=_i("MIN_MINUTES_BEFORE_START", 30),
            fee_rate=_f("FEE_RATE", 0.07),
            time_in_force=_env("ORDER_TIME_IN_FORCE", "immediate_or_cancel"),
            paper_bankroll_cents=_dollars_to_cents("PAPER_BANKROLL", 100),
            max_order_cents=_dollars_to_cents("MAX_ORDER_DOLLARS", 5),
            max_event_exposure_cents=_dollars_to_cents("MAX_EVENT_EXPOSURE_DOLLARS", 10),
            max_total_exposure_cents=_dollars_to_cents("MAX_TOTAL_EXPOSURE_DOLLARS", 50),
            max_open_events=_i("MAX_OPEN_EVENTS", 15),
            daily_loss_limit_cents=_dollars_to_cents("DAILY_LOSS_LIMIT_DOLLARS", 25),
            min_cash_cents=_dollars_to_cents("MIN_CASH_DOLLARS", 5),
            data_dir=data_dir,
            dashboard_port=_i("DASHBOARD_PORT", 8765),
            kill_switch_file=_env("KILL_SWITCH_FILE", str(Path(data_dir) / "STOP")),
        )

    def validate(self) -> None:
        if self.mode == "live":
            if not self.confirm_live:
                raise ValueError("live mode needs BOT_CONFIRM_LIVE=yes")
            if not self.api_key_id or not (self.private_key_path or self.private_key_pem):
                raise ValueError("live mode needs KALSHI_API_KEY_ID and a private key")
        if not 0 < self.kelly_fraction <= 1:
            raise ValueError("KELLY_FRACTION must be in (0, 1]")
