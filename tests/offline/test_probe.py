"""Probe abstraction layer: access-width dispatch, core registers, vector catch,
probe selection.

The access-width group is the regression test for the worst bug in this
project's history. `read_mem` used to take `width` and never use it, always
`memory_read8` -- RA peripherals do not support byte access, and J-Link does
not complain, it just silently hands back byte-swapped data. Measured:
`PORT4.PODR`, true value `0x0008`, read as `0x0800` -- so we mistook bit 3 for
bit 11, and chased it for a long time.
"""

import pytest

from zephyr_ra_mcp.probe import (CPUID, DEMCR, VECTOR_CATCH_MASK, JLinkProbe,
                                 MockProbe, Probe, ProbeError,
                                 _JLINK_REG_INDEX, _decode_cpuid)


class FakeJLink:
    """Records which access width was used."""

    def __init__(self, signed=False):
        self.calls: list[tuple[str, int, int]] = []
        self.signed = signed
        self.mem: dict[int, int] = {}

    # --- reads ---
    def memory_read32(self, addr, n):
        self.calls.append(("read32", addr, n))
        v = -1 if self.signed else 0x11223344
        return [v] * n

    def memory_read16(self, addr, n):
        self.calls.append(("read16", addr, n))
        return [0x0008] * n

    def memory_read8(self, addr, n):
        self.calls.append(("read8", addr, n))
        return [0xAA] * n

    # --- writes ---
    def memory_write32(self, addr, words):
        self.calls.append(("write32", addr, len(words)))

    def memory_write16(self, addr, halves):
        self.calls.append(("write16", addr, len(halves)))

    def memory_write8(self, addr, data):
        self.calls.append(("write8", addr, len(data)))

    def halted(self):
        return True

    def register_read(self, key):
        self.calls.append(("reg", key, 0))
        return -0x55555556 if self.signed else 0x20000000


def probe_with(fake) -> JLinkProbe:
    p = JLinkProbe()
    p._jlink = fake
    return p


# ---------- access width ----------

@pytest.mark.parametrize("width,addr,length,expected", [
    (4, 0x40040080, 4, "read32"),
    (2, 0x40040080, 2, "read16"),
    (1, 0x40040080, 1, "read8"),
])
def test_width_decides_which_access_is_used(width, addr, length, expected):
    f = FakeJLink()
    probe_with(f).read_mem(addr, length, width=width)
    assert f.calls[0][0] == expected


def test_the_width_argument_may_not_be_ignored():
    """Taking width and always doing read8 anyway **is** the original bug."""
    f = FakeJLink()
    probe_with(f).read_mem(0x40040080, 4, width=4)
    assert f.calls[0][0] != "read8"


def test_unaligned_falls_back_to_byte_access():
    """An odd address cannot take a 32-bit access -- falling back to read8 is
    the right answer."""
    f = FakeJLink()
    probe_with(f).read_mem(0x40040081, 4, width=4)
    assert f.calls[0][0] == "read8"

    f = FakeJLink()
    probe_with(f).read_mem(0x40040080, 3, width=4)
    assert f.calls[0][0] == "read8", \
        "a length that is not a multiple of 4 cannot use 32-bit either"


def test_16_bit_reads_come_back_in_the_right_byte_order():
    """PORT4.PODR, true value 0x0008 -- byte-swapped it would read 0x0800."""
    f = FakeJLink()
    raw = probe_with(f).read_mem(0x40040080, 2, width=2)
    assert raw == b"\x08\x00", "little-endian, low byte first"
    assert int.from_bytes(raw, "little") == 0x0008


def test_read_u32_always_uses_width_4():
    """System registers like CFSR / DEMCR cannot be read byte-wise either,
    same as the peripherals."""
    f = FakeJLink()
    probe_with(f).read_u32(CPUID)
    assert f.calls[0][0] == "read32"


def test_write_u32_always_uses_width_4():
    f = FakeJLink()
    probe_with(f).write_u32(DEMCR, 0x12345678)
    assert f.calls[0][0] == "write32"


@pytest.mark.parametrize("width,n,expected", [
    (4, 4, "write32"), (2, 2, "write16"), (1, 1, "write8"),
])
def test_writes_dispatch_on_width_too(width, n, expected):
    f = FakeJLink()
    probe_with(f).write_mem(0x40040080, b"\x00" * n, width=width)
    assert f.calls[0][0] == expected


# ---------- core registers ----------

def test_reading_core_regs_without_halting_must_raise():
    """The old version swallowed the exception, so `.get('PC', 0)` handed back
    0x00000000 -- a value that looks plausible and does not exist. Better to
    raise than to let the AI reason from fake data."""
    f = FakeJLink()
    f.halted = lambda: False
    with pytest.raises(ProbeError) as e:
        probe_with(f).read_core_regs()
    assert "halt" in str(e.value)


def test_signed_return_values_are_masked_to_unsigned():
    """pylink returns signed ints -- f"0x{v:08X}" then produces 0x-55555556."""
    f = FakeJLink(signed=True)
    regs = probe_with(f).read_core_regs()
    for name, v in regs.items():
        assert 0 <= v <= 0xFFFFFFFF, f"{name} = {v} is not an unsigned 32-bit value"


def test_SP_LR_PC_use_indices_not_names():
    """pylink does not accept "SP"/"LR"/"PC" -- it raises
    No register found matching name."""
    f = FakeJLink()
    probe_with(f).read_core_regs()
    keys = [c[1] for c in f.calls if c[0] == "reg"]
    assert 13 in keys and 14 in keys and 15 in keys
    assert "SP" not in keys and "PC" not in keys
    assert _JLINK_REG_INDEX == {"SP": 13, "LR": 14, "PC": 15}


def test_only_raises_when_every_register_fails():
    f = FakeJLink()

    def boom(key):
        raise RuntimeError("Cannot read register while CPU is running")
    f.register_read = boom
    with pytest.raises(ProbeError):
        probe_with(f).read_core_regs()


# ---------- vector catch (on the base class, shared by both probes) ----------

def test_arm_vector_catch_sets_DEMCR():
    p = MockProbe()
    p.connect("TEST_DEVICE")
    assert p.vector_catch_armed() is False
    r = p.arm_vector_catch(True)
    assert r["armed"] is True
    assert p.read_u32(DEMCR) & VECTOR_CATCH_MASK == VECTOR_CATCH_MASK
    assert p.vector_catch_armed() is True


def test_disarm_clears_only_the_VC_bits():
    p = MockProbe()
    p.connect("TEST_DEVICE")
    p.write_u32(DEMCR, 0x01000000)          # some other bit, TRCENA and the like
    p.arm_vector_catch(True)
    p.arm_vector_catch(False)
    assert p.read_u32(DEMCR) & VECTOR_CATCH_MASK == 0
    assert p.read_u32(DEMCR) & 0x01000000, "must not clear someone else's bits along with them"


def test_vector_catch_covers_every_fault_type():
    """Miss any one of them and that kind of fault cannot be caught -- and CFSR
    gets cleared by the handler anyway."""
    for bit in (4, 5, 6, 7, 8, 10):          # MM/NOCP/CHK/STAT/BUS/HARD
        assert VECTOR_CATCH_MASK & (1 << bit), f"bit {bit} is not included"


# ---------- probe selection ----------

class Emu:
    def __init__(self, sn, product=b"J-Link-OB"):
        self.SerialNumber = sn
        self.acProduct = product


def test_refuse_instead_of_guessing_when_several_probes_are_attached(monkeypatch):
    """The wrong one connects just as well and reads CPUID just as well -- every
    value after that comes from the other board, with no symptom at all."""
    import types
    fake_pylink = types.ModuleType("pylink")

    class FakeJL:
        def connected_emulators(self):
            return [Emu(111), Emu(222)]

        def open(self, serial_no=None):
            raise AssertionError("must not reach open")

    fake_pylink.JLink = lambda: FakeJL()
    fake_pylink.enums = types.SimpleNamespace(
        JLinkInterfaces=types.SimpleNamespace(SWD=1, JTAG=0))
    monkeypatch.setitem(__import__("sys").modules, "pylink", fake_pylink)

    with pytest.raises(ProbeError) as e:
        JLinkProbe().connect("TEST_DEVICE")
    msg = str(e.value)
    assert "111" in msg and "222" in msg, "must list the serial numbers so the caller can choose"
    assert "probe_serial" in msg


def test_a_single_probe_connects_as_usual(monkeypatch):
    import types
    fake_pylink = types.ModuleType("pylink")

    class FakeJL:
        product_name = "J-Link-OB"
        serial_number = 123456789

        def connected_emulators(self):
            return [Emu(123456789)]

        def open(self, serial_no=None):
            self.opened_with = serial_no

        def set_tif(self, tif):
            pass

        def connect(self, device, verbose=False):
            pass

        def memory_read32(self, addr, n):
            return [0x410FC241] * n

    fake_pylink.JLink = lambda: FakeJL()
    fake_pylink.enums = types.SimpleNamespace(
        JLinkInterfaces=types.SimpleNamespace(SWD=1, JTAG=0))
    monkeypatch.setitem(__import__("sys").modules, "pylink", fake_pylink)

    info = JLinkProbe().connect("TEST_DEVICE")
    assert info["core"] == "Cortex-M4"
    assert info["probe_serial"] == 123456789, "must always report the serial number actually used"


# ---------- the two implementations have to stay aligned ----------

def test_MockProbe_implements_every_abstract_method():
    """Phase A-E has to be developable without hardware -- a new probe
    capability must be implemented on both sides."""
    assert MockProbe().__class__.__abstractmethods__ == frozenset()


def test_JLinkProbe_implements_every_abstract_method():
    assert JLinkProbe.__abstractmethods__ == frozenset()


def test_both_implementations_have_matching_method_signatures():
    import inspect
    for name in Probe.__dict__:
        if not getattr(getattr(Probe, name, None), "__isabstractmethod__", False):
            continue
        a = inspect.signature(getattr(JLinkProbe, name))
        b = inspect.signature(getattr(MockProbe, name))
        assert list(a.parameters) == list(b.parameters), \
            f"{name} parameter names do not match: {a} vs {b}"


# ---------- CPUID decoding ----------

@pytest.mark.parametrize("cpuid,core", [
    (0x410FC241, "Cortex-M4"),
    (0x410FD213, "Cortex-M33"),
])
def test_cpuid_decoding(cpuid, core):
    assert _decode_cpuid(cpuid) == core


def test_an_unknown_cpuid_is_not_guessed_at():
    out = _decode_cpuid(0xDEADBEEF)
    assert out is None or "unknown" in out.lower()


# ---------------------------------------------------------------
# halt / resume must confirm the state, they may not report an assumption
#
# `pylink.halt()` returns success or failure, and J-Link's halt is asynchronous;
# `restart()` returns False when the core was not halted. Both return values
# used to be thrown away, and `h_halt` went further -- an unconditional
# `return ok(halted=True)`.
#
# Hit for real: one full test run where halt did not take effect, so the next
# send_shell did not refuse -- the contradiction between "halted=True" and
# "the shell answered" only becomes visible several layers later.
# ---------------------------------------------------------------

class _FakeHaltJLink:
    """Only provides halt/restart, and decides by configuration whether to
    actually change the state."""

    def __init__(self, owner, will_stop=True, will_run=True):
        self.owner = owner
        self.will_stop = will_stop
        self.will_run = will_run
        self.halt_calls = 0
        self.restart_calls = 0

    def halt(self):
        self.halt_calls += 1
        if self.will_stop:
            self.owner._state = True
        return True                # the probe says success -- that is the danger

    def restart(self):
        self.restart_calls += 1
        if self.will_run:
            self.owner._state = False
        return True


class FakeProbe(JLinkProbe):
    """Runs JLinkProbe's real halt/resume code, swapping out only the bottom
    layer."""

    def __init__(self, will_stop=True, will_run=True):
        self._state = False
        self._fake = _FakeHaltJLink(self, will_stop, will_run)
        self._STATE_TIMEOUT_S = 0.05
        self._STATE_POLL_S = 0.01

    def _jl(self):
        return self._fake

    def is_halted(self) -> bool:
        return self._state


def test_a_halt_that_did_not_take_effect_raises_instead_of_reporting_success():
    p = FakeProbe(will_stop=False)
    with pytest.raises(ProbeError) as e:
        p.halt()
    msg = str(e.value)
    assert "halt did not take effect" in msg
    assert "reset" in msg, "the error message has to give a next step"
    assert p._fake.halt_calls == 1


def test_a_resume_that_did_not_take_effect_raises():
    p = FakeProbe(will_run=False)
    p.halt()
    assert p.is_halted() is True
    with pytest.raises(ProbeError) as e:
        p.resume()
    msg = str(e.value)
    assert "resume did not take effect" in msg
    assert "bp_list" in msg, "has to point out that a breakpoint may be hitting again"


def test_resuming_an_already_running_core_is_not_a_failure():
    """restart() returns False when nothing was halted -- a legitimate no-op,
    not an error."""
    p = FakeProbe()
    assert p.is_halted() is False
    p.resume()                       # must not raise
    assert p._fake.restart_calls == 0, "already running, so there is no need to call the probe"


def test_halt_and_resume_do_not_raise_when_they_succeed():
    p = FakeProbe()
    p.halt()
    assert p.is_halted() is True
    p.resume()
    assert p.is_halted() is False


def test_both_probes_must_expose_the_same_public_api():
    """`connect` uses every capability of the probe, but **the offline tests
    all construct MockProbe directly and never go through connect**. So when
    MockProbe is missing a method, the symptom is that `ZEPHYR_RA_MOCK=1` dies
    on the very first connect with "unexpected error: AttributeError" while the
    whole test suite stays green -- that is exactly how we lost
    `detect_debug_resources` (2026-08-27).

    ABCs do not stop this: that method was only added to JLinkProbe, `Probe`
    never declared it, so no abstract method was left unimplemented.
    """
    def api(cls):
        return {n for n in dir(cls)
                if not n.startswith("_") and callable(getattr(cls, n))}

    assert api(JLinkProbe) == api(MockProbe),         f"only JLinkProbe has: {sorted(api(JLinkProbe) - api(MockProbe))}; "         f"only MockProbe has: {sorted(api(MockProbe) - api(JLinkProbe))}"


def test_mock_also_runs_through_detect_debug_resources():
    """Filling in 0 falls back to the default 8 / 4 -- which is exactly the
    hardcoded value we removed, so mock mode would never verify whether the bit
    decoding is right."""
    d = MockProbe().detect_debug_resources()
    assert d["breakpoints"] == 6 and d["watchpoints"] == 4


# ---------- the RTT control block: the two meanings of reading nothing ----------

def _put_rtt_cb(p, base, ups, downs):
    """Put an RTT control block into the fake memory.

    Layout: char acID[16]; int MaxUp; int MaxDown; then 24 bytes per buffer
    (sName, pBuffer, SizeOfBuffer, WrOff, RdOff, Flags).
    """
    import struct
    p.write_mem(base, b"SEGGER RTT".ljust(16, b"\0")
                + struct.pack("<II", len(ups), len(downs)), width=4)
    off = 24
    for size, wr, rd in list(ups) + list(downs):
        p.write_mem(base + off,
                    struct.pack("<IIIIII", 0, 0x20000000, size, wr, rd, 0),
                    width=4)
        off += 24


def test_rtt_pending_computes_how_much_has_not_been_read_yet():
    p = MockProbe()
    p.rtt_start(0x1FFE0410)
    _put_rtt_cb(p, 0x1FFE0410, ups=[(4096, 0, 0), (4096, 78, 0)],
                downs=[(16, 0, 0), (16, 15, 15)])
    assert p.rtt_pending(1) == 78, "the reply is sitting in the up-buffer"
    assert p.rtt_pending(0) == 0
    assert p.rtt_pending(1, "down") == 0, "the target has already read the command"


def test_rtt_pending_handles_ring_wraparound():
    p = MockProbe()
    p.rtt_start(0x1FFE0410)
    _put_rtt_cb(p, 0x1FFE0410, ups=[(1024, 10, 1000)], downs=[(16, 0, 0)])
    assert p.rtt_pending(0) == 34, "wr has wrapped around to ahead of rd"


def test_not_knowing_the_control_block_address_means_saying_so():
    """Return 0 and "there is no data" becomes the same thing as "we do not
    know whether there is data" -- and telling those two apart is the only
    reason this function exists."""
    p = MockProbe()
    assert p.rtt_pending(0) is None
    p.rtt_start(None)
    assert p.rtt_pending(0) is None


def test_an_out_of_range_index_must_not_invent_a_number():
    p = MockProbe()
    p.rtt_start(0x1FFE0410)
    _put_rtt_cb(p, 0x1FFE0410, ups=[(4096, 78, 0)], downs=[(16, 0, 0)])
    assert p.rtt_pending(5) is None
    assert p.rtt_pending(0) == 78


def test_rtt_pending_must_not_mask_the_error_it_is_diagnosing():
    """This path is only ever called when something else is already broken. If
    it raises on its own, what the caller gets is this error rather than the
    original one."""
    class ProbeThatCannotRead(MockProbe):
        def read_mem(self, addr, length, width=4):
            raise ProbeError("SWD is down")

    p = ProbeThatCannotRead()
    p.rtt_start(0x1FFE0410)
    assert p.rtt_pending(0) is None


# ---------- the fallback for when the DLL's RTT channel is stuck (§8.35) ----------

class _FakeJL:
    """Stand-in for the J-Link DLL: the RTT channel hands nothing over."""

    def __init__(self, gives=b""):
        self.gives = gives
        self.calls = 0

    def rtt_read(self, idx, n):
        self.calls += 1
        return list(self.gives)

    def rtt_start(self, addr=None):
        pass


class StuckDLL(JLinkProbe):
    """The RTT channel returns empty while memory access is fine -- the failure
    shape we measured."""

    def __init__(self, gives=b""):
        super().__init__()
        self.mem = MockProbe()
        self.jl = _FakeJL(gives)
        self.reads = 0

    def _jl(self):
        return self.jl

    def read_mem(self, addr, length, width=4):
        self.reads += 1
        return self.mem.read_mem(addr, length, width)

    def write_mem(self, addr, data, width=4):
        return self.mem.write_mem(addr, data, width)


CB = 0x1FFE0410
BUF = 0x20001000


def _rtt_with_data(p, payload, size=64, rd=0, wr=None):
    import struct
    wr = len(payload) if wr is None else wr
    p.write_mem(CB, b"SEGGER RTT".ljust(16, b"\0") + struct.pack("<II", 1, 1),
                width=4)
    p.write_mem(CB + 24, struct.pack("<IIIIII", 0, BUF, size, wr, rd, 0), width=4)
    p.write_mem(CB + 48, struct.pack("<IIIIII", 0, BUF + size, 16, 0, 0, 0),
                width=4)
    if payload:
        p.write_mem(BUF + rd, payload, width=1)
    p.rtt_start(CB)


def test_move_it_out_of_memory_when_the_DLL_will_not_hand_it_over():
    p = StuckDLL()
    _rtt_with_data(p, b"Zephyr version 4.4.99\n")
    p._RTT_STUCK_CHECK_S = 0
    assert p.rtt_read(0, 4096) == b"Zephyr version 4.4.99\n"
    assert p.rtt_pending(0) == 0, "after moving it, RdOff has to be pushed forward"
    assert p._rtt_stuck_recoveries == 1


def test_the_fallback_is_not_used_when_there_really_is_no_data():
    """Empty reads are normal (measured: 4-7 in a row during normal operation).
    If the control block says there is nothing, there is nothing."""
    p = StuckDLL()
    _rtt_with_data(p, b"", wr=0)
    p._RTT_STUCK_CHECK_S = 0
    assert p.rtt_read(0, 4096) == b""
    assert p._rtt_stuck_recoveries == 0


def test_early_empty_reads_must_not_query_the_control_block_every_time():
    """Asking on every empty read adds dozens of memory round-trips per second
    while the pump is idle."""
    p = StuckDLL()
    _rtt_with_data(p, b"data")
    before = p.reads
    assert p.rtt_read(0, 4096) == b""
    assert p.reads == before, "the first empty read must not touch the control block"


def test_the_control_block_is_never_touched_while_the_DLL_is_healthy():
    p = StuckDLL(gives=b"from dll")
    _rtt_with_data(p, b"from memory")
    p._RTT_STUCK_CHECK_S = 0
    before = p.reads
    assert p.rtt_read(0, 4096) == b"from dll"
    assert p.reads == before


def test_ring_wraparound_is_stitched_back_together():
    p = StuckDLL()
    # size=16, rd=12, wr=4 -> 4 bytes at the tail plus 4 at the head
    _rtt_with_data(p, b"", size=16, rd=12, wr=4)
    p.write_mem(BUF + 12, b"TAIL", width=1)
    p.write_mem(BUF, b"HEAD", width=1)
    p._RTT_STUCK_CHECK_S = 0
    assert p.rtt_read(0, 4096) == b"TAILHEAD"
    assert p.rtt_pending(0) == 0


def test_only_the_requested_amount_is_taken_the_rest_stays():
    p = StuckDLL()
    _rtt_with_data(p, b"0123456789")
    p._RTT_STUCK_CHECK_S = 0
    assert p.rtt_read(0, 4) == b"0123"
    assert p.rtt_pending(0) == 6
