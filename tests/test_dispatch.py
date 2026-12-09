from __future__ import annotations

from datetime import UTC, datetime, timedelta

from weatheralert import dispatch, rules, runner
from weatheralert.config import Config
from weatheralert.models import Alert, AlertType, Evaluation, Severity
from weatheralert.state import State

T = datetime(2026, 12, 9, 15, 0, tzinfo=UTC)  # 12:00 in Asunción


def _ev(key: str, sev: Severity | None, active: bool = True) -> Evaluation:
    alert = Alert(key=key, severity=sev, title="t", message="m") if sev else None
    return Evaluation(key=key, active=active, alert=alert)


def _run(cfg: Config, state: State, evs: list[Evaluation], t: datetime, **kw) -> dispatch.Plan:
    p = dispatch.plan(evs, kw.get("extra", []), kw.get("unknown", set()), state, t, cfg)
    for a in p.send + p.consume:
        dispatch.mark_sent(a, state, t)
    return p


def test_cooldown_and_escalation(cfg: Config) -> None:
    s = State()
    assert len(_run(cfg, s, [_ev("NOW", Severity.WARNING)], T).send) == 1
    assert _run(cfg, s, [_ev("NOW", Severity.WARNING)], T + timedelta(minutes=5)).send == []
    assert _run(cfg, s, [_ev("NOW", Severity.INFO)], T + timedelta(minutes=10)).send == []
    esc = _run(cfg, s, [_ev("NOW", Severity.SEVERE)], T + timedelta(minutes=15)).send
    assert [a.severity for a in esc] == [Severity.SEVERE]
    assert _run(cfg, s, [_ev("NOW", Severity.SEVERE)], T + timedelta(minutes=70)).send == []
    assert len(_run(cfg, s, [_ev("NOW", Severity.WARNING)], T + timedelta(minutes=76)).send) == 1
    # After that re-send at WARNING, a new SEVERE counts as an escalation again.
    assert len(_run(cfg, s, [_ev("NOW", Severity.SEVERE)], T + timedelta(minutes=80)).send) == 1


def test_cooldown_override(cfg: Config) -> None:
    cfg.alerts.cooldown_overrides = {"RISK": 180}
    s = State()
    _run(cfg, s, [_ev("RISK", Severity.WARNING)], T)
    assert _run(cfg, s, [_ev("RISK", Severity.WARNING)], T + timedelta(minutes=90)).send == []
    assert len(_run(cfg, s, [_ev("RISK", Severity.WARNING)], T + timedelta(minutes=180)).send) == 1


def test_all_clear_after_30_min_and_only_once(cfg: Config) -> None:
    s = State()
    _run(cfg, s, [_ev("APPROACHING", Severity.WARNING)], T)
    _run(cfg, s, [_ev("APPROACHING", None, active=True)], T + timedelta(minutes=10))
    assert _run(cfg, s, [_ev("APPROACHING", None, active=False)], T + timedelta(minutes=35)).send == []
    clear = _run(cfg, s, [_ev("APPROACHING", None, active=False)], T + timedelta(minutes=40)).send
    assert [a.clears for a in clear] == ["APPROACHING"]
    assert _run(cfg, s, [_ev("APPROACHING", None, active=False)], T + timedelta(minutes=45)).send == []
    # New episode right after the all-clear alerts immediately (cooldown reset).
    assert len(_run(cfg, s, [_ev("APPROACHING", Severity.WARNING)], T + timedelta(minutes=50)).send) == 1


def test_no_all_clear_while_source_is_failing(cfg: Config) -> None:
    s = State()
    _run(cfg, s, [_ev("NOW", Severity.WARNING)], T)
    p = _run(cfg, s, [], T + timedelta(hours=2), unknown={"NOW"})
    assert p.send == []


def test_risk_has_no_all_clear(cfg: Config) -> None:
    s = State()
    _run(cfg, s, [_ev("RISK", Severity.WARNING)], T)
    assert _run(cfg, s, [_ev("RISK", None, active=False)], T + timedelta(hours=2)).send == []


def test_quiet_hours(cfg: Config) -> None:
    cfg.alerts.quiet_hours_enabled = True
    night = datetime(2026, 12, 9, 3, 30, tzinfo=UTC)  # 00:30 local
    assert dispatch.in_quiet_hours(night, cfg) and not dispatch.in_quiet_hours(T, cfg)
    s = State()
    p = _run(cfg, s, [_ev("NOW", Severity.WARNING)], night)
    assert p.send == [] and len(p.suppressed) == 1
    # Suppressed alerts are not recorded as sent: they go out once quiet hours end.
    assert len(_run(cfg, s, [_ev("NOW", Severity.WARNING)], T).send) == 1
    s2 = State()
    assert len(_run(cfg, s2, [_ev("NOW", Severity.SEVERE)], night).send) == 1  # severe overrides
    # The all-clear for a night-time episode is consumed silently.
    p = _run(cfg, s2, [_ev("NOW", None, active=False)], night + timedelta(minutes=40))
    assert p.send == [] and len(p.consume) == 1
    assert not s2.alerts["NOW"].notified_active


def test_dedupe_id_alerts_once_per_bulletin(cfg: Config) -> None:
    s = State()
    a1 = Alert("OFFICIAL:aviso", Severity.WARNING, "t", "m", dedupe_id="abc")
    ev = Evaluation("OFFICIAL:aviso", True, a1)
    assert len(_run(cfg, s, [ev], T).send) == 1
    assert _run(cfg, s, [ev], T + timedelta(hours=3)).send == []
    a2 = Alert("OFFICIAL:aviso", Severity.WARNING, "t", "m2", dedupe_id="def")
    assert len(_run(cfg, s, [Evaluation("OFFICIAL:aviso", True, a2)], T + timedelta(minutes=5)).send) == 1


def test_source_down_after_three_failures_and_isolation(cfg: Config, monkeypatch) -> None:
    sent: list[Alert] = []

    class FakeNotifier:
        def __init__(self, *a, **k) -> None: ...
        def backends(self) -> list:
            return [("fake", None)]
        def send(self, alert: Alert) -> list[str]:
            sent.append(alert)
            return ["fake"]

    def fake_sources(cfg, client, state, now, db=None):
        def boom():
            raise ConnectionError("S3 unreachable")

        def ok():
            ev = Evaluation(AlertType.NOW, True, Alert(AlertType.NOW, Severity.WARNING, "t", "TS"))

            class R:
                def summary(self) -> str:
                    return "fine"

            return R(), [ev]

        return [("glm", True, {AlertType.APPROACHING}, boom), ("metar", True, {AlertType.NOW}, ok)]

    monkeypatch.setattr(runner, "_sources", fake_sources)
    monkeypatch.setattr(runner, "Notifier", FakeNotifier)

    for i in range(4):
        report = runner.run_once(cfg, now=T + timedelta(minutes=5 * i))
        assert {o.name: o.ok for o in report.outcomes} == {"glm": False, "metar": True}

    keys = [a.key for a in sent]
    assert keys.count(AlertType.NOW) == 1  # the healthy source still alerted
    assert keys.count("SOURCE_DOWN:glm") == 1  # exactly once, on the 3rd failure
    down = next(a for a in sent if a.key == "SOURCE_DOWN:glm")
    assert down.low_priority and "S3 unreachable" in down.message
    state = State.load(cfg.state_path)
    assert state.sources["glm"].consecutive_failures == 4


def test_failed_delivery_is_retried(cfg: Config) -> None:
    s = State()
    p = dispatch.plan([_ev("NOW", Severity.WARNING)], [], set(), s, T, cfg)
    assert len(p.send) == 1  # ...but nothing delivered, so no mark_sent
    p = dispatch.plan([_ev("NOW", Severity.WARNING)], [], set(), s, T + timedelta(minutes=5), cfg)
    assert len(p.send) == 1


def test_source_down_alert_shape() -> None:
    a = rules.source_down_alert("dmh", 3, "x" * 500)
    assert a.dedupe_id == "down" and len(a.message) < 220


def test_shared_key_all_clear_when_one_owner_still_reports(cfg: Config, monkeypatch) -> None:
    """NOW is owned by METAR and EMAs: a dead METAR must not block the EMAs' all-clear."""
    sent: list[Alert] = []
    phase = {"storm": True}

    class FakeNotifier:
        def __init__(self, *a, **k) -> None: ...
        def backends(self) -> list:
            return [("fake", None)]
        def send(self, alert: Alert) -> list[str]:
            sent.append(alert)
            return ["fake"]

    class R:
        def summary(self) -> str:
            return "ok"

    def fake_sources(cfg, client, state, now, db=None):
        def metar_down():
            raise RuntimeError("latest SGAS METAR is 700 min old")

        def emas():
            alert = Alert(AlertType.NOW, Severity.WARNING, "t", "EMAs") if phase["storm"] else None
            return R(), [Evaluation(AlertType.NOW, phase["storm"], alert)]

        return [("metar", True, {AlertType.NOW}, metar_down), ("emas", True, {AlertType.NOW}, emas)]

    monkeypatch.setattr(runner, "_sources", fake_sources)
    monkeypatch.setattr(runner, "Notifier", FakeNotifier)
    runner.run_once(cfg, now=T)
    phase["storm"] = False
    runner.run_once(cfg, now=T + timedelta(minutes=35))
    assert [a.key for a in sent] == [AlertType.NOW, f"{AlertType.NOW}:CLEAR"]


def test_run_parallel_deadline_isolates_a_hung_source() -> None:
    import threading
    import time as _time

    release = threading.Event()

    def hung():
        release.wait(10)  # e.g. a DNS lookup that never answers
        return "late"

    def boom():
        raise ConnectionError("reset by peer")

    t0 = _time.monotonic()
    out = runner.run_parallel([("dmh", hung), ("glm", lambda: "ok"), ("metar", boom)], deadline_s=0.3)
    elapsed = _time.monotonic() - t0
    release.set()
    assert elapsed < 1.0
    assert out["glm"][0] == "ok" and out["glm"][1] is None
    assert isinstance(out["metar"][1], ConnectionError)
    assert isinstance(out["dmh"][1], TimeoutError) and "0s" in str(out["dmh"][1])
