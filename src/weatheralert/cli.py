"""Typer CLI: run-once, status, test-notify, replay, install, uninstall, init-config."""

from __future__ import annotations

import logging
import logging.handlers
import shutil
import sys
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

import httpx
import typer

from weatheralert import launchd
from weatheralert.config import DEFAULT_CONFIG_PATH, LOG_DIR, Config, load_config
from weatheralert.models import Alert, Severity
from weatheralert.notify import Notifier, _which
from weatheralert.sources import USER_AGENT
from weatheralert.state import State

app = typer.Typer(add_completion=False, no_args_is_help=True, help="Severe-weather alerts for Asunción.")

ConfigOpt = Annotated[
    Path | None,
    typer.Option("--config", "-c", help="config.toml (default: $WEATHERALERT_CONFIG or ~/Library/Application Support/weatheralert/config.toml)"),
]
DryRunOpt = Annotated[bool, typer.Option("--dry-run", help="Print alerts instead of sending; never writes state.")]
VerboseOpt = Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")]


def _setup_logging(verbose: bool = False, log_file: bool = False) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if log_file:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        handlers.append(
            logging.handlers.RotatingFileHandler(
                LOG_DIR / "weatheralert.log", maxBytes=1_000_000, backupCount=5, encoding="utf-8"
            )
        )
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )
    for noisy in ("botocore", "boto3", "urllib3", "httpx", "httpcore", "s3transfer"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _local(cfg: Config, dt: datetime) -> str:
    return dt.astimezone(ZoneInfo(cfg.location.timezone)).strftime("%Y-%m-%d %H:%M:%S %Z")


def _ago(ts: float | str | None) -> str:
    if ts is None:
        return "never"
    dt = datetime.fromisoformat(ts) if isinstance(ts, str) else datetime.fromtimestamp(ts, UTC)
    mins = (datetime.now(UTC) - dt).total_seconds() / 60
    return f"{mins:.0f} min ago" if mins < 120 else f"{mins / 60:.1f} h ago"


@app.command("run-once")
def run_once_cmd(
    config: ConfigOpt = None,
    dry_run: DryRunOpt = False,
    log_file: Annotated[bool, typer.Option("--log-file", help="Also log to ~/Library/Logs/weatheralert/.")] = False,
    verbose: VerboseOpt = False,
) -> None:
    """Poll all sources once, evaluate rules, send alerts."""
    from weatheralert.runner import run_once

    _setup_logging(verbose, log_file)
    cfg = load_config(config)
    report = run_once(cfg, dry_run=dry_run)

    typer.echo(f"\n== run at {_local(cfg, report.at)} (config: {cfg.source_path or 'defaults'}) ==")
    for o in report.outcomes:
        status = "OK " if o.ok else "ERR"
        typer.echo(f"[{status}] {o.name:<9} ({o.seconds:4.1f}s) {o.summary or o.error}")
        for e in o.evaluations:
            if e.alert:
                typer.echo(f"        rule hit → {e.alert.key} [{e.alert.severity.label}] {e.alert.message}")
            else:
                typer.echo(f"        rule {e.key}: no alert (active={e.active})")
    if not report.sent and not report.suppressed:
        typer.echo("No notifications this run (nothing new, or within cooldown).")
    verb = "WOULD SEND" if dry_run else "SENT"
    for alert, via in report.sent:
        typer.echo(f"{verb} {alert.key} [{alert.severity.label}] via {via or 'NOTHING (no backend enabled/succeeded; will retry)'}: {alert.title} — {alert.message}")
    for alert in report.suppressed:
        typer.echo(f"QUIET {alert.key} suppressed (quiet hours): {alert.message}")


@app.command()
def status(config: ConfigOpt = None) -> None:
    """Last run, per-source readings, alert/cooldown state, recent alerts."""
    _setup_logging()
    cfg = load_config(config)
    state = State.load(cfg.state_path)
    lr = state.last_run
    typer.echo(f"config : {cfg.source_path or 'built-in defaults'}")
    typer.echo(f"state  : {cfg.state_path}")
    typer.echo(f"launchd: {'loaded' if launchd.is_loaded() else 'not loaded'} ({launchd.PLIST_PATH})")
    typer.echo(f"menubar: {'loaded' if launchd.is_loaded(launchd.MENUBAR_LABEL) else 'not loaded'}")
    typer.echo(f"macOS  : {'terminal-notifier' if _which('terminal-notifier') else 'osascript (install terminal-notifier for sound/grouping)'}")
    typer.echo(f"phone  : ntfy={'topic set' if cfg.notify.ntfy.topic else 'off'}, pushover={'on' if cfg.notify.pushover.enabled else 'off'}")
    if not lr:
        typer.echo("\nNo runs recorded yet. Try: weatheralert run-once")
        return
    typer.echo(f"\nLast run: {_local(cfg, datetime.fromisoformat(lr['at']))} ({_ago(lr['at'])})")
    for name, s in lr.get("sources", {}).items():
        health = state.sources.get(name)
        fails = f" (failures in a row: {health.consecutive_failures})" if health and health.consecutive_failures else ""
        line = s["summary"] if s["ok"] else f"ERROR {s['error']}"
        typer.echo(f"  {name:<9} {line}{fails}")
    _print_stations(cfg)
    if state.alerts:
        typer.echo("\nAlert state:")
        for key, st in sorted(state.alerts.items()):
            sev = Severity(st.last_severity).label if st.last_severity else "-"
            typer.echo(
                f"  {key:<22} last sent {_ago(st.last_sent_at):<14} severity {sev:<8} "
                f"active seen {_ago(st.last_active_at):<14} open episode={st.notified_active}"
            )
    typer.echo("\nRecent alerts:")
    for h in state.history[-10:] or []:
        if h.get("suppressed"):
            flag = " (suppressed: quiet hours)"
        else:
            flag = f" via {','.join(h['via'])}" if h.get("via") else " (NOT DELIVERED)"
        typer.echo(f"  {h['at'][:16]} [{h['severity']}] {h['title']} — {h['message']}{flag}")
    if not state.history:
        typer.echo("  (none)")


def _print_stations(cfg: Config) -> None:
    """Nearby DMH EMA readings from the SQLite time series."""
    from weatheralert.views import station_rows

    rows = station_rows(cfg, datetime.now(UTC))
    if not rows:
        return
    typer.echo(f"\nDMH EMAs within {cfg.emas.radius_km:g} km ({cfg.obs_db_path}):")
    for r in rows:
        when = f"{_local(cfg, r.obs_time)[11:16]} ({r.age_min:.0f} min)" if r.obs_time and r.age_min is not None else "--:--"
        stale = "  [STALE]" if r.stale and r.obs_time else ""
        typer.echo(f"  {r.name:<32} {r.dist_km:4.1f} km  {when:<16} {r.text}{stale}")


@app.command("test-notify")
def test_notify(
    config: ConfigOpt = None,
    dry_run: DryRunOpt = False,
    severity: Annotated[str, typer.Option(help="info | warning | severe")] = "warning",
) -> None:
    """Send a test notification through every enabled backend."""
    _setup_logging()
    cfg = load_config(config)
    alert = Alert(
        key="TEST",
        severity=Severity[severity.upper()],
        title="🧪 weatheralert prueba",
        message="⚡ Tormenta a 35 km, acercándose — 42 rayos en 10 min (mensaje de prueba)",
    )
    with httpx.Client(timeout=cfg.http_timeout_s, headers={"User-Agent": USER_AGENT}) as client:
        notifier = Notifier(cfg.notify, client, dry_run=dry_run)
        typer.echo(f"backends: {[n for n, _ in notifier.backends()]}")
        ok = notifier.send(alert)
    typer.echo(f"delivered via: {ok or 'nothing'}")
    if not ok:
        raise typer.Exit(1)


@app.command()
def replay(
    start: Annotated[str, typer.Argument(help="Start time, e.g. 2026-12-08T21:00 (local time unless it has an offset/Z).")],
    minutes: Annotated[int, typer.Option(help="Length of the replay.")] = 120,
    step: Annotated[int, typer.Option(help="Minutes between simulated runs.")] = 5,
    config: ConfigOpt = None,
    verbose: VerboseOpt = False,
) -> None:
    """Run the GLM (APPROACHING) rule over a past period using archived GOES-19 data."""
    from weatheralert.geo import compass_es
    from weatheralert.replay import replay as do_replay

    _setup_logging(verbose)
    cfg = load_config(config)
    tz = ZoneInfo(cfg.location.timezone)
    t0 = datetime.fromisoformat(start.replace("Z", "+00:00"))
    if t0.tzinfo is None:
        t0 = t0.replace(tzinfo=tz)
    rows = do_replay(cfg, t0.astimezone(UTC), minutes, step)

    rings = sorted(cfg.glm.rings_km)
    hdr = " ".join(f"≤{r:g}km".rjust(7) for r in rings)
    typer.echo(f"\nGLM replay from {_local(cfg, t0)} — window {cfg.glm.window_minutes} min, step {step} min")
    typer.echo(f"{'local':<6} {hdr}  {'prev≤' + format(cfg.glm.alert_radius_km, 'g'):>8}  {'nearest':>12}  trend         rule / notification")
    for r in rows:
        counts = " ".join(str(r.current.count(x)).rjust(7) for x in rings)
        near = (
            f"{r.current.nearest_km:5.1f}km {compass_es(r.current.nearest_bearing or 0):<2}"
            if r.current.nearest_km is not None
            else "-"
        )
        trend = ",".join(t for t, on in (("más rayos", r.rising), ("acercándose", r.closer)) if on) or "-"
        ev = r.evaluation
        rule = f"{ev.alert.severity.label.upper()}" if ev.alert else ("active" if ev.active else "")
        notes = "; ".join(f"NOTIFY {a.title}: {a.message}" for a in r.notified)
        typer.echo(
            f"{r.at.astimezone(tz):%H:%M}  {counts}  {r.previous.count(cfg.glm.alert_radius_km):>8}  "
            f"{near:>12}  {trend:<13} {rule:<7} {notes}"
        )


@app.command("init-config")
def init_config(
    path: Annotated[Path, typer.Option(help="Destination.")] = DEFAULT_CONFIG_PATH,
    force: Annotated[bool, typer.Option("--force")] = False,
) -> None:
    """Copy the sample config.toml to ~/Library/Application Support/weatheralert/."""
    if path.exists() and not force:
        typer.echo(f"{path} already exists (use --force to overwrite)")
        raise typer.Exit(1)
    path.parent.mkdir(parents=True, exist_ok=True)
    with resources.as_file(resources.files("weatheralert") / "config.example.toml") as src:
        shutil.copyfile(src, path)
    typer.echo(f"wrote {path} — edit it (ntfy topic, quiet hours, thresholds)")


@app.command()
def install(
    config: ConfigOpt = None,
    interval: Annotated[int, typer.Option(help="Seconds between runs.")] = 300,
    print_only: Annotated[bool, typer.Option("--print", help="Only print the plist(s).")] = False,
    menubar: Annotated[bool, typer.Option("--menubar", help="Also install the menu-bar app (starts at login).")] = False,
) -> None:
    """Write ~/Library/LaunchAgents/com.luis.weatheralert.plist and load it."""
    cfg_path = (config or DEFAULT_CONFIG_PATH).expanduser().resolve()
    if print_only:
        typer.echo(launchd.render(cfg_path, interval).decode())
        if menubar:
            typer.echo(launchd.render_menubar(cfg_path).decode())
        return
    if menubar:
        try:
            import rumps  # noqa: F401
        except ImportError:
            typer.echo("menu-bar extra not installed: run `uv sync --extra menubar` first")
            raise typer.Exit(1) from None
    if not cfg_path.exists():
        typer.echo(f"{cfg_path} not found. Run `weatheralert init-config` first (or pass --config).")
        raise typer.Exit(1)
    launchd.install(cfg_path, interval)
    typer.echo(f"installed and loaded {launchd.PLIST_PATH} (every {interval}s); logs in {LOG_DIR}")
    if menubar:
        launchd.install_menubar(cfg_path)
        typer.echo(f"installed and loaded {launchd.MENUBAR_PLIST_PATH} (menu-bar app)")


@app.command()
def uninstall() -> None:
    """Unload the launchd agents (poller and menu bar) and delete their plists."""
    removed = launchd.uninstall()
    typer.echo("\n".join(f"removed {p}" for p in removed) or "no agent was installed")


@app.command()
def dashboard(
    config: ConfigOpt = None,
    port: Annotated[int, typer.Option(help="Local port (127.0.0.1 only)")] = 8765,
    no_browser: Annotated[bool, typer.Option("--no-browser", help="Don't open the browser")] = False,
) -> None:
    """Local web dashboard: radar map, lightning, nearby stations, charts and alert history."""
    from weatheralert import dashboard as dash

    _setup_logging()
    dash.serve(load_config(config), port=port, open_browser=not no_browser)


@app.command()
def menubar(config: ConfigOpt = None) -> None:
    """Menu-bar viewer: current level, sources, nearby stations, recent alerts (needs --extra menubar)."""
    _setup_logging()
    try:
        from weatheralert import menubar as mb
    except ImportError:
        typer.echo("menu-bar extra not installed: run `uv sync --extra menubar`")
        raise typer.Exit(1) from None
    mb.run(config)
