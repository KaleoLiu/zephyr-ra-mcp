"""Walk Zephyr's thread monitor list (`_kernel.threads`).

Why not just use the shell's `kernel thread list`: **once you halt, the shell
is dead** (the shell thread is not running) -- and a halt is exactly when you
most want to know where every thread is stuck. The list is walkable from the
debugger; it needs no cooperation from the target.

Offsets always come from DWARF, never hardcoded -- measured on this firmware
`next_thread` sits at +140 and `name` at +144, but that moves with Kconfig
(turn off `CONFIG_THREAD_NAME` and the `name` field is gone, shifting every
later field's offset forward).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .elf import ElfError, ElfInfo
from .dwarftype import type_db

# Mirrors include/zephyr/kernel_structs.h.
#
# BIT(2) was _THREAD_PRESTART in older Zephyr; in this version it is
# _THREAD_SLEEPING. The wrong version of this table turns "currently in
# k_msleep" into "has not started yet" -- a perfectly plausible, perfectly
# wrong conclusion. Check that version's kernel_structs.h before editing it.
STATE_BITS = [
    (1 << 0, "DUMMY"),
    (1 << 1, "PENDING"),
    (1 << 2, "SLEEPING"),
    (1 << 3, "DEAD"),
    (1 << 4, "SUSPENDED"),
    (1 << 5, "ABORTING"),
    (1 << 6, "SUSPENDING"),
    (1 << 7, "QUEUED"),
]

STACK_FILL = 0xAA          # CONFIG_INIT_STACKS fill value for the unused area
NUL = bytes(1)             # C string terminator, used to cut name[]
_MAX_THREADS = 64          # cap for when the list is corrupt, not an expected count
_MAX_STACK = 256 * 1024    # bigger than this means a garbage pointer -- do not read it

# The k_thread type has to be looked up through some variable of that type.
# Zephyr always has main and idle.
_THREAD_VARS = ("z_main_thread", "z_idle_threads")

_offset_cache: dict[str, dict] = {}


def _members(t: dict, base: int = 0, depth: int = 0) -> dict[str, dict]:
    """Flatten the members of anonymous unions / structs up into the outer level.

    Zephyr's `_thread_base` puts `prio` and `sched_locked` inside an anonymous
    union (sharing storage with `preempt`). Without seeing through it,
    `base.prio` simply cannot be found -- and that looks exactly like "this
    version has no priority field".
    """
    out: dict[str, dict] = {}
    for m in (t.get("members") or []):
        off = base + m.get("offset", 0)
        if m.get("name") is None:
            if depth < 4:
                for k, v in _members(m.get("type") or {}, off, depth + 1).items():
                    out.setdefault(k, v)
            continue
        out.setdefault(m["name"], {**m, "offset": off})
    return out


def _resolve(t: dict, path: str) -> tuple[int, int | None]:
    """Resolve 'base.prio' into (absolute offset, size). Raises KeyError if absent."""
    off = 0
    for part in path.split("."):
        m = _members(t).get(part)
        if m is None:
            raise KeyError(part)
        off += m["offset"]
        t = m.get("type") or {}
    return off, t.get("size")


def _thread_type(db) -> dict:
    tried = []
    for name in _THREAD_VARS:
        try:
            d = db.describe(name)
        except ElfError:
            d = None
        if d and d.get("members"):
            return d
        tried.append(name)
    raise ElfError(
        "No type information for struct k_thread (tried " + ", ".join(tried) + "). "
        "That usually means the ELF carries no DWARF -- it was stripped at build "
        "time, or this is not a debug build. Confirm CONFIG_DEBUG_INFO=y, then "
        "rebuild, flash, and connect again.")


def offsets(elf: ElfInfo) -> dict[str, Any]:
    """Work out this ELF's struct offsets. Cached by build_id.

    A different ELF gets a different set -- reading new firmware through an old
    layout yields garbage that looks entirely plausible.
    """
    key = elf.build_id
    hit = _offset_cache.get(key)
    if hit is not None:
        return hit

    db = type_db(elf)
    kt = _thread_type(db)

    try:
        kern = db.describe("_kernel")
    except ElfError:
        kern = None
    if not kern or not kern.get("members"):
        raise ElfError(
            "No type information for `_kernel`, so the thread list cannot be "
            "located. Confirm this is a Zephyr debug build "
            "(CONFIG_DEBUG_INFO=y).")

    km = _members(kern)
    if "threads" not in km:
        raise ElfError(
            "`_kernel` has no `threads` field -- this firmware was built with "
            "CONFIG_THREAD_MONITOR=n, so the thread monitor list does not "
            "exist at all. To list threads, add CONFIG_THREAD_MONITOR=y to "
            "prj.conf, then rebuild and flash.")

    out: dict[str, Any] = {
        "kernel_threads": km["threads"]["offset"],
        "fields": {},
        "missing": [],
    }

    # cpus[0].current: "which thread is running right now". Not fatal if absent.
    try:
        cpus = km["cpus"]
        elem = cpus["type"]["element"]
        out["kernel_current"] = (cpus["offset"]
                                 + _members(elem)["current"]["offset"])
    except (KeyError, TypeError):
        out["kernel_current"] = None

    # Without next_thread we cannot walk at all; a missing other field just
    # costs one column.
    try:
        out["fields"]["next_thread"] = _resolve(kt, "next_thread")[0]
    except KeyError:
        raise ElfError(
            "`struct k_thread` has no `next_thread` field -- that field comes "
            "from CONFIG_THREAD_MONITOR, and with it off there is no list to "
            "walk. Add CONFIG_THREAD_MONITOR=y, then rebuild and flash.")

    for key_, path in (("prio", "base.prio"),
                       ("state", "base.thread_state"),
                       ("name", "name"),
                       ("stack_start", "stack_info.start"),
                       ("stack_size", "stack_info.size"),
                       ("psp", "callee_saved.psp"),
                       ("entry", "entry.pEntry"),
                       ("exc_return", "arch.mode_exc_return"),
                       ("v1", "callee_saved.v1"), ("v2", "callee_saved.v2"),
                       ("v3", "callee_saved.v3"), ("v4", "callee_saved.v4"),
                       ("v5", "callee_saved.v5"), ("v6", "callee_saved.v6"),
                       ("v7", "callee_saved.v7"), ("v8", "callee_saved.v8")):
        try:
            off, size = _resolve(kt, path)
        except KeyError:
            out["missing"].append(path)
            continue
        out["fields"][key_] = off
        if key_ == "name":
            out["name_size"] = size or 32

    _offset_cache[key] = out
    return out


def init_stacks_enabled(elf_path: str | Path) -> bool | None:
    """Read CONFIG_INIT_STACKS from the .config sitting next to the ELF.

    With it off the stack carries no 0xAA fill, so the scanned "usage" is
    uninitialised memory presented as a result -- a number that looks entirely
    normal and is wrong. Returns None when it cannot be determined, so the
    caller can say "cannot tell" instead of handing back a guess.
    """
    cfg = Path(elf_path).parent / ".config"
    if not cfg.exists():
        return None
    for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("CONFIG_INIT_STACKS="):
            return line.split("=", 1)[1].strip() == "y"
        if line.strip() == "# CONFIG_INIT_STACKS is not set":
            return False
    return False


def _stack_used(probe, start: int, size: int) -> int:
    """High water mark: count up from the bottom of the stack while it is still 0xAA."""
    blob = probe.read_mem(start, size, width=4)
    i = 0
    while i < len(blob) and blob[i] == STACK_FILL:
        i += 1
    return size - i


def list_threads(probe, elf: ElfInfo, stack_usage: bool = True) -> dict[str, Any]:
    """Walk the list and return the state of every thread.

    Works both halted and running. While running, what you get is a snapshot
    "over the scan" -- each thread was read at a different moment, not all at
    the same instant (see PROJECT_PLAN §8.3).
    """
    off = offsets(elf)
    f = off["fields"]
    kern = elf.symbol("_kernel").addr & ~1

    def u32(addr: int) -> int:
        return int.from_bytes(probe.read_mem(addr, 4, width=4), "little")

    current = None
    if off.get("kernel_current") is not None:
        current = u32(kern + off["kernel_current"])

    fill = init_stacks_enabled(elf.path)
    want_stack = stack_usage and "stack_start" in f and "stack_size" in f

    threads: list[dict[str, Any]] = []
    seen: set[int] = set()
    node = u32(kern + off["kernel_threads"])
    truncated = False

    while node:
        if node in seen:
            truncated = True
            break
        if len(threads) >= _MAX_THREADS:
            truncated = True
            break
        seen.add(node)

        t: dict[str, Any] = {"addr": f"0x{node:08X}"}
        if current is not None:
            t["is_current"] = (node == current)

        if "name" in f:
            raw = bytes(probe.read_mem(node + f["name"],
                                       off.get("name_size", 32), width=1))
            t["name"] = raw.split(NUL)[0].decode("utf-8", "replace") or None

        if "prio" in f:
            t["prio"] = int.from_bytes(
                probe.read_mem(node + f["prio"], 1, width=1),
                "little", signed=True)

        if "state" in f:
            st = probe.read_mem(node + f["state"], 1, width=1)[0]
            t["state_raw"] = st
            flags = [n for b, n in STATE_BITS if st & b]
            # No bits set = runnable. That is a normal state, not "unknown".
            t["state"] = flags or ["READY"]

        if "psp" in f:
            t["psp"] = f"0x{u32(node + f['psp']):08X}"

        if "entry" in f:
            ep = u32(node + f["entry"])
            t["entry"] = f"0x{ep:08X}"
            try:
                span = elf.function_at(ep)
                if span is not None:
                    t["entry_function"] = span.name
            except (ElfError, AttributeError):
                pass

        if want_stack:
            start = u32(node + f["stack_start"])
            size = u32(node + f["stack_size"])
            t["stack_start"] = f"0x{start:08X}"
            t["stack_size"] = size
            if not start or not (0 < size <= _MAX_STACK):
                t["stack_used"] = None
                t["stack_note"] = "stack_info looks implausible -- did not read it"
            elif fill is False:
                t["stack_used"] = None
                t["stack_note"] = ("CONFIG_INIT_STACKS=n, so the stack has no "
                                   "0xAA fill and usage cannot be computed")
            else:
                used = _stack_used(probe, start, size)
                t["stack_used"] = used
                t["stack_pct"] = used * 100 // size
                if fill is None:
                    t["stack_note"] = ("no .config found, so CONFIG_INIT_STACKS "
                                       "could not be confirmed -- if it is n, "
                                       "this number means nothing")

        threads.append(t)
        node = u32(node + f["next_thread"])

    out: dict[str, Any] = {"threads": threads, "count": len(threads)}
    if current is not None:
        out["current"] = f"0x{current:08X}"
    if off["missing"]:
        out["unavailable_fields"] = off["missing"]
    if truncated:
        out["truncated"] = True
        out["warning"] = (f"the list loops after entry {len(threads)}, or ran "
                          f"past the cap of {_MAX_THREADS} -- this listing may "
                          "be incomplete. If the target is running, the "
                          "scheduler may simply have moved mid-scan; halt and "
                          "read again to tell the two apart.")
    return out


# ---------------------------------------------------------------
# Reconstruct the registers of a switched-out thread
# ---------------------------------------------------------------

# The 8 words hardware stacks on exception entry: R0 R1 R2 R3 R12 LR PC xPSR.
# The basic frame and the FPU extended frame have **identical first 8 words**
# -- the only difference is whether S0-S15 + FPSCR follow, which affects
# nothing but "how much to add to SP once it is popped".
_EXC_FRAME_WORDS = 8
_EXC_FRAME_BASIC = 32
_EXC_FRAME_FPU_EXTRA = 72
_XPSR_ALIGN_BIT = 1 << 9        # 8-byte alignment padding was applied on stacking
_XPSR_THUMB_BIT = 1 << 24       # always 1 on Cortex-M


def thread_registers(probe, elf: ElfInfo, node: int) -> tuple[dict, list[str]]:
    """Rebuild the registers of thread `node` as of the switch-out, ready to feed unwind().

    In PendSV, Zephyr saves v1-v8 (= R4-R11) and the PSP of the moment into
    `thread->callee_saved`, and that PSP points at the **hardware-stacked
    exception frame** (measured: 11/11 had word[6] inside a known function
    with the xPSR T bit set). So:

        R4-R11  <- callee_saved.v1-v8
        R0-R3, R12, LR, PC <- the exception frame
        SP      <- psp + frame size

    The frame size depends on EXC_RETURN's FType (bit 4). With
    `CONFIG_ARM_STORE_EXC_RETURN=y` Zephyr keeps it in `arch.mode_exc_return`,
    so there is nothing to guess; without that field we assume the basic frame
    and say so in the warnings.

    Returns (regs, warnings). **A warning is not a failure** -- the caller must
    still get the data, but must know which part of it is inferred.
    """
    off = offsets(elf)
    f = off["fields"]
    warn: list[str] = []

    def u32(a: int) -> int:
        return int.from_bytes(probe.read_mem(a, 4, width=4), "little")

    for need in ("callee_saved.psp", "callee_saved.v1"):
        key = need.split(".")[-1] if need != "callee_saved.psp" else "psp"
        if key not in f:
            raise ElfError(
                f"`struct k_thread` has no {need} -- the switched-out context "
                "cannot be recovered. This layout is Cortex-M specific "
                "(arch/arm/core); another architecture needs its own "
                "implementation.")

    psp = u32(node + f["psp"])
    if not psp:
        raise ElfError(
            f"callee_saved.psp of thread @0x{node:08X} is 0 -- it has most "
            "likely never been scheduled (just created, never switched in). "
            "Such a thread has no stack to look at.")

    try:
        words = [u32(psp + 4 * i) for i in range(_EXC_FRAME_WORDS)]
    except Exception as e:                                  # noqa: BLE001
        raise ElfError(
            f"cannot read the exception stack frame at 0x{psp:08X} "
            f"({type(e).__name__}) -- the location psp points at is "
            "unreadable, so the stack may already be corrupt.") from e

    r0, r1, r2, r3, r12, lr, pc, xpsr = words

    if not (xpsr & _XPSR_THUMB_BIT):
        warn.append(
            f"the Thumb bit of xPSR = 0x{xpsr:08X} is 0, but on Cortex-M it is "
            "always 1 -- psp most likely does not point at an exception frame, "
            "so the call chain below is not trustworthy.")

    size = _EXC_FRAME_BASIC
    exc = None
    if "exc_return" in f:
        exc = probe.read_mem(node + f["exc_return"], 1, width=1)[0]
        # The low byte of EXC_RETURN is always 0xEx or 0xFx. Anything else
        # means the field was never written (the thread has not yet been
        # switched through PendSV), and then bit 4 carries no information --
        # reading 0 would be taken as "extended frame", adding 72 bytes too
        # many to SP, wrecking frame 0's CFA while the resulting call chain
        # still looks entirely reasonable.
        if (exc & 0xF0) not in (0xE0, 0xF0):
            warn.append(
                f"arch.mode_exc_return = 0x{exc:02X} is not a legal EXC_RETURN "
                "low byte (expected 0xEx / 0xFx) -- this thread has probably "
                "never been switched through PendSV. Assumed the basic frame "
                "(32 bytes).")
            exc = None
        elif not (exc & 0x10):        # FType=0 -> extended frame with FPU state
            size += _EXC_FRAME_FPU_EXTRA
    else:
        warn.append(
            "the firmware has no CONFIG_ARM_STORE_EXC_RETURN, so whether this "
            "is an FPU extended frame cannot be determined; assumed the basic "
            "frame (32 bytes). With FPU_SHARING enabled, frame 0's SP may be "
            "72 bytes short.")
    if xpsr & _XPSR_ALIGN_BIT:
        size += 4

    regs = {"R0": r0, "R1": r1, "R2": r2, "R3": r3, "R12": r12,
            "LR": lr, "PC": pc,
            "SP": (psp + size) & 0xFFFFFFFF,
            "PSP": psp}
    for i in range(8):                # v1..v8 -> R4..R11
        key = f"v{i + 1}"
        if key in f:
            regs[f"R{i + 4}"] = u32(node + f[key])

    return regs, warn


def find_thread(probe, elf: ElfInfo, want: str) -> int:
    """Find a thread by name or address and return its address.

    Names can repeat (measured: two threads both called `udc` at once), and in
    that case do not just pick one -- the wrong one reads its stack just as
    happily, and the result looks entirely reasonable.
    """
    w = want.strip()
    if w.lower().startswith("0x"):
        return int(w, 16)

    off = offsets(elf)
    f = off["fields"]
    kern = elf.symbol("_kernel").addr & ~1

    def u32(a):
        return int.from_bytes(probe.read_mem(a, 4, width=4), "little")

    node, seen, hits, names = u32(kern + off["kernel_threads"]), set(), [], []
    while node and node not in seen and len(seen) < _MAX_THREADS:
        seen.add(node)
        nm = None
        if "name" in f:
            raw = bytes(probe.read_mem(node + f["name"],
                                       off.get("name_size", 32), width=1))
            nm = raw.split(NUL)[0].decode("utf-8", "replace")
        names.append(nm or f"0x{node:08X}")
        if nm == w:
            hits.append(node)
        node = u32(node + f["next_thread"])

    # The same walk `list_threads` does -- and it reports when the list was cut
    # short, either by the revisit guard or by the cap. Dropping that signal
    # here turned a partial list into an assertion of absence: "No thread named
    # X. Currently present: <names>" reads as the complete set, and the caller
    # goes off checking the spelling of a thread that is simply past the cut
    # (§8.44).
    truncated = bool(node) and node in seen or len(seen) >= _MAX_THREADS
    if not hits:
        if truncated:
            raise ElfError(
                f"No thread named \"{w}\" among the first {len(seen)} threads, "
                f"but the walk did not finish -- "
                + ("it came back to a thread it had already visited, so "
                   "_kernel.threads is looping (a corrupted next_thread "
                   "pointer does this)"
                   if bool(node) and node in seen else
                   f"it stopped at the {_MAX_THREADS}-thread cap")
                + f". So this is not proof the thread is absent. Seen so far: "
                  f"{', '.join(names)}. Use list_threads to see the same walk "
                  "with its truncation reported, or pass the address directly "
                  "(0x...).")
        raise ElfError(
            f"No thread named \"{w}\". Currently present: {', '.join(names)}. "
            "You can also pass an address directly (0x...), obtained from "
            "list_threads.")
    if len(hits) > 1:
        raise ElfError(
            f"{len(hits)} threads are all named \"{w}\" "
            f"({', '.join(f'0x{h:08X}' for h in hits)}) -- specify one by "
            "address instead. The wrong one reads its stack just as happily, "
            "and the result looks entirely reasonable.")
    return hits[0]


def thread_info(probe, elf: ElfInfo, node: int) -> dict[str, Any]:
    """Summary of a single thread (name / priority / state / whether it is running).

    `is_current` is the watershed for backtrace: for the thread that is running
    right now, `callee_saved` holds the stale values from the last time it was
    switched out.
    """
    off = offsets(elf)
    f = off["fields"]
    kern = elf.symbol("_kernel").addr & ~1

    def u32(a):
        return int.from_bytes(probe.read_mem(a, 4, width=4), "little")

    out: dict[str, Any] = {"addr": f"0x{node:08X}"}
    if "name" in f:
        raw = bytes(probe.read_mem(node + f["name"],
                                   off.get("name_size", 32), width=1))
        out["name"] = raw.split(NUL)[0].decode("utf-8", "replace") or None
    if "prio" in f:
        out["prio"] = int.from_bytes(
            probe.read_mem(node + f["prio"], 1, width=1), "little", signed=True)
    if "state" in f:
        st = probe.read_mem(node + f["state"], 1, width=1)[0]
        out["state"] = [n for b, n in STATE_BITS if st & b] or ["READY"]
    if off.get("kernel_current") is not None:
        out["is_current"] = (u32(kern + off["kernel_current"]) == node)
    return out
