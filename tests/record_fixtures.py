"""Re-record the unwind scenes in `tests/fixtures/`. Needs a board attached.

    python tests/record_fixtures.py

The fixtures are bound to `elf_build_id`. **Rebuild the firmware and you have to
run this**, otherwise the addresses no longer line up and the offline tests skip
instead of failing -- coverage lost silently, and this is the piece that least
deserves to be lost silently (a wrong unwind produces a call chain that is
syntactically correct and entirely made up).

The method: wrap `unwind()` in a recording `read_u32` and store only the
addresses it **actually read**, so the fixture is guaranteed sufficient and
minimal -- no guessing how big a stack window to capture. On replay, reading an
address that was never recorded fails, and that failure is itself the signal
that unwind behaviour changed.

This script talks to the **board under test**, so every setting comes from the
`test` section, exactly like `tests/hw/`: ZEPHYR_RA_TEST_ELF /
ZEPHYR_RA_TEST_SVD / ZEPHYR_RA_TEST_DEVICE / ZEPHYR_RA_TEST_BOARD, or the
matching keys of `tests/local_config.json` (copy `local_config.example.json`).
**Do not take them from the `specimen` section**: a specimen is a fixed set of
artifacts on disk for the offline parser tests and deliberately does not follow
the board (tests/support.py says why). The one moment you re-record is the one
moment the two most likely differ -- bringing up another board -- and mixing
them would connect to the board in front of you with another part's device
name and SVD, then file the result under this board's label.

With several probes attached, name the serial with ZEPHYR_RA_TEST_PROBE (the
same variable the tests use).
"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
os.environ.setdefault("ZEPHYR_RA_PROJECT", tempfile.mkdtemp(prefix="zra-rec-"))

from zephyr_ra_mcp import server                      # noqa: E402
from zephyr_ra_mcp.unwind import debug_info           # noqa: E402
from support import BOARD, DEVICE, ELF_PATH, SVD_PATH, board_label  # noqa: E402

OUT = ROOT / "tests" / "fixtures"
# Both describe the board that is plugged in right now, so they come from
# the `test` section -- no path or part number is checked in here either (an
# unset one arrives as `<unset:ZEPHYR_RA_TEST_*>`, which cannot exist, so it is
# reported below instead of resolving to whatever happens to be on this disk).
ELF = str(ELF_PATH)
SVD = str(SVD_PATH)
# Recordings are filed per board as `<scene>.<label>.json`, where the label
# comes from the board's `profiles` block when it has one, and falls back to
# the raw Zephyr board name when it does not -- an ugly filename beats two
# boards silently sharing one. The
# filename only has to keep two boards apart, and the actual selection is by
# `elf_build_id`. Without the split, a run against a second board would
# overwrite the first one's set, and the only sign would be the other
# board's tests starting to skip. So an empty label is refused outright in
# preflight() rather than written as `<scene>..json` -- that filename still
# matches the glob and still loads, i.e. the collision would be complete and
# invisible.
LABEL = board_label(BOARD)
# With several probes attached connect refuses (and in that situation the
# J-Link DLL **hangs** rather than picking the wrong one), so this has to be
# specifiable here too. Reuses the variable the tests use.
PROBE_SERIAL = os.environ.get("ZEPHYR_RA_TEST_PROBE")


async def call(tool, **args):
    return json.loads((await server.call_tool(tool, args))[0].text)


def snapshot(name: str, note: str) -> None:
    p = server.PROBE
    regs = p.read_core_regs()
    reads: dict[str, int] = {}

    def rec(addr: int) -> int:
        v = p.read_u32(addr)
        reads[f"0x{addr:08X}"] = v
        return v

    res = debug_info(server.ELF).unwind(regs, rec, 32)
    data = {
        "note": note,
        "elf_build_id": server.ELF.build_id,
        "regs": dict(regs),
        "mem": reads,
        "expected_frames": [
            {k: f[k] for k in ("pc", "function", "file", "line", "via")}
            for f in res["frames"]],
        "expected_stopped_contains": res["stopped_reason"][:40],
    }
    (OUT / f"{name}.{LABEL}.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  {name}: {len(res['frames'])} frames, {len(reads)} memory reads")
    for f in res["frames"]:
        print(f"     {f['pc']} {f.get('function') or '?':<22} "
              f"{f.get('file') or '?'}:{f.get('line')} [{f['via']}]")


def preflight() -> str:
    """What is missing, or "" when we can record. Named settings only.

    Every one of these fails late and misleadingly if left to connect: an
    unset device reaches the J-Link DLL as "" and comes back as what looks
    like a hardware fault, and an empty LABEL silently files this board's
    recordings on top of another board's (see the note on LABEL above).
    """
    if not DEVICE:
        return ("no J-Link device name configured. Set ZEPHYR_RA_TEST_DEVICE, "
                "or `test.device` in tests/local_config.json (copy "
                "local_config.example.json) -- connect cannot guess it, and "
                "an empty one is reported as a probe failure.")
    if not ELF_PATH.exists():
        return (f"{ELF_PATH} not found. Point ZEPHYR_RA_TEST_ELF at the "
                f"zephyr.elf of the firmware currently on the board, or set "
                f"`test.elf` in tests/local_config.json. The fixtures are "
                f"keyed by its build_id, so it has to be that exact build.")
    if not LABEL:
        return ("no label to file the recordings under: board is unset. Set "
                "ZEPHYR_RA_TEST_BOARD (the name `west build -b` takes), and "
                "give it a `label` under `profiles.<board>` in "
                "tests/local_config.json. Without it every board writes "
                "`<scene>..json` and the second recording overwrites the "
                "first, with no sign but the other board's tests skipping.")
    return ""


async def main() -> int:
    problem = preflight()
    if problem:
        print("cannot record:", problem)
        return 1
    kw = {}
    if PROBE_SERIAL:
        kw["probe_serial"] = int(PROBE_SERIAL)
    if SVD_PATH.exists():
        kw["svd_path"] = SVD
    else:
        # **Not "if" -- this run will not get through.** The unwind scenes
        # themselves need only DWARF, but main() climbs stages 0-5 first and
        # stage 5 (gpio) opens with `if not SVD.loaded`, so it always stops
        # there. Its message names `svd_path` -- the connect argument, which
        # is not a lever the reader of this script has -- so say the one that
        # is, before the failure arrives wearing the wrong face.
        print(f"cannot record: no SVD at {SVD_PATH}. Stage 5 reads PORT "
              f"registers by name and will stop the climb below. Set "
              f"ZEPHYR_RA_TEST_SVD, or `test.svd` in "
              f"tests/local_config.json.")
        return 1
    d = await call("connect", device=DEVICE, elf_path=ELF, **kw)
    if "error" in d:
        print("connect failed:", d["error"])
        return 1
    print(f"connected  build_id={server.ELF.build_id}")

    # A previous run may have left the CPU halted on a fault; without a reset
    # stage 3 (log timestamps advancing) fails, and the reason looks like the
    # log channel is broken.
    await call("reset", halt_after=False)
    await asyncio.sleep(2)
    for s in range(6):
        r = await call("stage_verify", stage_id=s)
        if not r.get("passed"):
            print(f"stage {s} did not pass: {r.get('evidence')}")
            return 1
    # stage 6 (bus) has no reliable automatic verifier, but halt/backtrace sit
    # underneath it
    await call("stage_override", stage_key="bus", reason="capturing unwind fixtures")

    print("\ncapturing idle (pure CFI chain):")
    await call("halt")
    snapshot("unwind_idle",
             "halted while idle: arch_cpu_idle -> idle -> z_thread_entry")
    await call("resume")

    print("\ncapturing null deref (crosses the exception boundary):")
    await call("send_shell", cmd="crash null", timeout_ms=1500)
    await asyncio.sleep(1.0)
    snapshot("unwind_null_deref",
             "null deref: cmd_crash_null should show up past the exception boundary")

    print("\ncapturing stack overflow (stacking failed -- frame not trustworthy):")
    await call("reset", halt_after=False)
    await asyncio.sleep(2)
    await call("send_shell", cmd="crash stack", timeout_ms=1500)
    await asyncio.sleep(1.5)
    snapshot("unwind_stack_overflow",
             "stack overflow: stacking failed (MSTKERR on v7-M, STKOF on "
             "Armv8-M); the exception frame may or may not be readable")

    # Store the raw registers behind the fault decode too, so the rule engine
    # (D6) can be regression-tested offline.
    #
    # **This one deliberately is not bound to elf_build_id**, unlike the three
    # unwind fixtures above. All it stores is CFSR / HFSR / MMFAR / BFAR plus the
    # decoded result -- what it verifies is the bit-decoding rules, which have
    # nothing to do with the ELF layout, so a rebuild does not invalidate it.
    # Binding it would only make it skip pointlessly after every build, i.e.
    # lose coverage silently.
    # The three unwind fixtures are bound because they record every address the
    # unwinder read.
    d = await call("decode_fault")
    keep = ("cfsr", "hfsr", "mmfar", "bfar", "active_bits", "likely_cause")
    (OUT / f"fault_stack_overflow.{LABEL}.json").write_text(
        json.dumps({k: d[k] for k in keep if k in d},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n  fault_stack_overflow.{LABEL}.json: {d.get('likely_cause')}")

    # A second overflow of a different shape, when the app offers one. Captured
    # **after** the fault fixture on purpose, so that one stays paired with the
    # recursive scene above.
    #
    # On Armv8-M this is not a duplicate. Measured on Target C: the recursive
    # overflow and this one produce **the same CFSR** (STKOF alone) and
    # opposite outcomes -- one walks cleanly past the exception boundary, the
    # other lands on `0xAAAAAA02` (Zephyr's INIT_STACKS fill) and cannot be
    # walked at all. Recording only one shape would suggest STKOF means the
    # exception frame is trustworthy, and it does not (§8.40).
    await call("reset", halt_after=False)
    await asyncio.sleep(2)
    r = await call("send_shell", cmd="crash deep", timeout_ms=1500)
    if r.get("lines") is not None and "not found" not in str(r.get("lines")):
        await asyncio.sleep(1.5)
        print("\ncapturing deep overflow (16 distinct frames):")
        snapshot("unwind_stack_overflow_deep",
                 "stack overflow through 16 distinct frames")
    else:
        print("\n  (this app has no `crash deep` -- scene skipped)")

    await call("reset", halt_after=False)     # don't leave the board on a fault
    await call("disconnect")
    print("\nDone. Run `pytest tests/offline/test_unwind.py -q` to confirm "
          "the replay passes.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
