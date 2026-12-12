from app.monitor.outage import OutageDetector
from tests.helpers import make_sample


def _run(samples):
    detector = OutageDetector()
    steps = [detector.update(sample) for sample in samples]
    return steps


def test_single_host_blip_does_not_open_an_incident():
    steps = _run([
        make_sample(0, success=3),
        make_sample(2.5, success=2),
        make_sample(5, success=3),
    ])
    assert all(step.opened is False and step.closed is None for step in steps)


def test_brief_outage_is_a_micro_dropout():
    steps = _run([
        make_sample(0, success=3),
        make_sample(2.5, state="offline", success=0),
        make_sample(5.0, success=3),
        make_sample(7.5, success=3),
    ])
    assert steps[1].opened is True
    assert steps[2].closed is None
    closed = steps[3].closed
    assert closed is not None
    assert closed["start_ts"] == 2.5
    assert closed["end_ts"] == 5.0
    assert closed["duration_s"] == pytest_approx(2.5)
    assert closed["kind"] == "micro"
    assert closed["severity"] == "micro"


def test_sustained_outage_records_duration_and_severity():
    steps = _run([
        make_sample(0, state="offline", success=0),
        make_sample(10, state="offline", success=0),
        make_sample(20, state="offline", success=0),
        make_sample(30, success=3),
        make_sample(40, success=3),
    ])
    closed = steps[-1].closed
    assert closed["kind"] == "outage"
    assert closed["severity"] == "minor"
    assert closed["duration_s"] == pytest_approx(30)
    assert closed["start_ts"] == 0
    assert closed["end_ts"] == 30
    assert "All connectivity checks failed" in closed["reason"]


def test_flap_stays_one_incident_and_loss_burst_is_not_a_full_outage():
    flap = _run([
        make_sample(0, state="offline", success=0),
        make_sample(2.5, success=3),
        make_sample(5.0, state="offline", success=0),
        make_sample(7.5, success=3),
        make_sample(10.0, success=3),
    ])
    closed = [step.closed for step in flap if step.closed]
    assert len(closed) == 1
    assert closed[0]["start_ts"] == 0
    assert closed[0]["end_ts"] == 7.5
    assert closed[0]["kind"] == "micro"

    burst = _run([
        make_sample(0, success=1, state="online"),
        make_sample(2.5, success=3),
        make_sample(5.0, success=3),
    ])
    assert burst[0].opened is True
    assert burst[0].current["kind"] == "micro"
    assert burst[-1].closed["kind"] == "micro"
    assert burst[-1].closed["saw_offline"] is False


def test_loss_burst_upgrades_when_the_link_goes_offline():
    steps = _run([
        make_sample(0, success=1, state="degraded"),
        make_sample(20, state="offline", success=0),
        make_sample(80, success=3),
        make_sample(90, success=3),
    ])
    closed = steps[-1].closed
    assert closed["start_ts"] == 0
    assert closed["end_ts"] == 80
    assert closed["kind"] == "outage"
    assert closed["severity"] == "major"


def pytest_approx(value):
    import pytest
    return pytest.approx(value)
