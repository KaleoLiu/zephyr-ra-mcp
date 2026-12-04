"""Thread inspection and "the backtrace of a named thread".

Every offset comes from a real ELF's DWARF while the memory is synthetic --
that way, with no board attached, we still cover walking the list, resolving
names and assembling the exception frame, all places that go wrong silently.
"""

import struct

import pytest

from support import run  # noqa: F401  (same import convention as the other tests)
from zephyr_ra_mcp import threads as tv
from zephyr_ra_mcp.elf import ElfError


class FakeMemory:
    """Serves bytes by address. An address never written reads back 0, unless
    it is marked unreadable."""

    def __init__(self):
        self.b: dict[int, int] = {}
        self.unreadable: set[int] = set()

    def put(self, addr: int, data: bytes):
        for i, x in enumerate(data):
            self.b[addr + i] = x

    def u32(self, addr: int, v: int):
        self.put(addr, struct.pack("<I", v & 0xFFFFFFFF))

    def read_mem(self, addr: int, length: int, width: int = 4) -> bytes:
        for a in range(addr, addr + length):
            if a in self.unreadable:
                raise OSError(f"cannot read 0x{a:08X}")
        return bytes(self.b.get(a, 0) for a in range(addr, addr + length))

    def read_u32(self, addr: int) -> int:
        return struct.unpack("<I", self.read_mem(addr, 4))[0]


def _build(elf, threads):
    """Synthesise a thread list using the real DWARF offsets.

    threads: [(addr, name, prio, state, psp)], chained in the given order.
    """
    off = tv.offsets(elf)
    f = off["fields"]
    m = FakeMemory()
    kern = elf.symbol("_kernel").addr & ~1

    m.u32(kern + off["kernel_threads"], threads[0][0] if threads else 0)
    for i, (addr, name, prio, state, psp) in enumerate(threads):
        nxt = threads[i + 1][0] if i + 1 < len(threads) else 0
        m.u32(addr + f["next_thread"], nxt)
        m.put(addr + f["name"], name.encode() + b"\x00")
        m.put(addr + f["prio"], struct.pack("<b", prio))
        m.put(addr + f["state"], bytes([state]))
        m.u32(addr + f["psp"], psp)
    return m, off, f, kern


T_A, T_B, T_C = 0x20001000, 0x20002000, 0x20003000


@pytest.fixture
def three_threads(elf):
    return _build(elf, [(T_A, "alpha", 5, 0, 0x20010000),
                        (T_B, "dup", -2, 2, 0x20010100),
                        (T_C, "dup", -2, 2, 0x20010200)])


# ---------- walking and resolving the list ----------

def test_the_whole_list_gets_walked(elf, three_threads):
    m, *_ = three_threads
    r = tv.list_threads(m, elf, stack_usage=False)
    assert r["count"] == 3
    assert [t["name"] for t in r["threads"]] == ["alpha", "dup", "dup"]


def test_a_looping_list_gets_reported_instead_of_walked_forever(elf):
    m, off, f, kern = _build(elf, [(T_A, "a", 0, 0, 0), (T_B, "b", 0, 0, 0)])
    m.u32(T_B + f["next_thread"], T_A)          # link it back into a loop
    r = tv.list_threads(m, elf, stack_usage=False)
    assert r.get("truncated") is True
    assert "loops" in r["warning"]


def test_a_name_that_is_not_found_must_list_the_candidates(elf, three_threads):
    m, *_ = three_threads
    with pytest.raises(ElfError) as e:
        tv.find_thread(m, elf, "no-such-thread")
    msg = str(e.value)
    assert "alpha" in msg and "dup" in msg


def test_a_duplicate_name_must_be_refused_not_picked_from(elf, three_threads):
    """The wrong one reads its stack just as well, and looks entirely
    reasonable."""
    m, *_ = three_threads
    with pytest.raises(ElfError) as e:
        tv.find_thread(m, elf, "dup")
    msg = str(e.value)
    assert f"0x{T_B:08X}" in msg and f"0x{T_C:08X}" in msg


def test_an_address_can_be_given_directly(elf, three_threads):
    m, *_ = three_threads
    assert tv.find_thread(m, elf, f"0x{T_C:08X}") == T_C


# ---------- assembling the exception frame ----------

def _put_frame(m, psp, pc, lr=0x1234, xpsr=0x01000000,
               node=None, elf=None, exc=0xFD):
    """Lay down one exception frame. Default exc=0xFD (basic frame, FType=1).

    **exc_return must always be set explicitly** -- reading 0 means "this field
    was never written", not "extended frame".
    """
    for i, v in enumerate([0xA0, 0xA1, 0xA2, 0xA3, 0xAC, lr, pc, xpsr]):
        m.u32(psp + 4 * i, v)
    if node is not None and elf is not None:
        f = tv.offsets(elf)["fields"]
        if "exc_return" in f:
            m.put(node + f["exc_return"], bytes([exc]))


def test_the_registers_get_rebuilt_from_callee_saved(elf, three_threads):
    m, off, f, _ = three_threads
    psp = 0x20010000
    _put_frame(m, psp, pc=0x00001234, lr=0x00005678,
               node=T_A, elf=elf)
    for i in range(8):
        if f"v{i + 1}" in f:
            m.u32(T_A + f[f"v{i + 1}"], 0xB0 + i)

    regs, warns = tv.thread_registers(m, elf, T_A)
    assert regs["PC"] == 0x00001234
    assert regs["LR"] == 0x00005678
    assert regs["PSP"] == psp
    # basic frame is 32 bytes, and this xPSR has no alignment bit
    assert regs["SP"] == psp + 32
    assert regs["R4"] == 0xB0 and regs["R11"] == 0xB7


def test_the_alignment_bit_of_xPSR_must_count_towards_SP(elf, three_threads):
    m, off, f, _ = three_threads
    psp = 0x20010000
    _put_frame(m, psp, pc=0x1234, xpsr=0x01000000 | (1 << 9),
               node=T_A, elf=elf)
    regs, _ = tv.thread_registers(m, elf, T_A)
    assert regs["SP"] == psp + 36, "4 bytes short and frame 0's CFA is wrong"


def test_the_FPU_extended_frame_adds_another_72_bytes(elf, three_threads):
    m, off, f, _ = three_threads
    if "exc_return" not in f:
        pytest.skip("this ELF has no arch.mode_exc_return")
    psp = 0x20010000
    _put_frame(m, psp, pc=0x1234, node=T_A, elf=elf, exc=0xED)
    regs, _ = tv.thread_registers(m, elf, T_A)
    assert regs["SP"] == psp + 32 + 72

    m.put(T_A + f["exc_return"], bytes([0xFD]))     # bit 4 = 1 -> basic frame
    regs, _ = tv.thread_registers(m, elf, T_A)
    assert regs["SP"] == psp + 32


def test_a_wrong_Thumb_bit_warns_but_still_hands_back_the_data(elf, three_threads):
    """xPSR's T bit is always 1 on Cortex-M. A 0 means psp points somewhere it
    should not."""
    m, *_ = three_threads
    _put_frame(m, 0x20010000, pc=0x1234, xpsr=0, node=T_A, elf=elf)
    regs, warns = tv.thread_registers(m, elf, T_A)
    assert regs["PC"] == 0x1234, "a warning does not mean withholding the data"
    assert any("Thumb" in w for w in warns)


def test_a_psp_of_0_must_spell_out_why(elf):
    m, off, f, kern = _build(elf, [(T_A, "brandnew", 0, 0, 0)])
    with pytest.raises(ElfError) as e:
        tv.thread_registers(m, elf, T_A)
    assert "never been scheduled" in str(e.value)


def test_an_unreadable_exception_frame_must_name_the_address(elf, three_threads):
    m, *_ = three_threads
    m.unreadable.add(0x20010000)
    with pytest.raises(ElfError) as e:
        tv.thread_registers(m, elf, T_A)
    assert "0x20010000" in str(e.value)


# ---------- thread_info ----------

def test_thread_info_can_tell_which_thread_is_running(elf, three_threads):
    m, off, f, kern = three_threads
    if off.get("kernel_current") is None:
        pytest.skip("_kernel.cpus[0].current is not in this ELF")
    m.u32(kern + off["kernel_current"], T_B)
    assert tv.thread_info(m, elf, T_B)["is_current"] is True
    assert tv.thread_info(m, elf, T_A)["is_current"] is False


def test_an_illegal_exc_return_falls_back_to_the_basic_frame_and_warns(elf, three_threads):
    """Reading 0 means "never written", not "extended frame".

    Treat it as an extended frame and SP is 72 bytes too high, frame 0's CFA is
    entirely wrong -- and the call chain that comes out still looks perfectly
    reasonable. The hardest kind of mistake to spot.
    """
    m, off, f, _ = three_threads
    if "exc_return" not in f:
        pytest.skip("this ELF has no arch.mode_exc_return")
    psp = 0x20010000
    _put_frame(m, psp, pc=0x1234)           # deliberately no exc_return (left 0)
    regs, warns = tv.thread_registers(m, elf, T_A)
    assert regs["SP"] == psp + 32, ("an illegal exc_return must not be taken for "
                                    "an extended frame")
    assert any("EXC_RETURN" in w for w in warns)
