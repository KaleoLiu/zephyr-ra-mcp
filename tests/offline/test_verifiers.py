"""The stage verifiers themselves (`STAGE_VERIFIERS`).

**This file exists because of two bugs that only ever showed up on hardware
(2026-08-27).** The verifiers had not one line of offline test -- the only place
that ran them was `tests/hw/`, at a cost of 8 minutes plus a board. So the
stage 3 verifier that "points you at 'the target hung' one time in three" lived
on for a long while, and it only got dug up while chasing a failure that looked
entirely unrelated (`send_shell is not available at stage 3`).

Three principles are checked here: return self-verifiable evidence rather than a
boolean; a verifier fails for one reason only; a verifier must not raise.
"""

import json

import pytest

from support import run
from zephyr_ra_mcp import server


class _FakeProbe:
    def __init__(self, halted=False):
        self._halted = halted

    def is_halted(self):
        return self._halted


@pytest.fixture
def live_probe(monkeypatch):
    p = _FakeProbe()
    monkeypatch.setattr(server, "PROBE", p)
    monkeypatch.setattr(server.SESSION, "connected", True)
    return p


def _feed_log(monkeypatch, batches):
    """Make h_read_log return each batch in turn (empty once they run out)."""
    seq = list(batches)

    async def fake(a):
        lines = seq.pop(0) if seq else []
        return [server.TextContent(type="text",
                                   text=json.dumps({"lines": lines}))]

    monkeypatch.setattr(server, "h_read_log", fake)


_T = "[00:00:{:02d}.000,000] <inf> main: tick {}"


# ---------- stage 3: log ----------

def test_an_empty_first_read_must_still_be_able_to_pass(live_probe, monkeypatch):
    """A cursor some other reader just drained is perfectly normal. The
    original shape was "compare the second read with the first", and when the
    first is empty that comparison is unsound -- measured: it fails every
    time."""
    _feed_log(monkeypatch, [[], [_T.format(1, 1)], [_T.format(2, 2)]])
    passed, evidence, detail = run(server._v_log({"gap_ms": 1}))
    assert passed, evidence
    assert "advanced" in evidence
    assert detail["t_first"] < detail["t_last"]


def test_one_line_per_second_must_still_be_waited_out(live_probe, monkeypatch):
    """The firmware decides its own log rate. Sleep once and conclude, and a
    window that misses the next tick gets judged "the timestamps did not
    advance" -- and that message says "the target may be halted or hung", while
    the board is perfectly fine. Measured 2 wrong out of 6."""
    _feed_log(monkeypatch, [[_T.format(1, 1)], [], [], [_T.format(2, 2)]])
    passed, evidence, _ = run(server._v_log({"gap_ms": 1, "deadline_s": 1.0}))
    assert passed, evidence


def test_the_halt_explanation_must_override_the_other_guesses(monkeypatch):
    """If the target is halted, "no log" and "the timestamps did not advance"
    have the very same cause -- and the advice to check the CONFIG / the buffer
    index all points the wrong way."""
    monkeypatch.setattr(server, "PROBE", _FakeProbe(halted=True))
    monkeypatch.setattr(server.SESSION, "connected", True)
    _feed_log(monkeypatch, [[_T.format(1, 1)]])
    passed, evidence, detail = run(server._v_log({"gap_ms": 1,
                                                  "deadline_s": 0.0}))
    assert not passed
    assert "halted" in evidence and "not a config problem" in evidence
    assert "CONFIG_LOG_BACKEND_RTT" not in evidence
    assert detail["halted"]


def test_no_data_at_all_and_no_timestamps_are_two_different_things(live_probe,
                                                                   monkeypatch):
    _feed_log(monkeypatch, [[]])
    _, e1, _ = run(server._v_log({"gap_ms": 1, "deadline_s": 0.0}))
    assert "nothing at all" in e1

    _feed_log(monkeypatch, [["a line with no timestamp"]])
    _, e2, _ = run(server._v_log({"gap_ms": 1, "deadline_s": 0.0}))
    assert "no Zephyr timestamps" in e2
    assert e1 != e2, ("a verifier fails for one reason only, so the messages "
                      "have to be tellable apart")


def test_do_not_say_the_target_hung_when_timestamps_do_not_advance(live_probe,
                                                                   monkeypatch):
    """Anything reaching this branch is definitely not halted (that got caught
    above), so "it hung" is a guess. That is exactly how the original message
    pointed people the wrong way."""
    _feed_log(monkeypatch, [[_T.format(5, 5)], [_T.format(5, 5)]])
    passed, evidence, _ = run(server._v_log({"gap_ms": 1, "deadline_s": 0.01}))
    assert not passed
    assert "hung" not in evidence
    assert "not halted" in evidence


# ---------- stage 4: shell ----------

def _feed_shell(monkeypatch, responses):
    seq = list(responses)

    async def fake(a):
        r = seq.pop(0) if seq else {"lines": []}
        return [server.TextContent(type="text", text=json.dumps(r))]

    monkeypatch.setattr(server, "h_send_shell", fake)


def test_retry_when_the_first_attempt_gets_no_response(monkeypatch):
    _feed_shell(monkeypatch, [{"lines": []},
                              {"lines": ["Zephyr version 4.4.99"]}])
    passed, evidence, detail = run(server._v_shell({"retry_gap_s": 0}))
    assert passed
    assert detail["attempts_used"] == 2


def test_say_so_when_a_retry_was_needed(monkeypatch):
    """"Passed on the 2nd try" and "passed on the 1st" are different facts.
    Folding them into one sentence washes the intermittency out, and the next
    person to see a sporadic failure will go re-check the config from
    scratch."""
    _feed_shell(monkeypatch, [{"lines": []},
                              {"lines": ["Zephyr version 4.4.99"]}])
    _, evidence, _ = run(server._v_shell({"retry_gap_s": 0}))
    assert "attempt 2" in evidence


def test_passing_on_the_first_try_leaves_no_trace_of_retrying(monkeypatch):
    _feed_shell(monkeypatch, [{"lines": ["Zephyr version 4.4.99"]}])
    _, evidence, detail = run(server._v_shell({"retry_gap_s": 0}))
    assert "attempt" not in evidence
    assert detail["attempts_used"] == 1


def test_do_not_retry_when_there_is_a_response_but_a_wrong_one(monkeypatch):
    """Retrying a definite failure only burns time -- and it makes the evidence
    lie."""
    _feed_shell(monkeypatch, [{"lines": ["unknown command"]},
                              {"lines": ["Zephyr version 4.4.99"]}])
    passed, _, detail = run(server._v_shell({"retry_gap_s": 0}))
    assert not passed
    assert detail["attempts_used"] == 1


def test_use_send_shells_own_wording_when_it_knows_the_reason(monkeypatch):
    """The target being halted, say. Do not layer a guess on top of it, and do
    not retry."""
    _feed_shell(monkeypatch, [{"error": "The target is halted",
                               "hint": "resume first"},
                              {"lines": ["Zephyr version 4.4.99"]}])
    passed, evidence, detail = run(server._v_shell({"retry_gap_s": 0}))
    assert not passed
    assert evidence == "The target is halted"
    assert detail["attempts_used"] == 1


# ---------- the contract ----------

def test_a_verifier_must_not_raise(live_probe, monkeypatch):
    """The contract is to return self-verifiable evidence. A mistyped name is a
    definite "did not pass" plus a definite reason; turning it into an
    "unexpected error" makes the caller think the tool is broken."""
    passed, evidence, _ = run(server.STAGE_VERIFIERS["bus"](
        {"peripheral": "no such peripheral whatsoever"}))
    assert passed is False
    assert evidence


# ============================================================
# stage 7: external devices (added 2026-08-28)
# ============================================================
#
# This stage used to be reachable only through `stage_override`, and what an
# override leaves behind is a sentence -- typing a sentence and actually
# verifying return identically shaped results. The verifier is not here for
# gating (stage 8's unlocks is empty; passing 7 adds not one tool), it is here
# so the record turns from "I say it passed" into evidence you can check
# yourself.
#
# **"Does not guess" is not "cannot verify":** the caller sets the question, the
# tool only executes and compares.


def _v7(**params):
    return run(server.STAGE_VERIFIERS["device"](params))


class _FakeSvd:
    def __init__(self, table):
        self.table = table

    def read(self, probe, name):
        if name not in self.table:
            raise server.SvdError(f"Register {name} not found. Closest "
                                  "candidates: " + ", ".join(sorted(self.table)))
        raw = self.table[name]
        return {"name": name, "raw": raw, "value": f"0x{raw:X}"}


@pytest.fixture
def fake_svd(monkeypatch):
    db = _FakeSvd({"IIC0.ICDRR": 0x68, "IIC0.ICSR2": 0xFF})
    monkeypatch.setattr(server, "SVD", db)
    return db


def test_giving_no_way_to_read_must_spell_out_which_ones_exist(live_probe):
    passed, why, _ = _v7()
    assert not passed
    # All four forms have to be named, or the caller only learns "wrong
    # parameters"
    for form in ("cmd", "register", "symbol", "address"):
        assert form in why
    # And it has to say why the tool will not pick one for you
    assert "the wrong one" in why


def test_giving_two_ways_to_read_at_once_is_refused(live_probe):
    """Two questions, and no telling which one to verify. Picking one is
    guessing."""
    passed, why, detail = _v7(register="IIC0.ICDRR", address="0x40053000",
                              expect="0x68")
    assert not passed
    assert set(detail["given"]) == {"register", "address"}


def test_without_expect_it_is_not_verification(live_probe):
    passed, why, _ = _v7(register="IIC0.ICDRR")
    assert not passed
    assert "expect" in why


def test_report_the_value_that_was_read_when_it_matches(live_probe, fake_svd):
    passed, why, detail = _v7(register="IIC0.ICDRR", expect="0x68")
    assert passed
    assert "0x68" in why            # the evidence has to be checkable itself
    assert detail["actual"] == "0x68"


def test_three_kinds_of_reading_get_three_different_next_steps(live_probe,
                                                               fake_svd,
                                                               monkeypatch):
    """When you can tell them apart, do not list possibilities. All ones
    (module stop), all zeros (nothing driving it), and "read fine but the wrong
    value" (wrong address picked) have entirely different next steps."""
    _, why, detail = _v7(register="IIC0.ICSR2", expect="0x68")   # 0xFF
    assert detail["actual"] == "0xFF"
    assert "0x68" in why and "all ones" in why and "module stop" in why

    monkeypatch.setattr(server, "SVD", _FakeSvd({"X.Y": 0x00}))
    _, why0, _ = _v7(register="X.Y", expect="0x68")
    assert "all zeros" in why0 and "module stop" not in why0

    monkeypatch.setattr(server, "SVD", _FakeSvd({"X.Y": 0x71}))
    _, why1, _ = _v7(register="X.Y", expect="0x68")
    assert "wrong address/register" in why1 and "nothing is driving" not in why1


def test_mask_compares_only_the_named_bits(live_probe, fake_svd):
    # ICSR2 = 0xFF: looking only at bit 3, 0x08 matches; over the whole byte it
    # does not
    assert _v7(register="IIC0.ICSR2", expect="0x08", mask="0x08")[0]
    assert not _v7(register="IIC0.ICSR2", expect="0x08", mask="0xFF")[0]


def test_an_unrecognized_register_is_a_failure_not_an_exception(live_probe,
                                                                fake_svd):
    """A verifier's contract is to return evidence. A mistyped name turning
    into an "unexpected error" makes the caller think the tool is broken -- the
    same reason `_v_bus` catches SvdError itself."""
    passed, why, _ = _v7(register="IIC9.NOPE", expect="0x68")
    assert not passed
    assert "candidates" in why


def test_the_cmd_form_compares_substrings(live_probe, monkeypatch):
    async def fake(a):
        return [server.TextContent(
            type="text", text=json.dumps({"lines": ["0x68"]}))]

    monkeypatch.setattr(server, "h_send_shell", fake)
    assert _v7(cmd="i2c read_byte i2c0 0x68 0x75", expect="0x68")[0]
    assert not _v7(cmd="i2c read_byte i2c0 0x68 0x75", expect="0x71")[0]


def test_cmd_with_no_output_and_cmd_with_wrong_output_are_stated_separately(
        live_probe, monkeypatch):
    """The next steps differ: the former means the command itself does not
    work, the latter means the device answered with the wrong value."""
    async def empty(a):
        return [server.TextContent(type="text", text=json.dumps({"lines": []}))]

    monkeypatch.setattr(server, "h_send_shell", empty)
    passed, why, _ = _v7(cmd="i2c scan i2c0", expect="0x68")
    assert not passed
    assert "no output at all" in why


# ---------- Q3: where a stage came from ----------

def test_overridden_stages_must_not_be_folded_into_the_verified_ones(monkeypatch):
    """`stage` is only a number -- it does not show how many of those steps got
    past on a typed sentence."""
    monkeypatch.setattr(server.SESSION, "stage", 5)
    monkeypatch.setattr(server.SESSION, "stage_passed", [0, 1, 2, 3, 4])
    monkeypatch.setattr(server.SESSION, "stage_overrides",
                        {"log": "confirmed by hand"})
    r = json.loads(run(server.h_status({}))[0].text)["stages"]
    assert r["verified"] == [0, 1, 2, 3, 4]
    assert r["overridden"] == {"log": "confirmed by hand"}
    assert "no_evidence" not in r


def test_a_stage_number_reached_without_grounds_must_be_stated(monkeypatch):
    monkeypatch.setattr(server.SESSION, "stage", 5)
    monkeypatch.setattr(server.SESSION, "stage_passed", [0, 1])
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})
    r = json.loads(run(server.h_status({}))[0].text)["stages"]
    assert r["no_evidence"] == [2, 3, 4]
    assert r["overridden"] is None
