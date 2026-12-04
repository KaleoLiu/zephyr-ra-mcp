"""Named SFR access and fault decoding.

Design decision D2: the AI addresses registers by name ("IIC0.ICSR2"), never
by bare address. Bitfield decoding is a table lookup, not a guess, so the
output can be machine-verified.

Design decision: decode_fault is a pure rule engine -- no LLM involved.
What each Cortex-M CFSR bit means is settled, not inferred.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .probe import Probe, CFSR, HFSR, MMFAR, BFAR


@dataclass
class Field:
    name: str
    offset: int
    width: int
    description: str = ""

    def extract(self, value: int) -> int:
        return (value >> self.offset) & ((1 << self.width) - 1)


@dataclass
class Register:
    name: str
    addr: int
    size: int
    fields: list[Field]
    description: str = ""


class SvdError(RuntimeError):
    pass


def _flatten_registers(periph):
    """Flatten a peripheral's registers into a single sequence.

    Real Renesas SVDs lean heavily on `<dim>` arrays (PORT's PCNTR, the DMAC
    channel registers). cmsis-svd wraps those in an SVDRegisterArray, and that
    object has no .name -- only .registers -- so iterating it as an ordinary
    register blows up with AttributeError.
    """
    for item in periph.registers:
        expanded = getattr(item, "registers", None)
        if expanded is not None:
            yield from expanded
        else:
            yield item


class SvdDatabase:
    """Loads an SVD and answers queries against it.

    First version: load from a CMSIS-SVD file. If Renesas' official SVD turns
    out not to cover enough, hal_renesas' BSP headers can fill the gaps
    (see ARCHITECTURE.md §10.3).
    """

    def __init__(self, svd_path: str | Path | None = None) -> None:
        self._regs: dict[str, Register] = {}
        self._peripherals: dict[str, list[str]] = {}
        if svd_path:
            self.load(svd_path)

    def load(self, svd_path: str | Path) -> None:
        try:
            from cmsis_svd.parser import SVDParser
        except ImportError as e:
            raise SvdError("cmsis-svd is missing. Run `pip install cmsis-svd`.") from e

        p = Path(svd_path)
        if not p.exists():
            raise SvdError(f"SVD not found: {p}")

        # Build into locals and swap in at the end. Two reasons, and both have
        # the same shape -- a register table that describes a part other than
        # the one on the wire, answering plausibly:
        #
        #   * This replaces, it does not merge. SVD is a module-level singleton
        #     and `load` is called once per connect, so accumulating meant that
        #     after reconnecting to a different part the previous chip's
        #     peripherals were still queryable -- read_sfr would return a
        #     perfectly reasonable-looking number for a peripheral this part
        #     does not have, instead of the SvdError the caller is owed. It is
        #     the same reason connect drops the stage back to 1: facts do not
        #     travel to another board.
        #   * A parse that raises partway through leaves the old table intact
        #     rather than a half-populated one.
        regs: dict[str, Register] = {}
        peripherals: dict[str, list[str]] = {}

        device = SVDParser.for_xml_file(str(p)).get_device()
        for periph in device.peripherals:
            base = periph.base_address
            names = []
            for reg in _flatten_registers(periph):
                full = f"{periph.name}.{reg.name}"
                regs[full.upper()] = Register(
                    name=full,
                    addr=base + reg.address_offset,
                    size=(reg.size or 32) // 8,
                    description=(reg.description or "").strip(),
                    fields=[
                        Field(f.name, f.bit_offset, f.bit_width,
                              (f.description or "").strip())
                        for f in (reg.fields or [])
                    ],
                )
                names.append(full)
            peripherals[periph.name.upper()] = names

        self._regs = regs
        self._peripherals = peripherals

    def _need_loaded(self) -> None:
        """With no SVD loaded, the thing to say is "go load one" -- not "no such name".

        This used to answer "register X not found" regardless -- so the caller
        assumed a typo and went off trying name variants, when what it actually
        had to do was pass svd_path at connect time. **An error message that
        points the wrong way wastes more time than no message at all.**
        """
        if not self._regs:
            raise SvdError(
                "No SVD loaded, so every named SFR access is unavailable. Pass "
                "svd_path at connect time (e.g. svd/<your-part>.svd). "
                "See PROJECT_PLAN.md §12 for how to obtain it.")

    def register(self, name: str) -> Register:
        self._need_loaded()
        key = name.upper()
        if key in self._regs:
            return self._regs[key]
        periph = key.split(".")[0]
        if periph in self._peripherals:
            raise SvdError(
                f"{periph} has no register \"{name}\". Available: "
                + ", ".join(self._peripherals[periph][:20])
            )
        import difflib
        near = difflib.get_close_matches(key, self._regs.keys(), n=3, cutoff=0.6)
        hint = f" Closest candidates: {', '.join(near)}." if near else ""
        raise SvdError(
            f"No register \"{name}\", and no peripheral \"{periph}\" either.{hint}"
            " Use list_sfr to list every register of a given peripheral.")

    def peripheral_registers(self, periph: str) -> list[str]:
        """List a peripheral's registers.

        When it does not exist, **raise instead of returning an empty list** --
        "this peripheral has no registers" and "there is no such peripheral"
        are two different things, and an empty list leaves the caller unable to
        tell them apart. The second one is usually a misspelling -- and note that
        vendor SVD names are not always the ones you expect (measured:
        the I2C peripheral is named IIC0, not I2C0).
        """
        self._need_loaded()
        key = periph.upper()
        if key not in self._peripherals:
            import difflib
            near = difflib.get_close_matches(key, self._peripherals.keys(),
                                             n=5, cutoff=0.5)
            hint = f" Closest candidates: {', '.join(near)}." if near else ""
            raise SvdError(f"The SVD has no peripheral \"{periph}\".{hint}")
        return self._peripherals[key]

    @property
    def loaded(self) -> bool:
        return bool(self._regs)

    def stats(self) -> dict:
        return {"peripherals": len(self._peripherals),
                "registers": len(self._regs)}

    # ---------- read / write ----------

    def read(self, probe: Probe, name: str) -> dict[str, Any]:
        reg = self.register(name)
        # Access at the register's own width -- peripherals do not support
        # byte accesses, and the wrong width silently reads back byte-swapped
        # garbage (see probe.read_mem).
        raw = probe.read_mem(reg.addr, reg.size, width=reg.size)
        value = int.from_bytes(raw, "little")
        out = {
            "name": reg.name,
            "addr": f"0x{reg.addr:08X}",
            "value": f"0x{value:0{reg.size * 2}X}",
            "raw": value,
            "description": reg.description,
            "fields": {f.name: f.extract(value) for f in reg.fields},
        }
        # All ones is almost never real state. An RA peripheral in module stop
        # (its bit in MSTPCRB/C/D set to 1) reads back as 0xFF... through the
        # debugger, and decoding that gives "every flag is set at once" --
        # IIC0.ICSR2 reading 0xFF shows NACKF=1, which looks like I2C got no
        # ACK, when in fact the module was never powered on.
        if value == (1 << (reg.size * 8)) - 1:
            out["warning"] = (
                "Read back all ones. That is usually not the register's real "
                "content but a module sitting in module stop (no clock "
                "supplied). Confirm the corresponding bit in "
                "MSTPCRB/MSTPCRC/MSTPCRD is 0, or enable the peripheral in the "
                "devicetree and rebuild. Until then, do not trust the fields "
                "decoded below."
            )
        return out

    def write(self, probe: Probe, name: str,
              value: int | None = None,
              fields: dict[str, int] | None = None) -> dict[str, Any]:
        reg = self.register(name)
        old = int.from_bytes(probe.read_mem(reg.addr, reg.size, width=reg.size), "little")

        if value is None:
            if not fields:
                raise SvdError("write_sfr needs either value or fields.")
            value = old
            by_name = {f.name.upper(): f for f in reg.fields}
            for fname, fval in fields.items():
                f = by_name.get(fname.upper())
                if f is None:
                    raise SvdError(
                        f"{reg.name} has no field \"{fname}\". Available: "
                        + ", ".join(x.name for x in reg.fields)
                    )
                # Range-check before masking. `(fval << f.offset) & mask`
                # quietly discards whatever did not fit, and the readback below
                # then compares against the *truncated* composite -- so a
                # request that was never honoured comes back verified: True.
                # That is the failure-looks-like-success shape, and it is the
                # same reason dwarftype._encode_for_write range-checks.
                if not 0 <= fval < (1 << f.width):
                    raise SvdError(
                        f"{reg.name}.{f.name} is {f.width} bit"
                        f"{'' if f.width == 1 else 's'} wide, so it holds "
                        f"0..{(1 << f.width) - 1}; {fval} does not fit. Nothing "
                        "was written. Pass a value in range, or if you meant to "
                        f"set the whole register use value=0x... instead "
                        f"({reg.name} is {reg.size} bytes).")
                mask = ((1 << f.width) - 1) << f.offset
                value = (value & ~mask) | ((fval << f.offset) & mask)

        # Same reasoning for the whole-register path: to_bytes is unsigned, so
        # a negative or over-wide value used to escape as OverflowError and
        # reach the caller as "unexpected error" -- which by this project's
        # definition means a message with guidance is missing.
        if not 0 <= value < (1 << (reg.size * 8)):
            raise SvdError(
                f"{reg.name} is {reg.size} bytes wide, so it holds "
                f"0..0x{(1 << (reg.size * 8)) - 1:X}; {value} does not fit. "
                "Nothing was written. Note that these registers are unsigned: "
                "to set the top bit, pass the positive pattern "
                f"(0x{1 << (reg.size * 8 - 1):X}), not a negative number.")

        probe.write_mem(reg.addr, value.to_bytes(reg.size, "little"), width=reg.size)

        # Always read back after writing. There are too many ways a peripheral
        # register write does not land: the module is in module stop, the
        # register is under PRCR write protection, the bits are read-only or
        # write-1-to-clear. **None of these raise anything** -- without a read
        # back we would report the value we intended to write as the value that
        # is now there, and the caller would go looking somewhere else for why
        # nothing happened.
        back = int.from_bytes(probe.read_mem(reg.addr, reg.size, width=reg.size),
                              "little")
        # There is deliberately no "ok": True field here. "The call succeeded"
        # and "the value went in" are two different things, and putting them
        # side by side lets the first bury the second -- whoever reads this only
        # takes in the first boolean.
        out = {"name": reg.name, "addr": f"0x{reg.addr:08X}",
               "old": f"0x{old:X}", "new": f"0x{value:X}",
               "readback": f"0x{back:0{reg.size * 2}X}",
               "verified": back == value}
        if back != value:
            # "Nothing went in at all" and "some bits differ" deserve separate
            # wording: the first almost always means the whole register is
            # unwritable (module stop / protection), while the second is
            # usually just per-bit hardware semantics (read-only, w1c,
            # self-clearing) and perfectly normal.
            if back == old and value != old:
                out["warning"] = (
                    f"The write did not take: read back 0x{back:X}, still the "
                    "pre-write value. Common causes: the module is in module "
                    "stop (no clock supplied -- reads are usually all ones in "
                    "that state), or the register is write-protected (RA's "
                    "PRCR). Confirm the matching MSTPCRB/C/D bit is 0 and "
                    "release PRCR first; do not treat this write as done.")
            else:
                diff = back ^ value
                out["warning"] = (
                    f"Read back 0x{back:X}, which differs from the written "
                    f"value 0x{value:X} (differing-bit mask 0x{diff:X}). If "
                    "those bits are read-only, write-1-to-clear or "
                    "self-clearing, this is normal -- check the datasheet "
                    "before reasoning any further.")
        return out


# ============================================================
# Cortex-M fault decoding -- pure rules, no LLM
# ============================================================

_CFSR_BITS = [
    # (bit, name, category, what it means)
    (0,  "IACCVIOL",  "MemManage", "Instruction fetch violated an MPU rule (jumped into a non-executable region)"),
    (1,  "DACCVIOL",  "MemManage", "Data access violated an MPU rule"),
    (3,  "MUNSTKERR", "MemManage", "Unstacking on exception return failed"),
    (4,  "MSTKERR",   "MemManage", "Stacking on exception entry failed (usually a stack overflow)"),
    (5,  "MLSPERR",   "MemManage", "MPU error during lazy floating-point state preservation"),
    (7,  "MMARVALID", "MemManage", "MMFAR holds a valid address"),
    (8,  "IBUSERR",   "BusFault",  "Bus error on an instruction fetch"),
    (9,  "PRECISERR", "BusFault",  "Precise data bus error (BFAR points at the offending address)"),
    (10, "IMPRECISERR", "BusFault", "Imprecise bus error (delayed by the write buffer -- PC is not trustworthy)"),
    (11, "UNSTKERR",  "BusFault",  "Bus error while unstacking on exception return"),
    (12, "STKERR",    "BusFault",  "Bus error while stacking on exception entry"),
    (13, "LSPERR",    "BusFault",  "Bus error during lazy floating-point state preservation"),
    (15, "BFARVALID", "BusFault",  "BFAR holds a valid address"),
    (16, "UNDEFINSTR", "UsageFault", "Undefined instruction"),
    (17, "INVSTATE",  "UsageFault", "Invalid state (usually the Thumb bit is clear -- a bad function pointer)"),
    (18, "INVPC",     "UsageFault", "Invalid PC load (bad EXC_RETURN)"),
    (19, "NOCP",      "UsageFault", "Access to a coprocessor that is not enabled (FPU is off)"),
    # An Armv8-M (Cortex-M33) only bit. On v7-M bit 20 is reserved and always
    # reads 0, so keeping it in the same table costs the M4 nothing -- and
    # measured, this is exactly what an M33 stack overflow sets. Leaving the
    # row out does not cost you "one field": it collapses the whole decode
    # back to "CFSR is all zeros".
    (20, "STKOF",     "UsageFault", "Stack overflow: SP crossed MSPLIM/PSPLIM and the hardware stopped it"),
    (24, "UNALIGNED", "UsageFault", "Unaligned access"),
    (25, "DIVBYZERO", "UsageFault", "Divide by zero"),
]


def decode_fault(probe: Probe) -> dict[str, Any]:
    """Read and decode Cortex-M fault state. All table lookup, nothing inferred."""
    cfsr = probe.read_u32(CFSR)
    hfsr = probe.read_u32(HFSR)
    mmfar = probe.read_u32(MMFAR)
    bfar = probe.read_u32(BFAR)

    active = [(n, cat, desc) for bit, n, cat, desc in _CFSR_BITS if cfsr & (1 << bit)]
    names = {n for n, _, _ in active}

    faulting_addr = None
    if "MMARVALID" in names:
        faulting_addr = f"0x{mmfar:08X}"
    elif "BFARVALID" in names:
        faulting_addr = f"0x{bfar:08X}"

    likely = _likely_cause(names, mmfar, bfar, cfsr)

    return {
        "cfsr": f"0x{cfsr:08X}",
        "hfsr": f"0x{hfsr:08X}",
        "mmfar": f"0x{mmfar:08X}",
        "bfar": f"0x{bfar:08X}",
        "forced_hardfault": bool(hfsr & (1 << 30)),
        "active_bits": [{"name": n, "category": c, "meaning": d}
                        for n, c, d in active],
        "faulting_address": faulting_addr,
        "likely_cause": likely,
    }


def _likely_cause(names: set[str], mmfar: int, bfar: int, cfsr: int = 0) -> str:
    # **Only look at MMFAR/BFAR when the hardware says they mean something
    # (§8.44).** MMARVALID / BFARVALID are the bits that say so, and without
    # them a register that simply reads 0 became "the accessed address is near
    # 0" -- i.e. a confident null-dereference verdict manufactured out of a
    # value the hardware had already flagged as meaningless. `decode_fault`
    # gates `faulting_address` on exactly these bits, so the two halves of one
    # answer contradicted each other: address None, cause "null pointer".
    addr = (mmfar if "MMARVALID" in names
            else bfar if "BFARVALID" in names else None)
    if {"DACCVIOL", "PRECISERR"} & names and addr is not None and addr < 0x100:
        return ("Almost certainly a null pointer dereference (the faulting "
                f"address 0x{addr:08X} is near 0).")
    if "STKOF" in names:
        return ("Stack overflow: SP crossed the stack limit register (Armv8-M's "
                "MSPLIM/PSPLIM) and the hardware stopped it right at the "
                "crossing. **This fires one step earlier than v7-M's MSTKERR** "
                "-- the error is raised before any stacking happens, so the "
                "stack itself was not corrupted, but the PC in the exception "
                "frame is still not trustworthy. Next step: `kernel stacks` to "
                "see which thread's high-water mark is pressed up against its "
                "limit, then raise that thread's stack size; recursion and "
                "large local variables are the usual sources.")
    if "MSTKERR" in names or "STKERR" in names:
        return ("Stacking failed on exception entry -- most commonly a thread "
                "stack overflow. Turn on CONFIG_HW_STACK_PROTECTION and check "
                "the high-water marks with the shell's `kernel stacks`.")
    if "INVSTATE" in names:
        return ("The Thumb bit is clear. Usually a function pointer that got "
                "overwritten, or a jump into a data region. Check whether a "
                "callback or the vector table was clobbered.")
    if "NOCP" in names:
        return "Touched the FPU while it is disabled. Check whether CONFIG_FPU is on."
    if "IMPRECISERR" in names:
        return ("Imprecise bus error: the PC does not point at the instruction "
                "that actually failed. Set ACTLR.DISDEFWBUF=1 temporarily to "
                "make the error precise, then reproduce it.")
    if "UNDEFINSTR" in names:
        return ("Undefined instruction -- likely a jump into a data region, or "
                "corrupted flash contents.")
    if "DIVBYZERO" in names:
        return ("Integer divide by zero. Look at the line in fault_location and "
                "trace where the divisor came from -- the usual sources are a "
                "config value that was never initialised, or dividing by an "
                "\"element count\" of an empty list. Note this fault only "
                "happens when DIV_0_TRP (bit 4) in SCB->CCR is set; with it "
                "off the same bug silently returns 0, so **\"it never faulted "
                "before\" does not mean it was never hit before**.")
    if "UNALIGNED" in names:
        return ("Unaligned access. Most often a byte buffer cast to uint32_t* "
                "or a struct pointer (parsing network packets or file "
                "headers), or taking the address of a member of a packed "
                "struct. Use memcpy or assemble it byte by byte instead. Note "
                "this fault only happens when UNALIGN_TRP (bit 3) in SCB->CCR "
                "is set -- with it off a single load/store silently succeeds, "
                "but LDM/STM/LDRD/STRD fault regardless, so the symptom drifts "
                "with whichever instruction the compiler picked.")
    if not names:
        # "We recognised none of the bits" and "CFSR really is 0" are two
        # completely different things, and the next step is the opposite in
        # each case. Measured: with the M33's STKOF (bit 20) missing from the
        # table, this said "no CPU fault happened at all" about cfsr =
        # 0x00100000 and pushed people off to check the vector table and the
        # watchdog -- while the CPU had already said, in as many words, stack
        # overflow.
        if cfsr:
            bits = [i for i in range(32) if cfsr & (1 << i)]
            return (f"CFSR = 0x{cfsr:08X}, which is **not 0**, but none of the "
                    f"set bits {bits} match a known definition. That means this "
                    "core has extension bits this table does not carry "
                    "(Armv8-M adds several over v7-M) -- it does not mean "
                    "\"no fault\". Look up the CFSR definition for this core, "
                    "or start from the PC at the fault plus MMFAR/BFAR.")
        return ("CFSR is all zeros. Two possibilities: (a) no CPU fault "
                "happened at all and this is a bad vector table or an external "
                "watchdog reset; (b) a fault did happen, but the firmware's "
                "handler already cleared CFSR (write-1-to-clear) -- which is "
                "exactly what Zephyr does. To tell them apart, arm vector catch "
                "and reproduce it.")
    return "See active_bits."
