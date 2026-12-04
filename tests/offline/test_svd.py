"""SVD: named SFR access (D2).

Needs a vendor SVD at the configured path (a vendor file; PROJECT_PLAN §12 says how to obtain
it). Loading takes about 10 seconds for 11,000 registers, so it is a
session-scoped fixture.

The values themselves are poured in through a MockProbe -- what this layer has
to verify is "are the address, the width and the field decoding right", and
none of that needs a real board.
"""

import pytest

from support import SPECIMEN_SVD, needs_default_specimen
from zephyr_ra_mcp.probe import MockProbe
from zephyr_ra_mcp.svd import SvdDatabase, SvdError


@pytest.fixture(scope="session")
def svd():
    """The SVD specimen. These tests verify the parser, so the file has to
    stay the same one the expectations were measured against."""
    needs_default_specimen("these SVD expectations")
    if not SPECIMEN_SVD.exists():
        pytest.skip(f"{SPECIMEN_SVD} not found; set ZEPHYR_RA_SPECIMEN_SVD")
    return SvdDatabase(SPECIMEN_SVD)


@pytest.fixture
def probe():
    p = MockProbe()
    p.connect("TEST_DEVICE")
    return p


def put(probe, addr, value, size):
    probe.write_mem(addr, value.to_bytes(size, "little"), width=size)


# ---------- loading and lookup ----------

def test_the_number_of_registers_loaded_is_plausible(svd):
    st = svd.stats()
    assert st["registers"] > 5000, "measured: about 11,000 registers on one part"
    assert st["peripherals"] > 50, "measured: 111 peripherals"
    assert svd.loaded is True


def test_register_arrays_get_expanded(svd):
    """Renesas SVDs lean heavily on <dim>. cmsis-svd wraps those in an
    SVDRegisterArray, and without expanding them it throws
    AttributeError: 'SVDRegisterArray' object has no attribute 'name'."""
    port4 = svd.peripheral_registers("PORT4")
    assert port4, "PORT4 should be findable"
    assert any("PODR" in r for r in port4)


def test_a_register_that_is_not_found_must_offer_candidates(svd):
    with pytest.raises(SvdError) as e:
        svd.register("PORT4.PODRR")
    assert "PODR" in str(e.value), "a typo has to get the closest name back"


def test_an_unknown_peripheral_must_raise_not_return_an_empty_list(svd):
    """Return an empty list and the caller cannot tell "no registers" from
    "no such peripheral"."""
    with pytest.raises(SvdError) as e:
        svd.peripheral_registers("NOSUCHPERIPH")
    assert "has no peripheral" in str(e.value)


def test_a_misspelled_peripheral_name_must_offer_candidates(svd):
    """Measured: the SVD calls it IIC0, not I2C0 -- a very easy mistake."""
    with pytest.raises(SvdError) as e:
        svd.peripheral_registers("I2C0")
    assert "Closest candidates" in str(e.value)


def test_with_nothing_loaded_it_says_go_load_one_not_no_such_name(probe):
    """An error pointing the wrong way wastes more time than no message at all
    -- the caller assumes it misspelled something."""
    empty = SvdDatabase()
    assert empty.loaded is False
    for call in (lambda: empty.register("PORT4.PODR"),
                 lambda: empty.peripheral_registers("PORT4")):
        with pytest.raises(SvdError) as e:
            call()
        assert "No SVD loaded" in str(e.value)
        assert "svd_path" in str(e.value)


# ---------- access width (same address, different width, different register) ----------

def test_PODR_is_16_bit_at_offset_0(svd):
    r = svd.register("PORT4.PODR")
    assert r.addr == 0x40040080
    assert r.size == 2


def test_PCNTR1_is_32_bit_at_the_very_same_address(svd):
    """This is not a contradiction in the SVD, it is RA's deliberate design: a
    16-bit access at offset 0 hits PODR, a 32-bit access at the same address
    hits PCNTR1 (PDR in the low half, PODR in the high half). **Both
    descriptions are correct** -- access at the register's own width and there
    is nothing to confuse."""
    r = svd.register("PORT4.PCNTR1")
    assert r.addr == 0x40040080
    assert r.size == 4
    assert svd.register("PORT4.PODR").addr == r.addr


def test_read_uses_the_registers_own_width(svd, probe, monkeypatch):
    seen = []
    orig = probe.read_mem

    def spy(addr, length, width=4):
        seen.append((addr, length, width))
        return orig(addr, length, width)
    monkeypatch.setattr(probe, "read_mem", spy)

    svd.read(probe, "PORT4.PODR")
    assert seen[0][2] == 2, "PODR is 16-bit; width=4 would read PCNTR1 instead"
    seen.clear()
    svd.read(probe, "PORT4.PCNTR1")
    assert seen[0][2] == 4


def test_PODR_bit_3_does_not_get_read_as_bit_11(svd, probe):
    """Regression test for the byte-swap bug. A true value of 0x0008 was
    measured coming back as 0x0800."""
    put(probe, 0x40040080, 0x0008, 2)
    d = svd.read(probe, "PORT4.PODR")
    assert d["raw"] == 0x0008
    assert d["value"] == "0x0008"


# ---------- field decoding ----------

def test_fields_come_back_decoded(svd, probe):
    put(probe, 0x40040080, 0x0008, 2)
    d = svd.read(probe, "PORT4.PODR")
    assert d["fields"], "there has to be field decoding, or this is just read_mem"


def test_all_ones_must_warn_not_to_trust_the_fields(svd, probe):
    """IIC0.ICSR2 reading 0xFF decodes to eight flags set at once (NACKF=1
    looks like I2C got no ACK), when in fact the module is in module stop with
    no clock supplied."""
    r = svd.register("IIC0.ICSR2")
    put(probe, r.addr, (1 << (r.size * 8)) - 1, r.size)
    d = svd.read(probe, "IIC0.ICSR2")
    assert d["warning"]
    assert "module stop" in d["warning"]
    assert "do not trust" in d["warning"]


def test_anything_but_all_ones_gets_no_warning(svd, probe):
    r = svd.register("IIC0.ICSR2")
    put(probe, r.addr, 0x02, r.size)
    assert svd.read(probe, "IIC0.ICSR2").get("warning") is None


def test_the_address_and_the_description_come_back(svd, probe):
    d = svd.read(probe, "PORT4.PODR")
    assert d["addr"] == "0x40040080"
    assert d["name"]
    assert "description" in d


# ---------- writing ----------

def test_write_with_a_plain_integer(svd, probe):
    svd.write(probe, "PORT4.PODR", value=0x0008)
    assert svd.read(probe, "PORT4.PODR")["raw"] == 0x0008


def test_writing_by_field_touches_only_that_field(svd, probe):
    r = svd.register("PORT4.PODR")
    fname = r.fields[0].name
    put(probe, r.addr, 0, r.size)
    svd.write(probe, "PORT4.PODR", fields={fname: 1})
    d = svd.read(probe, "PORT4.PODR")
    assert d["fields"][fname] == 1


def test_writes_use_the_correct_width(svd, probe, monkeypatch):
    seen = []
    orig = probe.write_mem

    def spy(addr, data, width=4):
        seen.append((addr, len(data), width))
        return orig(addr, data, width)
    monkeypatch.setattr(probe, "write_mem", spy)
    svd.write(probe, "PORT4.PODR", value=0x0008)
    assert seen[0][2] == 2


def test_a_field_that_does_not_exist_must_be_rejected(svd, probe):
    with pytest.raises(SvdError):
        svd.write(probe, "PORT4.PODR", fields={"NOSUCHFIELD": 1})


def test_neither_value_nor_fields_must_be_rejected(svd, probe):
    with pytest.raises(SvdError):
        svd.write(probe, "PORT4.PODR")


# ---------- range checks on write (§8.44) ----------
#
# Both halves of the same defect. `(fval << offset) & mask` quietly drops
# whatever did not fit and the readback below then compares against the
# *truncated* composite, so a request that was never honoured comes back
# verified: True -- the failure-looks-like-success shape. The whole-register
# path had the mirror problem: to_bytes is unsigned, so the value escaped as a
# bare OverflowError and reached the caller as "unexpected error".

def test_a_field_value_too_wide_for_the_field_is_refused_not_truncated(svd, probe):
    reg = svd.register("PORT4.PODR")
    f = reg.fields[0]
    too_wide = 1 << f.width                   # one bit past what the field holds
    before = probe.read_mem(reg.addr, reg.size, width=reg.size)

    with pytest.raises(SvdError) as e:
        svd.write(probe, "PORT4.PODR", fields={f.name: too_wide})

    msg = str(e.value)
    assert f.name in msg and f"0..{(1 << f.width) - 1}" in msg, \
        f"the message must say what the field can hold: {msg}"
    assert probe.read_mem(reg.addr, reg.size, width=reg.size) == before, \
        "a refused write must not have written anything"


def test_a_field_value_that_fits_is_still_written(svd, probe):
    """The guard must not cost the legitimate case."""
    f = svd.register("PORT4.PODR").fields[0]
    out = svd.write(probe, "PORT4.PODR", fields={f.name: (1 << f.width) - 1})
    assert out["verified"] is True


def test_a_register_value_that_does_not_fit_is_refused_with_guidance(svd, probe):
    reg = svd.register("PORT4.PODR")
    for bad in (1 << (reg.size * 8), -1):
        with pytest.raises(SvdError) as e:
            svd.write(probe, "PORT4.PODR", value=bad)
        # Not an OverflowError reaching the caller as "unexpected error", and
        # the message has to carry the next step rather than just the refusal.
        assert "does not fit" in str(e.value) and "Nothing was written" in str(e.value)


# ---------- loading a second SVD replaces the first (§8.44) ----------
#
# Deliberately built from two tiny SVDs rather than the vendor file: what is
# under test is replace-vs-merge, which needs two *different* parts and not a
# realistic one, and this way it costs milliseconds and runs on a machine that
# has no vendor SVD at all.

def _tiny_svd(device: str, periph: str, base: int) -> str:
    return f"""<?xml version="1.0" encoding="utf-8"?>
<device schemaVersion="1.1" xmlns:xs="http://www.w3.org/2001/XMLSchema-instance">
  <name>{device}</name>
  <version>1.0</version>
  <description>synthetic part for the reconnect test</description>
  <addressUnitBits>8</addressUnitBits>
  <width>32</width>
  <size>32</size>
  <peripherals>
    <peripheral>
      <name>{periph}</name>
      <baseAddress>0x{base:08X}</baseAddress>
      <registers>
        <register>
          <name>REG0</name>
          <addressOffset>0x0</addressOffset>
          <size>32</size>
        </register>
      </registers>
    </peripheral>
  </peripherals>
</device>
"""


@pytest.fixture
def two_parts(tmp_path):
    a = tmp_path / "part_a.svd"
    b = tmp_path / "part_b.svd"
    a.write_text(_tiny_svd("PARTA", "ONLYONA", 0x40000000), encoding="utf-8")
    b.write_text(_tiny_svd("PARTB", "ONLYONB", 0x40010000), encoding="utf-8")
    return a, b


def test_loading_another_SVD_replaces_the_table_it_does_not_merge(two_parts):
    """Reconnecting to a different part must not leave the previous chip's
    registers answering.

    SvdDatabase is a module-level singleton and `load` runs once per connect,
    so accumulating meant read_sfr would return a perfectly plausible number
    for a peripheral this part does not have, instead of the SvdError the
    caller is owed. Same reason connect drops the stage back to 1: facts do
    not travel to another board.
    """
    a, b = two_parts
    db = SvdDatabase(a)
    assert db.register("ONLYONA.REG0").addr == 0x40000000

    db.load(b)

    assert db.register("ONLYONB.REG0").addr == 0x40010000, "the new part must be loaded"
    with pytest.raises(SvdError):
        db.register("ONLYONA.REG0")
    with pytest.raises(SvdError):
        db.peripheral_registers("ONLYONA")


def test_a_failed_load_leaves_the_previous_table_intact(two_parts, tmp_path):
    """Half a table is the same hazard as the wrong table."""
    a, _ = two_parts
    db = SvdDatabase(a)

    with pytest.raises(SvdError):
        db.load(tmp_path / "does_not_exist.svd")

    assert db.loaded and db.register("ONLYONA.REG0").addr == 0x40000000
