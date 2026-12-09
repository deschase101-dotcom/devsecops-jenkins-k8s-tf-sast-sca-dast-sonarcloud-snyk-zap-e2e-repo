"""CLI: python -m kalshi_bot <command>

Everyday use (no terminal needed after setup):
    start      start the bot in the background (no window) and open the dashboard
    stop       stop the background bot
    dashboard  open the dashboard in the browser

Other commands:
    check      test the connection to Kalshi
    scan       show what it would bet on right now, without betting
    once       one trading cycle
    run        run in this window (what `start` launches in the background)
    report     text performance report
    install-shortcuts   Windows: desktop icons + start automatically at login
"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
COMMANDS = ["start", "stop", "dashboard", "check", "scan", "once", "run", "report", "install-shortcuts"]

log = logging.getLogger("kalshi_bot")


def notify(message: str, title: str = "Kalshi bot") -> None:
    """Print, and on Windows without a console also show a message box."""
    if sys.stdout is not None:
        print(message)
    elif os.name == "nt":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, message, title, 0x40)
        except Exception:
            pass


def setup_logging(data_dir: str, verbose: bool, to_file: bool) -> None:
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M")
    if sys.stderr is not None:
        h = logging.StreamHandler()
        h.setFormatter(fmt)
        root.addHandler(h)
    if to_file:
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(Path(data_dir) / "bot.log", maxBytes=2_000_000,
                                                  backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def is_running(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def dashboard_url(cfg) -> str:
    return f"http://127.0.0.1:{cfg.dashboard_port}/"


def pythonw() -> str:
    exe = Path(sys.executable)
    candidate = exe.with_name("pythonw.exe")
    return str(candidate if os.name == "nt" and candidate.exists() else exe)


def cmd_start(cfg, open_browser: bool) -> int:
    if not is_running(cfg.dashboard_port):
        kwargs: dict = {"cwd": str(PROJECT_DIR), "stdin": subprocess.DEVNULL,
                        "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if os.name == "nt":
            kwargs["creationflags"] = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                                       | subprocess.CREATE_NO_WINDOW)
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen([pythonw(), "-m", "kalshi_bot", "run"], **kwargs)
        for _ in range(40):
            time.sleep(0.5)
            if is_running(cfg.dashboard_port):
                break
        else:
            tail = ""
            try:
                tail = "".join((Path(cfg.data_dir) / "bot.log").read_text(encoding="utf-8").splitlines(True)[-8:])
            except OSError:
                pass
            notify("The bot did not start. Last log lines:\n\n" + (tail or "(no log yet)")
                   + "\n\nSend a photo of this to Claude.")
            return 1
    if open_browser:
        webbrowser.open(dashboard_url(cfg))
    notify(f"Kalshi bot is running in the background. Dashboard: {dashboard_url(cfg)}") if sys.stdout else None
    return 0


def cmd_stop(cfg) -> int:
    pid_file = Path(cfg.data_dir) / "bot.pid"
    if not is_running(cfg.dashboard_port):
        pid_file.unlink(missing_ok=True)
        notify("The bot is not running.")
        return 0
    try:
        pid = int(pid_file.read_text().strip())
    except (OSError, ValueError):
        notify("The bot is running but its process id is unknown. Restart the computer to stop it.")
        return 1
    import signal
    try:
        os.kill(pid, signal.SIGTERM)  # Windows: terminates the process
    except OSError as exc:
        notify(f"Could not stop the bot: {exc}")
        return 1
    for _ in range(20):
        if not is_running(cfg.dashboard_port):
            break
        time.sleep(0.5)
    else:
        if hasattr(signal, "SIGKILL"):  # mid-request and not stopping politely: force it
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            time.sleep(1)
    if is_running(cfg.dashboard_port):
        notify("The bot did not stop. Restart the computer to stop it.")
        return 1
    pid_file.unlink(missing_ok=True)
    notify("Kalshi bot stopped.")
    return 0


def cmd_run(cfg) -> int:
    from .bot import Bot
    from .dashboard import start_server
    try:
        server = start_server(cfg, cfg.dashboard_port)
    except OSError:
        log.info("bot already running (dashboard port %d in use) - not starting a second copy", cfg.dashboard_port)
        return 0
    pid_file = Path(cfg.data_dir) / "bot.pid"
    pid_file.write_text(str(os.getpid()))
    log.info("dashboard at %s", dashboard_url(cfg))
    try:
        Bot(cfg).run_forever()
    finally:
        server.shutdown()
        pid_file.unlink(missing_ok=True)
    return 0


def _ps_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def cmd_install_shortcuts() -> int:
    if os.name != "nt":
        print("install-shortcuts is for Windows. On Mac/Linux use docker compose or systemd (see README).")
        return 1
    target, wd = pythonw(), str(PROJECT_DIR)
    shortcuts = [
        ("Desktop", "Kalshi Bot", "-m kalshi_bot start"),
        ("Desktop", "Stop Kalshi Bot", "-m kalshi_bot stop"),
        ("Startup", "Kalshi Bot (auto start)", "-m kalshi_bot start --no-browser"),
    ]
    lines = ["$s = New-Object -ComObject WScript.Shell"]
    for folder, name, args in shortcuts:
        lines += [
            f"$p = Join-Path ([Environment]::GetFolderPath('{folder}')) {_ps_quote(name + '.lnk')}",
            "$l = $s.CreateShortcut($p)",
            f"$l.TargetPath = {_ps_quote(target)}",
            f"$l.Arguments = {_ps_quote(args)}",
            f"$l.WorkingDirectory = {_ps_quote(wd)}",
            f"$l.Description = {_ps_quote(name)}",
            "$l.Save()",
        ]
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", "; ".join(lines)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stderr or r.stdout)
        return 1
    print("Created desktop icons 'Kalshi Bot' and 'Stop Kalshi Bot', and set the bot to start at login.")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="kalshi_bot", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=COMMANDS)
    ap.add_argument("--csv", help="report: also write all fills to this CSV file")
    ap.add_argument("--no-browser", action="store_true", help="start: don't open the dashboard")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    os.chdir(PROJECT_DIR)  # .env and data/ live next to the code, wherever we're launched from
    from .config import Config
    cfg = Config.from_env()
    setup_logging(cfg.data_dir, args.verbose, to_file=args.command in ("run", "once"))

    try:
        if args.command == "start":
            return cmd_start(cfg, not args.no_browser)
        if args.command == "stop":
            return cmd_stop(cfg)
        if args.command == "dashboard":
            if not is_running(cfg.dashboard_port):
                return cmd_start(cfg, True)
            webbrowser.open(dashboard_url(cfg))
            return 0
        if args.command == "install-shortcuts":
            return cmd_install_shortcuts()
        if args.command == "run":
            return cmd_run(cfg)
        if args.command == "report":
            from .ledger import Ledger
            from .report import build_report, trades_csv
            ledger = Ledger(cfg.db_path)
            print(build_report(ledger, cfg.paper_bankroll_cents if cfg.mode == "paper" else None))
            if args.csv:
                with open(args.csv, "w", newline="") as fh:
                    fh.write(trades_csv(ledger))
                print(f"\nwrote {args.csv}")
            return 0
        if args.command == "check":
            from .bot import make_client
            from .market import cents
            client = make_client(cfg)
            print(f"env={cfg.env} mode={cfg.mode} base={cfg.base_url}")
            print("exchange status:", client.exchange_status())
            if client.authenticated:
                print(f"balance: ${(cents(client.get_balance(), 'balance') or 0) / 100:,.2f}")
            else:
                print("no API key configured: public market data only (fine for paper mode)")
            for sport, series in cfg.series:
                n = sum(1 for _ in client.iter_markets(series_ticker=series, status="open", max_pages=5))
                print(f"  {series:<20} {sport:<10} {n} open markets")
            return 0
        from .bot import Bot
        bot = Bot(cfg)
        print(bot.tick(trade=args.command == "once"))
        return 0
    except Exception as exc:
        log.exception("%s failed", args.command)
        notify(f"Kalshi bot error ({args.command}): {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
