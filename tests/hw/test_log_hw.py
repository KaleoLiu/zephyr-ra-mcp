"""Log fan-out and silence diagnosis (D7). Needs hardware."""

import asyncio
import time

import pytest

from support import acall, call, reset_and_climb, run
from zephyr_ra_mcp import server

pytestmark = pytest.mark.hw


def _ready():
    reset_and_climb(5)
    call("stage_override", stage_key="bus", reason="the test needs halt")


def test_two_cursors_do_not_steal_data_from_each_other():
    """Before the change: whoever read first took it away, the other side was
    always empty, and no error was ever raised.

    The two cannot be asserted equal -- the log is live, and whoever reads
    later picks up a few more lines. What has to be verified is "the first
    reader did not eat the data", i.e. a is a prefix of b.
    """
    async def scenario():
        await asyncio.sleep(2.5)
        a = await acall("read_log", cursor="watcher", timeout_ms=600)
        b = await acall("read_log", cursor="ondemand", timeout_ms=600)
        return a, b

    _ready()
    a, b = run(scenario())
    assert a["count"] > 0
    assert b["lines"][:len(a["lines"])] == a["lines"]


def test_tail_does_not_advance_any_cursor():
    """tail is a sliding window over "the last N lines", so of course it changes
    as new log arrives.

    What has to be verified is not idempotence but that it never touches a
    cursor -- whoever monitors continuously uses tail and never eats the data
    of whoever queries on demand.
    """
    async def scenario():
        await asyncio.sleep(2.5)
        before = (await acall("status"))["log_ring"]["cursors_behind"]
        t = await acall("read_log", tail=3)
        after = (await acall("status"))["log_ring"]["cursors_behind"]
        got = await acall("read_log", cursor="untouched", timeout_ms=600)
        return t, before, after, got

    _ready()
    t, before, after, got = run(scenario())
    assert t["consumed"] is False
    assert 0 < len(t["lines"]) <= 3
    assert set(after) == set(before), "tail must not create or advance any cursor"
    assert got["count"] > 0, "after a tail, everyone else can still read"


def test_the_pump_keeps_draining_between_calls():
    """The target-side up-buffer is only 1024 bytes -- without someone draining
    it continuously it gets overwritten.

    The whole thing has to run inside one event loop, because the pump is a
    task bound to that loop -- which is exactly the shape of the real MCP
    server (one process, one loop).
    """
    async def scenario():
        await acall("read_log", cursor="warmup", timeout_ms=300)
        st = await acall("status")
        before = st["log_ring"]["buffered_bytes"]
        await asyncio.sleep(3)
        st = await acall("status")
        return before, st

    _ready()
    before, st = run(scenario())
    assert st["log_ring"]["buffered_bytes"] > before, \
        "the pump should keep draining even when no call is coming in"
    assert st["log_pump"] == "running"
    assert st["log_pump_error"] is None


def test_shell_and_log_run_in_parallel_without_disturbing_each_other(monkeypatch):
    """Under a two-buffer setup the pump must not be paused (D7).

    The assertion here used to be `read_log(...)["count"] >= 0` -- a list
    length, which cannot be negative, so the test could not fail and the
    invariant in its own docstring was never checked (§8.44). Nor did the
    other two cover it: the "Zephyr version" line exercises the *shell*
    channel, and `total_dropped` counts host-ring overwrite, which stays 0
    precisely when the pump fetched nothing. The loss D7 describes is
    target-side, in a 1024-byte up-buffer with no host-visible counter.

    **The flag has to be read during the send.** `h_send_shell` resets
    LOG_PUMP_PAUSED in a `finally`, so checking it afterwards reads False
    whether or not the pause was ever applied -- the first rewrite of this
    test did exactly that and would have passed with the bug put back.
    Wrapping `_send_shell` and reading the flag on entry is what makes it
    falsifiable.
    """
    _ready()
    assert server.SESSION.log_buffer != server.SESSION.shell_buffer, \
        "this test is about the dual-buffer case; single-buffer is allowed to pause"

    seen = []
    original = server._send_shell

    async def spy(p, ch, a):
        seen.append(server.LOG_PUMP_PAUSED)
        return await original(p, ch, a)

    monkeypatch.setattr(server, "_send_shell", spy)
    d = call("send_shell", cmd="kernel version")
    assert "Zephyr version" in " ".join(d.get("response") or d.get("lines", []))

    assert seen == [False], (
        "send_shell paused the log pump on a dual-buffer setup. The log for "
        "that interval is dropped on the target and overwritten -- the "
        "up-buffer is 1024 bytes and nothing on the host side counts it.")
    assert call("status")["log_pump"] == "running"
    assert call("status")["log_ring"]["total_dropped"] == 0
    # Deliberately no "the ring advanced" assertion: measured on a quiet board,
    # LOG_RING.end was identical either side of the exchange (21997 both times)
    # because the firmware simply had nothing to say. That fails against a
    # perfectly good pump.


def test_no_redundant_link_check_while_data_is_flowing():
    _ready()
    run(asyncio.sleep(2.5))
    d = call("read_log", cursor="fresh", timeout_ms=800)
    assert d["count"] > 0
    assert d["silence_diagnosis"] is None


def test_silence_while_halted_says_halted_not_disconnected():
    """Silence has four causes, and folding them together leads people to the
    opposite conclusion."""
    _ready()
    call("halt")
    run(asyncio.sleep(0.5))
    while call("read_log", cursor="q", timeout_ms=300)["count"]:
        pass
    run(asyncio.sleep(6))

    d = call("read_log", cursor="q", timeout_ms=800)
    assert d["count"] == 0
    dg = d["silence_diagnosis"]
    assert dg["link_ok"] is True
    assert "halt" in dg["detail"]
    assert dg["silent_for_s"] >= 5
    call("resume")


def test_a_dead_link_has_to_be_stated_when_it_goes_silent(restores_link):
    """This case used to look exactly like a healthy but quiet target.

    **Measured flaky at about 1 run in 47** in an overnight soak (2026-08-30),
    and 45 further runs of this file did not reproduce it -- at that rate, 45
    green runs are 38% likely by chance, so they establish nothing.

    What they did establish is where the failure is *not*. `silence_diagnosis`
    only appears when both `not lines` and `silence > _SILENCE_CHECK_S` hold,
    so an obvious theory was that this sequence runs close to the 5 s
    threshold. Measured over 40 iterations of the exact sequence: silence
    7.1-7.2 s (a 2.1 s margin, 0.1 s spread) and `count` 0 every single time.
    It is not this test's internal timing. Whatever it is needs the full suite
    ahead of it.

    **The margin was thinner than that measurement suggested.** 7.1-7.2 s is
    the silence *at the 6 s sample*, not when the diagnosis first becomes
    available -- and polling from the moment the probe is pulled shows it
    appearing after about **4.5 s**. So the old fixed sample had ~1.5 s of
    room, not 2.1 s, and 1.5 s is well within what ~500 preceding tests can
    move. That fits every observation: it only ever failed in a full run, and
    never once in isolation.

    So this no longer samples at a fixed moment. **The link is dead and stays
    dead -- there is no race in the state, only in when you look at it.** The
    invariant is that a dead link is *eventually* reported, and polling is the
    right way to observe a steady state. Nothing is weakened: the diagnosis
    still has to appear, its contents are still checked, and the time it took
    is printed so a run that suddenly needs 20 s is visible even though it
    passes.
    """
    _ready()
    while call("read_log", cursor="dead", timeout_ms=300)["count"]:
        pass
    server.PROBE._jl().close()   # pull it out from underneath: the probe vanishes

    # **Poll, do not sample once.** The link is dead and stays dead: there is
    # no race in the state, only in when you look at it. Sampling once at
    # exactly 6 s tests a timing, not the invariant -- and the invariant is
    # that a dead link is *eventually* reported, not that it is reported at
    # the 6 s mark.
    #
    # `silence_diagnosis` needs both `not lines` and silence past
    # `_SILENCE_CHECK_S` (5 s). Both settle on their own if you keep looking:
    # nothing can be appended to the ring once the probe is gone, and the
    # silence only grows. Polling is therefore the correct way to observe a
    # steady state, and it weakens nothing -- the diagnosis still has to
    # appear, and its contents are still checked.
    t0 = time.monotonic()
    last = None
    dg = None
    while time.monotonic() - t0 < 25:
        last = call("read_log", cursor="dead", timeout_ms=800)
        dg = last.get("silence_diagnosis")
        if dg:
            break
        run(asyncio.sleep(1.0))
    took = round(time.monotonic() - t0, 1)

    assert dg is not None, (
        f"no diagnosis after {took}s with the probe gone. The last read "
        f"returned {({k: v for k, v in last.items() if k != 'lines'})}")
    # How long it took is worth seeing: this test was measured flaky at ~2% on
    # a single 6 s sample (§8.41), and a run that suddenly needs 20 s is a real
    # change even though it still passes.
    print(f"\n  dead-link diagnosis appeared after {took}s")
    assert dg["link_ok"] is False, dg
    assert "the silence does not mean the target is quiet" in dg["detail"], dg
    assert last["pump_error"], "the pump's exception must not be swallowed"


# ---------- Behaviour while halted (settled in PROJECT_PLAN §10.1 item 2) ----------

def test_send_shell_refuses_explicitly_while_halted_instead_of_waiting_for_nothing():
    """With the shell thread not running there cannot be a response. Sitting out
    the whole timeout and returning 0 lines makes "no response" read as "the
    shell is broken" -- entirely the wrong conclusion.
    """
    _ready()
    call("halt")
    d = call("send_shell", cmd="kernel version")
    assert "error" in d
    assert "halt" in d["error"]
    assert "resume" in d["hint"]
    assert "backtrace" in d["hint"], \
        "it has to name what to use instead while halted"
    call("resume")


def test_no_automatic_resume_while_halted():
    """Symmetric with read_core_regs not auto-halting: changing the target's
    state is the caller's decision.

    An auto-resume would run the target past the very point you just halted to
    look at, and the price may be unrecoverable.
    """
    _ready()
    call("halt")
    call("send_shell", cmd="kernel version")
    assert call("status")["halted"] is True, \
        "after being refused the target must still be stopped"
    call("resume")


def test_read_log_while_halted_does_not_refuse_it_just_reports_the_truth():
    """A true and complete answer, not a failure: "the target is halted, so
    there is no new log"."""
    _ready()
    call("halt")
    while call("read_log", cursor="h", timeout_ms=300)["count"]:
        pass
    run(asyncio.sleep(6))
    d = call("read_log", cursor="h", timeout_ms=500)
    assert "error" not in d, "this is not an error, it is a true answer"
    assert d["count"] == 0
    assert d["silence_diagnosis"]["link_ok"] is True
    assert "halt" in d["silence_diagnosis"]["detail"]
    call("resume")


def test_the_log_verifier_states_the_real_cause_while_halted():
    """Two different things: "may be halted" and "is definitely halted". A
    verifier should fail for exactly one reason -- when you can tell, do not
    list possibilities.
    """
    _ready()
    call("halt")
    d = call("stage_verify", stage_id=3)
    assert d["passed"] is False
    assert "halt" in d["evidence"]
    assert "The log channel itself is fine" in d["evidence"], \
        "nobody should be sent off to check the log config"
    assert "CONFIG_LOG_BACKEND_RTT" not in d["evidence"]
    call("resume")


def test_the_shell_verifier_does_not_layer_a_guess_on_top_while_halted():
    _ready()
    call("halt")
    d = call("stage_verify", stage_id=4)
    assert d["passed"] is False
    assert "halt" in d["evidence"]
    assert "CONFIG_SHELL_BACKEND_RTT" not in d["evidence"], \
        "advice pointing the wrong way wastes more time than no advice"
    call("resume")
