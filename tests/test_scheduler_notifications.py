import asyncio

import absulli.monitors.scheduler as scheduler_module
from absulli.monitors.scheduler import AbsulliScheduler


class FakeNotifier:
    def __init__(self):
        self.calls = []

    async def notify(self, db, event_type, title, body, **kwargs):
        self.calls.append((db, event_type, title, body, kwargs))


def make_scheduler():
    scheduler = object.__new__(AbsulliScheduler)
    scheduler.notifier = FakeNotifier()
    return scheduler


def test_reachability_transition_sends_failed_once(monkeypatch):
    store = {"abs_reachable": "true"}
    monkeypatch.setattr(scheduler_module, "get_setup_setting", lambda key, default="": store.get(key, default))
    monkeypatch.setattr(scheduler_module, "set_setup_setting", lambda key, value: store.__setitem__(key, value))
    scheduler = make_scheduler()
    db = object()

    asyncio.run(scheduler._record_abs_reachable(db, False))
    asyncio.run(scheduler._record_abs_reachable(db, False))

    assert [call[1] for call in scheduler.notifier.calls] == ["abs_connection_failed"]
    assert store["abs_reachable"] == "false"
    assert "abs_last_failure_at" in store


def test_reachability_transition_sends_restored_once(monkeypatch):
    store = {"abs_reachable": "false"}
    monkeypatch.setattr(scheduler_module, "get_setup_setting", lambda key, default="": store.get(key, default))
    monkeypatch.setattr(scheduler_module, "set_setup_setting", lambda key, value: store.__setitem__(key, value))
    scheduler = make_scheduler()
    db = object()

    asyncio.run(scheduler._record_abs_reachable(db, True))
    asyncio.run(scheduler._record_abs_reachable(db, True))

    assert [call[1] for call in scheduler.notifier.calls] == ["abs_connection_restored"]
    assert store["abs_reachable"] == "true"
    assert "abs_last_success_at" in store


def test_initial_reachability_state_does_not_send_notification(monkeypatch):
    store = {}
    monkeypatch.setattr(scheduler_module, "get_setup_setting", lambda key, default="": store.get(key, default))
    monkeypatch.setattr(scheduler_module, "set_setup_setting", lambda key, value: store.__setitem__(key, value))
    scheduler = make_scheduler()

    asyncio.run(scheduler._record_abs_reachable(object(), False))

    assert scheduler.notifier.calls == []
    assert store["abs_reachable"] == "false"


def test_refresh_update_status_runs_in_thread(monkeypatch):
    calls = []
    scheduler = object.__new__(AbsulliScheduler)
    scheduler.settings = object()

    async def fake_to_thread(function, *args):
        calls.append((function, args))

    monkeypatch.setattr(scheduler_module.asyncio, "to_thread", fake_to_thread)

    asyncio.run(scheduler.refresh_update_status())

    assert calls == [(scheduler_module.refresh_update_status, (scheduler.settings, scheduler_module.__version__))]


def test_steady_reachability_persists_timestamp_at_most_every_interval(monkeypatch):
    store = {"abs_reachable": "true"}
    writes = []
    clock = [1000.0]

    def fake_set(key, value):
        writes.append(key)
        store[key] = value

    monkeypatch.setattr(scheduler_module, "get_setup_setting", lambda key, default="": store.get(key, default))
    monkeypatch.setattr(scheduler_module, "set_setup_setting", fake_set)
    monkeypatch.setattr(scheduler_module.time, "monotonic", lambda: clock[0])
    scheduler = make_scheduler()
    db = object()

    for _ in range(10):
        asyncio.run(scheduler._record_abs_reachable(db, True))
        clock[0] += 15
    assert writes == ["abs_last_success_at"]

    clock[0] += scheduler_module.REACHABILITY_TIMESTAMP_PERSIST_SECONDS
    asyncio.run(scheduler._record_abs_reachable(db, True))
    assert writes == ["abs_last_success_at", "abs_last_success_at"]
    assert scheduler.notifier.calls == []


def test_reachability_transition_persists_state_and_timestamp_immediately(monkeypatch):
    store = {"abs_reachable": "true"}
    writes = []
    clock = [1000.0]

    def fake_set(key, value):
        writes.append(key)
        store[key] = value

    monkeypatch.setattr(scheduler_module, "get_setup_setting", lambda key, default="": store.get(key, default))
    monkeypatch.setattr(scheduler_module, "set_setup_setting", fake_set)
    monkeypatch.setattr(scheduler_module.time, "monotonic", lambda: clock[0])
    scheduler = make_scheduler()
    db = object()

    asyncio.run(scheduler._record_abs_reachable(db, True))
    clock[0] += 15
    asyncio.run(scheduler._record_abs_reachable(db, False))
    clock[0] += 15
    asyncio.run(scheduler._record_abs_reachable(db, True))

    assert writes == [
        "abs_last_success_at",
        "abs_reachable",
        "abs_last_failure_at",
        "abs_reachable",
        "abs_last_success_at",
    ]
    assert store["abs_reachable"] == "true"
