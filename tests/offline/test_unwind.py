"""DWARF backtrace (D8): replayed offline from fixtures recorded at a real scene.

The fixtures were produced by wrapping unwind in a recording read_u32, so they
hold only the addresses it actually read -- which makes "the replay read an
address the fixture does not have" a regression signal in itself: unwind's
behaviour changed.
"""

import pytest

from support import load_fixture
from zephyr_ra_mcp.unwind import DebugInfo, is_exc_return


class Replay:
    """Serve memory from the fixture. An address that was never recorded gets noted -- never silently answered with None."""

    def __init__(self, mem: dict[str, int]) -> None:
        self.mem = {int(k, 16): v for k, v in mem.items()}
        self.misses: list[int] = []

    def __call__(self, addr: int) -> int:
        if addr not in self.mem:
            self.misses.append(addr)
            raise KeyError(f"fixture has no 0x{addr:08X}")
        return self.mem[addr]


def replay(elf, name):
    fx = load_fixture(name, elf.build_id)
    r = Replay(fx["mem"])
    res = DebugInfo(elf).unwind(fx["regs"], r, 32)
    return fx, res, r


def _sig(frames):
    return [(f["function"], f["file"], f["line"], f["via"]) for f in frames]


def _stable(frames):
    """The part of a frame that the §8.44 lookup fix did not move."""
    return [(f["pc"], f["function"], f["via"]) for f in frames]


def assert_matches_fixture(res, fx):
    """Compare against the recorded expectation, honouring a stale marker.

    A fixture recorded before the §8.44 `pc - 1` fix has correct `regs`/`mem`
    -- those are the hardware recording -- but its derived `expected_frames`
    carry the pre-fix file and line. Comparing them produces
    `('idle', 'kernel.h', 7141) != ('idle', 'idle.c', 30)`: a real file and a
    real line on both sides, which reads as the unwinder being broken when the
    fact is that the expectation is out of date. That is precisely the
    wrong-direction message this project refuses to ship.

    So a marked fixture still checks everything the fix did not touch -- pc,
    function, via, frame count -- and says plainly what to do about the rest.
    """
    frames = res["frames"]
    stale = fx.get("expected_frames_stale")
    if not stale:
        assert _sig(frames) == _sig(fx["expected_frames"])
        return
    assert _stable(frames) == _stable(fx["expected_frames"]), (
        "this fixture is marked as having stale file/line expectations, but pc, "
        "function or via disagree too -- that is a real regression, not staleness. "
        + stale)
    import warnings
    warnings.warn(UserWarning(
        "file/line not compared for this fixture: " + stale))


def test_a_pure_CFI_chain(elf):
    """Halted while idle: three levels, all of them from CFI."""
    fx, res, r = replay(elf, "unwind_idle")
    assert r.misses == [], f"read addresses the fixture never recorded: {r.misses}"
    assert_matches_fixture(res, fx)
    assert [f["via"] for f in res["frames"]] == ["regs", "cfi", "cfi"]


def test_crossing_the_exception_boundary_shows_the_line_that_faulted(elf):
    """The core value: at a fault scene you must see cmd_crash_null, not just the handler."""
    fx, res, r = replay(elf, "unwind_null_deref")
    assert r.misses == [], f"read addresses the fixture never recorded: {r.misses}"
    frames = res["frames"]
    assert_matches_fixture(res, fx)

    # frame 0 is the exception entry written in assembly -- meaningless to the user
    assert frames[0]["aliases"] and len(frames[0]["aliases"]) > 1

    # What actually faulted is the first level past the exception boundary
    exc = next(f for f in frames if f["via"] == "exception")
    assert exc["function"] == "cmd_crash_null"
    assert exc["file"] == "main.c"

    # And from there CFI must still walk all the way back to the thread entry point
    assert frames[-1]["function"] == "z_thread_entry"
    assert sum(1 for f in frames if f["via"] == "cfi") >= 4


def test_a_return_address_is_looked_up_at_the_call_not_after_it(elf):
    """§8.44: `pc - 1` governs the symbol and line lookup, not only the CFI row.

    A return address points at the instruction *after* the call. Looking it up
    directly lands on the next line-table row -- measured on the recorded idle
    scene, that reported `idle` as sitting in `idle.c:30` when the call it is
    stopped in is `kernel.h:7141`, and `z_thread_entry` as `kernel.h:918` when
    that function is defined in `thread_entry.c`. Every one of those is a real
    file and a real line, which is what makes it dangerous.

    This asserts the rule against the ELF's own line table rather than against
    a recorded expectation, and it also asserts that the scene *discriminates*
    -- if `pc` and `pc - 1` gave the same answer here the test would pass
    while pinning nothing.
    """
    from zephyr_ra_mcp.unwind import DebugInfo

    di = DebugInfo(elf)
    fx, res, _ = replay(elf, "unwind_idle")

    discriminating = 0
    for f in res["frames"]:
        pc = int(f["pc"], 16)
        at_pc = di.source_of(pc)
        at_call = di.source_of(pc - 1)
        got = (f["file"], f["line"])

        if f["via"] == "cfi":
            assert got == at_call, (
                f"{f['function']} @ {f['pc']} is a return address, so it must be "
                f"described at pc-1 {at_call}, not at pc {at_pc}")
            if at_pc != at_call:
                discriminating += 1
        else:
            # Frame 0 came straight from the registers and an exception frame's
            # stacked PC is the interrupted instruction itself. Both are exact;
            # decrementing them walks back onto the previous line.
            assert got == at_pc, (
                f"{f['function']} @ {f['pc']} is an exact PC ({f['via']}), so it "
                f"must be described at pc {at_pc}, not at pc-1 {at_call}")

    assert discriminating, (
        "no frame in this scene distinguishes pc from pc-1, so this test would "
        "pass with the rule removed -- re-record it against a scene that does")


def test_MSTKERR_does_not_invent_a_call_chain(elf):
    """Stacking failed at that very moment -- stop and say so, do not produce a plausible-looking next level.

    What is in the frame when hardware stacking fails depends on where the
    broken SP landed -- measured: garbage addresses (0xAAAAAAAA) and also a
    solid field of 0. So there are several endings:

      - the exception frame reads back but the PC is garbage -> do not force it into some function
      - the return address in the frame is 0 -> say "top of the call chain" and stop
      - the frame cannot be read at all -> say so and stop

    All of them are legitimate, so what this checks is the invariant they
    share: **no level past the exception boundary was invented**, and the
    reason for stopping is always stated. Pinning the test to one particular
    ending makes it fail spuriously on the next firmware (measured: happened
    twice).

**The rule is not "no CFI past the boundary".** That was written for
    MSTKERR and is false on Armv8-M: measured on an M33 part, `crash stack`
    (recursive, 128-byte frames) gives STKOF with a perfectly walkable chain,
    while `crash deep` (16 distinct 512-byte frames) gives **the same CFSR**
    and an exception frame holding `0xAAAAAA02` -- Zephyr's INIT_STACKS fill.
    Same chip, same firmware, same bit; one shape walks and one does not.

    So what is asserted here is the invariant that holds across all three
    recordings: **the unwinder never invents a level.** A frame whose PC
    resolves to no known function must be the last one, and the reason for
    stopping must name it.
    """
    fx, res, r = replay(elf, "unwind_stack_overflow")
    frames = res["frames"]
    assert res["stopped_reason"], "going no further always has to state why"

    unresolved = [i for i, f in enumerate(frames) if f.get("function") is None]
    for i in unresolved:
        assert i == len(frames) - 1, (
            f"frame {i} resolves to no function yet the walk continued: "
            f"{frames[i]} then {frames[i + 1]}")
        pc = frames[i]["pc"].lower().lstrip("0x").lstrip("0")
        assert pc in res["stopped_reason"].lower().replace("0x", ""), (
            f"stopped at an unresolvable {frames[i]['pc']} without naming it: "
            f"{res['stopped_reason']}")

    # **Do not check that "the garbage address resolves to no function".** Where
    # a garbage value lands is luck: earlier fixtures had 0x6B034ECE /
    # 0x857C614E (inside no function at all), and after a firmware change one
    # happened to land in tcp_recv, so the test failed spuriously. And reporting
    # "this address is inside tcp_recv" is a fact, not an invention.
    #
    # The real invariant is the one below: whatever the frame resolves to,
    # MSTKERR never reports a location.
    from zephyr_ra_mcp.server import _fault_location
    assert _fault_location(frames, trust_exception=False) is None,         "with MSTKERR, wherever the unwinder got to, fault_location must not be reported"


def test_MSTKERR_reports_no_location_even_when_the_exception_frame_resolves_to_a_function():
    """Pin that invariant down on its own, without depending on the fixture's luck.

    The failure mode measured: the garbage PC in the exception frame happened
    to land inside a real function, so `fault_location` reported a position
    that is **syntactically correct and completely meaningless** -- and the
    caller takes it for the place things went wrong. When we cannot cross the
    exception boundary we know less, not more.
    """
    from zephyr_ra_mcp.server import _fault_location
    frames = [
        {"via": "regs", "function": "z_arm_bus_fault", "pc": "0x000074A8",
         "file": "fault_s.S", "line": 80},
        {"via": "exception", "function": "tcp_recv", "pc": "0x0001C0DE",
         "file": "tcp.c", "line": 123},
    ]
    assert _fault_location(frames, trust_exception=False) is None
    # Control: when it is trustworthy it must be reported, or this test checks nothing
    assert _fault_location(frames, trust_exception=True) is not None


def test_going_no_further_must_state_the_reason(elf):
    for name in ("unwind_idle", "unwind_null_deref"):
        _, res, _ = replay(elf, name)
        assert res["stopped_reason"]
        assert res["frame_count"] == len(res["frames"])


def test_max_frames_is_honoured(elf):
    fx = load_fixture("unwind_null_deref", elf.build_id)
    res = DebugInfo(elf).unwind(fx["regs"], Replay(fx["mem"]), 2)
    assert len(res["frames"]) == 2


def test_the_same_STKOF_can_be_unwalkable(elf):
    """The counter-example that keeps the `fault_location = None` guard.

    Recorded on an M33 part: `crash deep` overflows through 16 distinct 512-byte
    frames and reports **the same `CFSR = 0x00100000`** (STKOF alone) as the
    recursive overflow -- but its exception frame holds `0xAAAAAA02`, Zephyr's
    INIT_STACKS fill, and the walk stops after two frames.

    Same chip, same firmware, same bit, opposite outcome. So STKOF says nothing
    about whether the exception frame can be trusted, and the first
    measurement -- a chain that looked entirely right -- was exactly the wrong
    thing to generalise from.
    """
    fx = load_fixture("unwind_stack_overflow_deep", elf.build_id)
    res = DebugInfo(elf).unwind(fx["regs"], Replay(fx["mem"]), 32)
    frames = res["frames"]
    assert res["stopped_reason"]
    assert frames[-1].get("function") is None, \
        f"this scene's whole point is an unresolvable frame: {frames}"
    assert len(frames) <= 3, \
        f"nothing may be invented past the garbage frame: {frames}"


def test_a_missing_PC_must_be_refused_explicitly(elf):
    from zephyr_ra_mcp.elf import ElfError
    with pytest.raises(ElfError) as e:
        DebugInfo(elf).unwind({"SP": 0x20000000}, lambda a: 0)
    assert "PC" in str(e.value)


@pytest.mark.parametrize("v,expected", [
    (0xFFFFFFF9, True), (0xFFFFFFFD, True), (0xFFFFFFE9, True),
    (0x0000A64, False), (0, False), (None, False),
])
def test_EXC_RETURN_detection(v, expected):
    assert is_exc_return(v) is expected


def test_address_to_file_and_line(elf):
    di = DebugInfo(elf)
    f, ln = di.source_of(elf.symbol("main").addr & ~1)
    assert f == "main.c"
    assert ln and ln > 0


# ---------- the stale marker must not become a blanket excuse (§8.44) ----------

def _frame(pc, fn, file, line, via):
    return {"pc": pc, "function": fn, "file": file, "line": line, "via": via}


def test_a_stale_fixture_still_checks_everything_the_fix_did_not_move():
    """Only file and line are excused, and only when the marker is present."""
    recorded = [_frame("0x000267B4", "idle", "idle.c", 30, "cfi")]
    now = [_frame("0x000267B4", "idle", "kernel.h", 7141, "cfi")]

    # Unmarked: the difference is a failure, as it should be.
    with pytest.raises(AssertionError):
        assert_matches_fixture({"frames": now}, {"expected_frames": recorded})

    # Marked: file/line excused, and it says so rather than passing silently.
    with pytest.warns(UserWarning, match="record_fixtures"):
        assert_matches_fixture(
            {"frames": now},
            {"expected_frames": recorded,
             "expected_frames_stale": "re-record with record_fixtures.py"})


@pytest.mark.parametrize("broken", [
    _frame("0xDEADBEEF", "idle", "kernel.h", 7141, "cfi"),   # different pc
    _frame("0x000267B4", "tcp_recv", "kernel.h", 7141, "cfi"),  # different function
    _frame("0x000267B4", "idle", "kernel.h", 7141, "exception"),  # different via
])
def test_the_stale_marker_does_not_excuse_a_real_regression(broken):
    """pc, function and via were untouched by the lookup fix, so a fixture
    marked stale must still hold them -- otherwise the marker turns into a
    licence to ignore genuine breakage on the one board that cannot re-record."""
    recorded = [_frame("0x000267B4", "idle", "idle.c", 30, "cfi")]
    with pytest.raises(AssertionError, match="real regression"):
        assert_matches_fixture(
            {"frames": [broken]},
            {"expected_frames": recorded,
             "expected_frames_stale": "re-record with record_fixtures.py"})
