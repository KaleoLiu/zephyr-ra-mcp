"""Covering the four tools that had no behavioural test at all.

Found by scanning for "which tools are never called from any test":
`list_threads`, `stage_status`, `wp_set`, `write_sfr`. The first two are
pure observation, the other two change the target's state -- an untested
write path is the last blank you should leave standing.
"""

import asyncio

import pytest

from support import (app_ram_symbols, call, expect, needs_app_symbol,
                     reset_and_climb, run)
from zephyr_ra_mcp import server

pytestmark = pytest.mark.hw


def _unlock_all():
    reset_and_climb(6)
    call("stage_override", stage_key="bus", reason="the test needs execution control")
    call("stage_override", stage_key="device", reason="the test needs watchpoints")
    # A watchpoint left behind keeps biting the CPU, and what the next test
    # sees is "stage 4 verification failed" -- pointing nowhere near the real
    # cause. A reset does not clear them.
    call("bp_clear")


def _clear():
    call("bp_clear")
    call("resume")


# ---------------------------------------------------------------
# stage_status
# ---------------------------------------------------------------

def test_stage_status_says_which_tools_are_available_right_now():
    reset_and_climb(2)
    d = call("stage_status")
    assert d["current"]["id"] == 2
    avail = set(d["available_tools"])
    assert "read_var" in avail, "what stage 2 unlocks has to be in there"
    assert "read_sfr" not in avail, "stage 5's tools must not show up early"
    assert "stage_verify" in avail, "ALWAYS_AVAILABLE means every stage"


def test_the_stage_status_list_agrees_with_the_actual_gating():
    """A list that says available but will not run is worse than no list."""
    reset_and_climb(3)
    d = call("stage_status")
    for name in d["available_tools"]:
        if name in ("disconnect", "reset", "build", "flash"):
            continue                      # changes state, not called here
        r = call(name) if name in ("stage_status", "status", "bp_list") else None
        if r is not None:
            assert "at the current stage" not in str(r.get("error", "")), name


# ---------------------------------------------------------------
# list_threads (through call_tool, so gating and record are included)
# ---------------------------------------------------------------

def test_list_threads_is_blocked_at_stage_1():
    reset_and_climb(1)
    d = call("list_threads")
    assert "error" in d
    assert "stage_verify" in d["hint"]


def test_list_threads_lists_both_main_and_idle():
    reset_and_climb(2)
    d = call("list_threads", stack_usage=False)
    names = {t.get("name") for t in d["threads"]}
    assert "main" in names and "idle" in names, names
    assert d["count"] == len(d["threads"])
    assert sum(1 for t in d["threads"] if t.get("is_current")) == 1, \
        "only one thread can be current at a time"


def test_list_threads_stack_usage_stays_within_a_sane_range():
    reset_and_climb(2)
    d = call("list_threads", stack_usage=True)
    for t in d["threads"]:
        if t.get("stack_used") is None:
            continue
        assert 0 < t["stack_used"] <= t["stack_size"], t
        assert 0 <= t["stack_pct"] <= 100, t


def test_list_threads_still_works_while_halted():
    """The shell is dead once you halt -- which is the whole reason this tool exists."""
    _unlock_all()
    call("halt")
    try:
        d = call("list_threads", stack_usage=False)
        assert d["count"] > 0
        assert call("send_shell", cmd="kernel version").get("error"), \
            "while halted the shell should refuse explicitly"
    finally:
        call("resume")


# ---------------------------------------------------------------
# write_sfr
# ---------------------------------------------------------------

def test_write_sfr_writes_through_and_reads_back():
    """Uses LED1's PORT4.PODR bit 3 -- the firmware writes it every second too,
    so only the instant is verified."""
    reset_and_climb(5)
    before = call("read_sfr", name="PORT4.PODR")
    assert "error" not in before, before

    target = before["raw"] ^ 0x0008
    d = call("write_sfr", name="PORT4.PODR", value=target)
    assert "error" not in d, d
    # write_sfr reads back on its own. We still read once more here -- what has
    # to be verified is "the board really changed", while its own readback only
    # proves "the same path reads the same value back".
    # `verified` is deliberately not asserted True: the firmware writes this
    # register every second too, and when the two collide verified comes back
    # false with nothing actually broken.
    assert d["readback"] and "verified" in d
    after = call("read_sfr", name="PORT4.PODR")
    assert after["raw"] == target, \
        f"wrote 0x{target:04X}, read back {after['value']}"

    call("write_sfr", name="PORT4.PODR", value=before["raw"])


def test_write_sfr_offers_candidates_on_a_typo_instead_of_failing_silently():
    reset_and_climb(5)
    d = call("write_sfr", name="PORT4.PODRR", value=0)
    assert "error" in d
    assert "PODR" in str(d), \
        "candidates have to come along, or the caller has nowhere to look"


# The "SVD not loaded" path is not tested here: `server.SVD` is a module-level
# object that always exists (`load()` only fills it in), so forcing it to None
# is an impossible state and the AttributeError it produces says nothing about
# real behaviour. Measured: connect without svd_path makes read_sfr /
# write_sfr answer "the SVD is not loaded yet, pass svd_path at connect time"
# -- correct.


# ---------------------------------------------------------------
# wp_set
# ---------------------------------------------------------------

def test_wp_set_refuses_while_the_cpu_is_running():
    """J-Link only programs the DWT at the instant of the resume -- setting one
    while running fails silently."""
    _unlock_all()
    call("resume")
    run(asyncio.sleep(0.3))
    needs_app_symbol("net_poll_count", why="a variable that is written periodically")
    d = call("wp_set", symbol="net_poll_count", access="w")
    assert "error" in d
    assert "halt" in d["hint"].lower()
    _clear()


def test_wp_set_really_stops_when_the_variable_is_written():
    """Reporting "set successfully" is not enough -- it has to be shown to bite.

    Measured, and walked into: pylink's data_mask defaults to 0, which means
    "every bit of the data must match", and paired with the default data=0 that
    becomes "only trigger when the written value is 0" -- watching an
    incrementing counter never bites, and wp_set reports success all the same.
    """
    _unlock_all()
    call("halt")
    needs_app_symbol("net_poll_count", why="a variable that is written periodically")
    d = call("wp_set", symbol="net_poll_count", access="w")
    assert "error" not in d, d
    call("resume")

    stopped = False
    for _ in range(40):
        run(asyncio.sleep(0.25))
        if call("status")["halted"]:
            stopped = True
            break
    assert stopped, "the watchpoint was set and never stopped anything"

    bt = call("backtrace")
    assert bt.get("frame_count", 0) >= 1
    _clear()


def test_wp_set_offers_candidates_on_a_mistyped_symbol():
    """The typo is derived from a symbol this board really has.

    It used to be a hardcoded `net_poll_cnt` for `net_poll_count`, so on an
    application without that variable the candidate list quite correctly
    offered something else and the test failed -- for a reason that has
    nothing to do with whether candidates are offered (§8.44).
    """
    real = app_ram_symbols(1, why="a real name to misspell")[0]
    typo = real[:-1]                       # drop the last character
    _unlock_all()
    call("halt")
    d = call("wp_set", symbol=typo, access="w")
    _clear()
    assert "error" in d
    assert real in str(d),         f"a near-miss on {real!r} has to come back with it as a candidate: {d}"


def test_wp_set_refuses_explicitly_once_the_quota_is_used_up():
    """The DWT has fewer watchpoints than breakpoints.

    Measured 4 on every RA tried so far, against 6 breakpoints on the M4 and
    8 on the M33 parts -- so the count comes from the board profile rather
    than from a number written into the assertion.
    """
    quota = expect("watchpoints")
    _unlock_all()
    call("halt")
    # Taken from the board's own ELF rather than written in: what this test
    # needs is *some* watchable variables, and hardcoding one application's
    # networking globals made it fail on every other application (§8.44).
    syms = app_ram_symbols(quota + 2, why="more variables than the DWT has slots")
    rejected = None
    for i, s in enumerate(syms):
        d = call("wp_set", symbol=s, access="w")
        if "error" in d:
            rejected = (i, d)
            break
    assert rejected is not None, \
        "setting them forever means the quota is not being counted"
    i, d = rejected
    assert i >= 2, f"rejected already at number {i + 1}; the quota looks wrong"
    assert i == quota, \
        f"rejected at number {i + 1}, but the board profile says {quota}"
    assert "quota" in str(d).lower() or "watchpoint" in str(d).lower(), d
    _clear()
