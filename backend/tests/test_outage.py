"""The monitor's own outages must not page for the sites it monitors.

A database outage with the API still running stops ingest and evaluation
together. Sites keep working, and collectors buffer their readings until it
is back. Silence is only counted from when we could listen again, the same
rule as a process restart.
"""

from datetime import timedelta

import pytest
from sqlalchemy.exc import OperationalError

from app import evaluator
from app.evaluator import MonitorState, run_once
from app.models import Site, SiteStatus
from tests.conftest import add_sample, add_site, tick


@pytest.fixture
def monitor(db, cfg, notifier, monkeypatch):
    """Runs evaluator ticks on a fake clock, with a switch for a database outage."""
    clock = {"now": tick(0)}
    db_down = {"on": False}
    real_evaluate = evaluator.evaluate_all

    def evaluate_all(*args, **kwargs):
        if db_down["on"]:
            raise OperationalError("SELECT ...", {}, ConnectionRefusedError("connection refused"))
        return real_evaluate(*args, **kwargs)

    monkeypatch.setattr(evaluator, "utcnow", lambda: clock["now"])
    monkeypatch.setattr(evaluator, "evaluate_all", evaluate_all)

    class Monitor:
        down = db_down

        def tick(self, n: int, reporting=(), backlog_from: int | None = None) -> None:
            """Tick n: `reporting` sites deliver their reading (and, if backlog_from
            is set, everything they buffered since that tick), then we evaluate."""
            clock["now"] = tick(n)
            for site in reporting:
                for k in range(n if backlog_from is None else backlog_from, n + 1):
                    add_sample(db, site, tick(k))
            run_once(cfg, notifier)
            db.expire_all()

        def status(self, site):
            return db.get(Site, site.id).status

    return Monitor()


def test_database_outage_does_not_page_the_whole_fleet(db, monitor, notifier):
    """Regression: 60 s without a database, then the first tick after recovery
    saw every site silent for 65 s and marked all of them OFFLINE: one critical
    page per site, resolved moments later when the collectors caught up."""
    sites = [add_site(db, f"S-{i}", f"Site {i}") for i in range(5)]
    alive, dead = sites[:4], sites[4]  # S-4 really fails during the outage
    for n in range(5):
        monitor.tick(n, reporting=sites)
    assert {monitor.status(s) for s in sites} == {SiteStatus.HEALTHY}

    monitor.down["on"] = True
    for n in range(5, 17):  # 60 s: nothing can be stored or evaluated
        monitor.tick(n)
    monitor.down["on"] = False

    monitor.tick(17)  # back, but no collector has redelivered yet
    assert notifier.kinds == [] and {monitor.status(s) for s in sites} == {SiteStatus.HEALTHY}

    monitor.tick(19, reporting=alive, backlog_from=5)  # backlog arrives 10 s later
    for n in range(20, 25):
        monitor.tick(n, reporting=alive)
        if n <= 22:  # under 30 s of listening: no verdict on S-4 yet
            assert monitor.status(dead) == SiteStatus.HEALTHY

    assert [monitor.status(s) for s in alive] == [SiteStatus.HEALTHY] * 4
    assert monitor.status(dead) == SiteStatus.OFFLINE  # still caught, 35 s after recovery
    assert notifier.kinds == ["opened"]


def test_one_failed_tick_does_not_delay_detection(db, monitor):
    """A blip shorter than max_blind_gap keeps the listening stretch. Otherwise an
    evaluator that fails now and then would keep postponing the detection of a
    site that really went silent."""
    site = add_site(db)
    for n in range(5):
        monitor.tick(n, reporting=[site])  # last reading at tick 4
    monitor.down["on"] = True
    monitor.tick(6)
    monitor.down["on"] = False
    for n in range(7, 11):
        monitor.tick(n)
    assert monitor.status(site) == SiteStatus.HEALTHY  # tick 10: silent exactly 30 s
    monitor.tick(11)
    assert monitor.status(site) == SiteStatus.OFFLINE  # on time, as if nothing had failed


def test_follower_contact_carries_over_to_a_new_leader():
    """A follower that could reach the database was listening too (ingest works on
    every replica), so taking over must not grant every site a fresh grace period."""
    gap = timedelta(seconds=15)
    state = MonitorState()
    for n in range(10):  # follower lock checks every 5 s
        state.heard(tick(n), gap)
    assert state.listening_from(tick(10), gap) == tick(0)  # takeover: same stretch
    assert state.listening_from(tick(14), gap) == tick(14)  # 25 s without contact: new stretch
