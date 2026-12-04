"""The pure-function part of the closed-loop demo (no board needed).

The demo itself needs a board, but "how the next round's seed is derived" and
"how the log line is recognised" are pure computation. If those are wrong, the
symptom on real hardware is **the demo passes while verifying nothing** -- which
is exactly the kind of failure this demo exists to argue against.
"""

import demo_closed_loop as demo


def test_checksum_uses_the_same_arithmetic_as_the_firmware():
    """The firmware computes `seed * 2654435761u` (truncated on uint32
    overflow)."""
    assert demo.checksum(1) == 2654435761
    assert demo.checksum(0) == 0
    # An example that overflows: without truncating to 32 bit, the host side
    # gets a far larger number
    assert demo.checksum(3) == (3 * 2654435761) & 0xFFFFFFFF
    assert demo.checksum(0xFFFFFFFF) <= 0xFFFFFFFF


def test_the_seed_always_lands_in_five_digits():
    for v in (0, 1, 89999, 90000, 0xFFFFFFFF, 2654435761):
        s = demo.derive_seed(v)
        assert 10000 <= s <= 99999, v


def test_the_seed_is_never_the_same_as_the_current_value():
    """An unchanged seed means no relink, so that round verified nothing -- and
    `elf_changed` comes back False, which the demo misreads as a failure."""
    same = demo.derive_seed(12345)
    assert demo.derive_seed(12345, avoid=same) != same


def test_the_knob_holds_exactly_one_define():
    src = demo.knob_source(54321)
    defines = [ln for ln in src.splitlines() if ln.startswith("#define")]
    assert defines == ["#define DEMO_SEED 54321u"]


def test_the_line_the_firmware_prints_is_recognised():
    line = ("[00:00:00.109,000] <inf> main: demo: seed=41234 "
            "checksum=0xDEADBEEF")
    m = demo.LOG_RE.search(line)
    assert m and int(m.group(1)) == 41234
    assert int(m.group(2), 16) == 0xDEADBEEF


def test_other_log_lines_are_not_mistaken_for_it():
    for line in ("[00:00:01.000,000] <inf> main: tick 3",
                 "demo: seed=41234",                     # no checksum
                 "demo: seed=abc checksum=0xDEADBEEF"):
        assert demo.LOG_RE.search(line) is None, line
