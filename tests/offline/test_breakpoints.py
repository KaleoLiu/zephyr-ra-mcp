"""Breakpoint / watchpoint bookkeeping, and the probe calls behind it.

**These two tools were once covered by the hardware tests alone** (measured
2026-08-27: 9 of the 31 tools were in that state). And each of them has a
silent failure mode already on record:

- `bp_clear` used to delete the `SESSION.breakpoints` record without ever
  telling the probe to clear it -- the quota looks freed while the CPU still
  stops in the same place (§8, Phase D).
- `wp_set` while the CPU is running hands back a handle and reports success
  while `DWT_FUNCTION` stays 0, so the watchpoint never bites (§8.13).

Neither needs a board to verify: what has to be checked is "was the probe
really called" and "which situations must be refused". An 8-minute hardware
round should not be the only gatekeeper for that.
"""

import json

import pytest

from support import SPECIMEN_ELF as ELF_PATH, run
from zephyr_ra_mcp import server
from zephyr_ra_mcp.probe import MockProbe


class BookkeepingProbe(MockProbe):
    """Records every bp/wp set and clear, so the test can see whether the probe
    was actually called at all."""

    def __init__(self, halted=True):
        super().__init__()
        self._halted = halted
        self.set_calls = []
        self.clear_calls = []
        self.max_breakpoints = 6
        self.max_watchpoints = 4

    def is_halted(self):
        return self._halted

    def bp_set(self, addr):
        h = super().bp_set(addr)
        self.set_calls.append(("bp", addr, h))
        return h

    def bp_clear(self, handle):
        self.clear_calls.append(("bp", handle))
        super().bp_clear(handle)

    def wp_set(self, addr, access="w"):
        h = super().wp_set(addr, access)
        self.set_calls.append(("wp", addr, access, h))
        return h

    def wp_clear(self, handle):
        self.clear_calls.append(("wp", handle))
        super().wp_clear(handle)


@pytest.fixture
def probe(monkeypatch):
    if not ELF_PATH.exists():
        pytest.skip(f"{ELF_PATH} not found")
    from zephyr_ra_mcp.elf import ElfInfo
    p = BookkeepingProbe()
    monkeypatch.setattr(server, "PROBE", p)
    monkeypatch.setattr(server, "ELF", ElfInfo(ELF_PATH))
    monkeypatch.setattr(server.SESSION, "connected", True)
    monkeypatch.setattr(server.SESSION, "breakpoints", [])
    monkeypatch.setattr(server.SESSION, "stage", 7)
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})
    return p


def _call(name, **a):
    return json.loads(run(server.call_tool(name, a))[0].text)


# ---------- bp_clear has to actually call the probe ----------

def test_bp_clear_really_calls_the_probe_instead_of_only_deleting_the_record(probe):
    d = _call("bp_set", location="main")
    assert "error" not in d, d
    handle = d["handle"]
    c = _call("bp_clear", id=d["id"])
    assert "error" not in c, c
    assert ("bp", handle) in probe.clear_calls, (
        "delete only the SESSION record and the quota looks freed while the CPU "
        "still stops in the same place")
    assert server.SESSION.breakpoints == []


def test_bp_clear_without_an_id_clears_every_one(probe):
    _call("bp_set", location="main")
    _call("bp_set", location="z_arm_fatal_error")
    _call("bp_clear")
    assert len(probe.clear_calls) == 2
    assert server.SESSION.breakpoints == []


def test_a_watchpoint_must_be_cleared_with_wp_clear(probe):
    """Get the kind wrong and bp_clear gets handed a DWT handle -- the probe
    raises nothing, and the watchpoint stays there holding a slot."""
    d = _call("wp_set", symbol="SystemCoreClock")
    assert "error" not in d, d
    _call("bp_clear", id=d["id"])
    assert probe.clear_calls == [("wp", d["handle"])]


def test_a_failed_probe_clear_must_be_said_out_loud_not_swallowed(probe, monkeypatch):
    d = _call("bp_set", location="main")

    def boom(handle):
        raise RuntimeError("simulated probe refusal")

    monkeypatch.setattr(probe, "bp_clear", boom)
    c = _call("bp_clear", id=d["id"])
    assert c["probe_errors"], (
        "reporting success on something that did not clear is exactly the quota "
        "coming apart from the real state")
    assert "simulated probe refusal" in c["probe_errors"][0]

    # §8.44: the record has to survive too. Deleting it throws away `handle`,
    # which is the only way to retry, and makes the quota count the slot free
    # while the CPU still stops at that address -- the same "the record says
    # done, the hardware disagrees" shape this whole file is about.
    assert d["id"] not in c["cleared"],         "a breakpoint that did not clear must not be listed as cleared"
    assert c["still_set"] == [d["id"]]
    assert [b.id for b in server.SESSION.breakpoints] == [d["id"]],         "the record was dropped, so bp_clear can never be retried"
    assert c["remaining_slots"] == probe.max_breakpoints - 1,         "the quota must still count it, because the target still has it"
    assert "still armed" in c["warning"]


def test_clearing_an_id_that_does_not_exist_is_refused_and_lists_the_real_ones(probe):
    _call("bp_set", location="main")
    c = _call("bp_clear", id=999)
    assert "error" in c
    assert c["current"], "when nothing is found, attach the candidates -- do not just say not found"


# ---------- the two preconditions of wp_set ----------

def test_setting_a_watchpoint_while_running_must_be_refused(probe):
    """J-Link only programs the DWT at the instant of the resume. Set one while
    running and you get a handle and a success report while DWT_FUNCTION stays
    0 -- it never bites, with no symptom whatsoever."""
    probe._halted = False
    d = _call("wp_set", symbol="SystemCoreClock")
    assert "error" in d
    assert "Halt first" in d["hint"]
    assert probe.set_calls == [], "if it is refused, the probe must not have been called already"


def test_an_exhausted_watchpoint_quota_must_be_refused(probe):
    for i in range(probe.max_watchpoints):
        d = _call("wp_set", symbol="SystemCoreClock")
        assert "error" not in d, d
    d = _call("wp_set", symbol="SystemCoreClock")
    assert "error" in d and "quota is exhausted" in d["error"]
    # Count only the wps -- MockProbe.wp_set calls bp_set internally, so every
    # watchpoint leaves two entries in set_calls.
    assert sum(1 for c in probe.set_calls if c[0] == "wp") == probe.max_watchpoints


def test_the_breakpoint_quota_is_the_number_the_probe_reported(probe):
    """This was once hardcoded to 8, while a Cortex-M4's FPB has only 6
    instruction comparators."""
    for _ in range(probe.max_breakpoints):
        assert "error" not in _call("bp_set", location="main")
    d = _call("bp_set", location="main")
    assert "error" in d
    assert str(probe.max_breakpoints) in d["error"]


def test_the_bp_and_wp_quotas_are_counted_separately(probe):
    """Share one counter and filling all 4 watchpoints reports the breakpoints
    gone too."""
    for _ in range(probe.max_watchpoints):
        _call("wp_set", symbol="SystemCoreClock")
    d = _call("bp_set", location="main")
    assert "error" not in d, "running out of watchpoints must not touch the breakpoint quota"


def test_the_thumb_bit_of_a_symbol_address_must_be_masked_off(probe):
    """Bit 0 of a function symbol is the Thumb flag, not part of the address --
    hand it straight over and the breakpoint lands on an odd address."""
    d = _call("bp_set", location="main")
    assert int(d["addr"], 16) % 2 == 0
    assert probe.set_calls[0][1] % 2 == 0
