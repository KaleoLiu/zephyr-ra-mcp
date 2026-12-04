"""J-Link probe wrapper layer.

The real implementation goes through pylink-square (which additionally needs
the SEGGER J-Link Software Pack installed).
MockProbe lets Phase A~E be developed and tested with no board attached.
"""

from __future__ import annotations

import struct
import time
from abc import ABC, abstractmethod
from typing import Any

# --- Cortex-M system register addresses (used by decode_fault) ---
CFSR = 0xE000ED28
HFSR = 0xE000ED2C
MMFAR = 0xE000ED34
BFAR = 0xE000ED38
CPUID = 0xE000ED00
DEMCR = 0xE000EDFC
FP_CTRL = 0xE0002000    # Flash Patch control: NUM_CODE = hardware breakpoints
DWT_CTRL = 0xE0001000   # DWT control: NUMCOMP = hardware watchpoints

# DEMCR vector catch: stops the CPU into debug state at the moment of the
# fault, ahead of the firmware's fault handler. Without it, decode_fault will
# almost certainly read CFSR = 0 -- Zephyr's handler clears CFSR once it is
# done (write-1-to-clear), so reading it afterwards shows nothing at all.
# Confirmed on hardware.
_VC_MMERR = 1 << 4
_VC_NOCPERR = 1 << 5
_VC_CHKERR = 1 << 6
_VC_STATERR = 1 << 7
_VC_BUSERR = 1 << 8
_VC_HARDERR = 1 << 10
VECTOR_CATCH_MASK = (_VC_MMERR | _VC_NOCPERR | _VC_CHKERR
                     | _VC_STATERR | _VC_BUSERR | _VC_HARDERR)

CORE_REGS = ["R0", "R1", "R2", "R3", "R4", "R5", "R6", "R7",
             "R8", "R9", "R10", "R11", "R12", "SP", "LR", "PC",
             "XPSR", "MSP", "PSP", "CONTROL"]

# J-Link names R13/R14/R15 as "R13 (SP)" / "R14" / "R15 (PC)" and does not
# accept "SP" / "LR" / "PC" (measured: it throws JLinkException: No register
# found matching name). Indices are sturdier than strings; these come from
# register_list().
_JLINK_REG_INDEX = {"SP": 13, "LR": 14, "PC": 15}


class ProbeError(RuntimeError):
    """Every probe-layer error. The message must say what the caller can do next."""


class Probe(ABC):
    """The probe interface. server.py depends on this abstraction and nothing else."""

    @abstractmethod
    def connect(self, device: str, interface: str = "SWD",
                serial: int | None = None) -> dict[str, Any]: ...

    @abstractmethod
    def disconnect(self) -> None: ...

    @abstractmethod
    def read_mem(self, addr: int, length: int, width: int = 4) -> bytes: ...

    @abstractmethod
    def write_mem(self, addr: int, data: bytes, width: int = 4) -> None: ...

    @abstractmethod
    def read_core_regs(self) -> dict[str, int]: ...

    @abstractmethod
    def halt(self) -> None: ...

    @abstractmethod
    def resume(self) -> None: ...

    @abstractmethod
    def step(self) -> None: ...

    @abstractmethod
    def reset(self, halt_after: bool = True) -> None: ...

    @abstractmethod
    def is_halted(self) -> bool: ...

    @abstractmethod
    def bp_set(self, addr: int) -> int: ...

    @abstractmethod
    def bp_clear(self, handle: int) -> None: ...

    @abstractmethod
    def wp_set(self, addr: int, access: str = "w") -> int: ...

    @abstractmethod
    def wp_clear(self, handle: int) -> None: ...

    @abstractmethod
    def rtt_start(self, block_addr: int | None = None) -> None: ...

    @abstractmethod
    def rtt_read(self, buffer_index: int, num_bytes: int) -> bytes: ...

    @abstractmethod
    def rtt_write(self, buffer_index: int, data: bytes) -> int: ...

    # --- Quotas (surfaced to the AI so it knows there is a trade-off) ---
    max_breakpoints: int = 8
    max_watchpoints: int = 4

    # Recorded at rtt_start, used by rtt_pending. Implemented in the base
    # class: all it needs is read_mem.
    _rtt_cb: int | None = None

    # RTT control block: char acID[16]; int MaxUp; int MaxDown;
    # then MaxUp up buffers followed by the down buffers, 24 bytes each:
    # sName, pBuffer, SizeOfBuffer, WrOff, RdOff, Flags.
    _RTT_HDR = 24
    _RTT_BUF = 24

    def _rtt_desc(self, buffer_index: int, direction: str = "up"):
        """Return (descriptor addr, pBuffer, size, WrOff, RdOff); None if it
        cannot be read.
        """
        if self._rtt_cb is None:
            return None
        try:
            hdr = bytes(self.read_mem(self._rtt_cb, self._RTT_HDR, width=4))
            max_up, max_down = struct.unpack_from("<II", hdr, 16)
            limit = max_up if direction == "up" else max_down
            if not 0 <= buffer_index < limit:
                return None
            idx = buffer_index + (max_up if direction == "down" else 0)
            addr = self._rtt_cb + self._RTT_HDR + idx * self._RTT_BUF
            raw = bytes(self.read_mem(addr, self._RTT_BUF, width=4))
            _, ptr, size, wr, rd, _ = struct.unpack("<IIIIII", raw)
            if not size or not ptr:
                return None
            return addr, ptr, size, wr, rd
        except Exception:  # noqa: BLE001
            # A diagnostic must never mask the very error it is diagnosing
            return None

    def rtt_pending(self, buffer_index: int, direction: str = "up") -> int | None:
        """How many bytes in that buffer the other side has not taken yet.
        Returns None when we do not know.

        It exists because "nothing came back" means two completely different
        things, and **silence by itself cannot tell them apart**: the target
        did not answer, or the target answered and the host side never got it.
        The second one really happens (§8.35) -- the reply is sitting safely in
        the up-buffer while `rtt_read` returns empty for 3.4 seconds straight.
        Saying "check CONFIG_SHELL_BACKEND_RTT" there points the caller at
        something that is not broken.

        This is computed by **reading target memory directly**, bypassing
        J-Link's RTT channel -- which is exactly why it still works when that
        channel is the thing that broke.
        """
        d = self._rtt_desc(buffer_index, direction)
        if d is None:
            return None
        _, _, size, wr, rd = d
        return (wr - rd) % size

    def rtt_read_via_memory(self, buffer_index: int,
                            num_bytes: int = 4096) -> bytes:
        """Bypass J-Link's RTT channel and move the up-buffer contents directly.

        The SEGGER RTT protocol is just a ring buffer: `pBuffer[RdOff:WrOff]`
        is the data, and you write `RdOff` back once you have taken it. All it
        needs is memory access -- and memory access is fine while the RTT
        channel is stuck (it is exactly how we read WrOff/RdOff in the first
        place).

        Measured 5/5 at recovering, in full, the data the DLL would not hand
        over (§8.35), the whole boot log included. **Note that this advances
        RdOff** -- it is destructive, just like `rtt_read`.
        """
        d = self._rtt_desc(buffer_index, "up")
        if d is None:
            return b""
        addr, ptr, size, wr, rd = d
        if wr == rd:
            return b""
        avail = (wr - rd) % size
        take = min(avail, max(0, num_bytes))
        if not take:
            return b""
        if rd + take <= size:
            data = bytes(self.read_mem(ptr + rd, take, width=1))
        else:                                   # wraps around to the start
            head = size - rd
            data = (bytes(self.read_mem(ptr + rd, head, width=1))
                    + bytes(self.read_mem(ptr, take - head, width=1)))
        self.write_mem(addr + 16, struct.pack("<I", (rd + take) % size), width=4)
        return data

    def read_u32(self, addr: int) -> int:
        # width=4 is the point: system registers such as CFSR/DEMCR cannot be
        # read byte-wise, exactly like peripherals
        return struct.unpack("<I", self.read_mem(addr, 4, width=4))[0]

    def write_u32(self, addr: int, value: int) -> None:
        self.write_mem(addr, struct.pack("<I", value), width=4)

    # --- Vector catch ---
    # Implemented via DEMCR, so it only needs memory reads/writes -- which is
    # why it lives in the base class: JLinkProbe and MockProbe share one
    # behaviour.

    def arm_vector_catch(self, enable: bool = True) -> dict[str, Any]:
        """Stop the CPU at the moment of the fault, instead of letting the
        firmware's handler run first.

        Without it, decode_fault can only read CFSR after the fact -- and
        Zephyr's fault handler has already cleared it, so what we measured was
        all zeros, which is to say nothing at all. It has to be armed
        **before** the problem is reproduced.
        """
        old = self.read_u32(DEMCR)
        new = (old | VECTOR_CATCH_MASK) if enable else (old & ~VECTOR_CATCH_MASK)
        self.write_u32(DEMCR, new)
        cur = self.read_u32(DEMCR)
        return {"armed": bool(cur & VECTOR_CATCH_MASK),
                "demcr": f"0x{cur:08X}", "demcr_before": f"0x{old:08X}"}

    def vector_catch_armed(self) -> bool:
        try:
            return bool(self.read_u32(DEMCR) & VECTOR_CATCH_MASK)
        except Exception:
            return False


    # This deliberately sits in the base class rather than in JLinkProbe: it
    # only uses read_u32, nothing J-Link specific. **We have measured what
    # putting it in the subclass costs**: MockProbe did not have the method
    # while connect called it unconditionally -- `ZEPHYR_RA_MOCK=1` died on the
    # very first connect with "unexpected error: AttributeError", and not one
    # offline test went red, because every one of them constructs MockProbe
    # directly and never goes through connect.
    def detect_debug_resources(self) -> dict[str, int]:
        """Read the real breakpoint / watchpoint counts out of FP_CTRL / DWT_CTRL.

        Hardcoding 8 is wrong: the Cortex-M4 FPB has only 6 instruction
        comparators. Rather than guess from a table, ask the hardware -- then
        swapping chips needs no code change.
        """
        fp_ctrl = self.read_u32(FP_CTRL)
        num_code = ((fp_ctrl >> 12) & 0x7) << 4 | ((fp_ctrl >> 4) & 0xF)
        num_comp = (self.read_u32(DWT_CTRL) >> 28) & 0xF
        if num_code:
            self.max_breakpoints = num_code
        if num_comp:
            self.max_watchpoints = num_comp
        return {"breakpoints": self.max_breakpoints,
                "watchpoints": self.max_watchpoints,
                "fp_ctrl": f"0x{fp_ctrl:08X}"}


class JLinkProbe(Probe):
    """The pylink implementation."""

    def __init__(self) -> None:
        self._jlink = None
        self._rtt_running = False
        self._rtt_empty_since: dict[int, float] = {}
        self._rtt_stuck_recoveries = 0

    def connect(self, device: str, interface: str = "SWD",
                serial: int | None = None) -> dict[str, Any]:
        try:
            import pylink
        except ImportError as e:
            raise ProbeError(
                "pylink-square is missing. Run `pip install pylink-square`, "
                "and separately install the SEGGER J-Link Software and "
                "Documentation Pack."
            ) from e

        jl = pylink.JLink()

        # With no serial given, the J-Link DLL picks one itself -- with two
        # boards attached that is a dice roll, and the wrong one connects just
        # as happily and answers CPUID just as happily, with nothing looking
        # out of place. Every value read afterwards belongs to the other board.
        # This failure has no symptom, so refuse rather than guess (the same
        # principle as the stage verifiers).
        if serial is None:
            try:
                found = jl.connected_emulators()
            except Exception:  # noqa: BLE001
                found = []
            if len(found) > 1:
                listed = ", ".join(
                    f"{e.SerialNumber} ({e.acProduct.decode(errors='replace')})"
                    for e in found)
                raise ProbeError(
                    f"Detected {len(found)} J-Links: {listed}. No probe was "
                    "specified, and the wrong one connects just fine and reads "
                    "CPUID just fine -- every value read after that belongs to "
                    "the other board, with no symptom whatsoever. Give the "
                    "serial number via probe_serial.")

        try:
            jl.open(serial_no=serial)
        except Exception as e:
            raise ProbeError(
                f"Failed to open the J-Link: {e}. Check that the board is "
                "plugged in over USB, and that no other program (RTT Viewer / "
                "e2studio) is holding the probe."
            ) from e

        tif = (pylink.enums.JLinkInterfaces.SWD if interface.upper() == "SWD"
               else pylink.enums.JLinkInterfaces.JTAG)
        jl.set_tif(tif)
        try:
            jl.connect(device, verbose=False)
        except Exception as e:
            raise ProbeError(
                f"Failed to connect to target {device}: {e}. Check that the "
                "device name is correct -- it is the J-Link device name for "
                "your part, which J-Link Commander will list -- and check "
                "the SWD "
                "wiring and nRESET."
            ) from e

        self._jlink = jl
        cpuid = self.read_u32(CPUID)
        try:
            used = jl.serial_number
        except Exception:  # noqa: BLE001
            used = None
        return {
            "product": jl.product_name,
            # Always report the serial actually used. Swap probes on the same
            # machine without noticing and everything you read comes from the
            # other board -- and it looks completely normal.
            "probe_serial": used,
            "device": device,
            "cpuid": f"0x{cpuid:08X}",
            "core": _decode_cpuid(cpuid),
        }

    def disconnect(self) -> None:
        if self._jlink:
            if self._rtt_running:
                try:
                    self._jlink.rtt_stop()
                except Exception:
                    pass
                self._rtt_running = False
            self._jlink.close()
            self._jlink = None

    def _jl(self):
        if self._jlink is None:
            raise ProbeError("Not connected yet. Call connect first.")
        return self._jlink

    def read_mem(self, addr: int, length: int, width: int = 4) -> bytes:
        """Pick the access width from `width`. **Never fall back to
        memory_read8 for everything.**

        RA peripheral registers do not support byte access. Measured on
        PORT4.PODR (true value 0x0008):

            memory_read8  -> 00 08   (byte-swapped garbage)
            memory_read16 -> 0x0008  (correct)

        A byte read raises nothing; it silently hands back the wrong value --
        that is how we read bit 3 as bit 11 and chased it for a long time.
        SRAM/flash are unaffected, but peripherals must always be read at the
        register's natural width.
        """
        jl = self._jl()
        if width == 4 and addr % 4 == 0 and length % 4 == 0:
            words = jl.memory_read32(addr, length // 4)
            return b"".join(w.to_bytes(4, "little") for w in words)
        if width == 2 and addr % 2 == 0 and length % 2 == 0:
            halves = jl.memory_read16(addr, length // 2)
            return b"".join(h.to_bytes(2, "little") for h in halves)
        return bytes(jl.memory_read8(addr, length))

    def write_mem(self, addr: int, data: bytes, width: int = 4) -> None:
        """Same as read_mem: peripheral registers must be written at the right
        width, or the value that lands is wrong.
        """
        jl = self._jl()
        n = len(data)
        if width == 4 and addr % 4 == 0 and n % 4 == 0:
            jl.memory_write32(addr, [int.from_bytes(data[i:i + 4], "little")
                                     for i in range(0, n, 4)])
        elif width == 2 and addr % 2 == 0 and n % 2 == 0:
            jl.memory_write16(addr, [int.from_bytes(data[i:i + 2], "little")
                                     for i in range(0, n, 2)])
        else:
            jl.memory_write8(addr, list(data))

    def read_core_regs(self) -> dict[str, int]:
        """Read the core registers. Fails loudly when the CPU is not halted,
        rather than handing back half a set.

        Measured: while the CPU runs, J-Link throws "Cannot read register N
        while CPU is running" for every register. The old version swallowed the
        exception and returned a dict with keys missing, so the caller's
        .get(name, 0) got PC=0x00000000 -- a value that looks perfectly
        reasonable and does not exist. Better to raise than to let the AI
        reason over fabricated data.

        It does not halt on its own: halting changes the target's timing
        (peripherals keep running, PWM freezes at whatever duty it is at), so
        the caller decides whether to pay that price.
        """
        jl = self._jl()
        if not self.is_halted():
            raise ProbeError(
                "The CPU is running, so the core registers cannot be read "
                "(memory reads are unaffected). Call halt first and resume when "
                "you are done. Note that peripherals keep running while halted, "
                "so watchdogs and comms may time out."
            )
        out: dict[str, int] = {}
        failed: list[str] = []
        for name in CORE_REGS:
            try:
                v = jl.register_read(_JLINK_REG_INDEX.get(name, name))
            except Exception:
                failed.append(name)
                continue
            # pylink returns a signed int; f"0x{v:08X}" straight off it
            # gives "0x-55555556"
            out[name] = v & 0xFFFFFFFF
        if not out:
            raise ProbeError(
                f"Halted, but every core register failed to read "
                f"({', '.join(failed)}). Check that the connection is still "
                "alive; disconnect and connect again if needed."
            )
        # A partial failure is not annotated here (it would pollute the type of
        # the register dict); the caller can diff against CORE_REGS to see which
        # ones are missing.
        return out

    # How long to wait when confirming state after halt/resume. J-Link's halt
    # is asynchronous -- the call returning does not mean the core has entered
    # debug state.
    _STATE_TIMEOUT_S = 1.0
    _STATE_POLL_S = 0.02

    def halt(self) -> None:
        """Stop the core, **and confirm it really stopped**.

        `pylink.halt()` returns success or failure, and J-Link's halt is
        asynchronous -- drop that return value and skip the state check, and
        failure looks exactly like success. We hit it: `h_halt` reported
        `halted=True` while the core was still running, so the next
        `send_shell` did not refuse, and the contradiction only surfaced
        several layers later.
        """
        jl = self._jl()
        ok = jl.halt()
        deadline = time.time() + self._STATE_TIMEOUT_S
        while time.time() < deadline:
            if self.is_halted():
                return
            time.sleep(self._STATE_POLL_S)
        raise ProbeError(
            f"halt did not take effect (the probe reported {ok}; after "
            f"{self._STATE_TIMEOUT_S:.1f} s DHCSR still shows the core "
            "running). The core may be stuck somewhere it cannot be "
            "interrupted -- a tight loop with interrupts off, WFI with the "
            "clock gated, or a reset in progress. Try reset(halt_after=true) "
            "first.")

    def resume(self) -> None:
        """Resume execution, **and confirm it really moved**.

        `pylink.restart()` returns False when the core was not halted to begin
        with -- that is a legitimate no-op, not an error, so the only real
        failure is "it was stopped, we asked, and it did not move".
        """
        if not self.is_halted():
            return
        jl = self._jl()
        ok = jl.restart()
        deadline = time.time() + self._STATE_TIMEOUT_S
        while time.time() < deadline:
            if not self.is_halted():
                return
            time.sleep(self._STATE_POLL_S)
        raise ProbeError(
            f"resume did not take effect (the probe reported {ok}; after "
            f"{self._STATE_TIMEOUT_S:.1f} s DHCSR still shows halted). A "
            "breakpoint/watchpoint may be hitting at the same address and "
            "stopping it again immediately -- use bp_list to see what is "
            "occupied, bp_clear it if needed, and try again.")

    def step(self) -> None:
        self._jl().step()

    def reset(self, halt_after: bool = True) -> None:
        """Reset, then give the core a bounded moment to reach the requested state.

        **Deliberately does not raise on a mismatch, unlike halt()/resume().**
        For `halt_after=False` a core that is running again and then stops at a
        breakpoint is a legitimate outcome, not a failure, so the only honest
        thing to do is settle and let the caller report what is actually true
        (`h_reset` reads `is_halted()` afterwards rather than echoing the
        argument -- §8.44). What this polling buys is that the state read
        straight afterwards is the settled one and not a transient.
        """
        self._jl().reset(halt=halt_after)
        deadline = time.time() + self._STATE_TIMEOUT_S
        while time.time() < deadline:
            if self.is_halted() == halt_after:
                return
            time.sleep(self._STATE_POLL_S)

    def is_halted(self) -> bool:
        return bool(self._jl().halted())

    def bp_set(self, addr: int) -> int:
        return self._jl().breakpoint_set(addr, thumb=True)

    def bp_clear(self, handle: int) -> None:
        self._jl().breakpoint_clear(handle)

    def wp_set(self, addr: int, access: str = "w") -> int:
        """Set a data watchpoint. **The CPU must already be halted.**

        `data_mask=0xFFFFFFFF` is not an optimisation, it is correctness:
        pylink defaults it to 0, and the semantics are "bits set to 1 are
        **not** compared" -- so the default 0 means every bit of the data is
        compared, which together with the equally default `data=0` amounts to
        "only fires when the value written happens to be 0". Watching a counter
        that increments never bites, and J-Link hands back a handle all the
        same. That is exactly how it failed silently on hardware.

        The other half is on the caller: J-Link only programs the DWT at the
        instant of `go`, so setting one while the core runs gets you a handle
        while DWT_FUNCTION stays 0. That is why `h_wp_set` rejects "the CPU is
        running" up front.

        Incidentally: the default data_mask also makes J-Link take up an extra
        comparator for the data compare, so the second watchpoint fails. With
        this fixed all 4 can be set, matching DWT_CTRL.NUMCOMP.
        """
        try:
            return self._jl().watchpoint_set(
                addr,
                data_mask=0xFFFFFFFF,       # ignore the data value: address-only
                read=("r" in access),
                write=("w" in access),
            )
        except Exception as e:              # noqa: BLE001
            # pylink wraps J-Link's error code in a ValueError whose message
            # is a single negative number -- letting that escape turns it into
            # an "unexpected error".
            raise ProbeError(
                f"The probe refused to set a watchpoint at 0x{addr:08X} "
                f"({type(e).__name__}: {e}). The usual cause is that the "
                f"hardware comparators are used up -- this chip has "
                f"{self.max_watchpoints}. Use bp_list to see what is occupied "
                "and clear what you do not need."
            ) from e

    def wp_clear(self, handle: int) -> None:
        self._jl().watchpoint_clear(handle)

    # --- RTT ---
    # The address comes from the caller, out of the ELF's _SEGGER_RTT symbol
    # (see ARCHITECTURE.md D1); we do not rely on pylink's auto-detection
    # (unreliable on some Cortex-M parts).

    def rtt_start(self, block_addr: int | None = None) -> None:
        self._jl().rtt_start(block_addr)
        self._rtt_running = True
        self._rtt_cb = block_addr
        self._rtt_empty_since = {}

    # How long a run of empty reads has to last before we ask the control
    # block. Asking every time adds dozens of memory accesses per second while
    # the pump idles (a round trip measures 2.4 ms), and almost every time all
    # it tells us is "there really is no data".
    _RTT_STUCK_CHECK_S = 0.5

    def rtt_read(self, buffer_index: int, num_bytes: int) -> bytes:
        """Read RTT. Falls back to moving memory directly when the DLL will
        not hand anything over.

        **This fallback is not defensive code, it is a measured failure mode
        (§8.35).** After a target reset the J-Link DLL's RTT session sometimes
        (measured 5/150) stops delivering entirely -- log and shell both cut
        out at once, while the data sits safely in the control block.
        `rtt_stop` + `rtt_start` does not bring it back, and reconnecting
        worked only 1 time in 5 (pylink's DLL is shared within the process, so
        closing the connection does not reset its internal RTT state). Reading
        memory directly recovered everything, 5/5.

        Without this fallback the symptoms are "the firmware suddenly stopped
        logging" and "the shell does not answer" -- both of which point the
        caller at the firmware.
        """
        data = bytes(self._jl().rtt_read(buffer_index, num_bytes))
        if data:
            self._rtt_empty_since.pop(buffer_index, None)
            return data

        t0 = self._rtt_empty_since.setdefault(buffer_index, time.monotonic())
        if time.monotonic() - t0 < self._RTT_STUCK_CHECK_S:
            return data
        if not self.rtt_pending(buffer_index):
            return data                 # really no data -- that is normal silence

        data = self.rtt_read_via_memory(buffer_index, num_bytes)
        if data:
            self._rtt_stuck_recoveries += 1
            self._rtt_empty_since.pop(buffer_index, None)
        return data

    def rtt_write(self, buffer_index: int, data: bytes) -> int:
        return self._jl().rtt_write(buffer_index, list(data))


class MockProbe(Probe):
    """For development with no hardware. Behaves well enough to exercise
    every path through the server.
    """

    def __init__(self) -> None:
        self._mem: dict[int, int] = {}
        self._halted = False
        self._bps: dict[int, int] = {}
        self._next_handle = 1
        self._rtt_queue: list[bytes] = [
            b"*** Booting Zephyr OS build v4.1.0 ***\n",
            b"[00:00:00.001,000] <inf> main: hello from mock RA\n",
        ]
        self._connected = False
        self.write_u32(CPUID, 0x411FD210)  # Cortex-M33 r1p0 (illustrative)
        # FPB / DWT need values too, or detect_debug_resources() reads 0 and
        # falls back to the default 8 / 4 -- which is precisely the hardcoded
        # number we removed, so mock mode would never check whether the
        # decoding is right. These are the 6 BP / 4 WP typical of a Cortex-M4.
        self.write_u32(FP_CTRL, 0x00000260)    # NUM_CODE = 6, NUM_LIT = 2
        self.write_u32(DWT_CTRL, 0x40000000)   # NUMCOMP = 4

    def connect(self, device, interface="SWD", serial=None):
        self._connected = True
        return {"product": "MockProbe", "device": device,
                "cpuid": "0x411FD210", "core": "Cortex-M33"}

    def disconnect(self) -> None:
        self._connected = False

    def read_mem(self, addr, length, width=4) -> bytes:
        return bytes(self._mem.get(addr + i, 0) for i in range(length))

    def write_mem(self, addr, data, width=4) -> None:
        for i, b in enumerate(data):
            self._mem[addr + i] = b

    def read_core_regs(self):
        # Same behaviour as JLinkProbe: raise when not halted. If the mock were
        # more permissive than the real hardware, the offline tests would miss
        # this path entirely.
        if not self._halted:
            raise ProbeError(
                "The CPU is running, so the core registers cannot be read. "
                "Call halt first."
            )
        return {n: 0 for n in CORE_REGS} | {"PC": 0x00001234, "SP": 0x20008000}

    def halt(self): self._halted = True
    def resume(self): self._halted = False
    def step(self): pass
    def reset(self, halt_after=True): self._halted = halt_after
    def is_halted(self): return self._halted

    def bp_set(self, addr):
        h = self._next_handle
        self._next_handle += 1
        self._bps[h] = addr
        return h

    def bp_clear(self, handle): self._bps.pop(handle, None)
    def wp_set(self, addr, access="w"): return self.bp_set(addr)
    def wp_clear(self, handle): self._bps.pop(handle, None)

    def rtt_start(self, block_addr=None):
        self._rtt_cb = block_addr

    def rtt_read(self, buffer_index, num_bytes) -> bytes:
        return self._rtt_queue.pop(0) if self._rtt_queue else b""

    def rtt_write(self, buffer_index, data) -> int:
        # simulate a Zephyr shell response
        cmd = data.decode(errors="replace").strip()
        self._rtt_queue.append(f"{cmd}\nmock shell response\nuart:~$ ".encode())
        return len(data)


def _decode_cpuid(cpuid: int) -> str:
    partno = (cpuid >> 4) & 0xFFF
    return {
        0xC20: "Cortex-M0", 0xC60: "Cortex-M0+", 0xC23: "Cortex-M3",
        0xC24: "Cortex-M4", 0xC27: "Cortex-M7", 0xD21: "Cortex-M33",
        0xD22: "Cortex-M55", 0xD23: "Cortex-M85",
    }.get(partno, f"unknown(0x{partno:03X})")
