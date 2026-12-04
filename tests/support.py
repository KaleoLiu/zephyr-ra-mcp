"""Constants and helpers shared by the tests.

Deliberately not named conftest: `tests/conftest.py` and `tests/hw/conftest.py`
share a name, pytest loads both, and importing one from the other collides. The
shared things live here, and both sides import this one module.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# server.py loads session.json from $ZEPHYR_RA_PROJECT at import time.
# Without isolation the tests would edit the real session in the user's project
# -- and stage progress is persisted, so one test run could wipe out an actual
# bring-up's progress.
os.environ.setdefault("ZEPHYR_RA_PROJECT",
                      tempfile.mkdtemp(prefix="zra-test-session-"))

# --------------------------------------------------------------------
# Where this machine keeps its artifacts
#
# **No path, part number or board name is checked in.** Those are facts
# about one particular desk, not about this project, and a default that
# names somebody else's chip is the exact failure this suite exists to
# catch: a plausible value from the wrong part passes for the wrong reason.
#
# Order of precedence: the environment variable, then `tests/local_config.json`
# (gitignored -- copy `tests/local_config.example.json` and edit), then
# nothing. Nothing is a perfectly good answer: every path-dependent test
# already skips with a message naming what is missing.
# --------------------------------------------------------------------
_LOCAL_PATH = Path(__file__).parent / "local_config.json"

# **Absent and unparsable must not look the same.** Both end up with an empty
# `_LOCAL`, so every downstream skip says "... or fill in
# tests/local_config.json" -- while the file *is* filled in and one trailing
# comma is the only thing wrong with it. That message names a lever that
# cannot work: the reader goes and edits a file that is already correct, and
# the whole suite keeps skipping. So the parse error is kept and carried into
# the skip texts, and warned about at import as well, because a single bad
# character here silently disables every path-dependent test at once.
_LOCAL_ERROR = ""
try:
    _LOCAL = json.loads(_LOCAL_PATH.read_text(encoding="utf-8"))
except OSError:
    _LOCAL = {}          # simply not there -- the normal fresh-checkout case
except ValueError as e:  # JSONDecodeError, and a bad encoding, are both this
    _LOCAL = {}
    _LOCAL_ERROR = (f"tests/local_config.json exists but is not valid JSON, "
                    f"so it is being ignored entirely ({e})")
    warnings.warn(_LOCAL_ERROR, stacklevel=2)


def _because() -> str:
    """The tail of a skip message: the real reason nothing was configured.

    Appended wherever a message would otherwise tell the reader to fill in a
    file they have already filled in.
    """
    return (" " + _LOCAL_ERROR + ".") if _LOCAL_ERROR else ""


def _cfg(section: str, key: str, env: str, default: str = "") -> str:
    """One setting, from the environment or this machine's local config."""
    return os.environ.get(env) or (_LOCAL.get(section, {}) or {}).get(key) or default


def _path(section: str, key: str, env: str) -> Path:
    """A configured path. Relative ones resolve against the repo root, so a
    local config can say `svd/<part>.svd` without hardcoding a drive.

    An unset one becomes a path that cannot exist rather than the cwd -- the
    tests all check `.exists()` and skip, and `Path("")` resolves to the cwd,
    which would make them run against whatever happens to be there.
    """
    v = _cfg(section, key, env)
    if not v:
        # **The marker must stay a single path component.** The parse error
        # text contains "tests/local_config.json", and folding it in here
        # makes Path split on that slash: `.name` then returns only
        # "local_config.json exists but ...>", and every message that prints
        # the path renders the separator in the host OS's flavour. The
        # reason belongs in the skip *text*, not in the path -- that is what
        # `_because()` is for, and every skip that prints one of these
        # markers appends it.
        return Path("<unset:" + env + ">")
    q = Path(v)
    return q if q.is_absolute() else ROOT / q


ELF_PATH = _path("test", "elf", "ZEPHYR_RA_TEST_ELF")
BUILD_DIR = _path("test", "build_dir", "ZEPHYR_RA_TEST_BUILD_DIR")
APP_PATH = _path("test", "app", "ZEPHYR_RA_TEST_APP")
SVD_PATH = _path("test", "svd", "ZEPHYR_RA_TEST_SVD")
DEVICE = _cfg("test", "device", "ZEPHYR_RA_TEST_DEVICE")
BOARD = _cfg("test", "board", "ZEPHYR_RA_TEST_BOARD")
PROBE_SERIAL = os.environ.get("ZEPHYR_RA_TEST_PROBE")


# --------------------------------------------------------------------
# Specimens for the offline tests
#
# `tests/offline/` verifies **parsers** -- of DWARF, of the SVD, of zephyr.dts
# -- and a parser test needs a *fixed specimen*, not whatever board happens to
# be attached. The two were the same variable until a third part was brought
# up, when running the whole suite with that board's env vars pointed the
# SVD/DTS/DWARF tests at a different chip: 27 failures that said nothing about
# the parsers and everything about a port living at a different address.
#
# So: `ZEPHYR_RA_TEST_*` selects the **board under test** (tests/hw), and
# `ZEPHYR_RA_SPECIMEN_*` selects the **artifacts being parsed** (tests/offline).
# The specimen settings do not follow the board -- deliberately. A specimen
# only has to keep existing on disk; it does not need its board plugged in.
# --------------------------------------------------------------------
SPECIMEN_ELF = _path("specimen", "elf", "ZEPHYR_RA_SPECIMEN_ELF")
SPECIMEN_BUILD_DIR = _path("specimen", "build_dir", "ZEPHYR_RA_SPECIMEN_BUILD_DIR")
SPECIMEN_APP = _path("specimen", "app", "ZEPHYR_RA_SPECIMEN_APP")
SPECIMEN_SVD = _path("specimen", "svd", "ZEPHYR_RA_SPECIMEN_SVD")

# The device the offline expectations were measured against. This exists so
# the specimen can be **relocated** (a different checkout, another machine) --
# not so the parser tests can be pointed at any chip. Several of them pin
# measured content, not just format: a specific port register address, a bit
# that must not be read as another bit, an LED on a specific pin. Aim them at
# another part and they fail about that part, which says nothing about the
# parser.
SPECIMEN_DEVICE = _cfg("specimen", "device", "ZEPHYR_RA_SPECIMEN_DEVICE")


def needs_default_specimen(what: str) -> None:
    """Skip when the specimen has been swapped for a different chip."""
    import pytest
    if not SPECIMEN_DEVICE:
        pytest.skip(
            f"{what} are measured against one specific part, and no specimen "
            f"device is configured. Set ZEPHYR_RA_SPECIMEN_DEVICE, or put one "
            f"in tests/local_config.json (see local_config.example.json)."
            + _because())
    if SPECIMEN_DEVICE not in SPECIMEN_SVD.name:
        pytest.skip(
            f"{what} pin values measured on {SPECIMEN_DEVICE}, but the "
            f"specimen is {SPECIMEN_SVD.name}. ZEPHYR_RA_SPECIMEN_* is for "
            f"relocating that specimen, not for swapping chips -- point it "
            f"back, or use tests/hw to exercise another board.")


# --------------------------------------------------------------------
# Per-board expectations
#
# Every value in here was **measured on that board**, never assumed -- which
# is exactly why it is not checked in. A profile is a fact about somebody's
# desk, and shipping one would offer another engineer a number their part
# never produced. Being another Cortex-M33 does not make two parts the same
# part; it took actually plugging a third one in to find that the rules table
# had quietly been written around the first.
#
# So profiles live in `tests/local_config.json` (gitignored), keyed by the
# Zephyr board name -- the string `west build -b` takes. Recognised keys:
#
#   label          neutral name this board's fixtures are filed under
#   core           e.g. "Cortex-M4"          (from CPUID)
#   breakpoints    from FP_CTRL, not assumed
#   watchpoints    from DWT_CTRL
#   sysclock       Hz, read back off the target
#   i2c_peripheral the SVD's name for it -- not always the obvious one
#   led_pin        measured by watching PODR, not read off a schematic
#
# A missing key means "not measured on this board yet". Tests that need it
# skip with a reason rather than falling back to another board's value: a
# plausible number from the wrong chip is the failure this project keeps
# guarding against, and it would show up as a pass.
# --------------------------------------------------------------------
BOARD_PROFILES: dict[str, dict] = _LOCAL.get("profiles") or {}


def expect(key: str):
    """A measured expectation for the board under test.

    Skips -- loudly, naming what is missing -- rather than borrowing another
    board's number.
    """
    import pytest
    if not BOARD:
        # The branch a fresh checkout always lands in: with no board name
        # there is not even a key to look a profile up by, so saying "no
        # profile for ''" would point at the profiles when the missing thing
        # is one step earlier.
        pytest.skip(
            "no board under test is configured, so there is nothing to look a "
            "measured profile up by. Set ZEPHYR_RA_TEST_BOARD -- or `test.board` "
            "in tests/local_config.json (gitignored; copy "
            "tests/local_config.example.json) -- to the Zephyr board name, and "
            "give that name a `profiles.<board>` block." + _because())
    prof = BOARD_PROFILES.get(BOARD)
    if prof is None:
        pytest.skip(
            f"no measured profile for board {BOARD!r}. Add a `profiles.{BOARD}` "
            f"block to tests/local_config.json (gitignored; copy "
            f"tests/local_config.example.json) once the values have actually "
            f"been read off that board -- do not copy another board's."
            + _because())
    v = prof.get(key)
    if v is None:
        pytest.skip(
            f"{key!r} has not been measured on {BOARD!r} yet. Measure it and "
            f"add it under `profiles.{BOARD}` in tests/local_config.json; "
            f"borrowing another board's value would make this test pass for "
            f"the wrong reason.")
    return v


_APP_ELF_CACHE = {}


def needs_app_symbol(*names: str, why: str = ""):
    """Skip -- loudly -- when the board's application does not define these symbols.

    **The fifth way this suite was pinned to one board (§8.44).** §8.40 gave
    the *measured values* this treatment: `expect()` skips rather than
    borrowing another board's number. The tests that depend on an application
    *symbol* never got it, so on a board whose application does not carry the
    test scaffolding they **fail** where they should **skip** -- and a failure
    reads as "the tool is broken" when the fact is "this board's application
    has no such variable". Measured bringing up a third application: 11 of 87
    hardware tests, all of this one shape (`recurse`, `recurse_fp`,
    `net_poll_count`, `log_const_main`, and the `crash div0/unalign/undef`
    shell commands, none of which that application has).

    Two distinct skip paths, the same separation `expect()` keeps: no board
    ELF configured at all, versus this application not having the symbol.
    """
    import pytest

    if not ELF_PATH or not Path(ELF_PATH).exists():
        pytest.skip(
            f"no ELF for the board under test ({ELF_PATH!r}), so whether its "
            "application defines "
            + ", ".join(repr(n) for n in names)
            + " cannot be established. Set ZEPHYR_RA_TEST_ELF, or `test.elf` in "
              "tests/local_config.json." + _because())

    key = str(ELF_PATH)
    elf = _APP_ELF_CACHE.get(key)
    if elf is None:
        from zephyr_ra_mcp.elf import ElfInfo
        elf = _APP_ELF_CACHE[key] = ElfInfo(ELF_PATH)

    if not names:                 # a bare "is there an app ELF at all" check
        return
    missing = [n for n in names if n not in elf._symbols]
    if missing:
        pytest.skip(
            f"this board's application does not define "
            + ", ".join(repr(n) for n in missing)
            + (f" ({why})" if why else "")
            + ". That is a fact about the application, not about the server -- "
              "add the scaffolding to this board's app if you want this "
              "covered here, but do not point the suite at another board's ELF "
              "to make it pass.")


def app_ram_symbols(count: int, why: str = "") -> list[str]:
    """`count` distinct writable RAM variables that this board's application has.

    Same lesson as `devstate_symbol()`: do not hardcode names. A test that
    needs "some variables to watch" was written against one application's
    networking globals, so on any other application it failed with "no symbol
    named net_poll_count" -- which reads as the tool being broken (§8.44).
    What those tests actually need is *some* symbols, and the board's own ELF
    is where to get them.

    Skips loudly if the application cannot supply that many, rather than
    returning a short list and letting the assertion fail for the wrong
    reason.
    """
    import pytest

    needs_app_symbol(why=why or f"{count} RAM variables to watch")
    elf = _APP_ELF_CACHE[str(ELF_PATH)]
    names = sorted(
        n for n, sym in elf._symbols.items()
        # Writable RAM, a plain object, word-sized, and not one of the
        # duplicated names (those are refused by design -- see ElfInfo.symbol).
        #
        # **Decided by section, not by an address window.** The first version
        # tested `0x20000000 <= addr < 0x30000000`, which is one chip's SRAM
        # base written into a helper whose whole purpose is to be
        # chip-independent -- and a part whose SRAM starts at 0x1FFE0000
        # matched nothing at all, so both callers degraded to a skip and
        # quietly lost coverage they used to have. Sections come from the ELF,
        # so they move with the part.
        if sym.kind == "STT_OBJECT" and sym.size == 4
        and sym.section in ("bss", "datas", "noinit")
        and n not in elf._ambiguous and not n.startswith("_")
    )
    if len(names) < count:
        pytest.skip(
            f"this board's application has only {len(names)} plain word-sized "
            f"RAM variables, and {count} are needed" + (f" ({why})" if why else "")
            + ".")
    return names[:count]


def board_label(board: str = "") -> str:
    """The neutral name a board's recordings are filed under.

    Fixture filenames deliberately do **not** carry a product name. What the
    filename has to do is keep two boards' recordings from overwriting each
    other; which board it was is not something the file has to assert, and
    the actual selection is by `elf_build_id` anyway. A board with no profile
    falls back to its own name -- better a slightly ugly filename than two
    boards silently sharing one.
    """
    b = board or BOARD
    return (BOARD_PROFILES.get(b) or {}).get("label") or b


FIXTURES = Path(__file__).parent / "fixtures"
HW_ENABLED = os.environ.get("ZEPHYR_RA_HW") == "1"


def run(coro):
    """Run an async handler from a synchronous test.

    Deliberately no pytest-asyncio: all that is needed here is "run one
    coroutine to completion", and an extra dependency buys nothing.
    """
    return asyncio.run(coro)


def fixture_files(name: str) -> list[Path]:
    """Every recording of `name`, one per board (`<name>.<label>.json`)."""
    return sorted(FIXTURES.glob(f"{name}.*.json"))


def load_fixture(name: str, build_id: str | None = None) -> dict:
    """Load the recording of `name` made against `build_id`.

    Fixtures are per board: `unwind_idle.target_a.json`,
    `unwind_idle.target_c.json`. Selecting by `elf_build_id` rather than by
    the label means the choice is made by **the thing that actually has to
    match** -- rebuild one board's firmware and only that board's recording
    goes stale, which is exactly what should happen.

    When nothing matches, skip and list what *is* on disk with its build_id.
    A bare "fixture is stale" tells you nothing about which one to re-record.
    """
    import pytest
    cands = fixture_files(name)
    if not cands:
        pytest.skip(f"no recordings of {name} in {FIXTURES}")
    loaded = [(p, json.loads(p.read_text(encoding="utf-8"))) for p in cands]
    if build_id is None:
        return loaded[0][1]
    for p, fx in loaded:
        if fx.get("elf_build_id") == build_id:
            # Which board this came from -- lets a test find the sibling
            # recording of the same scene (e.g. the fault decode that goes
            # with an unwind) instead of guessing from the ELF path.
            fx["_target"] = p.name.split(".")[-2]
            return fx
    have = ", ".join(f"{p.name}={fx.get('elf_build_id', '?')[:12]}"
                     for p, fx in loaded)
    pytest.skip(
        f"no recording of {name} matches the specimen ELF "
        f"({build_id[:12]}). On disk: {have}. Re-record with "
        f"`python tests/record_fixtures.py` against the matching board.")


# ---------- for the hardware tests ----------

def call(tool: str, **args) -> dict:
    from zephyr_ra_mcp import server
    return json.loads(run(server.call_tool(tool, args))[0].text)


async def acall(tool: str, **args) -> dict:
    """Same as `call`, but does not open an event loop of its own.

    The real MCP server's loop lives for the whole process, which is what lets
    the background pump keep draining RTT between calls. If a test opens one
    `asyncio.run` per call, the pump is only alive while a call is in progress
    -- that is not the server's behaviour. To verify properties like "it drains
    between calls too", write the whole scenario as one coroutine and run it
    with this function.
    """
    from zephyr_ra_mcp import server
    return json.loads((await server.call_tool(tool, args))[0].text)


def climb_to(stage: int) -> int:
    """Pass the stages in order up to `stage`. Returns the stage actually reached.

    **Every stage must be asserted, not merely called.** This used to throw away
    `stage_verify`'s return value, so when a stage failed the climb stopped there
    quietly, still returned a number, and the test carried on -- the real failure
    surfaced a few lines later wearing a completely different face.

    Measured (2026-08-27): stage 3 did not pass, the climb stopped at 3, and the
    test then got "Tool 'send_shell' is not available at the current stage (3)".
    The message is not wrong, but it points at gating, while what was actually
    broken was the log-timestamp verifier -- the evidence was right there in
    `stage_verify`'s return value, and it had been thrown away.
    """
    from zephyr_ra_mcp import server
    for sid in range(stage):
        d = call("stage_verify", stage_id=sid)
        assert d.get("passed"), (
            f"climbing to stage {stage} got stuck at stage {sid}: "
            f"{d.get('evidence') or d.get('error')}")
    return server.SESSION.stage


def reset_and_climb(stage: int = 6) -> int:
    """Put the board back into a clean running state before climbing stages.

    A previous test may have left the CPU halted on a fault or a breakpoint --
    that makes stage 3 (log timestamps advancing) fail, and the failure looks
    like the log channel is broken.
    """
    from zephyr_ra_mcp import server
    call("reset", halt_after=False)
    run(asyncio.sleep(2.0))
    server.SESSION.stage = 0
    server.SESSION.stage_passed = []
    server.SESSION.stage_overrides = {}
    return climb_to(stage)


def devstate_symbol(elf) -> str:
    """Find a `__devstate_dts_ord_*` that really exists (device_state, has bitfields).

    Do not hardcode the ordinal. These names come from the devicetree device
    ordinal -- one more node in the firmware (measured: adding a ramdisk0) shifts
    the ordinals and the symbol you picked simply disappears. What the test
    verifies is "are the bitfields parsed correctly", not that one particular
    ordinal exists.

    The consequence of hardcoding was measured: the test died on
    `'NoneType' object is not subscriptable`, a message that says nothing at all
    about the devicetree having changed.
    """
    hits = elf.search("__devstate_dts_ord_", limit=200)
    if not hits:
        raise AssertionError(
            "No __devstate_dts_ord_* symbol at all in the ELF. That means the "
            "firmware has no devicetree devices, or this ELF is not a build of "
            "this project.")
    # Take the lowest ordinal, so failure messages stay stable across builds
    def _ord(s):
        tail = s.name.rsplit("_", 1)[-1]
        return int(tail) if tail.isdigit() else 1 << 30
    return min(hits, key=_ord).name
