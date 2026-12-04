"""DWARF type resolution and decoding.

Most of this needs no board: the types come from the ELF and decoding is a pure
function. Only "what is the value" needs hardware.
"""

import struct

import pytest

from support import devstate_symbol, run
from zephyr_ra_mcp import server
from zephyr_ra_mcp.dwarftype import MAX_ARRAY, TypeDb, type_db
from zephyr_ra_mcp.elf import ElfError


@pytest.fixture(scope="module")
def db(elf):
    return type_db(elf)


# ---------- type resolution ----------

def test_a_typedef_keeps_its_display_name_and_names_the_underlying_type(db):
    t = db.describe("SystemCoreClock")
    assert t["kind"] == "base"
    assert t["name"] == "uint32_t", "uint32_t reads better than unsigned int -- keep it"
    assert t["underlying"] == "unsigned int"
    assert t["size"] == 4
    assert t["encoding"] == "unsigned"


def test_an_inner_typedef_does_not_overwrite_the_outer_name(db):
    """uint32_t -> __uint32_t -> unsigned int -- the display name should be the
    outermost one."""
    t = db.describe("timer_core_last_cycle")
    assert t["name"] == "uint64_t"
    assert t["underlying"] == "long long unsigned int"


def test_signed_and_unsigned_are_told_apart(db):
    assert db.describe("errno")["encoding"] == "signed"
    assert db.describe("SystemCoreClock")["encoding"] == "unsigned"


def test_bool(db):
    t = db.describe("panic_mode")
    assert t["encoding"] == "boolean"
    assert t["size"] == 1


def test_a_function_pointer_is_not_displayed_as_None(db):
    t = db.describe("recurse_fp")
    assert t["kind"] == "pointer"
    assert t["name"] and "None" not in t["name"]
    assert t["target_kind"] == "subroutine_type"


def test_an_array_carries_its_element_type_and_length(db):
    t = db.describe("_irq_vector_table")
    assert t["kind"] == "array"
    assert t["count"] == 96
    assert t["element"]["size"] == 4


def test_a_struct_carries_its_member_offsets(db):
    t = db.describe("log_const_main")
    assert t["kind"] == "struct"
    names = [m["name"] for m in t["members"]]
    assert "level" in names
    for m in t["members"]:
        assert m["offset"] is not None


def test_a_bitfield_records_its_bit_information(db, elf):
    t = db.describe(devstate_symbol(elf))
    assert t["kind"] == "struct"
    bf = [m for m in t["members"] if m.get("bit_size") is not None]
    assert bf, "device_state should have bitfield members"
    assert all(m.get("bit_offset") is not None
               or m.get("data_bit_offset") is not None for m in bf)


def test_union(db):
    assert db.describe("sub_crash")["kind"] == "union"


def test_a_variable_that_does_not_exist_returns_None(db):
    assert db.describe("definitely_not_a_variable_xyz") is None


# ---------- decoding ----------

def test_decoding_an_unsigned_number(db):
    t = db.describe("SystemCoreClock")
    assert db.decode((120_000_000).to_bytes(4, "little"), t) == 120_000_000


def test_a_negative_signed_value_does_not_become_a_huge_positive_one(db):
    """This is the whole reason this layer exists. The old decode_scalar
    defaulted to unsigned, so -1 read back as 4294967295 -- not a precision
    problem, **a wrong value**."""
    t = db.describe("errno")
    assert db.decode((-1).to_bytes(4, "little", signed=True), t) == -1
    assert db.decode((-2147483648).to_bytes(4, "little", signed=True), t) \
        == -2147483648


def test_decoding_a_bool(db):
    t = db.describe("panic_mode")
    assert db.decode(b"\x00", t) is False
    assert db.decode(b"\x01", t) is True
    assert db.decode(b"\x7f", t) is True


def test_decoding_floats():
    f32 = {"kind": "base", "size": 4, "encoding": "float", "name": "float"}
    f64 = {"kind": "base", "size": 8, "encoding": "float", "name": "double"}
    assert TypeDb.__dict__["_decode_base"].__func__(
        struct.pack("<f", 1.5), 4, "float") == pytest.approx(1.5)
    assert TypeDb.__dict__["_decode_base"].__func__(
        struct.pack("<d", -0.25), 8, "float") == pytest.approx(-0.25)
    assert "unsupported" in TypeDb.__dict__["_decode_base"].__func__(
        b"\x00" * 2, 2, "float")


def test_a_pointer_into_a_known_function_says_so(db, elf):
    t = db.describe("recurse_fp")
    addr = elf.symbol("recurse").addr
    v = db.decode(addr.to_bytes(4, "little"), t)
    assert v["points_to"] == "recurse"


def test_a_NULL_pointer(db):
    v = db.decode(b"\x00" * 4, db.describe("recurse_fp"))
    assert v["note"] == "NULL"
    assert "points_to" not in v


def test_a_char_pointer_can_have_its_string_pulled_out(db):
    t = db.describe("sys_getopt_optarg")
    assert t["kind"] == "pointer"
    v = db.decode((0x1000).to_bytes(4, "little"), t,
                  read_mem=lambda a, n: b"hello\x00rest")
    assert v["string"] == "hello"


def test_a_failed_string_read_does_not_break_the_whole_decode(db):
    t = db.describe("sys_getopt_optarg")

    def boom(a, n):
        raise RuntimeError("cannot read")

    v = db.decode((0x1000).to_bytes(4, "little"), t, read_mem=boom)
    assert "string" not in v
    assert v["value"] == "0x00001000"


def test_non_text_is_not_forced_into_a_string(db):
    t = db.describe("sys_getopt_optarg")
    v = db.decode((0x1000).to_bytes(4, "little"), t,
                  read_mem=lambda a, n: b"\x01\x02\x03\x00")
    assert "string" not in v, "decoding it into garbage is worse than not decoding it"


def test_array_decoding_and_truncation(db):
    t = db.describe("_irq_vector_table")
    raw = b"".join((i).to_bytes(4, "little") for i in range(96))
    v = db.decode(raw, t)
    assert v["count"] == 96
    assert len(v["values"]) == MAX_ARRAY
    assert v["truncated"] is True
    assert v["values"][:3] == [0, 1, 2]


def test_an_array_of_unknown_length_is_not_guessed_at(db):
    """_sw_isr_table is generated by the linker -- DWARF has no length for it."""
    t = db.describe("_sw_isr_table")
    v = db.decode(b"\x00" * 64, t)
    assert "unsupported" in v


def test_a_char_array_is_read_as_a_string():
    t = {"kind": "array", "count": 8, "size": 8,
         "element": {"kind": "base", "size": 1, "encoding": "unsigned_char"}}
    db_ = TypeDb.__new__(TypeDb)
    v = TypeDb.decode(db_, b"ok\x00\x00\x00\x00\x00\x00", t)
    assert v["string"] == "ok"


def test_enum_valid_and_invalid_values():
    t = {"kind": "enum", "size": 4, "name": "state",
         "enumerators": {0: "IDLE", 1: "RUN"}}
    db_ = TypeDb.__new__(TypeDb)
    assert TypeDb.decode(db_, (1).to_bytes(4, "little"), t)["name"] == "RUN"
    bad = TypeDb.decode(db_, (9).to_bytes(4, "little"), t)
    assert bad["name"] is None
    assert "not a valid value" in bad["note"], \
        "making up a name would hide an invalid state completely"


def test_decoding_a_bitfield():
    """DWARF 4: bit_offset counts from the MSB of the storage unit."""
    m = {"name": "f", "offset": 0, "bit_size": 3, "bit_offset": 5,
         "storage_size": 1, "type": {"encoding": "unsigned", "size": 1}}
    t = {"kind": "struct", "size": 1, "members": [m]}
    db_ = TypeDb.__new__(TypeDb)
    # bit_offset=5, bit_size=3, unit=8 -> the low 3 bits
    assert TypeDb.decode(db_, b"\x05", t)["f"] == 5
    assert TypeDb.decode(db_, b"\x07", t)["f"] == 7


def test_a_signed_bitfield():
    m = {"name": "f", "offset": 0, "bit_size": 4, "bit_offset": 4,
         "storage_size": 1, "type": {"encoding": "signed", "size": 1}}
    t = {"kind": "struct", "size": 1, "members": [m]}
    db_ = TypeDb.__new__(TypeDb)
    assert TypeDb.decode(db_, b"\x0f", t)["f"] == -1


def test_a_member_beyond_the_bytes_that_were_read_is_not_decoded_anyway():
    t = {"kind": "struct", "size": 8,
         "members": [{"name": "a", "offset": 4,
                      "type": {"kind": "base", "size": 4,
                               "encoding": "unsigned"}}]}
    db_ = TypeDb.__new__(TypeDb)
    assert "unsupported" in TypeDb.decode(db_, b"\x00" * 4, t)["a"]


# ---------- same-name ambiguity ----------

def test_the_same_type_across_many_CUs_is_not_ambiguity(db):
    """Every CU carries its own copy of the type DIEs -- the one uint32_t is
    121 different offsets across 121 CUs. Comparing DIE offsets misjudges
    perfectly normal things as ambiguous."""
    assert db.is_ambiguous("SystemCoreClock") is False
    assert db.is_ambiguous("_kernel") is False


def test_a_genuine_same_name_different_type_clash_is_caught(db):
    """C's static is file-scoped -- different .c files can hold different
    things under the same name."""
    assert db.is_ambiguous("data") is True
    v = db.variants("data")
    assert len(v) > 1


def test_variants_does_not_mislead_when_there_is_no_ambiguity(db):
    assert db.is_ambiguous("errno") is False


# ---------- type checks before writing ----------

def test_an_unsigned_type_refuses_a_negative_value():
    t = {"kind": "base", "encoding": "unsigned", "name": "uint32_t", "size": 4}
    with pytest.raises(Exception) as e:
        server._encode_for_write(-1, t, 4)
    assert "outside the range" in str(e.value)
    assert "Nothing was written" in str(e.value)


def test_an_unsigned_type_refuses_an_out_of_range_value():
    t = {"kind": "base", "encoding": "unsigned", "name": "uint32_t", "size": 4}
    with pytest.raises(Exception):
        server._encode_for_write(2 ** 32, t, 4)
    assert server._encode_for_write(2 ** 32 - 1, t, 4) == b"\xff" * 4


def test_a_signed_type_accepts_negative_values():
    t = {"kind": "base", "encoding": "signed", "name": "int", "size": 4}
    assert server._encode_for_write(-5, t, 4) == (-5).to_bytes(4, "little",
                                                               signed=True)
    with pytest.raises(Exception):
        server._encode_for_write(-(2 ** 31) - 1, t, 4)


def test_writing_a_bool():
    t = {"kind": "base", "encoding": "boolean", "name": "_Bool", "size": 1}
    assert server._encode_for_write(True, t, 1) == b"\x01"
    assert server._encode_for_write(0, t, 1) == b"\x00"


def test_writing_a_float():
    t = {"kind": "base", "encoding": "float", "name": "float", "size": 4}
    assert server._encode_for_write(1.5, t, 4) == struct.pack("<f", 1.5)


def test_an_enum_refuses_an_invalid_value():
    t = {"kind": "enum", "name": "state", "size": 4,
         "enumerators": {0: "IDLE", 1: "RUN"}}
    assert server._encode_for_write(1, t, 4) == (1).to_bytes(4, "little")
    with pytest.raises(Exception) as e:
        server._encode_for_write(9, t, 4)
    assert "Valid values" in str(e.value)


def test_a_struct_does_not_accept_an_integer_write(monkeypatch, elf):
    """Overwriting a stretch of struct with one integer is the single easiest
    way to make every later inference wrong."""
    import json
    monkeypatch.setattr(server, "ELF", elf)
    monkeypatch.setattr(server.SESSION, "stage", 8)
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})

    class FakeProbe:
        def read_mem(self, *a, **k):
            return b"\x00" * 8

        def write_mem(self, *a, **k):
            raise AssertionError("this must never be written")

    monkeypatch.setattr(server, "PROBE", FakeProbe())
    d = json.loads(run(server.call_tool(
        "write_var", {"symbol": "log_const_main", "value": 0}))[0].text)
    assert "error" in d
    assert "struct" in d["error"]
    assert "write_mem" in d["hint"]


# ---------- the memory shape of the index (§8.18) ----------

def test_the_index_stores_offsets_not_DIE_objects(db):
    """Storing DIE objects means materializing the whole of DWARF -- measured
    at 3.4 million objects and 500 MB, of which only a few dozen are ever
    actually looked up."""
    db.describe("SystemCoreClock")            # force the index to be built
    assert db._index, "the index should be built by now"
    assert all(isinstance(v, int) for v in db._index.values()),         "the index's values must be DIE offsets"
    assert all(isinstance(o, int)
               for offs in db._candidates.values() for o in offs),         "same-name candidates hold offsets only, too"


def test_no_DIE_or_abbrev_cache_is_left_behind_after_a_lookup(db):
    """pyelftools caches parsed DIEs and abbrev tables on the CU / DWARFInfo,
    and `release_cu` clears their **private fields**. If those names ever
    change, nothing raises -- it just silently goes back to 500 MB. So this
    asserts "they really are empty", to make it speak up."""
    db.describe("_kernel")
    db.is_ambiguous("data")
    db.variants("data")
    dw = db._dw
    assert dw._cu_cache, \
        "the CUs themselves stay (only a few hundred; they find a DIE by offset)"
    assert sum(len(cu._dielist) for cu in dw._cu_cache) == 0,         "DIEs must not stay in the CU's cache"
    assert sum(len(cu._diemap) for cu in dw._cu_cache) == 0
    assert dw._abbrevtable_cache == {}, "abbrev tables get released once scanned, too"
    assert not any("_abbrev_table" in cu.__dict__ for cu in dw._cu_cache)


def test_frozen_during_the_scan_and_always_unfrozen_at_the_end(elf):
    """`gc.freeze()` takes the scan's peak from 431 MB down to 131 MB (with the
    SVD already loaded).

    But a missing `unfreeze` raises nothing -- the existing objects stay in the
    permanent generation **forever** and are never collected again, and the
    only symptom is "memory mysteriously grows over a long run". The failure
    path is asserted here as well.
    """
    import gc

    d = TypeDb(elf)

    def boom():
        assert gc.get_freeze_count() > 0, "the scan should be running frozen"
        raise RuntimeError("blew up halfway through the scan")

    d._scan_variable_dies = boom
    with pytest.raises(RuntimeError):
        d._build_index()
    assert gc.get_freeze_count() == 0, \
        "the scan must unfreeze when it ends -- failures included"


def test_describe_does_not_reparse_on_a_repeated_lookup(db):
    """The price of an index that holds no DIEs is reparsing on every lookup,
    so the result has to be cached."""
    assert db.describe("_kernel") is db.describe("_kernel")


def test_the_type_description_cache_has_a_ceiling(elf):
    """The `attempts` lesson (§8.16) applies here too: an unbounded cache never
    raises, it just gets slower and fatter."""
    d = TypeDb(elf)
    d._index = {}                 # only the caching behaviour, no real index build
    for i in range(TypeDb.DESC_CACHE_MAX + 50):
        assert d.describe(f"definitely_not_a_variable_{i}") is None
    assert len(d._desc_cache) <= TypeDb.DESC_CACHE_MAX


# ---------- caching ----------

def test_cached_by_build_id(elf, tmp_path):
    import shutil
    from zephyr_ra_mcp.elf import ElfInfo
    assert type_db(elf) is type_db(elf)
    p = tmp_path / "copy.elf"
    shutil.copy(elf.path, p)
    with open(p, "ab") as f:
        f.write(b"x")
    other = ElfInfo(p)
    assert type_db(other) is not type_db(elf), \
        "once the ELF changes, the old types must not be used to read the new firmware"


def test_the_missing_ELF_error_mentions_build(tmp_path):
    from zephyr_ra_mcp.elf import ElfError, ElfInfo
    with pytest.raises(ElfError) as e:
        ElfInfo(tmp_path / "missing.elf")
    assert "build" in str(e.value)


def test_a_TLS_variable_is_refused_before_any_read_or_write(monkeypatch, elf):
    """The address is a TLS offset, so accessing it is writing memory at
    random -- refuse before touching hardware at all."""
    import json
    monkeypatch.setattr(server, "ELF", elf)
    monkeypatch.setattr(server.SESSION, "stage", 8)
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})

    class NoTouch:
        def read_mem(self, *a, **k):
            raise AssertionError("hardware must not be touched")

        def write_mem(self, *a, **k):
            raise AssertionError("hardware must not be touched")

    monkeypatch.setattr(server, "PROBE", NoTouch())
    for tool, args in (("read_var", {"symbol": "errno"}),
                       ("write_var", {"symbol": "errno", "value": 0})):
        d = json.loads(run(server.call_tool(tool, args))[0].text)
        assert "error" in d
        assert "thread-local" in d["error"]
        assert "TLS" in d["error"]


# ---------------------------------------------------------------
# anonymous union / struct
#
# C's semantics put an anonymous member directly in the outer scope
# (`thread->base.prio`). Wrapping it under a `None` key had two consequences:
# with two anonymous members at the same level, the later one silently
# overwrites the earlier; and `None` mixed with `str` in one dict cannot be
# sorted, so the downstream hash throws TypeError -- what the caller sees is an
# "unexpected error", a message pointing in completely the wrong direction.
# Measured: read_var("z_main_thread") fell over entirely because of this.
# ---------------------------------------------------------------

def _decode(db, t, raw):
    return db.decode(raw, t)


def test_anonymous_members_are_flattened_into_the_outer_struct(db):
    t = {
        "kind": "struct", "name": "has_an_anonymous_member", "size": 8,
        "members": [
            {"name": None, "offset": 0, "type": {
                "kind": "struct", "name": None, "size": 4,
                "members": [
                    {"name": "prio", "offset": 0, "type": {
                        "kind": "base", "name": "int8_t", "size": 1,
                        "encoding": "signed"}},
                ]}},
            {"name": "the_one_after", "offset": 4, "type": {
                "kind": "base", "name": "uint32_t", "size": 4,
                "encoding": "unsigned"}},
        ],
    }
    v = _decode(db, t, bytes([7, 0, 0, 0, 1, 0, 0, 0]))
    assert None not in v, f"an anonymous member must not use None as its key: {v}"
    assert v["prio"] == 7, v
    assert v["the_one_after"] == 1, v


def test_two_anonymous_members_do_not_overwrite_each_other(db):
    """Both used to land under None, and the later one silently overwrote the
    earlier."""
    def anon(off, field):
        return {"name": None, "offset": off, "type": {
            "kind": "struct", "name": None, "size": 4,
            "members": [{"name": field, "offset": 0, "type": {
                "kind": "base", "name": "uint32_t", "size": 4,
                "encoding": "unsigned"}}]}}

    t = {"kind": "struct", "name": "two_anonymous", "size": 8,
         "members": [anon(0, "first"), anon(4, "second")]}
    v = _decode(db, t, bytes([1, 0, 0, 0, 2, 0, 0, 0]))
    assert v.get("first") == 1, v
    assert v.get("second") == 2, v


def test_a_decoded_struct_can_be_serialized_as_is(db):
    """With None as a key, sort_keys blows up -- and downstream really does use
    it that way."""
    import json

    t = {"kind": "struct", "name": "s", "size": 4,
         "members": [
             {"name": None, "offset": 0, "type": {
                 "kind": "struct", "name": None, "size": 2,
                 "members": [{"name": "a", "offset": 0, "type": {
                     "kind": "base", "name": "uint16_t", "size": 2,
                     "encoding": "unsigned"}}]}},
             {"name": "b", "offset": 2, "type": {
                 "kind": "base", "name": "uint16_t", "size": 2,
                 "encoding": "unsigned"}},
         ]}
    v = _decode(db, t, bytes([1, 0, 2, 0]))
    json.dumps(v, sort_keys=True)      # must not throw TypeError
