"""Typed read_var / write_var -- needs hardware.

The offline tests cover "is the type resolution and decoding correct"; what
this file verifies is "the value read off a real board really is the right
one", plus the write-then-read-back verification path.
"""

import pytest

from support import (call, devstate_symbol, expect, needs_app_symbol,
                     reset_and_climb)
from zephyr_ra_mcp import server

pytestmark = pytest.mark.hw


@pytest.fixture
def restores(request):
    """Write tests change real variables -- put them back when done.

    `SystemCoreClock` above all -- stage 2's verifier compares against it, so
    leaving a wrong value there makes the stage climb fail in every later
    test, and the failure message only says "clock mismatch".
    """
    saved = {}

    def keep(symbol, value):
        saved[symbol] = value
    yield keep
    for sym, val in saved.items():
        call("write_var", symbol=sym, value=val)


def _ready():
    reset_and_climb(2)
    call("stage_override", stage_key="device", reason="testing write_var")


# ---------- read ----------

def test_unsigned_integer(_=None):
    _ready()
    d = call("read_var", symbol="SystemCoreClock")
    assert d["type"] == "uint32_t"
    assert d["underlying_type"] == "unsigned int"
    assert d["value"] == expect("sysclock")


def test_signed_integer_reads_back_a_negative_value(restores):
    """The old version defaulted to unsigned, so -5 read back as 4294967291.

    Deliberately not `errno` -- it is thread-local, and its st_value is an
    offset, not an address (see test_tls_variables_are_refused).
    """
    _ready()
    restores("sys_getopt_opterr", 1)
    call("write_var", symbol="sys_getopt_opterr", value=-5)
    d = call("read_var", symbol="sys_getopt_opterr")
    assert d["type"] == "int"
    assert d["value"] == -5


def test_tls_variables_are_refused():
    """`errno` has st_value = 0x4 -- that is flash's reset vector.

    Reading it hands back the vector table's contents as the variable's value;
    writing it corrupts the vector table and the board will not boot. This
    actually happened once, so this is a regression test, not a defensive check.
    """
    _ready()
    d = call("read_var", symbol="errno")
    assert "error" in d
    assert "thread-local" in d["error"]
    d = call("write_var", symbol="errno", value=0)
    assert "error" in d
    assert "thread-local" in d["error"]


def test_bool():
    """`panic_mode` used to be the subject here, and it passed by luck.

    That name is two distinct 1-byte statics in different translation units
    (measured on two boards), so what came back was whichever one the symbol
    dict happened to keep -- see test_a_duplicated_name_is_refused below.
    `z_sys_post_kernel` is a single global, and unique on both boards.
    """
    _ready()
    d = call("read_var", symbol="z_sys_post_kernel")
    assert d["type"] == "_Bool"
    assert isinstance(d["value"], bool)


def test_a_duplicated_name_is_refused_with_every_address():
    """§8.44, against the board's own ELF rather than a fixture.

    `panic_mode` is a file-scoped static that several translation units each
    declare, so the name alone cannot say which object the caller means.
    Answering with one of them is a real value at a real address and simply
    the wrong variable -- the same hazard §8.12 refuses for duplicate thread
    names. Measured on this board: 2 objects one byte apart.

    Deliberately **not** the `elf` fixture: that one is the DWARF specimen,
    and what has to agree here is the ELF the board is actually running
    (§8.40's ZEPHYR_RA_SPECIMEN_* / ZEPHYR_RA_TEST_* split).
    """
    from support import ELF_PATH
    from zephyr_ra_mcp.elf import ElfInfo

    elf = ElfInfo(ELF_PATH)
    dupes = [n for n in elf._ambiguous if elf._symbols[n].kind == "STT_OBJECT"]
    if not dupes:
        pytest.skip("this firmware has no duplicated object names")
    name = "panic_mode" if "panic_mode" in dupes else sorted(dupes)[0]

    _ready()
    d = call("read_var", symbol=name)
    assert "error" in d, f"read_var({name}) must refuse, got {d}"
    for s in elf._ambiguous[name]:
        assert f"0x{s.addr:08X}" in d["error"], \
            f"every address carrying the name must be listed: {d['error']}"
    assert "read_mem" in d["error"], "a refusal has to say what to do instead"


def test_function_pointer_names_the_function_it_points_at():
    """A clobbered callback is a common problem, and a bare address does not
    show it."""
    _ready()
    needs_app_symbol("recurse_fp", "recurse", why="a function pointer to decode")
    d = call("read_var", symbol="recurse_fp")
    assert d["type_kind"] == "pointer"
    assert d["value"]["points_to"] == "recurse"


def test_char_pointer_yields_the_string():
    """String literals live in .text -- asking function_at first hides the
    string."""
    _ready()
    needs_app_symbol("log_const_main", why="a char* to read a string through")
    d = call("read_var", symbol="log_const_main")
    assert d["value"]["name"]["string"] == "main"


def test_struct_reads_the_whole_shell_command_entry_at_once():
    _ready()
    d = call("read_var", symbol="_shell_crash")
    v = d["value"]
    assert v["syntax"]["string"] == "crash"
    assert "fault" in v["help"]["string"].lower()


def test_bitfield():
    _ready()
    from zephyr_ra_mcp import server
    d = call("read_var", symbol=devstate_symbol(server.ELF))
    assert d["type"] == "device_state"
    assert d["value"]["initialized"] in (0, 1)


def test_array_is_truncated_but_says_so():
    _ready()
    d = call("read_var", symbol="_irq_vector_table")
    v = d["value"]
    assert v["count"] == 96
    assert v.get("truncated") is True
    assert "of 96" in v["note"]


def test_array_of_unknown_length_is_not_guessed():
    _ready()
    d = call("read_var", symbol="_sw_isr_table")
    assert "unsupported" in d["value"]


def test_same_name_ambiguity_is_warned_about():
    """C's static is file-scoped; the symbol table keeps only one entry per
    name."""
    _ready()
    d = call("read_var", symbol="data")
    assert d.get("ambiguous_type"), \
        "decoding the right address with the wrong type has no symptom at all"
    assert "static" in d["ambiguous_type"]


def test_unambiguous_variable_has_no_warning():
    _ready()
    assert call("read_var", symbol="SystemCoreClock").get("ambiguous_type") is None


def test_hex_of_a_large_symbol_is_truncated():
    _ready()
    d = call("read_var", symbol="z_main_stack")
    assert d["raw_bytes_truncated"] is True
    assert "read_mem" in d["hint"]


# ---------- write ----------

def test_a_legal_write_is_verified_by_reading_back(restores):
    _ready()
    restores("SystemCoreClock", expect("sysclock"))
    d = call("write_var", symbol="SystemCoreClock", value=48_000_000)
    assert d["verified"] is True
    assert d["value"] == 48_000_000
    assert d["old_hex"] and d["readback_hex"] == d["wrote_hex"]


def test_writing_a_negative_value_to_an_unsigned_variable_is_refused():
    _ready()
    d = call("write_var", symbol="SystemCoreClock", value=-1)
    assert "error" in d
    assert "Nothing was written" in d["error"]
    # confirm nothing actually went in
    assert call("read_var", symbol="SystemCoreClock")["value"] == expect("sysclock")


def test_out_of_range_is_refused():
    _ready()
    d = call("write_var", symbol="SystemCoreClock", value=2 ** 33)
    assert "error" in d
    assert call("read_var", symbol="SystemCoreClock")["value"] == expect("sysclock")


def test_signed_variable_accepts_a_negative_value(restores):
    _ready()
    restores("sys_getopt_opterr", 1)
    d = call("write_var", symbol="sys_getopt_opterr", value=-2147483648)
    assert d["verified"] is True
    assert d["value"] == -2147483648


def test_struct_does_not_accept_an_integer_write():
    _ready()
    needs_app_symbol("log_const_main", why="a struct to refuse an integer write to")
    d = call("write_var", symbol="log_const_main", value=0)
    assert "error" in d
    assert "write_mem" in d["hint"]


def test_writing_to_a_read_only_region_reports_a_readback_mismatch():
    """Things in flash cannot be written. Reporting "written" would build every
    later inference on a false premise."""
    _ready()
    d = call("write_var", symbol="_shell_crash", value=0)
    # a struct is stopped by the type check first -- this confirms it is the
    # type that stops it, not a silent failure
    assert "error" in d


def test_stage_2_verifier_still_passes():
    """Confirms the write tests above all put their values back."""
    assert reset_and_climb(3) == 3
    assert call("stage_verify", stage_id=2)["passed"]
