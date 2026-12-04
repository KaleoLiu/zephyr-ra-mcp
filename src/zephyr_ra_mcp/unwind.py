"""DWARF backtrace: address -> function/file:line, then walk up the call chain.

**Really unwind with the CFI in `.debug_frame` -- never scan the stack and
guess.** Stack scanning treats any value that happens to look like a return
address as a caller, and produces a call chain that looks entirely plausible
but is fabricated. That is unacceptable under "rather refuse than guess" --
when we cannot go further we say so, and say where we got stuck.

**Cortex-M exception boundaries need their own handling.** When LR is an
EXC_RETURN (`0xFFFFFFxx`), the interrupted context is not in anything CFI
describes -- it is in the exception frame the hardware stacked. The fault site
is always exactly this case: vector catch stops the CPU at the handler entry,
and without crossing the boundary the backtrace stops at the handler -- while
the layer below is precisely what the user needs to see.

Errors are always `ElfError`: this is still an ELF/DWARF problem, and
`call_tool` already catches it.
"""

from __future__ import annotations

import bisect
import re
from pathlib import Path
from typing import Any, Callable

from .elf import ElfError, ElfInfo

# ARM's DWARF register numbers are simply r0-r15.
_DW_SP, _DW_LR, _DW_PC = 13, 14, 15
_REG_NAMES = {i: f"R{i}" for i in range(13)}
_REG_NAMES.update({_DW_SP: "SP", _DW_LR: "LR", _DW_PC: "PC"})

MAX_FRAMES = 32


def check_exception_frame(exc_return: int, sp: int, pc: int,
                          xpsr: int, cfsr: int | None = None) -> dict:
    """Ask whether the hardware could have written this exception frame.

    **The CFSR bit does not answer this.** Measured on one part, one firmware,
    the same `CFSR = 0x00100000` (STKOF alone): a recursive overflow left the
    frame intact and unwound 16 correct levels, while an overflow through 16
    distinct frames left fill bytes and could not be walked at all. So
    "stacking failed" is not a property of the bit -- it has to be asked of
    the frame that was actually read.

    What is checked here are **architectural impossibilities**, not patterns.
    That distinction is the whole point. Matching the `0xAA` INIT_STACKS fill
    was the obvious idea and it does not work: measured, an Armv7-M MSTKERR
    scene held no fill at all -- stale live data, with a RAM address sitting
    in the xPSR slot -- and the unwinder turned it into
    `tcp_recv @ tcp.c:541`. A real function, a real file, a real line, and
    entirely invented. A fill-pattern check accepts that frame. These do not.

    The three that carry the weight, all of them things a Cortex-M cannot do:

    - **T-bit, and only when the fault cause allows it.** There is no ARM
      state on this profile, so a stacked xPSR with bit 24 clear normally
      describes a state that cannot have existed. **INVSTATE is the exception,
      and it is a real one**: that fault *is* "the Thumb bit was clear", so
      its frame legitimately carries T=0. Measured -- the first version of
      this function called T=0 impossible outright, and `crash undef` on real
      hardware then lost a `fault_location` it had always reported. So the
      rule is applied only when `cfsr` is known and says the cause was
      something else; with no `cfsr` the check is not applied at all, because
      "I cannot tell" must not be spent as evidence.
    - **Reserved bits [23:20].** Architecturally zero.
    - **Exception number against EXC_RETURN.** Bit 3 says which mode was
      interrupted; in Thread mode IPSR reads 0, in Handler mode it does not.
      A frame that disagrees with its own EXC_RETURN is not a frame.

    **Passing is necessary, not sufficient**, and callers must treat it that
    way. With `CONFIG_INIT_STACKS` off, whatever the overflow ran into is
    stale data rather than fill -- and stale data left by an *earlier* genuine
    exception frame passes every check here while describing a moment that has
    nothing to do with this fault. So this can prove a frame is garbage; it
    cannot prove one is real.
    """
    failed = []
    skipped = []
    invstate = bool(cfsr) and bool(cfsr & (1 << 17))
    # **A CFSR of 0 is "I cannot tell", not "it was not INVSTATE" (§8.44).**
    # Zephyr's fault handler clears CFSR write-1-to-clear, so any read that
    # was not taken at the fault itself (vector catch) comes back 0 -- which
    # is exactly the state that carries no information. Spending it as
    # evidence would re-introduce the regression §8.40a records: a genuine
    # INVSTATE frame, whose T=0 is correct, declared architecturally
    # impossible, and its fault_location suppressed.
    if not cfsr:
        skipped.append({"check": "thumb_state",
                        "detail": "no usable CFSR (" + ("not supplied"
                                  if cfsr is None else "reads 0, which is "
                                  "what a handler that already cleared it "
                                  "leaves behind") + "), so an INVSTATE "
                                  "fault -- whose frame legitimately has "
                                  "T=0 -- cannot be ruled out"})
    elif invstate:
        skipped.append({"check": "thumb_state",
                        "detail": "CFSR reports INVSTATE, which is exactly "
                                  "'the Thumb bit was clear'; T=0 is "
                                  "expected here, not evidence of garbage"})
    elif not (xpsr >> 24) & 1:
        failed.append({
            "check": "thumb_state",
            "detail": f"stacked xPSR is 0x{xpsr:08X}, so the T bit is 0. "
                      "Cortex-M has no ARM state, so the interrupted context "
                      "cannot have been executing in it."})
    if (xpsr >> 20) & 0xF:
        failed.append({
            "check": "reserved_bits",
            "detail": f"stacked xPSR is 0x{xpsr:08X}; bits [23:20] are "
                      f"0x{(xpsr >> 20) & 0xF:X} and are architecturally zero."})
    exc, thread_mode = xpsr & 0x1FF, bool(exc_return & 0x8)
    if thread_mode and exc:
        failed.append({
            "check": "exception_number",
            "detail": f"EXC_RETURN 0x{exc_return:08X} says Thread mode was "
                      f"interrupted, where IPSR reads 0, but the stacked xPSR "
                      f"names exception {exc}."})
    elif not thread_mode and not exc:
        failed.append({
            "check": "exception_number",
            "detail": f"EXC_RETURN 0x{exc_return:08X} says Handler mode was "
                      f"interrupted, but the stacked xPSR names no exception."})
    if pc & 1:
        failed.append({
            "check": "pc_alignment",
            "detail": f"stacked PC is 0x{pc:08X}; the hardware clears bit 0, "
                      "so an odd value was not written by exception entry."})
    return {
        "frame_at": f"0x{sp:08X}",
        # Named so a reader can see what was *not* asked. A check that did
        # not run is not a check that passed.
        "not_applicable": skipped,
        "stacked_pc": f"0x{pc:08X}",
        "stacked_xpsr": f"0x{xpsr:08X}",
        "checks": ["thumb_state", "reserved_bits", "exception_number",
                   "pc_alignment"],
        "failed": failed,
        # Deliberately not called "trustworthy". Everything here can do is
        # rule a frame out; see the docstring.
        "impossible": bool(failed),
    }


def is_exc_return(v: int | None) -> bool:
    """The top 24 bits of an EXC_RETURN are all ones."""
    return v is not None and (v & 0xFF000000) == 0xFF000000


def _dec(x) -> str:
    return x.decode(errors="replace") if isinstance(x, bytes) else str(x)


def _is_abs(p: str) -> bool:
    """A POSIX leading `/`, or a Windows `C:/` / `C:\\`."""
    return p.startswith("/") or bool(re.match(r"^[A-Za-z]:[\\/]", p))


def _join(base: str | None, name: str, comp: str | None) -> str | None:
    if _is_abs(name):
        return name.replace("\\", "/")
    if base and _is_abs(base):
        parts = [base]
    elif base and comp:
        parts = [comp, base]
    elif base:
        parts = [base]
    elif comp:
        parts = [comp]
    else:
        return None
    head = "/".join(p.replace("\\", "/").rstrip("/") for p in parts)
    return f"{head}/{name}"


def _file_paths(hdr, cu) -> list[str | None]:
    """Resolve the line program's file_entry list into full paths.

    `fe.name` is **just the file name** (measured: under this project's DWARF 3
    it is literally `main.c`); the directory lives in the `include_directory`
    that `dir_index` points at. Skipping this step costs two things: the Zephyr
    tree is full of `main.c` and the bare name cannot tell you which one; and,
    more importantly, **without a path you cannot stat**, so you cannot compare
    the source against the ELF for staleness.

    The two DWARF versions index differently, and getting it wrong shifts the
    whole table by one -- while every shifted path **looks entirely plausible**
    (each one is a real directory), the file just is not in it:

      DWARF <=4: `dir_index` is 1-based, 0 means the CU's `DW_AT_comp_dir`
      DWARF 5  : 0-based, and the directory table's own first entry is comp_dir
    """
    comp = None
    try:
        a = cu.get_top_DIE().attributes.get("DW_AT_comp_dir")
        if a is not None:
            comp = _dec(a.value)
    except Exception:  # noqa: BLE001
        comp = None
    dirs = [_dec(d) for d in (getattr(hdr, "include_directory", None) or [])]
    v5 = hdr.version >= 5
    out: list[str | None] = []
    for fe in hdr.file_entry:
        name = _dec(fe.name)
        idx = fe.get("dir_index", 0) or 0
        if v5:
            base = dirs[idx] if 0 <= idx < len(dirs) else None
        else:
            base = comp if idx == 0 else (
                dirs[idx - 1] if 1 <= idx <= len(dirs) else None)
        out.append(_join(base, name, comp))
    return out


def source_freshness(built_path, items: list[dict]) -> dict:
    """Are the sources `items` points at newer than the `built_path` artifact?

    Two callers, one and the same error: the frames of `backtrace` /
    `decode_fault` (artifact: the ELF), and `read_devicetree`'s `defined_in`
    (artifact: `zephyr.dts`). `items` only needs two keys, `file_path` (full
    path) and `file` (for display); when `file_path` is None it may carry a
    `no_path_reason` saying why -- the reason comes from the producer, we do
    not guess it here.

    This project already guards carefully against two kinds of mismatch: does
    the ELF match the on-board firmware (`build_id`), and is the on-board
    firmware stale after a build (`stage` drops back to 1). **The third has
    never been guarded**: if the source is newer than the ELF, a frame's line
    number refers to the **old** version, and applied to the current file it
    lands on a completely different line -- the file name is real, the line
    number is real, the call chain came out of CFI rather than a guess, and
    only the code it points at is wrong, **with no symptom at all**.

    And it is easier to hit than the other two: in this tool's usage, the one
    editing the source is the caller itself. Edit, don't build yet, go look at
    the fault site -- and you are there.

    Three deliberate design choices:

    1. **A warning, not a refusal.** mtime comparison produces false positives
       -- `git checkout` or `west update` touch the time without touching the
       content. List the file names and let the caller judge; do not block the
       backtrace.
    2. **"Could not check" and "no problem" must be said separately.** DWARF
       holds the paths of the machine that did the build, and when the ELF is
       carried over from elsewhere the files are simply not there. Reporting
       that as "not stale" is a lie.
    3. **Always return a `verdict`, even when everything is fine.** Omit the
       field and the caller cannot tell "checked, all good" from "never
       checked at all" -- the shape of §8.7.
    """
    try:
        built_ns = Path(built_path).stat().st_mtime_ns
    except OSError as e:
        return {"verdict": "unknown", "checked": 0,
                "unchecked": [{"file": str(built_path),
                               "reason": f"cannot stat the artifact itself: {e}"}]}

    stale: list[dict] = []
    unchecked: list[dict] = []
    checked = 0
    seen: set[str] = set()
    for fr in items:
        path, name = fr.get("file_path"), fr.get("file")
        if not path:
            if name and name not in seen:
                seen.add(name)
                # The reason comes from the producer -- this function serves two
                # sources, and hardcoding "DWARF gave no directory" would hand
                # the devicetree path a message pointing the wrong way.
                unchecked.append(
                    {"file": name,
                     "reason": fr.get("no_path_reason")
                     or "no full path, so this file cannot be located"})
            continue
        if path in seen:
            continue
        seen.add(path)
        # **This must be the host OS's judgement, not `_is_abs`'s string
        # judgement.** They mean different things: `_is_abs` serves `_join`
        # ("do we still need to prepend a directory?"), while the question
        # here is "does this path point at anything on *this* machine?".
        #
        # On Windows, `Path("/zephyr/zephyr/kernel/thread.c").is_absolute()`
        # is **False** -- a POSIX root path is taken as "the root of the
        # current drive" and resolved against the process's CWD drive.
        # Measured: on this machine it stats `C:\zephyr\zephyr\kernel\thread.c`
        # (a different local checkout) and **succeeds** -- `checked` +1,
        # verdict `fresh`.
        #
        # Which means an ELF built on another platform -- exactly the case
        # design point 2 promises to catch -- gets a confident `fresh` that
        # measured a file with nothing to do with this ELF. That is worse than
        # not checking, because `fresh` is an active guarantee.
        if not Path(path).is_absolute():
            unchecked.append(
                {"file": path,
                 "reason": "not an absolute path on this machine (the ELF may "
                           "have been built on another platform). Statting it "
                           "anyway would resolve some other file against the "
                           "current drive and report an unrelated conclusion."})
            continue
        try:
            ns = Path(path).stat().st_mtime_ns
        except OSError:
            unchecked.append(
                {"file": path,
                 "reason": "file is not on this machine (the artifact may have "
                           "been built elsewhere)"})
            continue
        checked += 1
        if ns > built_ns:
            stale.append({"file": path,
                          "newer_by_s": round((ns - built_ns) / 1e9, 1)})

    if stale:
        verdict = "stale"
    elif checked == 0:
        verdict = "unknown"
    elif unchecked:
        verdict = "partial"
    else:
        verdict = "fresh"

    out: dict = {"verdict": verdict, "checked": checked}
    if stale:
        out["stale"] = stale
        out["warning"] = (
            "These sources are newer than the build artifact -- they were "
            "edited after the build. The line numbers reported here (and the "
            "devicetree node contents) come from the **old** version; applied "
            "to the current files they land on a completely different line, "
            "with no symptom at all. Next step: build again, then look again; "
            "until then read the backtrace via `pc` / `function` / `offset`, "
            "not via line numbers. "
            "(mtime only reflects time: git checkout, west update and other "
            "content-preserving operations trigger it too, so this is a "
            "warning, not a conclusion.)")
    if unchecked:
        out["unchecked"] = unchecked
    return out


class DebugInfo:
    """A DWARF view of the ELF. Once opened the file stays open -- pyelftools
    reads lazily."""

    def __init__(self, elf: ElfInfo) -> None:
        self.elf = elf
        self._fh = None
        self._dw = None
        self._fde_index: list[tuple[int, Any]] | None = None
        self._row_cache: dict[int, Any] = {}
        self._line_cache: dict[int, list[tuple[int, str, int]]] = {}
        self._aranges = None

    # ---------- lazy loading ----------

    def _dwarf(self):
        if self._dw is not None:
            return self._dw
        try:
            from elftools.elf.elffile import ELFFile
        except ImportError as e:
            raise ElfError(
                "pyelftools is missing. Run `pip install pyelftools`.") from e
        self._fh = open(self.elf.path, "rb")
        ef = ELFFile(self._fh)
        if not ef.has_dwarf_info():
            raise ElfError(
                f"{self.elf.path} has no DWARF debug info, which backtrace "
                "needs. Check that the build was not stripped and that "
                "CONFIG_DEBUG_INFO=y (on by default in Zephyr).")
        dw = ef.get_dwarf_info()
        if not dw.has_debug_info:
            raise ElfError(
                f"{self.elf.path} has an empty .debug_info; cannot backtrace.")
        self._dw = dw
        return dw

    def close(self) -> None:
        if self._fh:
            self._fh.close()
        self._fh, self._dw = None, None

    # ---------- address -> file:line ----------

    def _lines_for(self, addr: int) -> list[tuple[int, str, int, str | None]]:
        dw = self._dwarf()
        if self._aranges is None:
            self._aranges = dw.get_aranges()
        cu_off = self._aranges.cu_offset_at_addr(addr) if self._aranges else None
        if cu_off is None:
            return []
        if cu_off in self._line_cache:
            return self._line_cache[cu_off]

        rows: list[tuple[int, str, int, str | None]] = []
        for cu in dw.iter_CUs():
            if cu.cu_offset != cu_off:
                continue
            lp = dw.line_program_for_CU(cu)
            if lp is None:
                break
            hdr = lp.header
            # DWARF 5's file_entry is 0-based; DWARF <=4 is 1-based.
            base = 0 if hdr.version >= 5 else 1
            names = []
            for fe in hdr.file_entry:
                n = fe.name
                names.append(n.decode(errors="replace") if isinstance(n, bytes) else n)
            paths = _file_paths(hdr, cu)
            for e in lp.get_entries():
                st = e.state
                if st is None or st.end_sequence:
                    continue
                idx = st.file - base
                fname = names[idx] if 0 <= idx < len(names) else "?"
                fpath = paths[idx] if 0 <= idx < len(paths) else None
                rows.append((st.address, fname, st.line, fpath))
            break
        rows.sort(key=lambda r: r[0])
        self._line_cache[cu_off] = rows
        return rows

    def source_full_of(
            self, addr: int) -> tuple[str | None, int | None, str | None]:
        """File name, line number, and the full path (None when the directory
        cannot be resolved)."""
        rows = self._lines_for(addr)
        if not rows:
            return None, None, None
        i = bisect.bisect_right(rows, addr, key=lambda r: r[0]) - 1
        if i < 0:
            return None, None, None
        return rows[i][1], rows[i][2], rows[i][3]

    def source_of(self, addr: int) -> tuple[str | None, int | None]:
        f, ln, _ = self.source_full_of(addr)
        return f, ln

    def describe(self, addr: int, via: str, lookup: int | None = None) -> dict:
        """The full description of one frame. What we cannot look up stays
        None -- we do not invent it.

        `addr` is what gets reported; `lookup` is the address the symbol and
        line tables are asked about. They differ for a return address, which
        points *after* the call -- see the comment at the call site. Reporting
        the undecremented `pc` is deliberate: it is the value actually in the
        register, and a caller comparing it against a disassembly must find
        it there.
        """
        at = addr if lookup is None else lookup
        fn = self.elf.function_at(at)
        f, ln, path = (None, None, None)
        try:
            f, ln, path = self.source_full_of(at)
        except Exception:  # noqa: BLE001
            pass          # a missing line number must not fail the whole backtrace
        return {
            "pc": f"0x{addr:08X}",
            "function": fn.name if fn else None,
            # When one address carries several symbols, list them all. Zephyr's
            # exception entry has six aliases, and reporting just one makes
            # "which kind of fault" look settled when it is not.
            "aliases": fn.names if fn and len(fn.names) > 1 else None,
            "offset": (addr - fn.addr) if fn else None,
            "file": f,
            # The full path. `file` is only the name, which cannot tell you
            # which `main.c` in the Zephyr tree this is -- and without a path
            # there is no way to check whether it is newer than the ELF.
            "file_path": path,
            "line": ln,
            "via": via,
        }

    # ---------- CFI ----------

    def _fdes(self) -> list[tuple[int, Any]]:
        if self._fde_index is not None:
            return self._fde_index
        from elftools.dwarf.callframe import FDE
        dw = self._dwarf()
        if not dw.has_CFI():
            raise ElfError(
                f"{self.elf.path} has no .debug_frame (CFI), so no reliable "
                "backtrace is possible. Scanning the stack for things that "
                "look like return addresses produces a fabricated call chain; "
                "this tool deliberately does not do that.")
        idx = [(e.header["initial_location"], e)
               for e in dw.CFI_entries() if isinstance(e, FDE)]
        idx.sort(key=lambda t: t[0])
        self._fde_index = idx
        return idx

    def _fde_for(self, addr: int):
        idx = self._fdes()
        i = bisect.bisect_right(idx, addr, key=lambda t: t[0]) - 1
        if i < 0:
            return None
        start, fde = idx[i]
        return fde if start <= addr < start + fde.header["address_range"] else None

    def _row_for(self, addr: int):
        """The CFI rule row in effect at this address, plus its CIE."""
        fde = self._fde_for(addr)
        if fde is None:
            return None, None
        key = id(fde)
        table = self._row_cache.get(key)
        if table is None:
            table = fde.get_decoded().table
            self._row_cache[key] = table
        row = None
        for r in table:
            if r["pc"] <= addr:
                row = r
            else:
                break
        return row, fde.cie

    # ---------- unwind ----------

    def unwind(self, regs: dict[str, int], read_u32: Callable[[int], int],
               max_frames: int = MAX_FRAMES,
               cfsr: int | None = None) -> dict:
        from elftools.dwarf.callframe import RegisterRule

        cur: dict[int, int | None] = {}
        for num, name in _REG_NAMES.items():
            if name in regs:
                cur[num] = regs[name]
        if cur.get(_DW_PC) is None:
            raise ElfError("no PC among the core registers, so no backtrace is "
                           "possible. Halt first, then read them.")

        def mem(a: int) -> int | None:
            try:
                return read_u32(a)
            except Exception:  # noqa: BLE001
                return None

        frames: list[dict] = []
        frame_checks: list[dict] = []
        stopped = "hit the max_frames limit"
        via = "regs"
        seen: set[tuple[int, int]] = set()

        while len(frames) < max_frames:
            pc = cur.get(_DW_PC)
            if pc is None or pc in (0, 0xFFFFFFFF):
                stopped = "return address is 0 -- top of the call chain"
                break
            pc &= ~1
            sp = cur.get(_DW_SP) or 0
            if (pc, sp) in seen:
                stopped = (f"PC/SP repeated (0x{pc:08X}/0x{sp:08X}); stopping "
                           "to avoid an infinite loop")
                break
            seen.add((pc, sp))

            # A return address points at the instruction *after* the call, so
            # looking it up directly lands on the next row -- and when the
            # callee never returns (z_fatal_error, k_panic) or the call was a
            # tail call, that address is one past the caller's last byte, so
            # `function_at` resolves it to the *next symbol entirely* and names
            # a function that is not in the call chain at all. Subtracting 1
            # lands inside the call instruction itself.
            #
            # This applies to the symbol and line lookup exactly as it applies
            # to the CFI row -- all three are asking "which instruction is
            # this". Doing it for only one of them was §8.44.
            #
            # Only `via == "cfi"` frames are return addresses. Frame 0 came
            # straight from the registers, and an exception frame's stacked PC
            # is the interrupted instruction itself; both are exact, and
            # decrementing them walks back onto the previous line.
            lookup = pc - 1 if via == "cfi" else pc

            frames.append(self.describe(pc, via, lookup))

            # --- the exception boundary takes precedence over CFI ---
            lr = cur.get(_DW_LR)
            if is_exc_return(lr):
                nxt, why = self._pop_exception_frame(cur, lr, regs, mem,
                                                     frame_checks, cfsr)
                if nxt is None:
                    stopped = why
                    break
                cur, via = nxt, "exception"
                continue

            # --- ordinary CFI unwind ---
            row, cie = self._row_for(lookup)
            if row is None:
                fn = self.elf.function_at(lookup)
                if fn is None:
                    # This address is not inside any known function at all. A
                    # healthy call chain never looks like this -- most likely
                    # we picked up a broken return address (a failed exception
                    # frame stacking, say). Saying "the call chain ended" would
                    # paper over that.
                    stopped = (f"0x{pc:08X} is not within any known function, "
                               "so this return address is itself broken (a "
                               "failed exception-frame stacking or an "
                               "overwritten stack both do this). Every frame "
                               "up to here is untrustworthy.")
                else:
                    stopped = (f"0x{pc:08X} ({fn.name}) has no matching CFI "
                               "FDE, so we cannot go further up. Usually a "
                               "hand-written assembly function or a thread "
                               "entry point -- the call chain genuinely ends "
                               "here.")
                break

            cfa_rule = row.get("cfa")
            if cfa_rule is None or cfa_rule.expr is not None:
                stopped = (f"the CFA at 0x{pc:08X} is described by a DWARF "
                           "expression, which this tool does not support yet.")
                break
            base = cur.get(cfa_rule.reg)
            if base is None:
                stopped = ("computing the CFA needs "
                           f"{_REG_NAMES.get(cfa_rule.reg, cfa_rule.reg)}, "
                           "but this frame has no value for it.")
                break
            cfa = (base + cfa_rule.offset) & 0xFFFFFFFF

            nxt: dict[int, int | None] = dict(cur)
            for key, rule in row.items():
                if not isinstance(key, int):
                    continue
                t = rule.type
                if t == RegisterRule.UNDEFINED:
                    nxt[key] = None
                elif t == RegisterRule.SAME_VALUE:
                    nxt[key] = cur.get(key)
                elif t == RegisterRule.OFFSET:
                    nxt[key] = mem((cfa + rule.arg) & 0xFFFFFFFF)
                elif t == RegisterRule.VAL_OFFSET:
                    nxt[key] = (cfa + rule.arg) & 0xFFFFFFFF
                elif t == RegisterRule.REGISTER:
                    nxt[key] = cur.get(rule.arg)
                else:
                    nxt[key] = None      # EXPRESSION and friends -- empty beats wrong

            ra_reg = cie["return_address_register"]
            ra = nxt.get(ra_reg)
            if ra is None:
                stopped = (f"the CFI at 0x{pc:08X} says the return address is "
                           "undefined -- this is normally the top of the call "
                           "chain (a thread entry point).")
                break
            nxt[_DW_SP] = cfa            # the caller's SP is this frame's CFA
            nxt[_DW_PC] = ra
            if ra_reg != _DW_LR:
                nxt[_DW_LR] = cur.get(_DW_LR)
            cur, via = nxt, "cfi"

        return {"frames": frames, "stopped_reason": stopped,
                "frame_count": len(frames),
                # One entry per exception boundary crossed, in the order
                # they were crossed. Empty means no boundary was crossed --
                # **which is not the same as "the frame was fine"**, and a
                # caller must not read it as a pass.
                "frame_checks": frame_checks,
                # Line numbers speak about *which version* of the source --
                # see source_freshness.
                "source_check": source_freshness(self.elf.path, frames)}

    def _pop_exception_frame(self, cur, exc_return, regs, mem,
                             frame_checks=None, cfsr=None):
        """Cross a Cortex-M exception boundary.

        On exception entry the hardware stacks 8 words: R0 R1 R2 R3 R12 LR PC
        xPSR. EXC_RETURN bit 2 says which stack they went on, and bit 4 says
        whether there is an FPU extended frame.
        """
        use_psp = bool(exc_return & 0x4)
        sp = regs.get("PSP") if use_psp else cur.get(_DW_SP)
        if sp is None:
            return None, ("LR is an EXC_RETURN, so the interrupted context is "
                          f"on the {'PSP' if use_psp else 'MSP'} stack, but "
                          "that stack pointer cannot be read. Check that the "
                          "full set of core registers was read after halting.")

        words = [mem(sp + 4 * i) for i in range(8)]
        if any(w is None for w in words):
            return None, (f"cannot read the exception stack frame at "
                          f"0x{sp:08X}, so the exception boundary cannot be "
                          "crossed.")

        r0, r1, r2, r3, r12, lr, pc, xpsr = words
        # Recorded, not acted on: this still crosses the boundary and still
        # returns the frames. Whether to believe them is the caller's
        # decision, and decode_fault is where it is made.
        if frame_checks is not None:
            frame_checks.append(
                check_exception_frame(exc_return, sp, pc, xpsr, cfsr))
        size = 32
        if not (exc_return & 0x10):     # FType=0 -> extended frame with FPU registers
            size += 72
        if xpsr & (1 << 9):             # stacking applied 8-byte alignment padding
            size += 4

        nxt = dict(cur)
        nxt.update({0: r0, 1: r1, 2: r2, 3: r3, 12: r12,
                    _DW_LR: lr, _DW_PC: pc,
                    _DW_SP: (sp + size) & 0xFFFFFFFF})
        return nxt, ""


_CACHE: dict[tuple[str, str], DebugInfo] = {}


def debug_info(elf: ElfInfo) -> DebugInfo:
    """Cached by (path, build_id). A changed ELF automatically gets a fresh
    one -- we never read new firmware through old DWARF."""
    key = (str(elf.path), elf.build_id)
    di = _CACHE.get(key)
    if di is None:
        for k in [k for k in _CACHE if k[0] == key[0]]:
            _CACHE.pop(k).close()
        di = _CACHE[key] = DebugInfo(elf)
    return di
