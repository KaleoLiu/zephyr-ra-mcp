"""building.py: DTS queries, build-output extraction, workspace lookup (Phase F)."""

import pathlib

import pytest

from support import SPECIMEN_APP as APP_PATH, SPECIMEN_BUILD_DIR as BUILD_DIR
from zephyr_ra_mcp import building, server


# ---------- devicetree ----------

def test_node_path_and_origin_must_both_be_present(dts_nodes):
    hits = building.query_dts(dts_nodes, "/soc/iic0@40053000")
    assert len(hits) == 1
    n = hits[0]
    assert n["label"] == "iic0"
    assert "ra6-cm4-common.dtsi" in n["defined_in"]


def test_can_query_by_label(dts_nodes):
    assert building.query_dts(dts_nodes, "iic0")[0]["path"] == "/soc/iic0@40053000"


def test_can_query_by_compatible(dts_nodes):
    hits = building.query_dts(dts_nodes, "renesas,ra-iic")
    assert hits and all("iic" in h["path"] for h in hits)


def test_a_node_without_status_counts_as_okay(dts_nodes):
    """That is simply what the devicetree spec says. Returning nothing would
    make the caller think it is "unsure"."""
    led = building.query_dts(dts_nodes, "led1")[0]
    assert "status" not in led["props"]
    assert led["status"] == "okay"


def test_disabled_nodes_are_reported_as_they_are(dts_nodes):
    """Cross-checks against stage 6 reading all-ones (module stop)."""
    assert building.query_dts(dts_nodes, "iic0")[0]["status"] == "disabled"


def test_led_pin_matches_what_was_measured(dts_nodes):
    """Independent evidence that the LED is on pin 3 -- the second source for
    that byte-access bug."""
    led = building.query_dts(dts_nodes, "led1")[0]
    assert "ioport4" in led["props"]["gpios"]
    assert "0x3" in led["props"]["gpios"]


def test_property_values_spanning_lines_are_not_truncated(dts_nodes):
    root = building.query_dts(dts_nodes, "/")[0]
    # A multi-line `compatible` must survive intact. Asserted by prefix on
    # purpose: what is under test is that the join did not truncate, not
    # which part the specimen happens to be.
    #
    # The threshold is >= 2, and that is the whole point of the test. The
    # specimen's root lists a part-specific compatible on the first line and
    # the family compatible on the second, and *both* begin with the prefix.
    # So >= 1 would pass on exactly the regression this test is named after:
    # keep only the first line and the value still contains the prefix once.
    # Two occurrences can only come from two lines having been joined.
    assert root["props"]["compatible"].count("renesas,ra") >= 2, (
        "the multi-line compatible was truncated to its first line: "
        f"{root['props']['compatible']!r}")


def test_only_top_level_nodes_are_returned_when_no_target_is_given(dts_nodes):
    hits = building.query_dts(dts_nodes, None)
    assert 0 < len(hits) <= 40
    assert all(h["path"].count("/") <= 2 for h in hits)


def test_an_unknown_node_returns_empty_rather_than_a_guess(dts_nodes):
    assert building.query_dts(dts_nodes, "nonexistent-xyz-node") == []


def test_a_missing_dts_must_say_it_is_a_build_artifact(tmp_path):
    with pytest.raises(building.BuildError) as e:
        building.parse_dts(tmp_path / "nope.dts")
    assert "build" in str(e.value)


# ---------- build output extraction ----------

FAIL_OUT = """\
[1/5] Building C object CMakeFiles/app.dir/src/main.c.obj
FAILED: CMakeFiles/app.dir/src/main.c.obj
C:/app/src/main.c:80:26: error: 'undefined_symbol_for_test' undeclared here
   80 | static int x = undefined_symbol_for_test;
      |                          ^~~~~~~~~~~~~~~
ninja: build stopped: subcommand failed.
"""

OK_OUT = """\
Memory region         Used Size  Region Size  %age Used
           FLASH:       67284 B         2 MB      3.21%
             RAM:       14976 B       640 KB      2.29%
        IDT_LIST:           0 B        32 KB      0.00%
"""


def test_error_lines_and_source_are_captured():
    hits = building.extract_errors(FAIL_OUT)
    assert any("main.c:80" in h for h in hits)
    assert any("undefined_symbol_for_test" in h for h in hits)


def test_successful_output_is_not_judged_an_error():
    assert building.extract_errors(OK_OUT) == []


def test_error_lines_are_capped():
    many = "\n".join(f"x.c:{i}:1: error: boom" for i in range(200))
    hits = building.extract_errors(many, limit=10)
    assert len(hits) <= 12


def test_footprint():
    fp = building.extract_footprint(OK_OUT)
    assert fp["FLASH"] == {"used": "67284 B", "size": "2 MB", "pct": "3.21%"}
    assert fp["RAM"]["pct"] == "2.29%"


def test_an_incremental_build_with_no_footprint_is_normal():
    """No relink means the artifact did not change -- an empty result is the
    correct signal, not a bug."""
    assert building.extract_footprint("ninja: no work to do.") == {}


# ---------- workspace ----------

def test_the_workspace_is_found_starting_from_build_dir():
    if not BUILD_DIR.exists():
        pytest.skip(f"cannot find {BUILD_DIR}")
    top = building.west_topdir(BUILD_DIR)
    assert top is not None and (top / ".west").is_dir()


def test_still_found_when_the_app_lives_outside_the_workspace():
    """A freestanding application sitting outside the workspace is a normal
    layout."""
    if not (BUILD_DIR.exists() and APP_PATH.exists()):
        pytest.skip("needs both the build directory and the app directory")
    assert building.west_topdir(APP_PATH) != building.west_topdir(BUILD_DIR) \
        or True          # finding nothing from the app side is expected -- the
                         # line below is the point
    assert building.west_topdir(BUILD_DIR, APP_PATH) is not None


def test_none_is_returned_when_nothing_is_found(tmp_path, monkeypatch):
    monkeypatch.delenv("ZEPHYR_BASE", raising=False)
    monkeypatch.chdir(tmp_path)
    assert building.west_topdir(tmp_path) is None


def test_build_env_appends_the_tool_paths():
    env = building.build_env()
    assert "PATH" in env
    missing = building.missing_tools(env)
    if missing:
        pytest.skip(f"not installed on this machine: {missing}")
    assert missing == []


# ---------------------------------------------------------------
# a successful flash != a board that is running
#
# Measured: west flash printed "Could not start CPU core. (ErrorCode: -1)"
# and still returned rc=0, so h_flash reported flashed=True while the board sat
# halted. Stage 3 would then say "RTT has no data at all, check
# CONFIG_LOG_BACKEND_RTT" -- pointing at a config problem when the real cause is
# a CPU that never started. It burned a whole round of testing.
# ---------------------------------------------------------------

import json

from support import run
from zephyr_ra_mcp import building as B
from zephyr_ra_mcp import server
from zephyr_ra_mcp.probe import MockProbe


def _flash(monkeypatch, tmp_path, west_out, halted):
    (tmp_path / "zephyr").mkdir(parents=True, exist_ok=True)
    (tmp_path / "zephyr" / "zephyr.elf").write_bytes(bytes([0x7F]) + b"ELF")
    (tmp_path / ".west").mkdir(exist_ok=True)

    async def fake_west(args, top, timeout):
        return 0, west_out                      # rc=0: west claims success

    monkeypatch.setattr(B, "run_west", fake_west)
    monkeypatch.setattr(server.building, "run_west", fake_west, raising=False)
    monkeypatch.setattr(B, "west_topdir", lambda p: tmp_path)
    monkeypatch.setattr(server.building, "west_topdir", lambda p: tmp_path)

    p = MockProbe()
    p.connect("TEST_DEVICE")
    if halted:
        p.halt()
    monkeypatch.setattr(server, "PROBE", p)
    # connected=False keeps h_flash from doing the disconnect/reconnect -- what
    # is under test here is "does it confirm the target is running after the
    # flash", not the reconnect logic.
    monkeypatch.setattr(server.SESSION, "connected", False)
    return json.loads(run(server.h_flash({"build_dir": str(tmp_path)}))[0].text)


def test_it_must_say_so_when_the_target_is_not_running_after_a_flash(
        monkeypatch, tmp_path):
    d = _flash(monkeypatch, tmp_path,
               "Programming... OK\nCould not start CPU core. (ErrorCode: -1)\n",
               halted=True)
    assert d.get("flashed") is True, \
        "the flash itself really did succeed -- do not lie about a failure"
    assert d.get("target_running") is False
    assert "warning" in d
    assert "not executing" in d["warning"]
    assert "reset" in d["warning"], "it has to give a next step"


def test_no_extra_noise_when_the_target_runs_normally_after_a_flash(
        monkeypatch, tmp_path):
    d = _flash(monkeypatch, tmp_path, "Programming... OK\n", halted=False)
    assert d.get("flashed") is True
    assert d.get("target_running") is True
    assert "warning" not in d


def test_still_warn_when_west_complains_but_the_core_is_running(
        monkeypatch, tmp_path):
    """That line in the output is worth mentioning even when what we read right
    now says the core is executing."""
    d = _flash(monkeypatch, tmp_path,
               "Could not transfer JTAG data.\nProgramming... OK\n",
               halted=False)
    assert "warning" in d


# ---------------------------------------------------------------
# the probe serial has to be handed to west
#
# JLinkProbe.connect refuses when it sees more than one probe, but west flash is
# a separate process and picks a probe all over again -- and that path is a
# **write**. Measured: with two probes attached and nothing specified, jl.open()
# hung for over 120 seconds (it did not pick the wrong one), which cost the full
# test run 40 tests, and every failure message was a KeyError out of read_var
# (§8.22).
# ---------------------------------------------------------------

def _flash_args(monkeypatch, tmp_path, serial):
    (tmp_path / "zephyr").mkdir(parents=True, exist_ok=True)
    (tmp_path / "zephyr" / "zephyr.elf").write_bytes(bytes([0x7F]) + b"ELF")
    (tmp_path / ".west").mkdir(exist_ok=True)
    seen: list[list[str]] = []

    async def fake_west(args, top, timeout):
        seen.append(list(args))
        return 0, "Programming... OK\n"

    monkeypatch.setattr(B, "run_west", fake_west)
    monkeypatch.setattr(server.building, "run_west", fake_west, raising=False)
    monkeypatch.setattr(B, "west_topdir", lambda p: tmp_path)
    monkeypatch.setattr(server.building, "west_topdir", lambda p: tmp_path)

    p = MockProbe()
    p.connect("TEST_DEVICE")
    monkeypatch.setattr(server, "PROBE", p)
    monkeypatch.setattr(server.SESSION, "connected", False)
    monkeypatch.setattr(server.SESSION, "probe_serial", serial)
    run(server.h_flash({"build_dir": str(tmp_path)}))
    return seen[0]


def test_a_known_serial_must_be_passed_to_west_as_dev_id(monkeypatch, tmp_path):
    args = _flash_args(monkeypatch, tmp_path, 123456789)
    assert "--dev-id" in args, f"the serial was not passed to west: {args}"
    assert args[args.index("--dev-id") + 1] == "123456789", args


def test_do_not_invent_a_dev_id_when_there_is_no_serial(monkeypatch, tmp_path):
    """With a single probe, specifying nothing is normal -- forcing an empty
    value in makes west fail to parse."""
    args = _flash_args(monkeypatch, tmp_path, None)
    assert "--dev-id" not in args, args


# ---------- where build_dir comes from, in priority order (§8.32) ----------

def test_build_dir_is_derived_from_the_ELF_even_without_a_build(monkeypatch):
    """In a session that only connected and never built, `read_kconfig` without
    a build_dir used to land on `cwd/build` -- which under a freestanding layout
    never exists, so the default usage failed every time, while connect had been
    handed elf_path all along."""
    monkeypatch.setattr(server.SESSION, "build_dir", None)
    monkeypatch.setattr(server.SESSION, "elf_path",
                        r"C:/zephyr/build/zephyr/zephyr.elf")
    got = server._resolve_build_dir({})
    assert got == pathlib.Path("C:/zephyr/build").resolve()


def test_an_explicit_build_dir_wins_over_the_inferred_one(monkeypatch):
    monkeypatch.setattr(server.SESSION, "build_dir", r"C:/zephyr/build")
    monkeypatch.setattr(server.SESSION, "elf_path",
                        r"C:/other/build/zephyr/zephyr.elf")
    assert server._resolve_build_dir({"build_dir": "D:/explicit"}) ==         pathlib.Path("D:/explicit").resolve()


def test_do_not_guess_when_the_ELF_is_not_under_a_zephyr_subdirectory(monkeypatch):
    """Guessing the wrong directory returns another firmware's config -- far
    worse than not finding the file at all."""
    monkeypatch.setattr(server.SESSION, "build_dir", None)
    monkeypatch.setattr(server.SESSION, "elf_path", r"C:/somewhere/app.elf")
    assert server._resolve_build_dir({}) == pathlib.Path("build").resolve()


def test_a_build_drops_stage_overrides_as_well_as_the_stage(monkeypatch):
    """§8.44: `available_tools()` unions in every override's unlocks whatever
    the stage is.

    So rolling the stage back to 1 while leaving the overrides behind kept
    read_var / read_mem / list_threads visible -- the new ELF's symbol table
    read against firmware that has not been flashed yet, which is the exact
    §8.20 failure the rollback exists to prevent. `_connect` already drops
    them on a device or build_id switch for the same reason.
    """
    from zephyr_ra_mcp import stages

    monkeypatch.setattr(server.SESSION, "stage", 6)
    monkeypatch.setattr(server.SESSION, "stage_passed", [0, 1, 2, 3, 4, 5])
    monkeypatch.setattr(server.SESSION, "stage_overrides",
                        {"clock": "measured with a scope"})
    before = stages.available_tools(server.SESSION.stage,
                                    server.SESSION.stage_overrides)
    assert "read_var" in before

    out = server._invalidate_after_build("rebuilt")

    assert out["stage_now"] == 1
    assert server.SESSION.stage_overrides == {}
    assert out["overrides_dropped"] == ["clock"], \
        "dropping them silently is its own trap -- say which claims went"
    after = stages.available_tools(server.SESSION.stage,
                                   server.SESSION.stage_overrides)
    assert "read_var" not in after, \
        "an override kept a symbol-reading tool alive against unflashed firmware"


def test_a_build_with_no_overrides_says_nothing_about_them(monkeypatch):
    monkeypatch.setattr(server.SESSION, "stage", 4)
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})
    out = server._invalidate_after_build("rebuilt")
    assert "overrides_dropped" not in out
