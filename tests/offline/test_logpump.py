"""The log pump's lifecycle.

The pump is a background task, and a task is bound to the event loop that
created it. The host switching loops means the pump is gone -- but
`Task.done()` is still False, so it "looks alive". This way of dying produces
no error message at all; the log simply stops at some moment.
"""

import asyncio

import pytest

from support import run
from zephyr_ra_mcp import server


def test_the_pump_is_rebuilt_after_the_event_loop_changes():
    async def start():
        server._pump_start()
        return server.LOG_PUMP

    first = run(start())
    second = run(start())
    assert first is not second, "a task on the old loop must not go on counting as alive"


def test_no_duplicate_pump_within_the_same_loop():
    async def twice():
        server._pump_start()
        a = server.LOG_PUMP
        server._pump_start()
        return a, server.LOG_PUMP

    a, b = run(twice())
    assert a is b


def test_pump_alive_never_lies():
    """Loop gone means it has to say stopped -- not running just because
    done() happens to be False."""
    async def start():
        server._pump_start()
    run(start())

    async def check():
        return server._pump_alive()
    assert run(check()) is False, "a task on the previous loop does not count as alive"


def test_status_matches_reality(monkeypatch):
    # An offline test must not depend on PROBE's state. If a hardware test ran
    # earlier in the same session, PROBE here would be somebody else's
    # connection -- tests should not affect each other.
    monkeypatch.setattr(server, "PROBE", None)
    monkeypatch.setattr(server.SESSION, "stage", 0)

    async def scenario():
        server._pump_start()
        import json
        d = json.loads((await server.call_tool("status", {}))[0].text)
        return d["log_pump"]

    assert run(scenario()) == "running"


def test_state_is_correct_after_the_pump_is_stopped():
    async def scenario():
        server._pump_start()
        server._pump_stop()
        return server._pump_alive()
    assert run(scenario()) is False
