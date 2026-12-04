"""ElfInfo: symbol lookup and "address -> function".

Every case here corresponds to a mistake actually made -- and one that gives
no symptom whatsoever.
"""

import pytest

from zephyr_ra_mcp.elf import ElfError, ElfInfo


def test_symbol_lookup_returns_the_address_and_the_size(elf):
    s = elf.symbol("main")
    assert s.addr != 0
    assert s.size > 0
    assert s.kind == "STT_FUNC"


def test_a_symbol_that_is_not_found_must_offer_candidates(elf):
    with pytest.raises(ElfError) as e:
        elf.symbol("SystemCoreClok")          # deliberate typo
    assert "SystemCoreClock" in str(e.value)


def test_function_at_hits_an_address_inside_the_function(elf):
    m = elf.symbol("main")
    assert elf.function_at(m.addr + 4).name == "main"


def test_address_0_belongs_to_no_function(elf):
    """newlib's vfscanf is SHN_ABS, addr 0, size 2132.

    Let it into the index and function_at(0) returns a wrong answer that looks
    entirely reasonable -- and the backtrace of a null deref is exactly what
    looks up addresses near 0.
    """
    assert elf.function_at(0) is None


def test_exc_return_belongs_to_no_function(elf):
    assert elf.function_at(0xFFFFFFF9) is None


def test_every_alias_at_the_same_address_is_listed(elf):
    """Zephyr's exception entry has six symbols at the same address, and every
    one of them has st_size = 0.

    Report just one name and "which kind of fault" looks settled when it is not.
    """
    f = elf.function_at(elf.symbol("z_arm_hard_fault").addr & ~1)
    assert f is not None, ("an assembly function has st_size=0 -- that must not "
                           "be a reason to fail the lookup")
    assert len(f.names) > 1
    assert "z_arm_hard_fault" in f.names
    assert "z_arm_mpu_fault" in f.names
    assert f.name == f.names[0]


def test_the_thumb_bit_is_masked_off(elf):
    """Bit 0 of a function symbol is the Thumb flag, not part of the address."""
    raw = elf.symbol("main").addr
    assert raw & 1, ("main in this ELF should carry the Thumb bit -- otherwise "
                     "this test means nothing")
    assert elf.function_at(raw).addr == raw & ~1


def test_rtt_control_block(elf):
    assert elf.rtt_control_block() != 0


def test_flash_sample_takes_from_the_flash_segment(elf):
    addr, data = elf.flash_sample(256)
    assert addr < 0x20000000, "should take the flash segment, not the RAM load segment"
    assert len(data) == 256


def test_build_id_changes_with_the_contents(tmp_path, elf):
    import shutil
    p = tmp_path / "copy.elf"
    shutil.copy(elf.path, p)
    assert ElfInfo(p).build_id == elf.build_id
    with open(p, "ab") as f:
        f.write(b"x")
    assert ElfInfo(p).build_id != elf.build_id


def test_the_st_value_of_a_tls_symbol_is_not_an_address(elf):
    """Measured: `errno` is STT_TLS with st_value = 0x4 -- that is flash's reset
    vector.

    Read it as an address and you get the vector table's contents as the
    variable's value; write it and you corrupt the vector table, and the board
    will not boot. This actually happened once, so **the lowest layer has to be
    able to answer "this is not an address"**.
    """
    errno = elf.symbol("errno")
    assert errno.kind == "STT_TLS"
    assert errno.is_tls
    assert errno.addr < 0x100, ("the offset looks just like a low address -- "
                                "which is precisely where the danger is")


def test_an_ordinary_global_is_not_tls(elf):
    assert not elf.symbol("SystemCoreClock").is_tls
    assert not elf.symbol("sys_getopt_opterr").is_tls


# ---------------------------------------------------------------
# build_id is cached (it used to recompute SHA-256 on every access, 13 ms).
# Break the invalidation and the "the ELF does not match the firmware on the
# board" detection fails silently -- and that is the only reason it exists.
# ---------------------------------------------------------------

def test_build_id_is_stable_for_the_same_file(elf):
    assert elf.build_id == elf.build_id


def test_build_id_follows_the_file_when_it_changes(elf, tmp_path):
    import os
    import shutil

    p = tmp_path / "zephyr.elf"
    shutil.copy(elf.path, p)
    e = ElfInfo(p)
    before = e.build_id

    with open(p, "ab") as f:            # the contents changed
        f.write(bytes(64))
    os.utime(p, (0, 0))                 # and the mtime is certainly different too

    assert e.build_id != before, ("the cache did not invalidate -- swapping the "
                                  "ELF would go undetected")


# ---------- a name is not unique in an ELF (§8.44) ----------
#
# Keying the symbol dict by name alone let the last one win silently. Measured
# on one firmware: 39 names carry two or more distinct symbols -- `lock` and
# `host_present` are three objects each -- and every one of them is STB_LOCAL,
# i.e. a file-scoped static or a per-translation-unit clone. Two separate
# harms, both without a symptom: write_var picks one of three real objects at a
# real address, and the function index only ever knew one of a cloned
# function's several code spans.

def _ambiguous_names(elf):
    return sorted(elf._ambiguous)


def test_a_name_several_symbols_claim_is_refused_with_the_addresses(elf):
    names = _ambiguous_names(elf)
    if not names:
        pytest.skip("this ELF happens to have no duplicate symbol names")

    name = names[0]
    with pytest.raises(ElfError) as e:
        elf.symbol(name)

    msg = str(e.value)
    # Refuse and list, exactly as backtrace does for duplicate thread names.
    for s in elf._ambiguous[name]:
        assert f"0x{s.addr:08X}" in msg, \
            f"every address carrying the name must be listed: {msg}"
    assert "read_mem" in msg, "the caller needs a way forward, not just a refusal"


def test_binding_settles_a_duplicate_rather_than_refusing(elf):
    """A global that locals merely shadow is not ambiguous.

    ELF binding says a program-wide GLOBAL/WEAK name is what a reference
    resolves to. Refusing those too would break ordinary lookups for no gain.
    """
    assert "main" not in elf._ambiguous
    assert elf.symbol("main").kind == "STT_FUNC"


def test_every_clone_of_a_duplicated_function_is_in_the_address_index(elf):
    """The half of this with no error message at all.

    A cloned static function exists at several addresses. With only one of them
    in the index, an address inside any of the others either falls into the
    neighbouring function's span -- reporting a real function that is simply
    the wrong one -- or resolves to nothing at all.
    """
    dupes = {n: v for n, v in elf._ambiguous.items()
             if all(s.kind == "STT_FUNC" for s in v)}
    if not dupes:
        pytest.skip("this ELF has no duplicated function names")

    name, syms = next(iter(sorted(dupes.items())))
    for s in syms:
        span = elf.function_at(s.addr)
        assert span is not None, \
            f"{name} at 0x{s.addr:08X} is in no span, so the index lost this clone"
        assert name in span.names, \
            (f"0x{s.addr:08X} resolved to {span.names} instead of {name} -- the "
             "index is attributing this clone's code to another function")
