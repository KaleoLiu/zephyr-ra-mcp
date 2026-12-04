"""Stage verifiers (D3 + Phase E). Needs a board attached.

Three principles to keep: return self-verifiable evidence, not a boolean; a
verifier fails for exactly one reason; refuse rather than guess. The failure
paths matter as much as the success paths -- a verifier that wrongly lets
you through is worse than no verifier at all.
"""

import pytest

from support import call, expect, reset_and_climb, run
from zephyr_ra_mcp import server, stages

pytestmark = pytest.mark.hw


def test_connect_reports_the_probe_it_actually_used(hw_connect):
    assert hw_connect["core"] == expect("core")
    assert hw_connect["probe_serial"], "it must always say which probe was used"
    assert hw_connect["vector_catch"]["armed"], \
        "armed by default, or the CFSR gets cleared"


def test_the_quota_is_asked_of_the_hardware_not_hardcoded(hw_connect):
    res = hw_connect["debug_resources"]
    # Measured 6 on the M4 part and 8 on both M33 parts -- which is the
    # whole point of asking FP_CTRL instead of keeping a lookup table.
    assert res["breakpoints"] == expect("breakpoints")
    assert res["watchpoints"] == expect("watchpoints")


def test_the_rtt_buffers_are_detected_from_dot_config(hw_connect):
    assert hw_connect["buffers_detected"]
    assert hw_connect["log_buffer"] != hw_connect["shell_buffer"]


def test_stages_0_through_5_pass_in_order():
    reset_and_climb(0)
    for sid in range(6):
        d = call("stage_verify", stage_id=sid)
        assert d["passed"], f"stage {sid} failed: {d['evidence']}"
        assert d["evidence"], "a verifier returns evidence, not just true"
        assert not isinstance(d["evidence"], bool)
    assert server.SESSION.stage == 6


def test_the_tool_count_grows_with_the_stage():
    reset_and_climb(0)
    before = len(stages.available_tools(server.SESSION.stage,
                                        server.SESSION.stage_overrides))
    reset_and_climb(6)
    after = len(stages.available_tools(server.SESSION.stage,
                                       server.SESSION.stage_overrides))
    assert after > before


def test_the_evidence_carries_the_actual_value():
    reset_and_climb(0)
    call("stage_verify", stage_id=0)
    call("stage_verify", stage_id=1)
    d = call("stage_verify", stage_id=2)
    clk = expect("sysclock")
    assert f"{clk:,}" in d["evidence"] or str(clk) in d["evidence"]


def test_the_gpio_verifier_names_the_pin_that_actually_toggles():
    """The result once the byte-access bug was fixed.

    Which pin it is comes from the board profile: measured pin 3 on one part
    (led1 on ioport4) and bit 6 on another. The invariant under test is that the
    verifier reports **the pin that actually moved**, not that the number is 3.
    """
    pin = expect("led_pin")
    reset_and_climb(5)
    d = call("stage_verify", stage_id=5)
    assert d["passed"]
    assert f"[{pin}]" in d["evidence"], \
        f"should be bit {pin}, actually: {d['evidence']}"


# ---------- Failure paths: does it ever wrongly let you through ----------

def test_a_wrong_expected_clock_is_refused():
    reset_and_climb(3)
    d = call("stage_verify", stage_id=2, params={"expect": 48000000})
    assert not d["passed"]
    assert "48,000,000" in d["evidence"] or "48000000" in d["evidence"]


def test_a_wrong_shell_command_is_refused():
    reset_and_climb(5)
    d = call("stage_verify", stage_id=4,
             params={"cmd": "kernel threads", "expect": "Zephyr version"})
    assert not d["passed"]
    assert "answered but without" in d["evidence"]


def test_a_bus_in_module_stop_is_refused():
    """Reading all ones means the module is off, not that a device answered."""
    reset_and_climb(6)
    d = call("stage_verify", stage_id=6, params={"peripheral": "IIC0"})
    assert not d["passed"]
    assert "all ones" in d["evidence"] or "0xFF" in d["evidence"]


def test_a_missing_parameter_is_refused_instead_of_guessed():
    reset_and_climb(6)
    d = call("stage_verify", stage_id=6)
    assert not d["passed"]
    assert "does not guess" in d["evidence"] or "has to be named" in d["evidence"]


def _through_bus():
    """Climb to 6, then establish stage 6 itself the way a user on this board would.

    Stage 7 cannot be verified with stage 6 outstanding -- verifying "an
    external device answers" while "the bus works" is still unestablished
    proves nothing (§8.44). `_v_bus` needs a peripheral named and a board that
    has one wired up, which is exactly the situation `stage_override` exists
    for, so these tests say so out loud rather than skipping the ordering rule.
    """
    reset_and_climb(6)
    d = call("stage_override", stage_key="bus",
             reason="stage 7's verifier is what is under test here; no bus "
                    "peripheral is wired up on this board")
    assert "error" not in d, d


def test_stage_7_refuses_without_a_question_instead_of_picking_one():
    """The same shape as `_v_bus`: it does not guess, but that is not the same
    as being unable to verify.

    If the tool picked a register for the caller, "a value was read" would get
    taken for "the device responded".
    """
    _through_bus()
    d = call("stage_verify", stage_id=7)
    assert "error" not in d, f"should be a failed verifier, not an exception: {d}"
    assert d["passed"] is False
    for form in ("cmd", "register", "symbol", "address"):
        assert form in d["evidence"], \
            f"all four ways to read have to be spelled out; {form} is missing"


def test_stage_7_really_goes_and_reads_once_it_is_given_a_question():
    """Passing or not has to come with evidence you can check yourself, not a
    boolean."""
    _through_bus()
    d = call("stage_verify", stage_id=7,
             params={"cmd": "kernel version", "expect": "Zephyr version"})
    assert "error" not in d, d
    assert d["passed"] is True
    assert "Zephyr version" in d["evidence"]


def test_stage_8_having_no_automatic_verifier_is_a_design_decision():
    """Application logic gates nothing (stage 8's unlocks is empty), and "run
    this command, the output must contain this string" is already send_shell."""
    # No _through_bus() here on purpose: "stage 8 has no automatic verifier"
    # is a permanent fact about stage 8, so it must be reported whatever the
    # session's stage is -- ahead of the ordering rule (§8.44).
    reset_and_climb(6)
    d = call("stage_verify", stage_id=8)
    assert "error" in d
    assert "has no automatic verifier" in d["error"]


def test_a_mistyped_peripheral_at_the_bus_stage_returns_False_not_an_exception():
    """A verifier's contract is to return self-verifiable evidence, not to raise.

    Measured: the SVD calls it IIC0, not I2C0 -- that kind of typo is very
    common, and an "unexpected error" makes the caller think the tool is
    broken rather than that they mistyped.

    The correct name is board-specific, so it comes from the profile; the
    mistyped one does not have to (`I2C0` is wrong on every RA).
    """
    expect("i2c_peripheral")        # skip unless we know the right name here
    reset_and_climb(6)
    d = call("stage_verify", stage_id=6, params={"peripheral": "I2C0"})
    assert "error" not in d, f"should be a failed verifier, not an exception: {d}"
    assert d["passed"] is False
    assert "candidates" in d["evidence"] or "no peripheral" in d["evidence"]


def test_list_sfr_offers_candidates_on_a_mistyped_name():
    reset_and_climb(6)
    d = call("list_sfr", peripheral="I2C0")
    assert "error" in d
    assert "candidates" in d["error"]


def test_list_sfr_returns_a_count_when_it_works():
    reset_and_climb(6)
    d = call("list_sfr", peripheral="PORT4")
    assert d["count"] > 0
    assert any("PODR" in r for r in d["registers"])
