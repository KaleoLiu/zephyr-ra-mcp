"""When the source is newer than the ELF, backtrace line numbers point at the
wrong line -- with no symptom at all.

This is the third "mismatch", and the first two were guarded long ago: ELF vs
the firmware on the board by `build_id`, ELF vs stage by dropping back to 1
after a build. This one -- source vs ELF -- was never guarded, and it is the
easiest one to hit: in this tool's usage scenario, the one editing the source
is the caller itself.

Every case below has the shape "get it wrong and it silently gives a
plausible but wrong answer".
"""

import os

import pytest

from zephyr_ra_mcp.unwind import (DebugInfo, _file_paths, _is_abs, _join,
                                  source_freshness)


# --------------------------------------------------------------------
# Fake pyelftools container: a dict plus attribute access, matching how
# Container is actually used
# --------------------------------------------------------------------
class _C(dict):
    def __getattr__(self, k):
        try:
            return self[k]
        except KeyError as e:      # pragma: no cover
            raise AttributeError(k) from e


class _CU:
    def __init__(self, comp_dir):
        self.comp_dir = comp_dir

    def get_top_DIE(self):
        attrs = {}
        if self.comp_dir is not None:
            attrs["DW_AT_comp_dir"] = _C(value=self.comp_dir)
        return _C(attributes=attrs)


def _hdr(version, dirs, files):
    return _C(version=version,
              include_directory=dirs,
              file_entry=[_C(name=n, dir_index=d) for n, d in files])


def _frame(path=None, name=None):
    return {"pc": "0x00001234", "function": "f", "file": name, "file_path": path}


def _elf(tmp_path, mtime):
    p = tmp_path / "zephyr.elf"
    p.write_bytes(b"\x7fELF")
    os.utime(p, (mtime, mtime))
    return p


def _src(tmp_path, name, mtime):
    p = tmp_path / name
    p.write_text("int main(void) { return 0; }\n", encoding="utf-8")
    os.utime(p, (mtime, mtime))
    return str(p).replace("\\", "/")


# --------------------------------------------------------------------
# Directory index: an off-by-one result looks entirely plausible
# --------------------------------------------------------------------
def test_DWARF4_dir_index_is_1_based():
    """0 is comp_dir; 1 is the first entry of include_directory.

    Treat it as 0-based and `main.c` gets reported as living under
    `include_directory[1]` -- a real directory, a path that looks completely
    normal, except the file is not in it.
    """
    hdr = _hdr(3, [b"C:/zephyr/build/zephyr", b"C:/app/src"],
               [(b"isr_tables.c", 1), (b"main.c", 2), (b"prj.c", 0)])
    got = _file_paths(hdr, _CU(b"C:/zephyr/build"))
    assert got[0] == "C:/zephyr/build/zephyr/isr_tables.c"
    assert got[1] == "C:/app/src/main.c"
    assert got[2] == "C:/zephyr/build/prj.c", "dir_index=0 must use comp_dir"


def test_DWARF5_dir_index_is_0_based():
    hdr = _hdr(5, [b"C:/app", b"C:/app/src"],
               [(b"a.c", 0), (b"main.c", 1)])
    got = _file_paths(hdr, _CU(b"C:/app"))
    assert got == ["C:/app/a.c", "C:/app/src/main.c"]


def test_an_out_of_range_index_is_not_found_not_the_nearest_one():
    """The case worth verifying is the one where comp_dir **is** present --
    with `_CU(None)` a None result might just mean there was no comp_dir,
    neatly dodging the real question: did it force-pick a directory?"""
    hdr = _hdr(3, [b"C:/app/src", b"C:/app/gen"], [(b"x.c", 9)])
    got = _file_paths(hdr, _CU(b"C:/app"))
    assert got != ["C:/app/src/x.c"] and got != ["C:/app/gen/x.c"], \
        "an out-of-range index must not have a directory picked to fill in"
    assert got == ["C:/app/x.c"], \
        "falling back to comp_dir is acceptable -- that is the DWARF default"


def test_out_of_range_index_with_no_comp_dir_returns_None():
    got = _file_paths(_hdr(3, [b"C:/app/src"], [(b"x.c", 9)]), _CU(None))
    assert got == [None]


def test_a_relative_directory_is_joined_under_comp_dir():
    hdr = _hdr(3, [b"../src"], [(b"main.c", 1)])
    assert _file_paths(hdr, _CU(b"C:/zephyr/build")) == \
        ["C:/zephyr/build/../src/main.c"]


def test_an_absolute_file_name_gets_no_directory_prepended():
    hdr = _hdr(3, [b"C:/app/src"], [(b"/opt/x/gen.c", 1)])
    assert _file_paths(hdr, _CU(b"C:/app")) == ["/opt/x/gen.c"]


@pytest.mark.parametrize("p,expect", [
    ("C:/zephyr", True), ("C:\\zephyr", True), ("/usr/src", True),
    ("src/main.c", False), ("../src", False), ("main.c", False),
])
def test_absolute_path_detection_covers_both_platforms(p, expect):
    assert _is_abs(p) is expect


def test_no_directory_and_no_comp_dir_returns_None():
    assert _join(None, "main.c", None) is None


# --------------------------------------------------------------------
# Old vs new comparison
# --------------------------------------------------------------------
def test_source_newer_than_the_ELF_is_stale_and_names_the_file(tmp_path):
    elf = _elf(tmp_path, 1_000_000)
    src = _src(tmp_path, "main.c", 1_000_600)      # 10 minutes later
    out = source_freshness(elf, [_frame(src, "main.c")])
    assert out["verdict"] == "stale"
    assert out["stale"][0]["file"] == src
    assert out["stale"][0]["newer_by_s"] == pytest.approx(600, abs=1)


def test_source_older_than_the_ELF_is_fresh(tmp_path):
    elf = _elf(tmp_path, 1_000_000)
    src = _src(tmp_path, "main.c", 999_000)
    out = source_freshness(elf, [_frame(src, "main.c")])
    assert out["verdict"] == "fresh"
    assert "stale" not in out and "unchecked" not in out


def test_there_is_a_verdict_even_when_everything_is_fine(tmp_path):
    """Omit the field and the caller cannot tell "checked, all good" from
    "never checked at all"."""
    elf = _elf(tmp_path, 1_000_000)
    src = _src(tmp_path, "main.c", 999_000)
    out = source_freshness(elf, [_frame(src, "main.c")])
    assert "verdict" in out and out["checked"] == 1


def test_a_missing_file_must_not_be_called_fresh(tmp_path):
    """This is exactly what an ELF carried over from another machine looks
    like. Answering "not stale" is a lie."""
    elf = _elf(tmp_path, 1_000_000)
    out = source_freshness(elf, [_frame("C:/nowhere/main.c", "main.c")])
    assert out["verdict"] == "unknown"
    assert out["checked"] == 0
    assert out["unchecked"][0]["file"] == "C:/nowhere/main.c"
    assert out["unchecked"][0]["reason"]


def test_half_found_half_not_must_not_claim_fresh(tmp_path):
    """The mixed case is where over-claiming is easiest -- "none of the ones
    I could find are newer" is not "none of them are newer"."""
    elf = _elf(tmp_path, 1_000_000)
    src = _src(tmp_path, "a.c", 999_000)
    out = source_freshness(elf, [_frame(src, "a.c"),
                                 _frame("C:/nowhere/b.c", "b.c")])
    assert out["verdict"] == "partial"
    assert out["checked"] == 1
    assert len(out["unchecked"]) == 1


def test_one_newer_file_makes_the_whole_verdict_stale(tmp_path):
    elf = _elf(tmp_path, 1_000_000)
    old = _src(tmp_path, "a.c", 999_000)
    new = _src(tmp_path, "b.c", 1_000_300)
    out = source_freshness(elf, [_frame(old, "a.c"), _frame(new, "b.c")])
    assert out["verdict"] == "stale"
    assert [x["file"] for x in out["stale"]] == [new]


def test_a_frame_with_no_path_says_why_it_could_not_be_checked(tmp_path):
    elf = _elf(tmp_path, 1_000_000)
    out = source_freshness(elf, [_frame(None, "main.c")])
    assert out["verdict"] == "unknown"
    assert "cannot be located" in out["unchecked"][0]["reason"]


def test_the_reason_for_not_found_comes_from_the_producer_not_hardcoded(tmp_path):
    """This function serves two sources. Hardcode "DWARF gave no directory"
    and the devicetree path -- where the real reason is that the west topdir
    could not be found -- gets a message pointing the wrong way."""
    elf = _elf(tmp_path, 1_000_000)
    item = {"file": "board.overlay", "file_path": None,
            "no_path_reason": "cannot find the west topdir"}
    out = source_freshness(elf, [item])
    assert out["unchecked"][0]["reason"] == "cannot find the west topdir"


def test_the_same_file_across_several_frames_counts_once(tmp_path):
    elf = _elf(tmp_path, 1_000_000)
    src = _src(tmp_path, "main.c", 1_000_600)
    out = source_freshness(elf, [_frame(src, "main.c")] * 4)
    assert out["checked"] == 1
    assert len(out["stale"]) == 1


def test_no_frames_is_unknown_not_fresh(tmp_path):
    out = source_freshness(_elf(tmp_path, 1_000_000), [])
    assert out["verdict"] == "unknown"


def test_an_unreadable_artifact_itself_is_reported(tmp_path):
    out = source_freshness(tmp_path / "nope.elf", [_frame("x", "x")])
    assert out["verdict"] == "unknown"
    assert "nope.elf" in out["unchecked"][0]["file"]
    assert "stat" in out["unchecked"][0]["reason"]


def test_stale_gives_a_next_step_and_is_not_phrased_as_a_conclusion(tmp_path):
    """mtime produces false positives (git checkout / west update touch the
    time without touching the content), so the message must be a warning plus
    a next step -- not "your line numbers are wrong"."""
    elf = _elf(tmp_path, 1_000_000)
    src = _src(tmp_path, "main.c", 1_000_600)
    w = source_freshness(elf, [_frame(src, "main.c")])["warning"]
    assert "build" in w
    assert "offset" in w, \
        "must offer a way to read it that does not rely on line numbers"
    assert "checkout" in w, \
        "must name where false positives come from, or the caller takes it as a conclusion"


def test_a_path_not_absolute_on_this_machine_is_stopped_before_stat(tmp_path):
    r"""On Windows `Path("/zephyr/kernel/thread.c").is_absolute()` is
    **False** -- a POSIX root path is taken as "the root of the current
    drive" and resolved against the CWD's drive.

    So an ELF built on another platform (exactly the kind design point 2 is
    there to catch) stats a different local checkout and **succeeds**,
    returning a confident `fresh`. Worse than not checking at all.
    """
    elf = _elf(tmp_path, 1_000_000)
    out = source_freshness(elf, [_frame("/zephyr/zephyr/kernel/thread.c",
                                        "thread.c")])
    assert out["verdict"] == "unknown", \
        "must not measure some other file and still say fresh"
    assert out["checked"] == 0
    assert "not an absolute path" in out["unchecked"][0]["reason"]


def test_a_relative_path_must_not_be_resolved_against_the_CWD(tmp_path):
    """`_join` produces a relative path when the base is relative and there is
    no comp_dir."""
    elf = _elf(tmp_path, 1_000_000)
    out = source_freshness(elf, [_frame("src/main.c", "main.c")])
    assert out["verdict"] == "unknown" and out["checked"] == 0


# --------------------------------------------------------------------
# Real ELF: the path must actually point at a file, and unwind's return must
# carry the verdict
# --------------------------------------------------------------------
def test_paths_resolved_from_a_real_ELF_point_at_real_files(elf):
    di = DebugInfo(elf)
    f, ln, path = di.source_full_of(elf.symbol("main").addr & ~1)
    assert f == "main.c" and ln
    assert path and path.endswith("/main.c")
    if not os.path.exists(path):
        # This ELF was built on another machine -- not what this test verifies
        pytest.skip(f"the ELF's DWARF path is not on this machine: {path}")
    assert os.path.isfile(path)


def test_every_frame_must_carry_a_file_path(elf):
    """**This is the only place on the whole path that produces `file_path`.**

    Measured: change `describe()`'s `"file_path": path` to `None` and all 479
    tests stay green -- because `source_full_of()` has tests (but it bypasses
    describe), while the `source_check` tests only check that the verdict lands
    in the allowed set, and an all-None result is exactly `unknown`, which is
    in that set.

    Which means the entire "source newer than the ELF" feature can be knocked
    out completely without a single test going red, and `unknown` looks
    completely reasonable. Precisely the shape this change exists to guard
    against.
    """
    fr = DebugInfo(elf).describe(elf.symbol("main").addr & ~1, "regs")
    assert fr["file"] == "main.c"
    assert fr["file_path"], \
        "describe() gave no file_path -- the freshness check silently dies"
    assert fr["file_path"].endswith("/main.c")


def test_unwinds_return_always_carries_source_check(elf):
    """decode_fault only takes `frames`, so this verdict has to be produced at
    the unwind layer -- otherwise every caller has to remember to do it."""
    di = DebugInfo(elf)
    pc = elf.symbol("main").addr & ~1
    out = di.unwind({"PC": pc, "SP": 0x20001000, "LR": 0}, lambda a: 0, 2)
    assert "source_check" in out
    sc = out["source_check"]
    if not os.path.exists(out["frames"][0].get("file_path") or ""):
        pytest.skip("the ELF's sources are not on this machine")
    assert sc["checked"] >= 1, \
        "the source is right here yet checked=0 -- the check never actually ran"
    assert sc["verdict"] in ("fresh", "stale", "partial")


def test_backtrace_still_returns_frames_when_stale(elf, monkeypatch):
    """The real invariant behind "a warning, not a refusal".

    The original only checked that `source_freshness` itself did not raise --
    a weakened copy of the previous test, never touching the actual question:
    does backtrace still return anything when stale?
    """
    import zephyr_ra_mcp.unwind as U
    monkeypatch.setattr(U, "source_freshness", lambda *a, **k: {
        "verdict": "stale", "checked": 1,
        "stale": [{"file": "x.c", "newer_by_s": 1.0}], "warning": "..."})
    pc = elf.symbol("main").addr & ~1
    out = DebugInfo(elf).unwind({"PC": pc, "SP": 0x20001000, "LR": 0},
                                lambda a: 0, 2)
    assert out["frames"], "being stale must not turn backtrace into nothing"
    assert out["source_check"]["verdict"] == "stale"


# --------------------------------------------------------------------
# devicetree is the second scene of the same error (the artifact is
# zephyr.dts, not the ELF)
#
# The input list must be read from CMake's depfile. Deriving it from each
# node's `defined_in` has two holes, and both of them give an overconfident
# `fresh` -- see dts_inputs's docstring.
# --------------------------------------------------------------------
@pytest.fixture
def any_stage_allowed(monkeypatch):
    """gating is not what this file is here to verify."""
    from zephyr_ra_mcp import server
    monkeypatch.setattr(server.SESSION, "stage", 8)
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})


def _depfile(tmp_path, body):
    d = tmp_path / "zephyr"
    d.mkdir(exist_ok=True)
    (d / "zephyr.dts.d").write_text(body, encoding="utf-8")
    return tmp_path


def test_depfile_continuations_and_several_files_per_line_both_parse(tmp_path):
    from zephyr_ra_mcp.building import dts_inputs
    bd = _depfile(tmp_path, "empty_file.o: C:/z/a.dts \\\n"
                            " C:/z/b.dtsi C:/z/c.h \\\n"
                            " C:/app/app.overlay\n")
    items, why = dts_inputs(bd)
    assert why is None
    assert [i["file"] for i in items] == \
        ["a.dts", "b.dtsi", "c.h", "app.overlay"]
    assert items[0]["file_path"] == "C:/z/a.dts"


def test_cutting_off_the_target_must_not_cut_at_the_drive_letter(tmp_path):
    """`empty_file.o: C:/...` -- going for the first colon cuts at `C:`, so
    the first dependency becomes `/z/a.dts` (drive letter gone) and then stats
    somewhere else entirely."""
    from zephyr_ra_mcp.building import dts_inputs
    items, _ = dts_inputs(_depfile(tmp_path, "empty_file.o: C:/z/a.dts\n"))
    assert items[0]["file_path"] == "C:/z/a.dts"


def test_spaces_in_paths_are_escaped(tmp_path):
    r"""This project's repo is literally called `Zephyr RTOS` -- the depfile
    writes it as `Zephyr\ RTOS`. Without unescaping it gets split into two
    files that do not exist, both reported as not found."""
    from zephyr_ra_mcp.building import dts_inputs
    items, _ = dts_inputs(_depfile(
        tmp_path, "x.o: C:/Users/K/Zephyr\\ RTOS/app.overlay\n"))
    assert [i["file_path"] for i in items] == \
        ["C:/Users/K/Zephyr RTOS/app.overlay"]


def test_no_depfile_is_unknown_and_says_what_to_do(tmp_path):
    from zephyr_ra_mcp.building import dts_inputs
    items, why = dts_inputs(tmp_path)
    assert items == []
    assert why and "build" in why, \
        "must give the next step, not just say it was not found"


def test_read_devicetrees_verdict_must_not_change_with_the_query(
        any_stage_allowed, tmp_path):
    """Same zephyr.dts, same moment: different queries must get the same
    verdict.

    The original fed the check **the nodes this query matched**, so no
    node_path returned `fresh` while querying one particular node returned
    `stale` -- and `fresh` is an active guarantee that carries no scope.
    """
    from support import call
    bd = _depfile(tmp_path, "x.o: {}\n".format(
        (tmp_path / "src.dtsi").as_posix()))
    (tmp_path / "src.dtsi").write_text("/* x */\n", encoding="utf-8")
    (tmp_path / "zephyr" / "zephyr.dts").write_text(
        "/dts-v1/;\n/ {\n\t/* node '/soc' defined in a.dtsi:1 */\n"
        "\tsoc {\n\t\tstatus = \"okay\";\n\t};\n};\n", encoding="utf-8")
    # zephyr.dts is newer than its source -> fresh; both queries must agree
    os.utime(tmp_path / "src.dtsi", (1_000_000, 1_000_000))
    os.utime(tmp_path / "zephyr" / "zephyr.dts", (2_000_000, 2_000_000))
    a = call("read_devicetree", build_dir=str(tmp_path))["source_check"]
    b = call("read_devicetree", build_dir=str(tmp_path),
             node_path="/soc")["source_check"]
    assert a == b == {"verdict": "fresh", "checked": 1}

    # source becomes newer -> both queries must flip to stale
    os.utime(tmp_path / "src.dtsi", (3_000_000, 3_000_000))
    a = call("read_devicetree", build_dir=str(tmp_path))["source_check"]
    b = call("read_devicetree", build_dir=str(tmp_path),
             node_path="/soc")["source_check"]
    assert a["verdict"] == b["verdict"] == "stale"


def test_read_devicetree_with_no_depfile_says_why_not_omits_the_field(
        any_stage_allowed, tmp_path):
    from support import call
    d = tmp_path / "zephyr"
    d.mkdir()
    (d / "zephyr.dts").write_text("/dts-v1/;\n/ {\n\tsoc {\n\t};\n};\n",
                                  encoding="utf-8")
    sc = call("read_devicetree", build_dir=str(tmp_path))["source_check"]
    assert sc["verdict"] == "unknown"
    assert "zephyr.dts.d" in sc["unchecked"][0]["file"]
