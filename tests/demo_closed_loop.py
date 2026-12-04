"""Closed-loop demo: three rounds of build -> flash -> observe -> modify, no human in the loop.

This is the project's own claim, exercised. Every leg had been verified
individually before (Phase F, §6), but "three rounds in a row with no manual
step" was only ever an inference -- and the gap between inference and
measurement has cost this project too many times already.

What each round does:

1. **Modify** -- rewrite `DEMO_SEED` in `src/demo_knob.h`.
2. **build** -- `elf_changed=True` is required, otherwise this round verified
   nothing. Then confirm `read_var` really is blocked by gating (with a new ELF
   against old firmware, a read takes the new symbol address into the old
   layout: it succeeds, the value is wrong, and nothing says so).
3. **flash** -- through `h_flash`, which releases the probe itself and
   reconnects.
4. **Observe** -- re-establish the facts stage by stage (stage 1-5), reset once
   for a clean boot, then ask **two independent paths** one question each:
   `read_log` for what the firmware printed itself, `read_var` for memory read
   directly.
5. The next round's seed is **derived from the checksum observed this round**,
   not a pre-baked sequence -- if observation does not genuinely make it back to
   the host, the loop cannot continue.

Why the firmware computes a checksum instead of just holding a constant:
**when the flash did not take but the ELF was already updated, comparing the
constant alone passes.** read_var uses the new ELF's address to read the old
firmware, and what it finds is exactly the value written last round. That is the
§8.20 shape, "failure that looks like success", and not letting that slip
through is the whole reason this demo exists.

How to run it (needs a board and a full toolchain):

    ZEPHYR_RA_HW=1 python tests/demo_closed_loop.py

or through the tests (same code, with asserts):

    ZEPHYR_RA_HW=1 pytest tests/hw/test_closed_loop_hw.py -s

**On exit it restores `demo_knob.h` and rebuilds / reflashes**, putting both the
tree and the board back where they were. That happens on mid-run failure too
(`finally`).
"""

from __future__ import annotations

import asyncio
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from support import APP_PATH, BOARD, BUILD_DIR, call, run  # noqa: E402

KNOB = APP_PATH / "src" / "demo_knob.h"

# The same constant as the firmware's demo_compute(). The comparison only means
# something if the host computes its own copy independently.
HASH_MULT = 2654435761
U32 = 0xFFFFFFFF

# `[00:00:01.234,567] <inf> main: demo: seed=41234 checksum=0x...`
LOG_RE = re.compile(r"demo: seed=(\d+) checksum=0x([0-9a-fA-F]{8})")

ROUNDS = 3
BOOT_WAIT_S = 20.0


def checksum(seed: int) -> int:
    return (seed * HASH_MULT) & U32


def derive_seed(observed: int, avoid: int | None = None) -> int:
    """Derive the next round's seed from an observed value.

    Fixed to five digits so the log line stays readable. If it comes out equal to
    the current value, nudge it by one -- an unchanged seed means no relink, and
    that round would verify nothing.
    """
    s = 10000 + (observed % 90000)
    if avoid is not None and s == avoid:
        s = 10000 + ((s - 10000 + 1) % 90000)
    return s


def knob_source(seed: int) -> str:
    return (
        "/* Knob for the closed-loop demo -- rewritten by tests/demo_closed_loop.py.\n"
        " *\n"
        " * Deliberately its own file: the demo only needs to overwrite the whole file,\n"
        " * with no regex substitution against main.c. Getting main.c wrong is fine when\n"
        " * the consequence is a broken build; the real trouble is a build that passes\n"
        " * having changed something else.\n"
        " *\n"
        " * The format is fixed to the single line below; editing it by hand is fine too.\n"
        " */\n"
        f"#define DEMO_SEED {seed}u\n"
    )


class DemoError(AssertionError):
    """The demo cannot continue. The message has to say which step it stuck on."""


def _sleep(s: float) -> None:
    run(asyncio.sleep(s))


def _drain_log() -> int:
    """Push the cursor to now, so everything read afterwards is post-reset.

    Without draining it, last round's boot message still in the ring gets matched
    first -- and that line looks completely normal, only the seed is stale.
    """
    total = 0
    for _ in range(20):
        d = call("read_log", timeout_ms=200)
        n = d.get("count", 0)
        total += n
        if n == 0:
            break
    return total


def _wait_boot_line(seed: int, log) -> tuple[int, int, str]:
    """Wait for the firmware to print this round's demo line itself."""
    deadline = time.time() + BOOT_WAIT_S
    seen: list[str] = []
    while time.time() < deadline:
        d = call("read_log", timeout_ms=500)
        if "error" in d:
            raise DemoError(f"read_log failed: {d['error']}")
        for ln in d.get("lines") or []:
            seen.append(ln)
            m = LOG_RE.search(ln)
            if m:
                got_seed = int(m.group(1))
                if got_seed != seed:
                    # That is the old line, not yet drained -- not a failure.
                    # Keep waiting.
                    continue
                return got_seed, int(m.group(2), 16), ln
        _sleep(0.3)
    raise DemoError(
        f"waited {BOOT_WAIT_S:.0f}s and never saw the seed={seed} boot line. "
        f"{len(seen)} log lines arrived in that window"
        + (f", last one: {seen[-1]!r}" if seen else " (no log at all)")
        + ". If the log channel itself is alive, what got flashed is not this "
          "round's firmware.")


def _need(d: dict, what: str) -> dict:
    if "error" in d:
        raise DemoError(f"{what} failed: {d['error']}"
                        + (f" ({d.get('hint')})" if d.get("hint") else ""))
    return d


def build_and_flash(seed: int, log) -> dict:
    """Modify -> build -> flash -> re-establish the facts. Returns this round's evidence."""
    KNOB.write_text(knob_source(seed), encoding="utf-8")
    log(f"  rewrote demo_knob.h: DEMO_SEED = {seed}")

    b = _need(call("build", board=BOARD, app_path=str(APP_PATH),
                   build_dir=str(BUILD_DIR)), "build")
    if not b.get("elf_changed"):
        raise DemoError(
            "build finished but the ELF did not change -- this round verified "
            "nothing. Most likely demo_knob.h is not included anywhere, or the "
            "seed is the same as last round's.")
    log(f"  build done, build_id {b['elf_build_id'][:12]}"
        f", stage {b['staging']['stage_was']} -> {b['staging']['stage_now']}")

    # Gating has to actually block. This check is not a formality: with a new
    # ELF against old firmware, read_var returns a value, the value is wrong, and
    # nothing gives it away.
    blocked = call("read_var", symbol="demo_seed")
    if "error" not in blocked or "is not available" not in blocked["error"]:
        raise DemoError("read_var is still usable after a build -- gating did not "
                        "take effect, and this is exactly where \"new ELF, old "
                        "firmware\" silently reads the wrong value.")
    log("  gating in effect: read_var is invisible at stage 1")

    f = _need(call("flash", build_dir=str(BUILD_DIR)), "flash")
    if f.get("warning"):
        log(f"  flash warning: {f['warning']}")
    log(f"  flash done (reconnected {f['probe']['reconnected']})")

    for sid in range(1, 6):
        v = _need(call("stage_verify", stage_id=sid), f"stage_verify({sid})")
        if not v["passed"]:
            raise DemoError(f"stage {sid} did not pass: {v['evidence']}")
    log("  stage 1-5 re-verified")
    return b


def observe(seed: int, log) -> dict:
    """Ask two independent paths one question each, and compare against the host's own arithmetic."""
    want = checksum(seed)

    _drain_log()
    _need(call("reset", halt_after=False), "reset")
    _sleep(1.0)

    log_seed, log_csum, line = _wait_boot_line(seed, log)
    log(f"  log   : {line.strip()}")

    var_seed = _need(call("read_var", symbol="demo_seed"), "read_var")["value"]
    var_csum = _need(call("read_var", symbol="demo_checksum"),
                     "read_var")["value"]
    boots = _need(call("read_var", symbol="demo_boots"), "read_var")["value"]
    log(f"  memory: demo_seed={var_seed} demo_checksum=0x{var_csum:08X} "
        f"demo_boots={boots}")

    if var_seed != seed:
        raise DemoError(
            f"demo_seed in memory is {var_seed}; this round wrote {seed}. "
            "What is running on the board is not the firmware just flashed.")
    if var_csum != want:
        raise DemoError(
            f"demo_checksum is 0x{var_csum:08X}; the host computes 0x{want:08X}. "
            "The constant matches but the computed value does not -- what is "
            "being read is the old firmware's memory.")
    if (log_seed, log_csum) != (var_seed, var_csum):
        raise DemoError(
            f"the two paths disagree: log says seed={log_seed}/0x{log_csum:08X}, "
            f"memory says seed={var_seed}/0x{var_csum:08X}. "
            "The disagreement is itself the signal -- do not pick a side to "
            "believe.")

    sh = _need(call("send_shell", cmd="kernel version"), "send_shell")
    ver = " ".join(sh.get("lines") or []) or "(no response)"
    log(f"  shell : {ver}")

    return {"seed": seed, "checksum": var_csum, "boots": boots,
            "log_line": line.strip(), "shell": ver}


def run_rounds(rounds: int = ROUNDS, log=print) -> dict:
    """Run the whole demo. Returns each round's evidence, then restores the tree and the board."""
    original = KNOB.read_text(encoding="utf-8") if KNOB.exists() else None
    if original is None:
        raise DemoError(
            f"{KNOB} not found. This demo needs demo_knob.h in the app plus "
            "demo_compute() in main.c (see the top of this file).")

    # The read_var / read_log / send_shell it needs are invisible at the low
    # stages (D3). Climb from 0 rather than assuming the current state -- the
    # premise of this demo is that nobody has to do anything first.
    for sid in range(0, 5):
        v = _need(call("stage_verify", stage_id=sid), f"stage_verify({sid})")
        if not v["passed"]:
            raise DemoError(f"stage {sid} did not even pass at the start: {v['evidence']}")

    start = _need(call("status"), "status")
    base_id = start.get("elf_build_id") or ""
    log(f"start: build_id {base_id[:12]}, stage {start.get('stage')}"
        f" (0-4 verified stage by stage)")

    # The first round's seed also comes from a real observation of the board --
    # never a hardcoded number.
    probe0 = call("read_var", symbol="demo_checksum")
    if "error" not in probe0:
        seed_now = _need(call("read_var", symbol="demo_seed"),
                         "read_var")["value"]
        first = derive_seed(probe0["value"], avoid=seed_now)
        log(f"first seed derived from the board's current value: "
            f"0x{probe0['value']:08X} -> {first}")
    else:
        clk = _need(call("read_var", symbol="SystemCoreClock"),
                    "read_var")["value"]
        first = derive_seed(clk)
        log(f"no demo_checksum on the board yet; using SystemCoreClock={clk} "
            f"-> {first}")

    results: list[dict] = []
    seed = first
    try:
        for n in range(1, rounds + 1):
            log(f"\n-- round {n} " + "-" * 40)
            t0 = time.time()
            build_and_flash(seed, log)
            ev = observe(seed, log)
            ev["round"] = n
            ev["seconds"] = round(time.time() - t0, 1)
            results.append(ev)
            log(f"  round {n} passed ({ev['seconds']}s)")
            nxt = derive_seed(ev["checksum"], avoid=seed)
            if n < rounds:
                log(f"  next seed derived from this round's checksum: "
                    f"0x{ev['checksum']:08X} -> {nxt}")
            seed = nxt
    finally:
        if KNOB.read_text(encoding="utf-8") != original:
            log("\n-- restoring " + "-" * 42)
            KNOB.write_text(original, encoding="utf-8")
            r = call("build", board=BOARD, app_path=str(APP_PATH),
                     build_dir=str(BUILD_DIR))
            if "error" in r:
                log(f"  restore build failed: {r['error']}")
            else:
                fl = call("flash", build_dir=str(BUILD_DIR))
                same = r.get("elf_build_id") == base_id
                log(f"  restored and reflashed (flash "
                    f"{'ok' if 'error' not in fl else 'failed'})"
                    f"; build_id {'same as at the start' if same else 'differs from the start'}")
                if not same:
                    log("  ** build_id differs from the start: tests/fixtures/ "
                        "is bound to build_id, so rerun "
                        "tests/record_fixtures.py -- otherwise the offline "
                        "unwind tests skip instead of failing. **")
                for sid in range(1, 6):
                    call("stage_verify", stage_id=sid)

    total = sum(r["seconds"] for r in results)
    log(f"\n{len(results)} rounds all passed, {total:.0f}s total"
        f" ({total / max(1, len(results)):.0f}s per round on average).")
    return {"rounds": results, "seconds": round(total, 1),
            "base_build_id": base_id}


def main() -> int:
    import json

    from support import DEVICE, ELF_PATH, PROBE_SERIAL, SVD_PATH

    args = {"device": DEVICE, "elf_path": str(ELF_PATH)}
    if SVD_PATH.exists():
        args["svd_path"] = str(SVD_PATH)
    if PROBE_SERIAL:
        args["probe_serial"] = int(PROBE_SERIAL)
    d = call("connect", **args)
    if "error" in d:
        print(f"could not connect: {d['error']}")
        return 1
    print(f"connected to {d.get('device')} (probe {d.get('probe_serial')})")
    try:
        out = run_rounds()
    finally:
        call("disconnect")
    print(json.dumps({"rounds": [r["round"] for r in out["rounds"]],
                      "seconds": out["seconds"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
