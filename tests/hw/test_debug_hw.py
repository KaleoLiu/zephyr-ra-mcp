"""Execution control, backtrace, fault diagnosis (Phase D + D8) -- needs hardware.

The offline unwind tests replay recorded fixtures; what this file verifies is
that the real scene actually produces that kind of data -- neither half is
enough on its own.
"""

import asyncio

import pytest

from support import call, needs_app_symbol, reset_and_climb, run
from zephyr_ra_mcp import server

pytestmark = pytest.mark.hw


def _unlock_all():
    reset_and_climb(6)
    call("stage_override", stage_key="bus", reason="the test needs execution control")
    call("stage_override", stage_key="device", reason="the test needs breakpoints")


def test_no_backtrace_while_running():
    """Same reason as read_core_regs, and deliberately no automatic halt (that
    would change the timing)."""
    _unlock_all()
    call("resume")
    d = call("backtrace")
    assert "error" in d
    assert "halt" in d["hint"]


def test_no_core_regs_while_running():
    _unlock_all()
    call("resume")
    d = call("read_core_regs")
    assert "error" in d, \
        "the old version swallowed the exception and returned PC=0x00000000 " \
        "-- a plausible value that does not exist"


def test_the_call_chain_while_idle():
    _unlock_all()
    call("halt")
    d = call("backtrace")
    fns = [f["function"] for f in d["frames"]]
    assert "z_thread_entry" in fns, \
        f"it should reach the thread entry point, actual: {fns}"
    assert d["stopped_reason"]
    call("resume")


def test_a_breakpoint_hit_shows_the_nested_call_chain():
    needs_app_symbol("recurse", why="a nested call chain to stop inside")
    _unlock_all()
    d = call("bp_set", location="recurse")
    assert "error" not in d, d
    assert d["addr"].endswith(("0", "2", "4", "6", "8", "A", "C", "E")), \
        "the symbol's Thumb bit has to be masked off, or it lands on an odd address"

    call("send_shell", cmd="crash stack", timeout_ms=1500)
    run(asyncio.sleep(1.0))
    assert call("status")["halted"]

    d = call("backtrace", max_frames=12)
    fns = [f["function"] for f in d["frames"]]
    assert fns[0] == "recurse"
    assert "shell_thread" in fns
    assert d["frames"][0]["file"] == "main.c"
    call("bp_clear")


def test_bp_clear_really_clears_the_hardware():
    """Deleting only the SESSION record makes the budget look freed while the
    CPU still stops in the same place."""
    needs_app_symbol("recurse", why="a function to set a breakpoint on")
    _unlock_all()
    call("bp_set", location="recurse")
    call("bp_clear")
    assert call("bp_list")["breakpoints"] == []
    call("reset", halt_after=False)
    run(asyncio.sleep(2.0))
    call("send_shell", cmd="kernel version", timeout_ms=1500)
    assert not call("status")["halted"], "it must not stop again once cleared"


def test_running_out_of_breakpoint_budget_is_refused():
    _unlock_all()
    call("bp_clear")
    n = server.PROBE.max_breakpoints
    for i in range(n):
        d = call("bp_set", location=f"0x{0xA24 + i * 4:X}")
        assert "error" not in d, f"number {i+1} already failed: {d}"
    d = call("bp_set", location="0xB00")
    assert "error" in d, f"going past {n} should be refused"
    call("bp_clear")


def test_null_deref_points_at_the_line_it_happened_on():
    """The core value: not "a MemManage fault occurred" but "main.c line 27"."""
    _unlock_all()
    call("send_shell", cmd="crash null", timeout_ms=1500)
    run(asyncio.sleep(1.0))
    assert call("status")["halted"]

    d = call("decode_fault")
    assert "null" in d["likely_cause"]
    assert d["faulting_address"] == "0x00000000"
    assert d["fault_location"], "halted, so it should be able to give a location"
    assert "cmd_crash_null" in d["fault_location"]
    assert "main.c" in d["fault_location"]

    exc = [f for f in d["backtrace"] if f["via"] == "exception"]
    assert exc, \
        "without crossing the exception boundary only z_arm_*_fault is visible"


@pytest.mark.parametrize("cmd,bit,where", [
    ("div0", "DIVBYZERO", "cmd_crash_div0"),
    ("unalign", "UNALIGNED", "cmd_crash_unalign"),
    ("undef", "UNDEFINSTR", "cmd_crash_undef"),
    # Pointing at cmd_crash_undef is **correct**: that is the address the
    # pointer with its Thumb bit cleared actually jumps to.
    ("invstate", "INVSTATE", "cmd_crash_undef"),
])
def test_each_UsageFault_is_decoded_and_located(cmd, bit, where):
    # The shell command and the function it faults in are the same fact: an
    # application without `cmd_crash_div0` has no `crash div0` to run, and the
    # CPU simply never stops -- which is not this decoder failing (§8.44).
    needs_app_symbol(where, why=f"the `crash {cmd}` shell command")
    """The four UsageFaults, as a regression rather than a memory.

    §8.15 recorded all five faults measured on a Cortex-M4 part -- but
    only `crash null` and `crash stack` were ever in the suite, so that claim
    had nothing watching it, and the board it was measured on is gone. These
    four now run every time.

    **DIVBYZERO and UNALIGNED do not trap by default** (`DIV_0_TRP` /
    `UNALIGN_TRP` in SCB->CCR): division by zero silently returns 0 and an
    unaligned access silently succeeds. The firmware's crash command sets its
    bit first, so if one of these ever stops faulting, the bit not being set is
    the thing to check before suspecting the decoder.

    What is asserted is the whole chain, because each link has failed
    separately before: the bit is recognised, the cause says what to do next
    (§8.15's hole was DIVBYZERO and UNALIGNED answering only "see
    active_bits."), and the exception boundary is crossed so the location is
    the faulting line rather than z_arm_usage_fault.
    """
    _unlock_all()
    call("send_shell", cmd=f"crash {cmd}", timeout_ms=1500)
    run(asyncio.sleep(1.0))
    assert call("status")["halted"], f"crash {cmd} did not stop the CPU"

    d = call("decode_fault")
    assert bit in {b["name"] for b in d["active_bits"]}, \
        f"CFSR {d['cfsr']} decoded as {[b['name'] for b in d['active_bits']]}"
    assert d["fault_location"], "halted at the fault, so a location is owed"
    assert where in d["fault_location"], d["fault_location"]
    assert "main.c" in d["fault_location"]

    cause = d["likely_cause"]
    assert len(cause) > 40 and "active_bits" not in cause, \
        f"a recognised bit still owes a next step, got: {cause}"
    assert [f for f in d["backtrace"] if f["via"] == "exception"], \
        "without crossing the exception boundary only z_arm_*_fault is visible"


def test_stack_overflow_knows_it_cannot_be_trusted():
    """Stacking failed, so the PC in the exception frame is garbage, and
    reporting a location here is worse than reporting none.

    **Assert the class of event, not the bit name.** The hardware calls it
    `MSTKERR` on Armv7-M and `STKOF` on Armv8-M (SP crossing MSPLIM/PSPLIM,
    which fires a step *earlier*). Pinning the name is the exact mistake
    §8.36 records on the product side -- and this assertion made it again:
    measured on an Armv8-M part it failed with `assert 'MSTKERR' in {'STKOF'}`
    while `decode_fault` was completely right.
    """
    _unlock_all()
    call("send_shell", cmd="crash stack", timeout_ms=1500)
    run(asyncio.sleep(1.5))

    d = call("decode_fault")
    bits = {b["name"] for b in d["active_bits"]}
    assert bits & {"MSTKERR", "STKOF"}, \
        f"stacking should have failed, active bits were {bits}"
    # Case-insensitive: the M4 path says it mid-sentence, the Armv8-M one
    # opens with it ("Stack overflow: SP crossed ..."). What matters is
    # that the cause is named, not where the sentence happens to start.
    assert "stack overflow" in d["likely_cause"].lower()
    assert d["fault_location"] is None, \
        "an address computed from broken data must not be reported"
    assert "untrustworthy" in d["backtrace_warning"]


def test_the_two_kinds_of_fault_are_told_apart():
    _unlock_all()
    call("send_shell", cmd="crash null", timeout_ms=1500)
    run(asyncio.sleep(1.0))
    a = call("decode_fault")

    reset_and_climb(6)
    call("stage_override", stage_key="bus", reason="second fault")
    call("send_shell", cmd="crash stack", timeout_ms=1500)
    run(asyncio.sleep(1.5))
    b = call("decode_fault")

    assert a["likely_cause"] != b["likely_cause"]
    assert a["cfsr"] != b["cfsr"]


def test_reset_re_arms_the_vector_catch():
    """DEMCR's VC bits do not survive a reset -- forget to re-arm and the next
    fault is not caught."""
    _unlock_all()
    call("reset", halt_after=False)
    run(asyncio.sleep(1.0))
    assert server.PROBE.vector_catch_armed()
