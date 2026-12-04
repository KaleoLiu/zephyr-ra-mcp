"""Reading the ELF: symbol -> address/size, locating _SEGGER_RTT, build id.

This is where "we hold the build artifact" pays off: the RTT control block
address can be looked up directly -- no scanning memory the way RTT Viewer
has to.
"""

from __future__ import annotations

import difflib
import hashlib
import struct
from dataclasses import dataclass
from pathlib import Path


@dataclass
class FuncSpan:
    """One function's address range.

    `names` is plural on purpose: several aliases can sit on the same address.
    Zephyr's exception entry does exactly that -- six symbols
    (`z_arm_hard_fault` / `z_arm_mpu_fault` / `z_arm_usage_fault` and the
    rest) all live at 0x513D, and every one of them has size 0. Reporting
    just one of the names hands out a misleading answer exactly where
    accuracy matters most -- at the fault site.
    """
    addr: int
    end: int
    names: list[str]

    @property
    def name(self) -> str:
        return self.names[0]


@dataclass
class Symbol:
    name: str
    addr: int
    size: int
    section: str
    kind: str = ""      # STT_FUNC / STT_OBJECT / STT_TLS / ...

    @property
    def is_tls(self) -> bool:
        """A thread-local variable.

        For this kind of symbol `st_value` is **not an address** -- it is the
        offset inside the TLS block. Measured: Zephyr's `errno` is STT_TLS
        with st_value = 0x4 -- read that as an address and you get the
        contents of the flash vector table; write it and you corrupt the
        reset vector.
        """
        return self.kind == "STT_TLS"


class ElfError(RuntimeError):
    pass


class ElfInfo:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if not self.path.exists():
            raise ElfError(f"ELF not found: {self.path}. Run a build first.")
        self._symbols: dict[str, Symbol] = {}
        # Every distinct symbol, duplicates included -- the function index has to
        # see all of them or a real code span goes missing from it.
        self._all_symbols: list[Symbol] = []
        # Names that more than one symbol claims and that binding cannot settle.
        self._ambiguous: dict[str, list[Symbol]] = {}
        # Functions sorted by address, for backtrace's "address -> function" lookup
        self._funcs: list[Symbol] = []
        self._load()

    def _load(self) -> None:
        try:
            from elftools.elf.elffile import ELFFile
            from elftools.elf.sections import SymbolTableSection
        except ImportError as e:
            raise ElfError("pyelftools is missing. Run `pip install pyelftools`.") from e

        # name -> [(Symbol, binding)]. A name is NOT unique in an ELF: file-scoped
        # statics and per-translation-unit function clones share one. Keying the
        # dict by name alone made the last one win silently -- measured on one
        # firmware, 39 names carry two or more distinct symbols, `lock` and
        # `host_present` among them, and `unpend_thread_no_timeout` exists as
        # three separate code spans of which only one reached the index.
        raw: dict[str, list[tuple[Symbol, str]]] = {}
        with open(self.path, "rb") as f:
            elf = ELFFile(f)
            sec_names = {i: s.name for i, s in enumerate(elf.iter_sections())}
            for sec in elf.iter_sections():
                if not isinstance(sec, SymbolTableSection):
                    continue
                for sym in sec.iter_symbols():
                    if not sym.name:
                        continue
                    st = sym["st_shndx"]
                    info = sym["st_info"]
                    s = Symbol(
                        name=sym.name,
                        addr=sym["st_value"],
                        size=sym["st_size"],
                        section=sec_names.get(st, "") if isinstance(st, int) else str(st),
                        kind=info["type"],
                    )
                    raw.setdefault(sym.name, []).append((s, info["bind"]))

        for name, entries in raw.items():
            # The same symbol can legitimately be listed more than once; only
            # genuinely different (address, size, kind, section) tuples count.
            distinct: dict[tuple, tuple[Symbol, str]] = {}
            for s, bind in entries:
                distinct.setdefault((s.addr, s.size, s.kind, s.section), (s, bind))
            syms = [s for s, _ in distinct.values()]
            self._all_symbols.extend(syms)

            if len(syms) == 1:
                self._symbols[name] = syms[0]
                continue
            # ELF binding settles most of these: a program-wide GLOBAL/WEAK name
            # is what a reference to it resolves to, whatever locals shadow it
            # inside their own file. Only when that does not single one out is
            # the name genuinely ambiguous to a caller who has nothing but the
            # name -- which is every caller we have.
            external = [s for s, bind in distinct.values()
                        if bind in ("STB_GLOBAL", "STB_WEAK")]
            if len(external) == 1:
                self._symbols[name] = external[0]
            else:
                self._symbols[name] = syms[0]   # keep *something* addressable
                self._ambiguous[name] = syms

        self._build_func_index()

    def _build_func_index(self) -> None:
        """Build the "address -> function" index.

        Bit 0 of a function symbol is the Thumb flag, not part of the address
        -- mask it off first. SHN_ABS / SHN_UNDEF symbols have no real load
        address (measured: newlib's vfscanf is SHN_ABS at addr 0); letting
        them into the index makes "which function owns address 0" return a
        plausible-looking wrong answer.
        """
        by_addr: dict[int, list[Symbol]] = {}
        for s in self._all_symbols:
            if s.kind != "STT_FUNC" or s.section.startswith("SHN_"):
                continue
            by_addr.setdefault(s.addr & ~1, []).append(s)

        addrs = sorted(by_addr)
        spans: list[FuncSpan] = []
        for i, a in enumerate(addrs):
            group = by_addr[a]
            size = max(s.size for s in group)
            # Hand-written assembly functions often leave .size unset
            # (Zephyr's exception entry is 0). Fall back to "up to the next
            # function" as the range -- better than not finding it at all.
            end = a + size if size else (addrs[i + 1] if i + 1 < len(addrs) else a + 2)
            spans.append(FuncSpan(addr=a, end=end,
                                  names=sorted(s.name for s in group)))
        self._funcs = spans

    # ---------- queries ----------

    def symbol(self, name: str) -> Symbol:
        # Refuse rather than pick. Same rule as backtrace's duplicate thread
        # names (§8.12): picking one of three file-scoped statics called `lock`
        # reads and writes a real object at a real address, so nothing anywhere
        # complains -- it is simply a different variable than the caller meant.
        if name in self._ambiguous:
            where = ", ".join(
                f"0x{s.addr:08X} ({s.section}, {s.size} bytes)"
                for s in sorted(self._ambiguous[name], key=lambda s: s.addr))
            raise ElfError(
                f"'{name}' is not unique in this ELF: {len(self._ambiguous[name])} "
                f"symbols carry that name -- {where}. These are file-scoped "
                "statics or per-translation-unit clones, so the name alone "
                "cannot say which one you mean and guessing would read or write "
                "the wrong object without any error. Use read_mem/write_mem at "
                "the address you want, or rename the variable in the source if "
                "you need to reach it by name.")
        if name in self._symbols:
            return self._symbols[name]
        near = difflib.get_close_matches(name, self._symbols.keys(), n=3, cutoff=0.5)
        hint = f" Closest candidates: {', '.join(near)}" if near else ""
        raise ElfError(f"No symbol named '{name}' in the ELF.{hint}")

    def address(self, name: str) -> int:
        return self.symbol(name).addr

    def function_at(self, addr: int) -> FuncSpan | None:
        """Which function an address falls inside.

        Returns None when none does -- it will not guess the nearest one.
        """
        import bisect
        addr &= ~1
        i = bisect.bisect_right(self._funcs, addr, key=lambda f: f.addr) - 1
        if i < 0:
            return None
        f = self._funcs[i]
        return f if f.addr <= addr < f.end else None

    def rtt_control_block(self) -> int:
        """Get the _SEGGER_RTT address.

        Not finding it usually means the firmware has RTT turned off, not that
        the address is hiding -- the error message has to say so.
        """
        for candidate in ("_SEGGER_RTT", "SEGGER_RTT"):
            if candidate in self._symbols:
                return self._symbols[candidate].addr
        raise ElfError(
            "No _SEGGER_RTT in the ELF. The firmware most likely does not "
            "have RTT enabled -- add CONFIG_USE_SEGGER_RTT=y and "
            "CONFIG_LOG_BACKEND_RTT=y to prj.conf and rebuild."
        )

    def flash_sample(self, length: int = 256) -> tuple[int, bytes]:
        """First `length` bytes of the first loadable segment in flash.

        Answers the one question build_id cannot: **is the board actually
        running this ELF**. build_id is only a file hash -- it compares "the
        ELF the session remembers" against "the ELF right now"; what really
        needs comparing is the ELF against target memory.
        """
        try:
            from elftools.elf.elffile import ELFFile
        except ImportError as e:
            raise ElfError("pyelftools is missing.") from e

        with open(self.path, "rb") as f:
            elf = ELFFile(f)
            for seg in elf.iter_segments():
                h = seg.header
                if h["p_type"] != "PT_LOAD" or h["p_filesz"] == 0:
                    continue
                addr = h["p_paddr"] or h["p_vaddr"]
                if addr >= 0x20000000:      # flash only -- skip RAM load segments
                    continue
                data = seg.data()[:length]
                if data:
                    return addr, data
        raise ElfError(
            f"No loadable segment in flash inside {self.path}, so there is "
            "nothing to compare the on-board firmware against."
        )

    @property
    def build_id(self) -> str:
        """File-content hash, used as a build id to catch an ELF that no
        longer matches the on-board firmware.

        Cached. It used to re-read the whole ELF and re-run SHA-256 on every
        access (13 ms measured), and one `read_var` call touches it three
        times via `type_db` -- 39 ms of a 43 ms call went here, while reading
        the hardware took 1 ms.

        Invalidated on (mtime, size) rather than cached unconditionally: the
        only reason this value exists is to notice that the ELF was replaced,
        so caching it forever is the same as switching it off. A stat costs a
        few microseconds.
        """
        try:
            st = self.path.stat()
            key = (st.st_mtime_ns, st.st_size)
        except OSError:
            key = None
        cached = self.__dict__.get("_build_id_cache")
        if cached is not None and key is not None and cached[0] == key:
            return cached[1]
        h = hashlib.sha256(self.path.read_bytes()).hexdigest()[:16]
        if key is not None:
            self.__dict__["_build_id_cache"] = (key, h)
        return h

    def search(self, pattern: str, limit: int = 20) -> list[Symbol]:
        p = pattern.lower()
        hits = [s for n, s in self._symbols.items() if p in n.lower()]
        return sorted(hits, key=lambda s: s.name)[:limit]


def decode_scalar(raw: bytes, size: int, signed: bool = False) -> int:
    """Turn the bytes we read back into a number (little-endian).

    Full type information needs DWARF; this first version infers from size
    alone.
    """
    fmt = {1: "b", 2: "h", 4: "i", 8: "q"}.get(size)
    if fmt is None:
        raise ElfError(f"Unsupported size {size} -- use read_mem to get the raw bytes instead.")
    if not signed:
        fmt = fmt.upper()
    return struct.unpack("<" + fmt, raw[:size])[0]
