"""decode_fault: a pure rule engine (D6), no hardware needed at all.

The order of the checks is itself part of the rule -- the null check comes
first, and it demands an address near 0. That is the only thing keeping null
deref and stack overflow apart. This file pins that order down.
"""

import json

import pytest

from support import FIXTURES
from zephyr_ra_mcp.probe import CFSR, HFSR, MMFAR, MockProbe
from zephyr_ra_mcp.svd import decode_fault

# CFSR bits (MemManage lives in the low byte)
IACCVIOL, DACCVIOL = 1 << 0, 1 << 1
MUNSTKERR, MSTKERR = 1 << 3, 1 << 4
MMARVALID = 1 << 7
UNDEFINSTR = 1 << 16
INVSTATE = 1 << 17
NOCP = 1 << 19
UNALIGNED = 1 << 24
DIVBYZERO = 1 << 25


def probe_with(cfsr=0, mmfar=0, hfsr=0):
    p = MockProbe()
    p.connect("TEST_DEVICE")
    p.write_u32(CFSR, cfsr)
    p.write_u32(MMFAR, mmfar)
    p.write_u32(HFSR, hfsr)
    return p


def test_null_deref():
    d = decode_fault(probe_with(DACCVIOL | MMARVALID, mmfar=0))
    assert "null" in d["likely_cause"]
    assert d["faulting_address"] == "0x00000000"
    assert {b["name"] for b in d["active_bits"]} == {"DACCVIOL", "MMARVALID"}


def test_stack_overflow_and_null_are_distinguishable():
    """Both are MemManage faults -- MSTKERR and whether the address is near 0 pull them apart."""
    null = decode_fault(probe_with(DACCVIOL | MMARVALID, mmfar=0))
    ovf = decode_fault(probe_with(DACCVIOL | MSTKERR | MMARVALID,
                                  mmfar=0x1FFE2150))
    assert "null" in null["likely_cause"]
    assert "stack overflow" in ovf["likely_cause"]
    assert null["likely_cause"] != ovf["likely_cause"]


def test_only_an_address_near_0_counts_as_null():
    """At 0x100 and above it must stop saying null -- that is a different problem."""
    far = decode_fault(probe_with(DACCVIOL | MMARVALID, mmfar=0x20001000))
    assert "null" not in far["likely_cause"]


def test_MSTKERR_takes_priority_over_the_address_check():
    """A stacking failure whose address happens to be near 0 -- still a stacking failure?

    The current rule puts the null check first. This test pins that behaviour
    down -- if the order is ever changed, it fails here first, rather than
    during some live diagnosis.
    """
    d = decode_fault(probe_with(DACCVIOL | MSTKERR | MMARVALID, mmfar=0x10))
    assert "null" in d["likely_cause"]


def test_thumb_bit_not_set():
    d = decode_fault(probe_with(INVSTATE))
    assert "Thumb" in d["likely_cause"]


def test_FPU_not_enabled():
    d = decode_fault(probe_with(NOCP))
    assert "FPU" in d["likely_cause"]


def test_a_CFSR_of_all_zeros_must_still_state_a_reason():
    """Zephyr's handler clears CFSR, so reading it afterwards always gives 0."""
    d = decode_fault(probe_with(0))
    assert d["cfsr"] == "0x00000000"
    assert d["likely_cause"]


def test_forced_hardfault():
    d = decode_fault(probe_with(DACCVIOL | MMARVALID, hfsr=1 << 30))
    assert d["forced_hardfault"] is True


def test_no_faulting_address_is_reported_when_the_address_is_invalid():
    """MMARVALID clear means the contents of MMFAR carry no meaning."""
    d = decode_fault(probe_with(DACCVIOL, mmfar=0xDEADBEEF))
    assert d["faulting_address"] != "0xDEADBEEF"


def test_matches_what_was_recorded_on_real_hardware():
    """This fixture has no `elf_build_id`, and it must not have one.

    Its inputs are the raw CFSR / HFSR / MMFAR values, and what it pins down
    is the bit-decoding rule -- rebuilding cannot invalidate it. Binding it to
    a build_id would only make it skip pointlessly after every build, which is
    losing coverage silently. `tests/fixtures/unwind_*.json` do have to be
    bound, because they record every address the unwinder read, and those are
    tied to the layout.
    """
    from support import fixture_files
    files = fixture_files("fault_stack_overflow")
    if not files:
        pytest.skip("no on-hardware fault fixtures recorded")
    # One per board, and they are **not** the same scene: the M4 records
    # MSTKERR, Armv8-M records STKOF (the limit register catching SP one step
    # earlier). Replaying all of them is what pins both decode paths offline
    # -- neither can be reached from the other's board.
    for p in files:
        want = json.loads(p.read_text(encoding="utf-8"))
        got = decode_fault(probe_with(int(want["cfsr"], 16),
                                      mmfar=int(want["mmfar"], 16),
                                      hfsr=int(want["hfsr"], 16)))
        assert got["likely_cause"] == want["likely_cause"], p.name
        assert ({b["name"] for b in got["active_bits"]}
                == {b["name"] for b in want["active_bits"]}), p.name


# ---------------------------------------------------------------
# UsageFault
#
# All five were actually triggered on hardware (crash div0 / unalign /
# undef / invstate); the CFSR bits and fault_location were right. What this
# pins down is the **explanation**: recognising the bit and then answering
# "See active_bits." says nothing -- and DIVBYZERO and UNALIGNED were once
# exactly that.
# ---------------------------------------------------------------

def _cause(bit):
    return decode_fault(probe_with(cfsr=bit))["likely_cause"]


@pytest.mark.parametrize("name,bit", [
    ("UNDEFINSTR", UNDEFINSTR), ("INVSTATE", INVSTATE), ("NOCP", NOCP),
    ("UNALIGNED", UNALIGNED), ("DIVBYZERO", DIVBYZERO),
])
def test_every_UsageFault_must_state_a_next_step(name, bit):
    d = decode_fault(probe_with(cfsr=bit))
    assert name in {b["name"] for b in d["active_bits"]}
    cause = d["likely_cause"]
    assert cause and "See active_bits." not in cause,         f"{name}: the bit is recognised but the explanation is not actionable"


def test_divide_by_zero_must_warn_that_it_is_silent_when_DIV_0_TRP_is_off():
    """"It never faulted before" does not mean it was never hit before -- this is the easiest part to get wrong."""
    c = _cause(DIVBYZERO)
    assert "DIV_0_TRP" in c
    assert "0" in c


def test_unaligned_must_name_the_common_sources_and_the_LDM_exception():
    c = _cause(UNALIGNED)
    assert "UNALIGN_TRP" in c
    assert "memcpy" in c
    assert "LDM" in c, "LDM/STM fault regardless of UNALIGN_TRP -- say so"


def test_UsageFault_is_not_mistaken_for_a_null_deref():
    """The null rule demands an address near 0, and a UsageFault has no MMFAR."""
    for bit in (UNALIGNED, DIVBYZERO, UNDEFINSTR):
        c = decode_fault(probe_with(cfsr=bit))["likely_cause"]
        assert "null" not in c.lower()


# ============================================================
# The bits Armv8-M (Cortex-M33) adds -- measured on an M33 part
# ============================================================
#
# This section fell out of real hardware: on the M33, `crash stack` gave
# CFSR = 0x00100000, and the table back then had no bit 20 -- so "we recognise
# none of the bits" got told as "CFSR is all zeros, maybe no CPU fault happened
# at all", pushing people off to check the vector table and the watchdog while
# the CPU had already said, in as many words, stack overflow. It can never be
# reproduced on an M4 (bit 20 is reserved in v7-M).

STKOF = 1 << 20


def test_STKOF_is_a_stack_overflow_not_an_unknown_bit():
    d = decode_fault(probe_with(STKOF))
    assert {b["name"] for b in d["active_bits"]} == {"STKOF"}
    assert "Stack overflow" in d["likely_cause"]
    # It has to state a next step, not just "STKOF happened"
    assert "kernel stacks" in d["likely_cause"]


def test_a_nonzero_CFSR_must_not_be_called_all_zeros():
    """A bit we do not recognise and "no fault" are two different things, and the next step is the opposite in each."""
    d = decode_fault(probe_with(1 << 30))          # reserved bit, deliberately not in the table
    assert d["active_bits"] == []
    assert "CFSR is all zeros" not in d["likely_cause"]
    assert "0x40000000" in d["likely_cause"]       # the actual value has to be said out loud
    assert "[30]" in d["likely_cause"]             # and which bits they are

    zero = decode_fault(probe_with(0))
    assert "CFSR is all zeros" in zero["likely_cause"]   # unchanged when it really is 0


def test_the_M33_stack_overflow_must_not_report_a_location_either(monkeypatch):
    """If the guard only knows MSTKERR, the M33 reports an address computed from a broken exception frame.

    Measured: `0xAAAAAAAA` -- it looks like an address and points nowhere.
    This decision lives in the handler layer (`h_decode_fault` computes
    `trust_exception`), so `_fault_location`'s own tests cannot cover it.
    """
    import json as _json

    from support import run
    from zephyr_ra_mcp import server

    p = probe_with(STKOF)
    p.halt()
    monkeypatch.setattr(server, "PROBE", p)
    monkeypatch.setattr(server, "_backtrace", lambda *a, **k: {
        "frames": [{"pc": "0x00004D20", "function": "z_arm_bus_fault", "via": "regs"},
                   {"pc": "0xAAAAAAAA", "function": None, "via": "exception"}],
        "stopped_reason": "bad return address"})
    out = _json.loads(run(server.h_decode_fault({}))[0].text)
    assert out["fault_location"] is None
    assert "STKOF" in out["backtrace_warning"]


def test_decode_fault_must_carry_source_check_through(monkeypatch):
    """`h_decode_fault` takes only `bt["frames"]`; every other field is dropped.

    Take that line out and the fault scene -- the place people most often reach
    for right after editing and before rebuilding -- carries no stale-source
    warning at all, while the backtrace path still does, so everything looks
    fine.
    """
    import json as _json

    from support import run
    from zephyr_ra_mcp import server

    p = probe_with(STKOF)
    p.halt()
    monkeypatch.setattr(server, "PROBE", p)
    monkeypatch.setattr(server, "_backtrace", lambda *a, **k: {
        "frames": [{"pc": "0x00004D20", "function": "f", "via": "regs"}],
        "stopped_reason": "top of the call chain",
        "source_check": {"verdict": "stale", "checked": 1,
                         "stale": [{"file": "main.c", "newer_by_s": 9.0}],
                         "warning": "…"}})
    out = _json.loads(run(server.h_decode_fault({}))[0].text)
    assert out["source_check"]["verdict"] == "stale"
    assert out["source_check"]["stale"][0]["file"] == "main.c"


# ============================================================
# §8.44 -- the address has to be flagged valid before it means anything
# ============================================================

def test_an_invalid_MMFAR_must_not_become_a_null_deref_verdict():
    """`addr = mmfar or bfar` read the registers whatever the hardware said.

    MMARVALID / BFARVALID are the bits that say the address means something.
    Without consulting them a register that simply reads 0 turned into "the
    accessed address is near 0", i.e. a confident null-dereference verdict
    manufactured out of a value the hardware had already flagged as
    meaningless -- while `faulting_address`, which does check those bits,
    reported None in the very same result. Two halves of one answer
    contradicting each other, with the wrong half the more persuasive.
    """
    d = decode_fault(probe_with(DACCVIOL, mmfar=0))       # MMARVALID clear

    assert d["faulting_address"] is None, "precondition: the address is not valid"
    assert "null" not in d["likely_cause"].lower(), (
        "claimed a null dereference from an address the hardware says is "
        f"meaningless: {d['likely_cause']}")


def test_a_valid_MMFAR_near_zero_still_reports_a_null_deref():
    """The guard must not cost the case it was written for."""
    d = decode_fault(probe_with(DACCVIOL | MMARVALID, mmfar=0))
    assert "null" in d["likely_cause"].lower()
    assert d["faulting_address"] == "0x00000000"
