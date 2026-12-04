"""The seven tools only the hardware tests covered -- filling in the handler layer.

**This file came out of counting (2026-08-28).** Counted which tests touch each
of the 31 tools: `disconnect` / `list_sfr` / `list_threads` /
`read_devicetree` / `read_kconfig` / `stage_override` / `write_sfr` -- these
seven appeared only in `tests/hw/`. The modules underneath (svd, threads,
building) are covered well enough -- what nothing touched was precisely
**the handler layer itself**: how the arguments come in, what comes back when
something is not found, whether a write is confirmed afterwards.

Filling it in caught four bugs, all of the same shape (failure that looks like
success):

- `stage_override` accepted a key it did not recognize, reported success, and
  unlocked not a single tool
- `read_kconfig` could not see `# CONFIG_X is not set` (measured: that .config
  has 878 lines of this shape), so "present but turned off" and "no such option
  at all" returned the identical empty result
- `write_sfr` reported **the value it meant to write** as `new`, and never read
  back
- when the probe raised, `disconnect` left the pump stopped while `connected`
  stayed True -- and every later disconnect raised the same exception on the
  same line, so the only way out was restarting the process

Each test below pins one of those.
"""

import pytest

# The mock probe does not look at the device name, so these two only have to
# differ from each other. **Deliberately not real part numbers**: a test that
# names a part invites the reader to think the behaviour is that part's, when
# every one of these assertions is about the handler.
_DEV_A = "TEST_DEVICE_A"
_DEV_B = "TEST_DEVICE_B"

from support import (SPECIMEN_ELF as ELF_PATH,  # parser specimens, not
                     SPECIMEN_SVD as SVD_PATH,  # the board under test
                     call, needs_default_specimen)
from zephyr_ra_mcp import server
from zephyr_ra_mcp.probe import MockProbe, ProbeError
from zephyr_ra_mcp.svd import SvdDatabase


@pytest.fixture
def any_stage_allowed(monkeypatch):
    """Gating is not what this file verifies (test_transport.py does)."""
    monkeypatch.setattr(server.SESSION, "stage", 8)
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})


@pytest.fixture(scope="session")
def _svd_db():
    needs_default_specimen("these SFR write expectations")
    if not SVD_PATH.exists():
        # This fixture loads the *specimen* SVD, so the lever is the specimen
        # variable. ZEPHYR_RA_TEST_SVD selects the board under test instead
        # (support.SVD_PATH), which this file never imports -- naming it here
        # would leave the reader setting it forever with nothing changing.
        pytest.skip(f"{SVD_PATH} not found; set ZEPHYR_RA_SPECIMEN_SVD, or "
                    "fill in specimen.svd in tests/local_config.json")
    return SvdDatabase(SVD_PATH)


@pytest.fixture
def svd_loaded(_svd_db, monkeypatch):
    """Hang a loaded SVD on the server, restore it when the test ends.

    Calling `server.SVD.load()` directly would leave every later test looking
    at a loaded SVD -- and "what to say when nothing is loaded" is a path this
    project cares about particularly.
    """
    monkeypatch.setattr(server, "SVD", _svd_db)
    return _svd_db


@pytest.fixture
def probe(monkeypatch):
    p = MockProbe()
    p.connect(_DEV_A)
    monkeypatch.setattr(server, "PROBE", p)
    monkeypatch.setattr(server.SESSION, "connected", True)
    return p


@pytest.fixture
def elf_loaded(elf, monkeypatch):
    """`elf` is the session fixture in tests/conftest.py (a real zephyr.elf)."""
    monkeypatch.setattr(server, "ELF", elf)
    return elf


# ============================================================
# stage_override
# ============================================================

def test_an_unrecognized_stage_key_is_rejected(any_stage_allowed):
    """`available_tools()` **silently skips** a key it does not recognize.
    Without a guard this reports success while unlocking nothing, and all the
    caller can do is start suspecting gating is broken."""
    d = call("stage_override", stage_key="log_backend", reason="testing")
    assert "error" in d and "log_backend" in d["error"]
    assert [x["key"] for x in d["stages"]].count("log") == 1, \
        "the real candidates must be listed"
    assert server.SESSION.stage_overrides == {}, \
        "a rejected call must leave no record behind"


def test_override_says_which_tools_it_unlocked(monkeypatch):
    monkeypatch.setattr(server.SESSION, "stage", 0)
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})
    d = call("stage_override", stage_key="log", reason="RTT confirmed with another tool")
    assert d["unlocked"] == ["read_log"]
    assert "read_log" in d["available_tools"]
    assert d.get("note") is None


def test_override_says_so_when_it_had_no_effect(monkeypatch):
    """Overriding a stage that already passed adds nothing. available_tools
    runs to two dozen entries -- making the caller diff it to find out whether
    the call did anything is the same as not saying."""
    monkeypatch.setattr(server.SESSION, "stage", 8)
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})
    d = call("stage_override", stage_key="log", reason="x")
    assert d["unlocked"] == []
    assert "added no tools" in d["note"]


def test_override_always_requires_a_reason(any_stage_allowed):
    d = call("stage_override", stage_key="log")
    assert "missing required argument" in d["error"] and "reason" in d["error"]


# ============================================================
# disconnect
# ============================================================

class UnreleasableProbe(MockProbe):
    def disconnect(self):
        raise RuntimeError("USB already unplugged")


def test_state_is_cleaned_even_when_the_probe_refuses_to_release(
        any_stage_allowed, monkeypatch):
    """If the exception escapes: the pump is already stopped, PROBE is still
    there, connected is still True. `status` then reports "connected, pump
    stopped" -- and the log never moves again."""
    p = UnreleasableProbe()
    p.connect(_DEV_A)
    monkeypatch.setattr(server, "PROBE", p)
    monkeypatch.setattr(server.SESSION, "connected", True)

    d = call("disconnect")
    assert "error" not in d
    assert d["probe_error"] and "USB already unplugged" in d["probe_error"]
    assert server.PROBE is None and server.SESSION.connected is False
    # And it must be possible to try again -- this used to raise the same
    # exception forever
    assert call("disconnect")["was_connected"] is False


def test_disconnect_without_a_connection_does_not_pretend_it_did_something(
        any_stage_allowed, monkeypatch):
    monkeypatch.setattr(server, "PROBE", None)
    monkeypatch.setattr(server.SESSION, "connected", False)
    d = call("disconnect")
    assert d["was_connected"] is False
    assert d["probe_error"] is None
    assert "this call did nothing" in d["note"]


def test_a_normal_disconnect_says_nothing_extra(any_stage_allowed, probe):
    d = call("disconnect")
    assert d["was_connected"] is True
    assert d["probe_error"] is None and d.get("note") is None


# ============================================================
# write_sfr -- always read back after writing
# ============================================================

class WriteSwallowingProbe(MockProbe):
    """Simulates module stop or PRCR protection: the write is swallowed, with
    no error whatsoever."""

    def write_mem(self, addr, data, width=4):
        pass


def test_a_write_that_did_not_land_is_said_outright_not_reported_as_the_written_value(
        any_stage_allowed, svd_loaded, monkeypatch):
    p = WriteSwallowingProbe()
    p.connect(_DEV_A)
    monkeypatch.setattr(server, "PROBE", p)
    d = call("write_sfr", name="PORT4.PODR", value=0x0008)
    assert d["verified"] is False
    assert d["readback"].endswith("0000")
    assert "did not take" in d["warning"]
    assert "module stop" in d["warning"] and "PRCR" in d["warning"]
    # "The call succeeded" and "the value went in" are two different things --
    # side by side the first buries the second
    assert "ok" not in d


def test_a_write_that_lands_leaves_no_warning(any_stage_allowed, svd_loaded, probe):
    d = call("write_sfr", name="PORT4.PODR", value=0x0008)
    assert d["verified"] is True
    assert d["readback"] == "0x0008"
    assert "warning" not in d


class SelfClearingProbe(MockProbe):
    """write-1-to-clear: the bits written read back as 0. That is normal
    hardware semantics -- it must not be worded the same way as "the whole
    write did not land"."""

    def write_mem(self, addr, data, width=4):
        super().write_mem(addr, bytes(len(data)), width)


def test_differing_bits_are_worded_separately_from_nothing_going_in(
        any_stage_allowed, svd_loaded, monkeypatch):
    p = SelfClearingProbe()
    p.connect(_DEV_A)
    # Seed the value past the overridden write_mem -- going through p.write_mem
    # would clear this line to 0 as well, old would equal the readback, and the
    # branch under test would never be reached
    MockProbe.write_mem(p, 0x40040080, (0x0001).to_bytes(2, "little"), width=2)
    monkeypatch.setattr(server, "PROBE", p)
    d = call("write_sfr", name="PORT4.PODR", value=0x0008)
    assert d["verified"] is False
    assert "did not take" not in d["warning"], \
        "old is 0x1 and the readback is 0x0 -- not untouched"
    assert "write-1-to-clear" in d["warning"]


# ============================================================
# list_sfr
# ============================================================

def test_a_misspelled_peripheral_gets_candidates_not_an_empty_list(
        any_stage_allowed, svd_loaded):
    d = call("list_sfr", peripheral="I2C0")
    assert "error" in d
    assert "IIC0" in d["error"], "measured: the SVD calls it IIC0, not I2C0"


def test_list_sfr_lists_the_registers(any_stage_allowed, svd_loaded):
    d = call("list_sfr", peripheral="PORT4")
    assert d["count"] == len(d["registers"]) > 0
    assert any(r.endswith("PODR") for r in d["registers"])


def test_with_no_svd_loaded_it_says_to_go_load_one(
        any_stage_allowed, probe, monkeypatch):
    monkeypatch.setattr(server, "SVD", SvdDatabase())
    d = call("list_sfr", peripheral="PORT4")
    assert "error" in d
    assert "No SVD loaded" in d["error"] and "svd_path" in d["error"], \
        'saying "PORT4 not found" sends the caller hunting for a typo'


# ============================================================
# list_threads -- the handler layer itself
# ============================================================

_THREE = {
    "count": 3,
    "threads": [
        {"addr": "0x20000100", "name": "main", "state": "queued"},
        {"addr": "0x20000200", "name": None, "state": "running",
         "is_current": True},
        {"addr": "0x20000300", "name": "idle", "state": "pending"},
    ],
}


def test_list_threads_falls_back_to_the_address_when_there_is_no_name(
        any_stage_allowed, probe, elf_loaded, monkeypatch):
    """With `CONFIG_THREAD_NAME` off, no thread has a name. A handler taking
    `t["name"]` directly blows up; taking None turns the stuck-detection state
    into a row of nulls -- that is, "everything looks the same every time",
    which judges real investigation to be going in circles."""
    monkeypatch.setattr(server.thread_view, "list_threads",
                        lambda *a, **k: _THREE)
    rec = []
    monkeypatch.setattr(server.SESSION, "record", lambda **kw: rec.append(kw))
    d = call("list_threads")
    assert d["count"] == 3
    assert rec[0]["state"]["names"] == ["main", "0x20000200", "idle"]
    assert rec[0]["state"]["current"] == "0x20000200"


def test_list_threads_is_recorded_for_stuck_detection(
        any_stage_allowed, probe, elf_loaded, monkeypatch):
    monkeypatch.setattr(server.thread_view, "list_threads",
                        lambda *a, **k: _THREE)
    n = len(server.SESSION.attempts)
    call("list_threads", hypothesis="want to know which thread is running")
    assert len(server.SESSION.attempts) == n + 1
    assert (server.SESSION.attempts[-1].hypothesis
            == "want to know which thread is running")


def test_list_threads_hypothesis_made_it_into_the_schema():
    """Add the reading end without adding it to the schema and the argument
    does not exist as far as the AI is concerned -- measured, the whole of
    stuck-detection condition B was dead for a long time because of it."""
    props = server.ALL_TOOLS["list_threads"].inputSchema["properties"]
    assert "hypothesis" in props


# ============================================================
# read_kconfig
# ============================================================

@pytest.fixture
def fake_build(tmp_path):
    d = tmp_path / "zephyr"
    d.mkdir()
    (d / ".config").write_text(
        "# Automatically generated file\n"
        "CONFIG_LOG_BACKEND_RTT=y\n"
        "# CONFIG_LOG_BACKEND_RTT_MODE_OVERWRITE is not set\n"
        "CONFIG_LOG_BACKEND_RTT_BUFFER=0\n"
        'CONFIG_BOARD="some_board"\n',
        encoding="utf-8")
    return tmp_path


def test_an_explicitly_disabled_option_is_visible(any_stage_allowed, fake_build):
    """`# CONFIG_X is not set` used to be skipped as a comment, so "present but
    turned off" and "no such option at all" returned the identical empty
    result. Their next steps are entirely different -- the advice §8.7 gives is
    precisely to switch to LOG_BACKEND_RTT_MODE_OVERWRITE."""
    d = call("read_kconfig", pattern="LOG_BACKEND_RTT_MODE_OVERWRITE",
             build_dir=str(fake_build))
    assert d["count"] == 1
    assert d["matches"]["CONFIG_LOG_BACKEND_RTT_MODE_OVERWRITE"] == "n"
    assert d["not_set"] == ["CONFIG_LOG_BACKEND_RTT_MODE_OVERWRITE"]


def test_disabled_and_set_options_are_still_told_apart_when_mixed(
        any_stage_allowed, fake_build):
    d = call("read_kconfig", pattern="LOG_BACKEND_RTT", build_dir=str(fake_build))
    assert d["count"] == 3
    assert d["matches"]["CONFIG_LOG_BACKEND_RTT"] == "y"
    assert len(d["not_set"]) == 1
    assert "the value n" in d["note"]


def test_no_match_raises_and_explains_both_possibilities(
        any_stage_allowed, fake_build):
    d = call("read_kconfig", pattern="LOG_BACKEND_UART", build_dir=str(fake_build))
    assert "error" in d
    # A typo and "the dependencies are unmet so it is not in .config at all"
    # have entirely different next steps -- both have to be said
    assert "dependencies are unmet" in d["hint"] and "prj.conf" in d["hint"]
    assert "CONFIG_LOG_BACKEND_RTT" in d["near"]


def test_candidates_are_not_padded_out(any_stage_allowed, fake_build):
    """Loosen difflib a little and it pads the list out with shared prefixes
    (measured: it offered CONFIG_W1 and CONFIG_BT). Candidates are there to
    compare spelling against -- padded ones cost more time than none at all."""
    d = call("read_kconfig", pattern="SOMETHING_ENTIRELY_UNRELATED",
             build_dir=str(fake_build))
    assert "error" in d
    assert d.get("near") is None


def test_with_no_config_it_says_to_go_build(any_stage_allowed, tmp_path):
    d = call("read_kconfig", pattern="LOG", build_dir=str(tmp_path))
    assert "error" in d and "build" in d["hint"]


def test_a_non_ascii_config_is_still_readable(any_stage_allowed, tmp_path):
    """A `.config` string value can be anything. With no encoding given,
    Windows reads it as cp950 -- one comment line is enough to turn the whole
    query into a UnicodeDecodeError."""
    d = tmp_path / "zephyr"
    d.mkdir()
    (d / ".config").write_text(
        'CONFIG_BOARD="плата"\nCONFIG_LOG=y\n',
        encoding="utf-8")
    r = call("read_kconfig", pattern="BOARD", build_dir=str(tmp_path))
    assert r["matches"]["CONFIG_BOARD"] == '"плата"'


# ============================================================
# read_devicetree
# ============================================================

_DTS = """/dts-v1/;
/ {
\t/* node '/soc' defined in dts/arm/renesas/ra/soc.dtsi:12 */
\tsoc {
\t\t/* node '/soc/iic0@40053000' defined in app.overlay:3 */
\t\tiic0: iic0@40053000 {
\t\t\tcompatible = "renesas,ra-iic";
\t\t\tstatus = "disabled";
\t\t};
\t};
};
"""


@pytest.fixture
def fake_dts(tmp_path):
    d = tmp_path / "zephyr"
    d.mkdir()
    (d / "zephyr.dts").write_text(_DTS, encoding="utf-8")
    return tmp_path


def test_a_missing_node_raises_and_says_how_to_look_one_up(
        any_stage_allowed, fake_dts):
    d = call("read_devicetree", node_path="spi9", build_dir=str(fake_dts))
    assert "error" in d
    assert "label" in d["hint"] and "compatible" in d["hint"]
    assert d["total_nodes"] > 0, \
        '"there is no such node" and "the dts is empty" must be told apart'


def test_a_disabled_node_warns_that_its_sfrs_read_back_as_all_ones(
        any_stage_allowed, fake_dts):
    """These two always show up together: node disabled -> the module is in
    module stop -> read_sfr reads all ones -> the fields decode as "every flag
    set at once"."""
    d = call("read_devicetree", node_path="iic0", build_dir=str(fake_dts))
    assert d["matches"] == 1
    assert "module stop" in d["note"]
    assert d["nodes"][0]["defined_in"].endswith("app.overlay:3")


def test_the_dts_is_read_as_utf8_too(any_stage_allowed, tmp_path):
    d = tmp_path / "zephyr"
    d.mkdir()
    (d / "zephyr.dts").write_text(
        "/dts-v1/;\n/ {\n\t/* node '/soc' defined in "
        "дерево.dtsi:1 */\n"
        "\tsoc {\n\t};\n};\n", encoding="utf-8")
    r = call("read_devicetree", node_path="/soc", build_dir=str(tmp_path))
    assert "дерево" in r["nodes"][0]["defined_in"]


# --------------------------------------------------------------------
# The first tool called when something goes wrong, broken itself
# (2026-08-28, only fell out of running the whole suite)
#
# Found like this: with `ZEPHYR_RA_HW=1` but no board attached, the session
# fixture in `tests/hw/conftest.py` calls connect, fails, then skips -- and
# **the failed connect leaves a built-but-unconnected probe in the globals**.
# Two entirely unrelated stage tests then blew up on
# `ProbeError: Not connected yet`, a message pointing at stage while the real
# cause sat in another file's fixture.
# --------------------------------------------------------------------

class UnconnectableProbe(MockProbe):
    # The message carries a marker that could never appear in a real error --
    # without it this test stays green when the *real* probe fails too, and
    # what it verified would be something else entirely.
    def connect(self, *a, **k):
        raise ProbeError("XYZZY No J-Link found. Check that USB is plugged in.")


class UnqueryableProbe(MockProbe):
    def is_halted(self):
        raise ProbeError("Not connected yet. Call connect first.")


def test_status_must_not_break_along_with_the_probe(any_stage_allowed, monkeypatch):
    """`status` is the first tool called when something goes wrong.

    It used to raise straight through when the probe broke -- so the one tool
    that can be asked "what is actually going on" answered with an exception:
    no stage, no pump state, no build_id, not even where it broke.
    """
    monkeypatch.setattr(server, "PROBE", UnqueryableProbe())
    monkeypatch.setattr(server.SESSION, "connected", True)

    d = call("status")
    assert "error" not in d, "status itself must not fail"
    assert d["halted"] is None
    assert d["probe_error"] and "Not connected yet" in d["probe_error"]
    # And the other fields must still come back -- that is the whole reason to
    # be calling status at all
    assert "stage" in d and "stages" in d and "log_pump" in d


def test_a_healthy_probe_leaves_no_needless_error_field(
        any_stage_allowed, monkeypatch):
    """The control: without it, the test above passes just as well when the
    answer is "always report an error"."""
    p = MockProbe()
    p.connect(_DEV_A)
    monkeypatch.setattr(server, "PROBE", p)
    monkeypatch.setattr(server.SESSION, "connected", True)
    d = call("status")
    assert d["probe_error"] is None
    assert d["halted"] in (True, False)


def test_a_failed_connect_must_not_leave_a_half_built_probe(elf_file,
        any_stage_allowed, monkeypatch, tmp_path):
    """`PROBE` is assigned **before** `connect()`, so it is still there when
    the connection fails.

    The consequences come in two layers: `_need_probe()` only looks at
    `PROBE is None`, so every later tool believes it is still connected; and
    `status` raises straight out of `is_halted()`.
    """
    monkeypatch.setattr(server, "PROBE", None)
    # **USE_MOCK has to be patched too.** It is a constant read from
    # ZEPHYR_RA_MOCK at import time, and the offline tests have never set it --
    # measured, `server.USE_MOCK is False`. Without this line h_connect goes
    # through the real JLinkProbe, `UnconnectableProbe` is dead code, and this
    # test turns into "this machine happens to have two probes plugged in, so
    # the multi-probe check refuses" -- while really loading the J-Link DLL and
    # really attempting a connection, from under tests/offline/.
    monkeypatch.setattr(server, "USE_MOCK", True)
    monkeypatch.setattr(server, "MockProbe", UnconnectableProbe)
    monkeypatch.setattr(server.SESSION, "connected", False)

    d = call("connect", device=_DEV_A, elf_path=str(ELF_PATH))
    assert "error" in d
    assert "XYZZY" in d["error"], \
        f"that was not the fake probe (it really went to hardware): {d['error']}"
    assert server.PROBE is None, "a failed connect must clear the probe"
    assert server.SESSION.connected is False
    # Cleaned up means status can still be asked questions
    assert "error" not in call("status")


# --------------------------------------------------------------------
# Stage progress does not travel to another board (2026-08-30)
#
# Found by pointing a session that had reached stage 8 on one board at a
# different one: every tool stayed unlocked, on evidence from the other board,
# and nothing said so. `.gitignore` states the principle for the same file --
# stage progress is "facts established on this particular board, by hand ...
# not something you inherit" -- but only `build` acted on it.
# --------------------------------------------------------------------

def _connected_at(monkeypatch, stage, device, build_id):
    p = MockProbe()
    p.connect(device)
    monkeypatch.setattr(server, "PROBE", p)
    monkeypatch.setattr(server.SESSION, "connected", True)
    monkeypatch.setattr(server.SESSION, "device", device)
    monkeypatch.setattr(server.SESSION, "elf_build_id", build_id)
    monkeypatch.setattr(server.SESSION, "stage", stage)
    monkeypatch.setattr(server.SESSION, "stage_passed", list(range(stage)))
    monkeypatch.setattr(server.SESSION, "stage_overrides", {"log": "by hand"})


def test_connecting_to_another_device_drops_the_stage(elf_file, any_stage_allowed,
                                                      monkeypatch):
    """Reaching stage 8 on one board must not unlock tools on the next one."""
    monkeypatch.setattr(server, "USE_MOCK", True)
    _connected_at(monkeypatch, 8, _DEV_A, "aaaaaaaaaaaaaaaa")

    d = call("connect", device=_DEV_B, elf_path=str(ELF_PATH))
    assert "error" not in d, d
    sw = d["switched_target"]
    assert sw, "switching boards silently is the whole bug"
    assert sw["stage_was"] == 8 and sw["stage_now"] == 1
    assert server.SESSION.stage == 1
    # the evidence lists go with it -- otherwise `status` reports stages as
    # verified for a board they were never verified on
    assert server.SESSION.stage_passed == [0]
    assert server.SESSION.stage_overrides == {}
    assert sw["discarded_overrides"] == {"log": "by hand"}
    assert "established again" in sw["why"]


def test_reconnecting_to_the_same_target_keeps_the_stage(elf_file, any_stage_allowed,
                                                         monkeypatch):
    """The control group. Without it, "drop the stage" could be unconditional
    and this file would still be green -- and every reconnect would throw away
    evidence that is still perfectly good."""
    monkeypatch.setattr(server, "USE_MOCK", True)
    from zephyr_ra_mcp.elf import ElfInfo
    same = ElfInfo(ELF_PATH).build_id
    _connected_at(monkeypatch, 8, _DEV_A, same)

    d = call("connect", device=_DEV_A, elf_path=str(ELF_PATH))
    assert "error" not in d, d
    assert d["switched_target"] is None
    assert server.SESSION.stage == 8
    assert server.SESSION.stage_passed == list(range(8))


def test_a_new_elf_for_the_same_device_also_drops_the_stage(elf_file, any_stage_allowed,
                                                            monkeypatch):
    """Same board, rebuilt firmware. `build` already handles the case where it
    did the building; this covers connecting to an ELF that changed some other
    way -- flashed from another checkout, or a `west build` outside this tool.
    """
    monkeypatch.setattr(server, "USE_MOCK", True)
    _connected_at(monkeypatch, 6, _DEV_A, "0000000000000000")

    d = call("connect", device=_DEV_A, elf_path=str(ELF_PATH))
    assert d["switched_target"]["stage_now"] == 1
    assert d["switched_target"]["from_build_id"] == "0000000000000000"


# ============================================================
# §8.44 -- the second review batch
# ============================================================

def test_reset_reports_the_state_it_found_not_the_one_it_asked_for(probe, any_stage_allowed,
                                                                   monkeypatch):
    """`halted=halt_after` echoed the argument, so a reset that did not achieve
    the requested state read as success -- the §8.19/§8.20 shape, and the one
    handler the project's "after 'done', confirm the state really changed"
    rule was not applied to."""
    monkeypatch.setattr(server.PROBE, "reset", lambda halt_after=True: None)
    monkeypatch.setattr(server.PROBE, "is_halted", lambda: False)

    d = call("reset", halt_after=True)

    assert d["requested_halt"] is True
    assert d["halted"] is False, "it must report what the target actually is"
    assert d["warning"] and "did not stop" in d["warning"]


def test_reset_that_did_what_was_asked_carries_no_warning(probe, any_stage_allowed,
                                                          monkeypatch):
    monkeypatch.setattr(server.PROBE, "reset", lambda halt_after=True: None)
    monkeypatch.setattr(server.PROBE, "is_halted", lambda: True)
    d = call("reset", halt_after=True)
    assert d["halted"] is True and d.get("warning") is None


def test_write_mem_accepts_a_width_and_passes_it_down(probe, any_stage_allowed):
    """`width` was documented in ARCHITECTURE.md and accepted by read_mem, but
    missing from write_mem's schema -- and _check_args rejects any key the
    schema does not declare, so it was unreachable. Everything went out at the
    default, and probe.write_mem drops to memory_write8 whenever the length is
    not a multiple of 4: the one access width RA peripherals do not support,
    performed by J-Link without complaint."""
    seen = []
    orig = server.PROBE.write_mem
    server.PROBE.write_mem = lambda addr, data, width=4: (
        seen.append(width), orig(addr, data, width))[1]

    d = call("write_mem", addr=0x20000000, data=[1, 2], width=2)

    assert "error" not in d, d
    assert d["width"] == 2
    assert seen == [2], "the width must reach the probe, not be dropped"


def test_write_mem_rejects_a_width_the_bus_cannot_do(probe, any_stage_allowed):
    d = call("write_mem", addr=0x20000000, data=[1, 2, 3], width=3)
    assert "error" in d and "1, 2 or 4" in d["error"]


def test_a_stage_cannot_be_verified_out_of_order(any_stage_allowed, monkeypatch):
    """stage_verify is ALWAYS_AVAILABLE and verifiers call handlers directly,
    bypassing call_tool's gating -- so a stage-4 verify really could pass at
    stage 0 and land the session at stage 5 with _v_flash never having run."""
    monkeypatch.setattr(server.SESSION, "stage", 1)

    d = call("stage_verify", stage_id=4)

    assert "error" in d
    assert d["current_stage"] == 1 and d["next_to_verify"] == 1
    assert server.SESSION.stage == 1, "a refused verify must not move the stage"


def test_re_verifying_an_established_stage_is_still_allowed(any_stage_allowed, monkeypatch):
    """Confirming a fact still holds is the point of the tool; only skipping
    ahead is refused."""
    monkeypatch.setattr(server.SESSION, "stage", 3)
    d = call("stage_verify", stage_id=1)
    assert "cannot be verified yet" not in str(d.get("error", ""))


def test_halt_reports_the_pc_as_unavailable_rather_than_zero(probe, any_stage_allowed,
                                                             monkeypatch):
    """`read_core_regs().get("PC", 0)` fabricated 0x00000000 out of a partial
    read -- and on RA that is the reset vector, so nothing about the value
    says "placeholder". h_read_core_regs already reported unreadable registers
    as `unavailable`; halt and step did not (§8.44)."""
    monkeypatch.setattr(server.PROBE, "read_core_regs", lambda: {"SP": 0x20001000})

    d = call("halt")
    assert d["pc"] is None, f"an unreadable PC must not come back as an address: {d['pc']}"

    d = call("step")
    assert d["pc"] is None


def test_decode_fault_accepts_max_frames(probe, any_stage_allowed):
    """The handler always read it; the schema did not declare it, and
    _check_args rejects undeclared keys -- so asking was refused and the cap
    sat at 16 whatever the caller wanted (§8.44)."""
    d = call("decode_fault", max_frames=4)
    assert "unrecognized" not in str(d.get("error", "")).lower()
    assert "max_frames" not in str(d.get("error", ""))


def test_an_override_bridges_the_gap_the_order_check_looks_for(any_stage_allowed, monkeypatch):
    """An override is the other legitimate way to establish a stage -- that is
    what it is for, and why `status` keeps `verified` and `overridden` apart.

    The first version of the order check only looked at SESSION.stage, so it
    refused a stage the caller had deliberately overridden past (a board with
    no bus wired up, say). Found on hardware: three stage tests that had been
    passing for months.
    """
    monkeypatch.setattr(server.SESSION, "stage", 6)
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})

    refused = call("stage_verify", stage_id=7)
    assert "error" in refused
    assert refused["missing"] == [{"id": 6, "key": "bus"}]
    assert "stage_override" in refused["hint"], \
        "the refusal has to name the way through, not just say no"

    call("stage_override", stage_key="bus", reason="no bus wired up on this board")
    allowed = call("stage_verify", stage_id=7)
    assert "cannot be verified yet" not in str(allowed.get("error", "")), \
        f"an overridden stage must count as established: {allowed}"
