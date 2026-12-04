"""Resolve variable types from DWARF, so read_var returns a meaningful value
instead of a pile of bytes.

**Addresses come from symtab, types come from DWARF.** That is not a
compromise -- it takes the best of each: measured on this ELF, the DWARF
entries for `SystemCoreClock` / `_kernel` are all `DW_AT_declaration`
(extern declarations, no `DW_AT_location`), but a declaration still carries
`DW_AT_type`. So ask the symbol table for the address (reliable to begin
with) and DWARF for the type (a declaration is enough).

Without this layer `decode_scalar` can only guess from the size, and it
defaults to unsigned -- an `int32_t` holding -1 reads back as 4294967295.
That is not "less precise", that is the wrong value.

Anything we do not understand is marked `unsupported` with a reason. Never
guess. Returning a result with the right type and the wrong number is far
worse than returning "I cannot read this".
"""

from __future__ import annotations

import gc
import json
import struct
from typing import Any

from .elf import ElfError, ElfInfo

# DW_ATE_* encodings (DWARF 4 §7.8)
_ATE = {
    0x01: "address", 0x02: "boolean", 0x03: "complex_float", 0x04: "float",
    0x05: "signed", 0x06: "signed_char", 0x07: "unsigned",
    0x08: "unsigned_char", 0x0A: "packed_decimal", 0x0D: "signed_fixed",
    0x0E: "unsigned_fixed", 0x10: "UTF",
}

_SIGNED = {"signed", "signed_char", "signed_fixed"}
_UNSIGNED = {"unsigned", "unsigned_char", "unsigned_fixed", "address", "UTF"}

# Unfolding level after level blows up fast: Zephyr's `_kernel` nests several
# deep and every level has arrays in it. These caps keep the response readable
# -- what gets cut is always reported as truncated, never passed off as whole.
MAX_DEPTH = 4
MAX_ARRAY = 64
MAX_MEMBERS = 48

# These qualifiers do not affect the memory layout -- walk straight through
# them when decoding.
_TRANSPARENT = {
    "DW_TAG_typedef", "DW_TAG_const_type", "DW_TAG_volatile_type",
    "DW_TAG_restrict_type", "DW_TAG_atomic_type",
}


def _name(die) -> str | None:
    a = die.attributes.get("DW_AT_name")
    if not a:
        return None
    v = a.value
    return v.decode(errors="replace") if isinstance(v, bytes) else str(v)


def _int_attr(die, key) -> int | None:
    a = die.attributes.get(key)
    if a is None:
        return None
    v = a.value
    if isinstance(v, int):
        return v
    # DW_AT_data_member_location can also be a location expression. We only
    # recognise the common DW_OP_plus_uconst(0x23); any other form returns
    # None and the caller marks it unsupported.
    if isinstance(v, (bytes, list)) and len(v) >= 2 and v[0] == 0x23:
        out, shift = 0, 0
        for b in list(v)[1:]:
            out |= (b & 0x7F) << shift
            shift += 7
            if not b & 0x80:
                break
        return out
    return None


class TypeDb:
    """A view of one ELF's variable types. The index is built lazily
    (12-17 seconds, measured).

    **The index stores DIE offsets into `.debug_info`, not DIE objects.**
    pyelftools caches every parsed DIE on the CU it belongs to, so "walk
    every DIE of every CU" means materialising the whole of DWARF as Python
    objects and holding on to all of it -- 3.4 million objects and 500 MB,
    measured, of which only a few dozen are ever looked up (see
    PROJECT_PLAN §8.18).

    Instead we release a CU's cache as soon as it is scanned, and at query
    time parse that one DIE on its own by offset (`_die_at`), releasing it
    again afterwards. The price is re-parsing on every query, so `describe()`
    caches its results -- looking up the same name twice never touches DWARF
    again.

    `describe()` hands back the cached dict itself, so **the caller must not
    modify it**.
    """

    # How many type descriptions to keep. The `attempts` lesson (§8.16)
    # applies here too: an unbounded cache costs more with every call, and
    # says nothing at all while it does. One ELF has only so many global
    # variables worth looking up -- 256 is plenty.
    DESC_CACHE_MAX = 256

    def __init__(self, elf: ElfInfo) -> None:
        self.elf = elf
        self._fh = None
        self._dw = None
        # name -> DIE offset (not a DIE object; see the class docstring)
        self._index: dict[str, int] | None = None
        self._candidates: dict[str, list[int]] = {}
        self._ambig_cache: dict[str, bool] = {}
        self._desc_cache: dict[str, dict | None] = {}
        # CUs this query touched, whose caches get released when it is done
        # (keyed by cu_offset)
        self._touched: dict[int, Any] = {}

    def close(self) -> None:
        if self._fh:
            self._fh.close()
        self._fh, self._dw, self._index = None, None, None
        self._candidates, self._ambig_cache = {}, {}
        self._desc_cache, self._touched = {}, {}

    # ---------- indexing ----------

    def _dwarf(self):
        if self._dw is not None:
            return self._dw
        try:
            from elftools.elf.elffile import ELFFile
        except ImportError as e:
            raise ElfError("pyelftools is missing. Run `pip install pyelftools`.") from e
        self._fh = open(self.elf.path, "rb")
        ef = ELFFile(self._fh)
        if not ef.has_dwarf_info():
            raise ElfError(
                f"{self.elf.path} has no DWARF debug info, so variable types "
                "cannot be determined. Check that the build was not stripped "
                "(Zephyr emits DWARF by default).")
        self._dw = ef.get_dwarf_info()
        return self._dw

    @staticmethod
    def release_cu(cu) -> None:
        """Release the DIE objects pyelftools cached on this CU.

        This reaches into pyelftools' private fields (`_dielist` / `_diemap`)
        because no public API does the job. **If those two names ever change,
        nothing here raises -- we just silently go back to 500 MB**, exactly
        the kind of failure this project least wants. So
        `tests/offline/test_dwarftype.py` asserts directly that the caches
        really are empty afterwards, making it speak up instead of slow down.
        """
        cu._dielist.clear()
        cu._diemap.clear()
        # The abbrev table is kept-once-parsed in the same way: 235 CUs come
        # out at 16,000 AbbrevDecl / 97,000 Container objects, about 50 MB.
        # Re-parsing one table takes under 1 ms -- there is no reason to hold
        # it in memory.
        cu.__dict__.pop("_abbrev_table", None)
        cu.dwarfinfo._abbrevtable_cache.pop(cu["debug_abbrev_offset"], None)

    def _cu_at(self, die_offset: int):
        cu = self._dwarf().get_CU_containing(die_offset)
        self._touched[cu.cu_offset] = cu
        return cu

    def _die_at(self, die_offset: int):
        """Parse a single DIE by offset (without materialising the whole CU)."""
        return self._cu_at(die_offset).get_DIE_from_refaddr(die_offset)

    def _release_touched(self) -> None:
        for cu in self._touched.values():
            self.release_cu(cu)
        self._touched = {}

    def _build_index(self) -> dict[str, int]:
        # The scan creates millions of throwaway DIEs, and a DIE's parent /
        # terminator point at each other in a cycle, so only the cyclic
        # collector can clear them -- and every time it runs it rescans
        # everything that is **already alive**. After the SVD is loaded the
        # registers alone account for 78,000 objects, so collection slows down
        # and the garbage piles up: 431 MB peak during the scan, measured.
        # Freezing first moves the existing objects into the permanent
        # generation, and the same ELF peaks at 131 MB.
        #
        # **This lowers the peak, not the resident size** -- the two differ by
        # only 7 MB once finished. The peak is the number that decides whether
        # this process eats the machine.
        gc.freeze()
        try:
            return self._scan_variable_dies()
        finally:
            # Dropping this line raises nothing: the existing objects stay in
            # the permanent generation **forever** and are never collected
            # again, and the only symptom is "memory mysteriously grows the
            # longer it runs".
            gc.unfreeze()

    def _scan_variable_dies(self) -> dict[str, int]:
        idx: dict[str, int] = {}
        located: set[str] = set()
        # Record a name that appears in more than one CU when the types are
        # **genuinely different**. C's `static` variables are file-scoped, so
        # two .c files may hold different things under the same name. The
        # symbol table has one entry per name too, and if each side picks its
        # own we can end up decoding B's address with A's type -- the value
        # looks like the right type, every byte of it is wrong, and there is
        # no symptom.
        #
        # Do not compare DW_AT_type DIE offsets: every CU carries its own copy
        # of a type DIE, so one `uint32_t` across 121 CUs is 121 different
        # offsets. Measured, comparing that way flags perfectly ordinary
        # things like SystemCoreClock and _kernel as ambiguous. What has to be
        # compared is the resolved description, and that is expensive -- so we
        # only collect candidates here and compare at query time.
        multi: dict[str, list[int]] = {}
        for cu in self._dwarf().iter_CUs():
            for die in cu.iter_DIEs():
                if die.tag != "DW_TAG_variable":
                    continue
                nm = _name(die)
                if not nm or "DW_AT_type" not in die.attributes:
                    continue
                if len(multi.setdefault(nm, [])) < 8:
                    multi[nm].append(die.offset)
                has_loc = "DW_AT_location" in die.attributes
                # The one with a location is more authoritative (a definition,
                # not a declaration), but most globals in this ELF only ever
                # appear as declarations -- so we take those too.
                if nm not in idx or (has_loc and nm not in located):
                    idx[nm] = die.offset
                    if has_loc:
                        located.add(nm)
            # **This line is not an optimisation.** Without it, scanning every
            # CU leaves all 3.4 million DIE objects alive (§8.18); holding one
            # CU at a time is a few MB.
            self.release_cu(cu)
        self._candidates = {n: d for n, d in multi.items() if len(d) > 1}
        return idx

    def _ensure_index(self) -> dict[str, int]:
        if self._index is None:
            self._index = self._build_index()
        return self._index

    def _lookup(self, name: str):
        off = self._ensure_index().get(name)
        return None if off is None else self._die_at(off)

    def is_ambiguous(self, name: str) -> bool:
        """Does this name map to several **genuinely different** types in DWARF?

        One type having a DIE in each of several CUs is normal and is not
        ambiguity. What gets compared is the resolved description, so the
        answer is cached.
        """
        self._ensure_index()
        if name in self._ambig_cache:
            return self._ambig_cache[name]
        offs = self._candidates.get(name)
        if not offs:
            self._ambig_cache[name] = False
            return False
        sigs = set()
        try:
            for o in offs:
                t = self._target(self._die_at(o))
                try:
                    sigs.add(json.dumps(self._describe_type(t, 0),
                                        sort_keys=True, default=str))
                except Exception:  # noqa: BLE001
                    continue
                if len(sigs) > 1:
                    break
        finally:
            self._release_touched()
        self._ambig_cache[name] = len(sigs) > 1
        return self._ambig_cache[name]

    def variants(self, name: str) -> list[str]:
        """List the type names seen when a name is ambiguous, so the caller
        can tell what the difference is."""
        self._ensure_index()
        out, seen = [], set()
        try:
            for o in self._candidates.get(name, []):
                t = self._target(self._die_at(o))
                if t is None:
                    continue
                try:
                    nm = self._describe_type(t, 0).get("name")
                except Exception:  # noqa: BLE001
                    continue
                if nm and nm not in seen:
                    seen.add(nm)
                    out.append(nm)
        finally:
            self._release_touched()
        return out

    # ---------- type resolution ----------

    def _target(self, die):
        """Follow DW_AT_type one step."""
        a = die.attributes.get("DW_AT_type")
        if a is None:
            return None
        cu = die.cu
        # The DIE resolved by this step lands in the CU's cache too, so this
        # CU has to go into _touched. By the time we get here it usually is
        # already there (_die_at put it in) -- but failing to record it is
        # failing to release it.
        self._touched.setdefault(cu.cu_offset, cu)
        return cu.get_DIE_from_refaddr(a.value + cu.cu_offset)

    def describe(self, var_name: str) -> dict | None:
        """Return the variable's type description, or None if DWARF has no
        such name.

        The result is cached (see the class docstring), so **treat the
        returned dict as read-only**.
        """
        if var_name in self._desc_cache:
            return self._desc_cache[var_name]
        try:
            die = self._lookup(var_name)
            if die is None:
                out = None
            else:
                t = self._target(die)
                out = self._describe_type(t, 0) if t is not None else None
        finally:
            self._release_touched()
        if len(self._desc_cache) >= self.DESC_CACHE_MAX:
            self._desc_cache.pop(next(iter(self._desc_cache)))
        self._desc_cache[var_name] = out
        return out

    def _describe_type(self, die, depth: int, alias: str | None = None) -> dict:
        if die is None:
            return {"kind": "void", "name": "void", "size": 0}
        if depth > MAX_DEPTH:
            return {"kind": "unsupported", "name": _name(die),
                    "reason": f"Nested deeper than {MAX_DEPTH} levels; not "
                              "expanding further. To see deeper, read that "
                              "member's address directly."}

        tag = die.tag
        if tag in _TRANSPARENT:
            # A typedef's name means something to a human (uint32_t reads
            # better than unsigned int), so carry the outermost one down as
            # the display name -- `alias or` guarantees only the outermost
            # sets it and inner typedefs never overwrite it. Decoding still
            # uses the underlying type.
            return self._describe_type(self._target(die), depth,
                                       alias or _name(die))

        size = _int_attr(die, "DW_AT_byte_size")
        nm = alias or _name(die)

        if tag == "DW_TAG_base_type":
            enc = _ATE.get(_int_attr(die, "DW_AT_encoding") or 0, "unknown")
            return {"kind": "base", "name": nm or _name(die),
                    "underlying": _name(die), "size": size, "encoding": enc}

        if tag == "DW_TAG_pointer_type":
            tgt = self._target(die)
            tkind = tgt.tag.replace("DW_TAG_", "") if tgt is not None else "void"
            # Function pointers and pointers to anonymous structs have no
            # name, and `None *` tells the caller nothing at all.
            tname = (_name(tgt) if tgt is not None else "void") or (
                "function" if tkind == "subroutine_type" else tkind)
            out = {"kind": "pointer", "name": nm or f"{tname} *",
                   "size": size or 4, "target_kind": tkind}
            # Record the target's encoding: char* and int* are handled
            # differently, and target_kind says only "base" for both.
            if tgt is not None:
                inner = tgt
                while inner is not None and inner.tag in _TRANSPARENT:
                    inner = self._target(inner)
                if inner is not None and inner.tag == "DW_TAG_base_type":
                    out["target_encoding"] = _ATE.get(
                        _int_attr(inner, "DW_AT_encoding") or 0, "unknown")
                    out["target_size"] = _int_attr(inner, "DW_AT_byte_size")
            return out

        if tag == "DW_TAG_enumeration_type":
            vals = {}
            for c in die.iter_children():
                if c.tag != "DW_TAG_enumerator":
                    continue
                cv = _int_attr(c, "DW_AT_const_value")
                if cv is not None:
                    vals[cv] = _name(c)
            out = {"kind": "enum", "name": nm or _name(die),
                   "size": size or 4, "enumerators": vals}
            if alias and _name(die) and alias != _name(die):
                out["underlying"] = _name(die)
            return out

        if tag == "DW_TAG_array_type":
            elem = self._describe_type(self._target(die), depth + 1)
            count = None
            for c in die.iter_children():
                if c.tag != "DW_TAG_subrange_type":
                    continue
                n = _int_attr(c, "DW_AT_count")
                if n is None:
                    ub = _int_attr(c, "DW_AT_upper_bound")
                    n = ub + 1 if ub is not None else None
                count = n
                break
            esz = elem.get("size")
            return {"kind": "array", "size": size or
                    (esz * count if esz and count else None),
                    "name": f"{elem.get('name')}[{count if count is not None else ''}]",
                    "count": count, "element": elem}

        if tag in ("DW_TAG_structure_type", "DW_TAG_union_type"):
            members = []
            for c in die.iter_children():
                if c.tag != "DW_TAG_member":
                    continue
                if len(members) >= MAX_MEMBERS:
                    members.append({"name": "...", "truncated": True})
                    break
                off = _int_attr(c, "DW_AT_data_member_location")
                if off is None and tag == "DW_TAG_union_type":
                    off = 0
                m = {"name": _name(c), "offset": off,
                     "type": self._describe_type(self._target(c), depth + 1)}
                bs = _int_attr(c, "DW_AT_bit_size")
                if bs is not None:
                    m["bit_size"] = bs
                    # DWARF 4 uses DW_AT_bit_offset (counted from the storage
                    # unit's MSB); DWARF 5 switched to DW_AT_data_bit_offset
                    # (counted from the start of the struct).
                    m["bit_offset"] = _int_attr(c, "DW_AT_bit_offset")
                    m["data_bit_offset"] = _int_attr(c, "DW_AT_data_bit_offset")
                    m["storage_size"] = _int_attr(c, "DW_AT_byte_size")
                members.append(m)
            out = {"kind": "union" if tag == "DW_TAG_union_type" else "struct",
                   "name": nm or _name(die), "size": size, "members": members}
            if alias and _name(die) and alias != _name(die):
                out["underlying"] = _name(die)
            return out

        if tag == "DW_TAG_subroutine_type":
            return {"kind": "function", "name": nm or "function", "size": size}

        return {"kind": "unsupported", "name": nm or _name(die), "size": size,
                "reason": f"{tag} is not supported yet. Use read_mem to read "
                          "the raw bytes."}

    # ---------- decoding ----------

    def decode(self, raw: bytes, t: dict, addr: int | None = None,
               read_mem=None) -> Any:
        """Turn bytes into a value according to the type. Anything we cannot
        read comes back as {'unsupported': reason}.

        If `read_mem(addr, length) -> bytes` is given, `char *` also fetches
        the string it points at. In structures like the shell command table
        or log source names, the one field that matters is a `char *` --
        showing a bare address there says nothing at all.
        """
        kind = t.get("kind")
        size = t.get("size") or 0

        if kind == "base":
            return self._decode_base(raw, size, t.get("encoding"))

        if kind == "pointer":
            if len(raw) < size:
                return {"unsupported": "not enough bytes"}
            v = int.from_bytes(raw[:size], "little")
            out: dict[str, Any] = {"value": f"0x{v:08X}"}
            if v == 0:
                out["note"] = "NULL"
            else:
                is_char = (t.get("target_encoding") in
                           ("signed_char", "unsigned_char")
                           and t.get("target_size") == 1)
                # For char*, try the string **first**. On Cortex-M string
                # literals live in .text, so asking function_at first hits
                # some function and hides the string -- a char* reported as
                # "points to shell_execute+42" is more misleading than saying
                # nothing.
                if is_char and read_mem is not None:
                    sv = self._read_cstring(v, read_mem)
                    if sv is not None:
                        out["string"] = sv
                        return out
                # Say so when it points at a known function -- a clobbered
                # callback is common, and a bare address does not show it.
                fn = self.elf.function_at(v)
                if fn:
                    out["points_to"] = (f"{fn.name}+{(v & ~1) - fn.addr}"
                                        if (v & ~1) != fn.addr else fn.name)
            return out

        if kind == "enum":
            if len(raw) < size:
                return {"unsupported": "not enough bytes"}
            v = int.from_bytes(raw[:size], "little")
            nm = t.get("enumerators", {}).get(v)
            if nm:
                return {"value": v, "name": nm}
            # Say plainly when it is not a valid enumerator. Inventing a name
            # makes "the state machine reached an illegal state" completely
            # invisible.
            return {"value": v, "name": None,
                    "note": "not a valid value for this enum"}

        if kind == "array":
            elem = t.get("element", {})
            esz = elem.get("size")
            count = t.get("count")
            if not esz or count is None:
                return {"unsupported": "array length or element size unknown"}
            # A char array read as a string is far more useful than a
            # byte-by-byte listing
            if elem.get("encoding") in ("signed_char", "unsigned_char") and esz == 1:
                s = raw[:count].split(b"\x00")[0]
                return {"string": s.decode(errors="replace"),
                        "bytes": min(count, len(raw))}
            n = min(count, MAX_ARRAY, len(raw) // esz)
            vals = [self.decode(raw[i * esz:(i + 1) * esz], elem,
                                read_mem=read_mem) for i in range(n)]
            out = {"count": count, "values": vals}
            if n < count:
                out["truncated"] = True
                out["note"] = (f"Only the first {n} of {count} were decoded. "
                               "For the rest, use read_mem with an explicit "
                               "range.")
            return out

        if kind in ("struct", "union"):
            out = {}
            for m in t.get("members", []):
                if m.get("truncated"):
                    out["..."] = (f"more than {MAX_MEMBERS} members; "
                                  "not all are listed")
                    continue
                off, mt = m.get("offset"), m.get("type", {})
                if off is None:
                    out[m.get("name") or "<anonymous>"] = {
                        "unsupported": "member offset is not a constant"}
                    continue
                if m.get("bit_size") is not None:
                    out[m.get("name") or "<anonymous>"] = self._decode_bitfield(raw, off, m)
                    continue
                msz = mt.get("size") or 0
                if off + msz > len(raw):
                    out[m.get("name") or "<anonymous>"] = {"unsupported": "beyond the range that was read"}
                    continue
                dec = self.decode(raw[off:off + msz], mt, read_mem=read_mem)
                if m.get("name") is None:
                    # Anonymous union / struct: C's semantics are that its
                    # members belong directly to the enclosing level
                    # (`thread->base.prio`, with no layer in between).
                    # Wrapping them under a None key does not match that, and
                    # it silently overwrites when one level has two anonymous
                    # members -- and None mixed with str in one dict cannot be
                    # sorted, so anything downstream that hashes it blows up
                    # (measured: read_var("z_main_thread") did exactly that).
                    if isinstance(dec, dict):
                        for k, v in dec.items():
                            out.setdefault(k, v)
                    else:
                        out.setdefault("<anonymous>", dec)
                    continue
                out[m["name"]] = dec
            return out

        if kind == "void":
            return None
        return {"unsupported": t.get("reason", f"unsupported type {kind}")}

    _STR_MAX = 64

    @classmethod
    def _read_cstring(cls, addr: int, read_mem) -> str | None:
        """Read what a char* points at as a NUL-terminated string.

        A failed read returns None (the address may not be valid at all -- a
        clobbered pointer is one of the very things we want to surface); it
        must never take the whole read_var down with it.
        """
        try:
            raw = read_mem(addr, cls._STR_MAX)
        except Exception:  # noqa: BLE001
            return None
        if not raw:
            return None
        cut = raw.split(b"\x00")[0]
        if not cut:
            return ""
        try:
            s = cut.decode("utf-8")
        except UnicodeDecodeError:
            return None          # not text; forcing out mojibake is worse
                                 # than not decoding at all
        if not s.isprintable():
            return None
        return s + ("..." if len(cut) == cls._STR_MAX else "")

    @staticmethod
    def _decode_base(raw: bytes, size: int, enc: str | None):
        if size == 0 or len(raw) < size:
            return {"unsupported": f"not enough bytes (need {size}, "
                                   f"have {len(raw)})"}
        if enc == "boolean":
            return bool(int.from_bytes(raw[:size], "little"))
        if enc == "float":
            if size == 4:
                return struct.unpack("<f", raw[:4])[0]
            if size == 8:
                return struct.unpack("<d", raw[:8])[0]
            return {"unsupported": f"{size}-byte float"}
        if enc in _SIGNED:
            return int.from_bytes(raw[:size], "little", signed=True)
        if enc in _UNSIGNED:
            return int.from_bytes(raw[:size], "little")
        return {"unsupported": f"unknown encoding {enc}"}

    @staticmethod
    def _decode_bitfield(raw: bytes, off: int, m: dict):
        bs = m["bit_size"]
        signed = m.get("type", {}).get("encoding") in _SIGNED
        dbo = m.get("data_bit_offset")
        if dbo is not None:                      # DWARF 5
            start = dbo
        else:                                    # DWARF 4
            unit = m.get("storage_size") or m.get("type", {}).get("size") or 4
            bo = m.get("bit_offset")
            if bo is None:
                return {"unsupported": "bitfield has no bit offset"}
            # DW_AT_bit_offset counts from the storage unit's MSB; on a
            # little-endian machine, convert it to a bit position measured
            # from the start of the struct.
            start = off * 8 + (unit * 8 - bo - bs)
        byte_lo = start // 8
        need = (start % 8 + bs + 7) // 8
        if byte_lo + need > len(raw):
            return {"unsupported": "beyond the range that was read"}
        chunk = int.from_bytes(raw[byte_lo:byte_lo + need], "little")
        v = (chunk >> (start % 8)) & ((1 << bs) - 1)
        if signed and v & (1 << (bs - 1)):
            v -= 1 << bs
        return v


_CACHE: dict[tuple[str, str], TypeDb] = {}


def type_db(elf: ElfInfo) -> TypeDb:
    """Cached by (path, build_id). A different ELF gets a different db, so old
    types are never used to read new firmware."""
    key = (str(elf.path), elf.build_id)
    db = _CACHE.get(key)
    if db is None:
        for k in [k for k in _CACHE if k[0] == key[0]]:
            _CACHE.pop(k).close()
        db = _CACHE[key] = TypeDb(elf)
    return db
