"""The build / flash loop (Phase F) -- needs hardware and a full Zephyr toolchain.

This group really does build and flash, so tens of seconds is the floor.
"""

import pytest

from support import APP_PATH, BOARD, BUILD_DIR, call, reset_and_climb
from zephyr_ra_mcp import building, server

pytestmark = [pytest.mark.hw, pytest.mark.slow]


def _need_toolchain():
    if not APP_PATH.exists():
        pytest.skip(f"app not found: {APP_PATH}")
    miss = building.missing_tools(building.build_env())
    if miss:
        pytest.skip(f"missing build tools: {miss}")


# ---------- queries (no toolchain needed) ----------

def test_read_devicetree_carries_the_provenance():
    reset_and_climb(2)
    d = call("read_devicetree", node_path="iic0", build_dir=str(BUILD_DIR))
    assert d["matches"] == 1
    n = d["nodes"][0]
    assert n["status"] == "disabled"
    assert n["defined_in"], \
        "it has to say which dts file and which line defined this node"
    assert d["note"] and "module stop" in d["note"]


def test_read_kconfig():
    reset_and_climb(2)
    d = call("read_kconfig", pattern="RTT_BUFFER", build_dir=str(BUILD_DIR))
    assert d["matches"]["CONFIG_LOG_BACKEND_RTT_BUFFER"] == "0"
    assert d["matches"]["CONFIG_SHELL_BACKEND_RTT_BUFFER"] == "1"


def test_kconfig_says_what_to_do_when_the_build_dir_is_missing(tmp_path):
    reset_and_climb(2)
    d = call("read_kconfig", pattern="LOG", build_dir=str(tmp_path))
    assert "error" in d and d["hint"]


# ---------- build ----------

def test_a_wrong_app_path_is_refused_explicitly():
    reset_and_climb(2)
    d = call("build", board=BOARD, app_path=str(BUILD_DIR),
             build_dir=str(BUILD_DIR))
    assert "error" in d
    assert "CMakeLists.txt" in d["error"]


def test_a_missing_workspace_lists_which_paths_were_tried(tmp_path):
    reset_and_climb(2)
    (tmp_path / "CMakeLists.txt").write_text("")
    d = call("build", board=BOARD, app_path=str(tmp_path),
             build_dir=str(tmp_path / "build"))
    assert "error" in d
    assert d["tried"], \
        "it has to say which locations were tried, or the user has no way in"


def test_an_incremental_build_does_not_change_the_elf():
    """Rebuild without touching the source and build_id should not move.

    This also protects tests/fixtures/ -- those unwind fixtures are bound to
    build_id, and if any casual build expires them the offline tests skip
    wholesale instead of failing, which is losing coverage silently.
    """
    _need_toolchain()
    reset_and_climb(2)
    before = server.SESSION.elf_build_id
    d = call("build", board=BOARD, app_path=str(APP_PATH),
             build_dir=str(BUILD_DIR))
    assert "error" not in d, d
    assert d["elf_changed"] is False
    assert d["elf_build_id"] == before


def test_a_successful_build_drops_the_stage_back_to_awaiting_flash(tmp_path):
    """With a new ELF against old firmware, read_var reads the old layout at
    the new symbol addresses -- with no symptom."""
    _need_toolchain()
    reset_and_climb(6)
    assert server.SESSION.stage == 6
    d = call("build", board=BOARD, app_path=str(APP_PATH),
             build_dir=str(BUILD_DIR))
    assert "error" not in d, d
    assert d["staging"]["stage_was"] == 6
    assert d["staging"]["stage_now"] == 1
    assert server.SESSION.stage == 1

    # after the drop, the value-reading tools must really be gone
    blocked = call("read_var", symbol="SystemCoreClock")
    assert "error" in blocked
    assert "not available at the current stage" in blocked["error"]
    # but flash has to still be there, or there is no way forward.
    # This used to read `assert "error" not in call("bp_list") or True`, which
    # `or True` makes a constant -- the dispatch ran and its result was thrown
    # away, so the check could not fail however bp_list errored (§8.44). And it
    # did not match its own comment either: bp_list is not flash.
    from zephyr_ra_mcp import stages
    assert "flash" in stages.available_tools(server.SESSION.stage, {}),         "the rollback left no way to get the new firmware onto the board"
    # Prove it really dispatches, not just that it is listed -- but without
    # flashing anything: an empty build_dir fails inside the handler, past the
    # gate, so the error tells us which of the two happened.
    d = call("flash", build_dir=str(tmp_path))
    assert "not available at the current stage" not in str(d.get("error", "")),         f"flash was gated away after the rollback: {d}"
    assert "no build artifacts" in str(d.get("error", "")).lower(),         f"expected the handler's own complaint, got {d}"


def test_a_failed_build_leaves_the_stage_alone(tmp_path):
    """No new ELF was produced, so board and ELF still agree -- dropping back
    would be the wrong move."""
    _need_toolchain()
    reset_and_climb(6)
    stage_before = server.SESSION.stage
    app = tmp_path / "broken"
    (app / "src").mkdir(parents=True)
    (app / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})\n"
        "project(broken)\ntarget_sources(app PRIVATE src/main.c)\n")
    (app / "prj.conf").write_text("")
    (app / "src" / "main.c").write_text(
        "int main(void) { return undefined_symbol_for_test; }\n")

    # the build dir has to sit inside the workspace for .west/ to be found,
    # but that is somebody else's tree -- clean up afterwards, do not leave a
    # lump of pristine build in the user's workspace.
    import shutil
    bd = building.west_topdir(BUILD_DIR) / "build_pytest_broken"
    try:
        d = call("build", board=BOARD, app_path=str(app), build_dir=str(bd),
                 pristine=True, timeout_s=1200)
        assert "error" in d
        assert any("undefined_symbol_for_test" in e for e in d["errors"]),             d["errors"]
        assert server.SESSION.stage == stage_before, \
            "a failed build must not move the stage"
    finally:
        shutil.rmtree(bd, ignore_errors=True)
        server.SESSION.build_dir = str(BUILD_DIR)


# ---------- flash ----------

def test_flash_handles_the_probe_lock_itself_and_reconnects():
    """While pylink holds the J-Link, west flash cannot get the device -- and
    the error message comes from the DLL."""
    _need_toolchain()
    reset_and_climb(2)
    d = call("flash", build_dir=str(BUILD_DIR))
    assert "error" not in d, d
    assert d["probe"]["was_connected"] is True
    assert d["probe"]["reconnected"] is True
    assert server.SESSION.connected


def test_every_stage_verifies_again_after_flashing():
    _need_toolchain()
    server.SESSION.stage = 1
    server.SESSION.stage_passed = []
    for sid in range(1, 6):
        d = call("stage_verify", stage_id=sid)
        assert d["passed"], f"stage {sid}: {d['evidence']}"
    assert server.SESSION.stage == 6


def test_flash_without_build_artifacts_says_to_build_first(tmp_path):
    reset_and_climb(2)
    d = call("flash", build_dir=str(tmp_path))
    assert "error" in d
    assert "build" in d["hint"]
