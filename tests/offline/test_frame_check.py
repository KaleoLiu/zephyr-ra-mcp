"""Is the exception frame one the hardware could have written? (PROJECT_PLAN §8.40)

**The CFSR bit does not answer this**, and that is the whole reason this layer
exists. Measured on one part, one firmware, the same `CFSR = 0x00100000`
(STKOF alone): a recursive overflow left the frame intact and unwound 16
correct levels, while an overflow through 16 distinct 512-byte frames left
bytes that could not be walked at all. Any rule written around the bit gets one
of those two wrong.

These tests replay **every recorded scene**, and they do it against
`check_exception_frame` directly rather than through `unwind()`. That is
deliberate: the check is a pure function of the four recorded values, so a
scene recorded on a board whose ELF is not on this machine is still pinned
here. Routing it through the unwinder instead would make the counter-examples
skip on every machine but one -- coverage lost silently, which is the failure
this repository keeps coming back to.
"""

import json

import pytest

from support import fixture_files
from zephyr_ra_mcp.unwind import check_exception_frame, is_exc_return


def _frame(fx):
    """The stacked frame the unwinder would have read, from the recording."""
    regs = {k: v & 0xFFFFFFFF for k, v in fx["regs"].items()}
    mem = {int(k, 16): v & 0xFFFFFFFF for k, v in fx["mem"].items()}
    lr = regs.get("LR", 0)
    if not is_exc_return(lr):
        return None
    sp = regs.get("PSP") if lr & 0x4 else regs.get("MSP")
    if sp is None or sp + 28 not in mem:
        return None
    return lr, sp, mem[sp + 24], mem[sp + 28]


def _scenes():
    for name in ("unwind_stack_overflow", "unwind_stack_overflow_deep",
                 "unwind_null_deref", "unwind_idle"):
        for p in fixture_files(name):
            yield p, json.loads(p.read_text(encoding="utf-8"))


# ---------------------------------------------------------------
# The counter-examples, which are the whole argument
#
# Ground truth, read out of each recording by hand (§8.40). **A stack overflow
# is not automatically a broken frame** -- that is precisely the finding, and
# the first version of this test got it wrong by assuming otherwise. Two of the
# three recorded overflows are garbage and one is intact, and all three carry
# the same "stacking failed" bit.
# ---------------------------------------------------------------

_IMPOSSIBLE = {
    # Armv7-M MSTKERR. No fill at all -- stale live data, with a RAM address
    # (0x1FFE53EC) sitting in the xPSR slot. The unwinder turns this into
    # `tcp_recv @ tcp.c:541`: real function, real file, real line, invented.
    # This is the scene a fill-pattern check would wave through.
    "unwind_stack_overflow.target_a.json": True,
    # Armv8-M STKOF, overflow through 16 distinct 512-byte frames. Landed on
    # INIT_STACKS fill; the next level could not be named at all.
    "unwind_stack_overflow_deep.target_c.json": True,
    # Armv8-M STKOF, **same CFSR as the one above**, recursive overflow. The
    # frame survived and the unwinder walked 16 correct levels off it. If this
    # ever starts being ruled out, the check has become "reject on the bit",
    # which is the rule this whole section exists to disprove.
    "unwind_stack_overflow.target_c.json": False,
    "unwind_null_deref.target_a.json": False,
    "unwind_null_deref.target_c.json": False,
}


def test_each_recorded_scene_gets_the_verdict_it_was_measured_to_deserve():
    judged = 0
    for p, fx in _scenes():
        want = _IMPOSSIBLE.get(p.name)
        if want is None:
            continue        # a scene recorded since; add it to the table above
        fr = _frame(fx)
        if fr is None:
            continue        # the unwinder never read that frame; nothing to judge
        verdict = check_exception_frame(*fr)
        assert verdict["impossible"] is want, (
            f"{p.name}: measured verdict is impossible={want}, got "
            f"{verdict['impossible']} -- {verdict}")
        if want:
            assert verdict["failed"], "ruled out with no reason given"
            for f in verdict["failed"]:
                assert f["check"] in verdict["checks"]
                assert f["detail"], "a failed check must say what was wrong"
        judged += 1
    assert judged >= 2, "too few scenes on disk to be pinning anything"


def test_two_overflows_with_the_same_bit_get_opposite_verdicts():
    """The single most important property here, and the reason the check exists.

    `unwind_stack_overflow.target_c` and `unwind_stack_overflow_deep.target_c`
    were recorded on one part, one firmware, with **the same CFSR**
    (`0x00100000`, STKOF alone). One frame is genuine and one is not. Any rule
    derived from the CFSR bit gives them the same answer and is therefore wrong
    about one of them. If this test ever fails because both now agree, the
    check has stopped discriminating and has quietly become the bit again.
    """
    verdicts = {}
    for p, fx in _scenes():
        if not p.name.endswith(".target_c.json") or "overflow" not in p.name:
            continue
        fr = _frame(fx)
        if fr is not None:
            verdicts[p.name] = check_exception_frame(*fr)["impossible"]
    if len(verdicts) < 2:
        pytest.skip(f"need both same-CFSR overflow scenes; have {list(verdicts)}")
    assert set(verdicts.values()) == {True, False}, (
        f"both same-CFSR overflow scenes got the same verdict: {verdicts}. "
        f"The check is no longer telling them apart.")


def test_the_fill_pattern_is_not_what_gives_it_away():
    """Pinning the counter-example to the reasoning, not just to the verdict.

    At least one recorded overflow frame contains **no 0xAA fill at all**. If
    that stops being true the argument in `check_exception_frame`'s docstring
    has quietly lost its evidence, and the cheaper fill check would start to
    look sufficient again.
    """
    seen = []
    for p, fx in _scenes():
        if not _IMPOSSIBLE.get(p.name):
            continue        # only the frames actually ruled out are relevant
        fr = _frame(fx)
        if fr is None:
            continue
        _, _, pc, xpsr = fr
        seen.append(0xAA not in (pc & 0xFF, (pc >> 24) & 0xFF,
                                 xpsr & 0xFF, (xpsr >> 24) & 0xFF))
    if not seen:
        pytest.skip("no overflow scene with a readable frame")
    assert any(seen), (
        "every recorded overflow frame now looks like INIT_STACKS fill. The "
        "scene that carried no fill was the reason for checking architectural "
        "invariants instead of a byte pattern -- re-record it, or the "
        "reasoning has lost its counter-example.")


def test_a_genuine_fault_frame_is_not_rejected():
    """The null-deref scenes are known-good: the unwinder crosses the boundary
    and lands on the function that really faulted. Ruling those out would make
    the check useless -- it would suppress every fault site, not the bad ones.
    """
    scenes = [(p, _frame(fx)) for p, fx in _scenes() if "null_deref" in p.name]
    if not scenes:
        pytest.skip("no null-deref scenes recorded")
    judged = 0
    for p, fr in scenes:
        if fr is None:
            continue
        verdict = check_exception_frame(*fr)
        assert verdict["impossible"] is False, (
            f"{p.name} is a known-good fault scene and was ruled out: "
            f"{verdict['failed']}")
        judged += 1
    assert judged, "no null-deref scene had a readable frame"


def test_a_scene_with_no_exception_boundary_is_not_judged_at_all():
    """The idle scenes are a plain halt: LR is a return address, not an
    EXC_RETURN. There is no frame, and "no frame" must not be reported as
    either verdict."""
    for p, fx in _scenes():
        if "idle" in p.name:
            assert _frame(fx) is None, (
                f"{p.name} is a plain halt and should have no exception frame")


# ---------------------------------------------------------------
# The invariants themselves
# ---------------------------------------------------------------

_THREAD = 0xFFFFFFFD      # Thread mode, PSP, no FP frame
_HANDLER = 0xFFFFFFF1     # Handler mode, MSP
_GOOD_XPSR = 0x01000000   # T set, reserved clear, no exception


def test_a_clean_frame_passes_every_check():
    v = check_exception_frame(_THREAD, 0x20004000, 0x00000674, _GOOD_XPSR)
    assert v["impossible"] is False
    assert v["failed"] == []
    assert v["frame_at"] == "0x20004000"
    assert v["stacked_pc"] == "0x00000674"


_INVSTATE = 1 << 17       # CFSR: "invalid state -- usually the Thumb bit is clear"
_OTHER_FAULT = 1 << 1     # CFSR: DACCVIOL, i.e. any cause that is not INVSTATE


def test_thumb_state_is_only_impossible_when_the_cause_says_it_is():
    """T=0 is normally impossible -- Cortex-M has no ARM state -- but **INVSTATE
    is a real exception to that**, and it cost a hardware regression to learn.

    An INVSTATE fault *is* "the Thumb bit was clear": the frame legitimately
    carries T=0. The first version of this check called T=0 impossible outright
    and `crash undef` on real hardware immediately lost a `fault_location` it
    had always reported correctly. The offline suite was fully green at the
    time, because no recorded scene is an INVSTATE fault -- the fixtures cover
    overflows and null derefs.
    """
    bad_t = _GOOD_XPSR & ~(1 << 24)

    ruled_out = check_exception_frame(_THREAD, 0x20004000, 0x674, bad_t,
                                      cfsr=_OTHER_FAULT)
    assert ruled_out["impossible"] is True
    assert [f["check"] for f in ruled_out["failed"]] == ["thumb_state"]
    assert "ARM state" in ruled_out["failed"][0]["detail"]

    invstate = check_exception_frame(_THREAD, 0x20004000, 0x674, bad_t,
                                     cfsr=_INVSTATE)
    assert invstate["impossible"] is False, (
        "an INVSTATE frame legitimately has T=0; ruling it out throws away a "
        "fault location that was correct")
    assert [c["check"] for c in invstate["not_applicable"]] == ["thumb_state"]


def test_without_a_cfsr_the_thumb_check_is_declined_rather_than_passed():
    """"I cannot tell" must not be spent as evidence.

    A plain `backtrace` has no fault to reason about, so it passes no CFSR --
    and then this check cannot distinguish an INVSTATE frame from a broken one.
    It reports itself as not applicable. Folding that into a silent pass would
    make the absence of a check look like the presence of one, which is the
    same collapse `rtt_pending()` returning None and `source_check`'s
    `unknown` both exist to prevent.
    """
    v = check_exception_frame(_THREAD, 0x20004000, 0x674,
                              _GOOD_XPSR & ~(1 << 24))
    assert v["impossible"] is False
    assert [c["check"] for c in v["not_applicable"]] == ["thumb_state"]
    assert "cannot be ruled out" in v["not_applicable"][0]["detail"]


def test_the_recorded_scenes_are_ruled_out_without_the_thumb_check_at_all():
    """The T-bit was never what caught the recorded frames, and this pins that.

    Both rejected scenes fail on the reserved bits and on the exception number,
    with no CFSR supplied at all -- so conditioning the T-bit check away costs
    exactly nothing on the evidence we hold. If that stops being true, the
    conditioning above has become load-bearing and deserves re-examining.
    """
    judged = 0
    for p, fx in _scenes():
        if not _IMPOSSIBLE.get(p.name):
            continue
        fr = _frame(fx)
        if fr is None:
            continue
        v = check_exception_frame(*fr)          # cfsr deliberately omitted
        assert v["impossible"] is True, f"{p.name} now survives without the T-bit check"
        assert "thumb_state" not in {f["check"] for f in v["failed"]}
        judged += 1
    assert judged, "no rejected scene available to check"


def test_reserved_bits_alone_catch_a_frame_whose_T_bit_happens_to_be_set():
    """This is not hypothetical. A recorded Armv7-M scene has xPSR
    `0x1FFE53EC` -- a RAM address that happens to carry T=1. The T-bit check
    passes it; the reserved bits and the exception number do not. **One
    invariant is not enough**, which is why all of them are checked.
    """
    v = check_exception_frame(_THREAD, 0x1FFEA8B8, 0x000018C0, 0x1FFE53EC)
    assert (0x1FFE53EC >> 24) & 1, "the premise: this value does have T set"
    assert v["impossible"] is True
    got = {f["check"] for f in v["failed"]}
    assert got == {"reserved_bits", "exception_number"}, got


def test_the_exception_number_must_agree_with_EXC_RETURN_both_ways():
    thread_claiming_an_exception = check_exception_frame(
        _THREAD, 0x20004000, 0x674, _GOOD_XPSR | 0x1EC)
    assert [f["check"] for f in thread_claiming_an_exception["failed"]] \
        == ["exception_number"]

    handler_claiming_none = check_exception_frame(
        _HANDLER, 0x20004000, 0x674, _GOOD_XPSR)
    assert [f["check"] for f in handler_claiming_none["failed"]] \
        == ["exception_number"]

    handler_naming_one = check_exception_frame(
        _HANDLER, 0x20004000, 0x674, _GOOD_XPSR | 3)
    assert handler_naming_one["impossible"] is False


def test_an_odd_stacked_pc_cannot_have_come_from_exception_entry():
    v = check_exception_frame(_THREAD, 0x20004000, 0x675, _GOOD_XPSR)
    assert [f["check"] for f in v["failed"]] == ["pc_alignment"]


def test_bit_zero_of_the_stacked_pc_does_not_discriminate_on_its_own():
    """Measured: the fill-derived PC `0xAAAAAA02` is **even**, so it passes the
    alignment check. Recording this keeps anyone from reaching for that check
    alone next time."""
    v = check_exception_frame(_THREAD, 0x200044C8, 0xAAAAAA02, _GOOD_XPSR)
    assert "pc_alignment" not in {f["check"] for f in v["failed"]}


def test_passing_is_reported_as_not_impossible_never_as_trustworthy():
    """The key is deliberately named `impossible`, not `trustworthy`.

    With CONFIG_INIT_STACKS off, an overflow runs into stale data rather than
    fill -- and stale data left by an earlier genuine exception frame satisfies
    every check here while describing a moment that has nothing to do with this
    fault. The checks rule frames out; they never rule one in, and the key name
    is what stops a caller from reading a pass as a guarantee.
    """
    v = check_exception_frame(_THREAD, 0x20004000, 0x674, _GOOD_XPSR)
    assert "trustworthy" not in v
    assert v["impossible"] is False


def test_a_cfsr_of_zero_is_not_evidence_that_it_was_not_INVSTATE():
    """§8.44: 0 means "I cannot tell", and must not be spent as evidence.

    Zephyr's handler clears CFSR write-1-to-clear, so any read not taken at
    the fault itself comes back 0. Treating that as a known-and-not-INVSTATE
    cause puts the §8.40a regression straight back: a genuine INVSTATE frame,
    whose T=0 is architecturally correct, gets declared impossible and loses
    its fault_location.
    """
    thumb_clear = dict(exc_return=0xFFFFFFFD, sp=0x20001000,
                       pc=0x00001234, xpsr=0x00000000)

    for cfsr, why in ((None, "not supplied"), (0, "cleared by the handler")):
        out = check_exception_frame(cfsr=cfsr, **thumb_clear)
        declined = [s["check"] for s in out["not_applicable"]]
        assert "thumb_state" in declined, \
            f"with CFSR {why} the T-bit rule must not be applied: {out}"
        assert not any(f["check"] == "thumb_state" for f in out["failed"])

    # And a CFSR that really does name another cause still rules it out --
    # the check must not become inert.
    known_other = check_exception_frame(cfsr=1 << 1, **thumb_clear)   # DACCVIOL
    assert any(f["check"] == "thumb_state" for f in known_other["failed"]), \
        "a known non-INVSTATE cause must still make T=0 impossible"
    assert known_other["impossible"]
