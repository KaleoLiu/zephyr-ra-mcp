"""The MCP server itself.

Built on the low-level Server API rather than FastMCP, because the tool list
has to be decided dynamically per stage (design decision D3) -- FastMCP's
static registration cannot do that.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import struct
import time
from pathlib import Path
from typing import Any

from mcp.server import Server
from mcp.server.lowlevel import NotificationOptions
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool, ToolAnnotations

from . import __version__, building, stages, threads as thread_view
from .building import BuildError
from .dwarftype import type_db
from .elf import ElfInfo, ElfError, decode_scalar
from .logring import LogRing
from .probe import (Probe, JLinkProbe, MockProbe, ProbeError,
                    CPUID, _decode_cpuid)
from .session import Session, Breakpoint
from .svd import SvdDatabase, SvdError, decode_fault
from .unwind import debug_info, is_exc_return, source_freshness

# ---------------------------------------------------------------
# Global state -- the only bridge between MCP calls (design decision D4)
# ---------------------------------------------------------------

SESSION = Session.load(os.environ.get("ZEPHYR_RA_PROJECT", "."))
PROBE: Probe | None = None
ELF: ElfInfo | None = None
SVD = SvdDatabase()

# _log_pump is the only place that reads the log channel from hardware; every
# other consumer reads this ring through its own cursor. See the note at the
# top of logring.py about RTT data being gone once read.
LOG_RING = LogRing()
LOG_PUMP: asyncio.Task | None = None
LOG_PUMP_ERROR: str | None = None
# In a single-buffer configuration log and shell share one channel, so the
# pump would eat the shell response. Pausing the pump for the duration of
# send_shell is the only clean answer -- under a two-buffer configuration this
# flag is never used at all.
LOG_PUMP_PAUSED = False
# When we last actually read data. This is what separates "the target is
# quiet" from "the link is dead" -- measured, 4-7 consecutive empty reads is
# normal during healthy operation, so silence by itself carries no information.
LOG_LAST_DATA: float = 0.0

USE_MOCK = os.environ.get("ZEPHYR_RA_MOCK", "0") == "1"

# Without an explicit version, mcp fills serverInfo with **its own** -- the
# client then shows "zephyr-ra-mcp 1.29.0", a plausible-looking number that is
# really the SDK's version.
app = Server("zephyr-ra-mcp", version=__version__)


# ---------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------

# --- Behaviour annotations (spec 2025-03-26 onwards) ---
#
# Kept as one table rather than an argument at each of the 31 `_t()` calls, so
# the partition can be read and audited in one place -- and so a new tool that
# nobody classified is caught by a test rather than inheriting a default.
#
# **The defaults are the reason this is worth doing.** `destructiveHint` and
# `openWorldHint` both default to *true*, so until this existed, a client that
# reads annotations had to treat `read_log` and `status` as destructive. And
# the direction that matters more: nothing marked `flash` or `write_var` as
# needing a confirmation, when §8.22 measured that picking the wrong probe
# writes the other board, and §8.44's `errno` case wrote the reset vector to 0
# and the board would not boot until it was reflashed.
#
# Do not derive this from "does the handler call SESSION.record()". That rule
# is about stuck detection and the two sets are not the same: `send_shell`
# records an observation and also runs an arbitrary command on the target.
READ_ONLY_TOOLS = frozenset({
    # Report only -- no target access at all
    "status", "stage_status",
    # Read the target over SWD
    "read_var", "read_mem", "read_sfr", "read_core_regs",
    "list_threads", "list_sfr", "backtrace", "decode_fault",
    # Read host-side artifacts, or the log ring the pump already filled.
    # read_log advances a named cursor, which is server-side bookkeeping --
    # it changes what the *next* call returns but nothing in the environment.
    "read_log", "read_kconfig", "read_devicetree",
    "bp_list",
})

# Of the tools that do change something, the ones whose effect cannot be undone
# by calling another tool in this set. halt is here deliberately: peripherals
# keep running while the core is stopped, so a watchdog or a comms link can
# time out and that interaction is not recoverable by resuming (§8.1, §8.14).
DESTRUCTIVE_TOOLS = frozenset({
    "build", "flash", "connect", "disconnect", "reset", "halt",
    "send_shell", "write_var", "write_mem", "write_sfr",
})


def _t(name: str, desc: str, props: dict, required: list[str] | None = None) -> Tool:
    read_only = name in READ_ONLY_TOOLS
    return Tool(
        name=name,
        description=desc,
        inputSchema={"type": "object", "properties": props,
                     "required": required or []},
        annotations=ToolAnnotations(
            readOnlyHint=read_only,
            # Only meaningful when readOnlyHint is false; state it explicitly
            # rather than leaning on a default that means "assume the worst".
            destructiveHint=False if read_only else (name in DESTRUCTIVE_TOOLS),
            # Everything here talks to one board over one probe. There is no
            # open world of external entities behind any of these.
            openWorldHint=False,
        ),
    )


ALL_TOOLS: dict[str, Tool] = {t.name: t for t in [
    # --- Flow layer ---
    _t("stage_status", "Show the current bring-up stage, the stages already passed, and the available tools.", {}),
    _t("stage_verify",
       "Verify whether the given stage passes; on success, unlock the next "
       "stage's tools. Returns self-verifiable evidence, not just true/false; "
       "on failure it names the single most likely cause.",
       {"stage_id": {"type": "integer"},
        "params": {"type": "object",
                   "description": "Stage-specific parameters. clock: {symbol, expect}; "
                                  "log: {timeout_ms, gap_ms}; shell: {cmd, expect}; "
                                  "gpio: {ports, samples, interval_ms}; "
                                  "bus: {peripheral}; "
                                  "device: exactly one of {cmd|register|symbol|address} "
                                  "plus expect (cmd compares substrings, the rest "
                                  "compare values, and may add mask/size)"}},
       ["stage_id"]),
    _t("stage_override",
       "Manually pass a stage (skipping verification). A reason is required. "
       "stage_key is the stage's key "
       "(probe/flash/clock/log/shell/gpio/bus/device/app), not a tool name; "
       "an unrecognized key is rejected. The returned unlocked list is what "
       "this call actually added.",
       {"stage_key": {"type": "string"}, "reason": {"type": "string"}},
       ["stage_key", "reason"]),

    # --- Connection layer ---
    _t("connect", "Connect to the J-Link and the target RA MCU, and take the RTT control block address from the ELF.",
       {"device": {"type": "string",
                   "description": "The J-Link device name for the target part, "
                                  "e.g. the full part number as J-Link lists it."},
        "elf_path": {"type": "string", "description": "build/zephyr/zephyr.elf"},
        "probe_serial": {"type": "integer"},
        "interface": {"type": "string", "enum": ["SWD", "JTAG"]},
        "svd_path": {"type": "string", "description": "Optional; required for named SFR access"},
        "catch_faults": {"type": "boolean", "default": True,
                         "description": "Arm vector catch so the CPU stops at the fault itself. "
                                        "With it off, decode_fault only ever reads a CFSR the handler already cleared."}},
       ["device", "elf_path"]),
    _t("disconnect",
       "Disconnect and stop the log pump. Local state is always left clean (you "
       "can connect again afterwards); if the probe side refuses to let go, that "
       "comes back in probe_error rather than failing the call.", {}),
    _t("status", "Current connection, halt state, stage, and attempt count.", {}),

    # --- Observation layer ---
    _t("read_log",
       "Read the Zephyr log. A background pump continuously drains RTT into a "
       "ring buffer and this reads from the ring, so multiple consumers never "
       "steal data from each other. By default the cursor advances (you only get "
       "lines newer than last time); pass tail to look at history without moving "
       "it. If a cursor fell behind and data in between was overwritten, that is "
       "reported as dropped_bytes.",
       {"timeout_ms": {"type": "integer", "default": 2000},
        "max_bytes": {"type": "integer", "default": 8192},
        "tail": {"type": "integer",
                 "description": "Return the last N lines without advancing the cursor. Use this for continuous monitoring."},
        "cursor": {"type": "string", "default": "default",
                   "description": "An independent read position. Different names for different purposes never interfere."},
        "level_filter": {"type": "string", "enum": ["err", "wrn", "inf", "dbg"]},
        "hypothesis": {"type": "string", "description": "Optional: what hypothesis this observation is meant to test. Only a filled-in hypothesis feeds stuck detection -- when the same one keeps coming back you get told to change direction (measure the physical layer, for instance)."}}),
    _t("send_shell",
       "Send a Zephyr shell command through the RTT down buffer, e.g. "
       "`kernel thread list`. If the target is halted this refuses outright and "
       "says why -- the shell thread is not running, so a response is impossible "
       "-- and it deliberately does not auto-resume (that would run the target "
       "past the very point you wanted to look at).",
       {"cmd": {"type": "string"},
        "timeout_ms": {"type": "integer", "default": 3000},
        "hypothesis": {"type": "string", "description": "Optional: what hypothesis this observation is meant to test. Only a filled-in hypothesis feeds stuck detection -- when the same one keeps coming back you get told to change direction (measure the physical layer, for instance)."}},
       ["cmd"]),
    _t("read_var",
       "Read a variable by symbol name. The address comes from the symbol table, "
       "the type from DWARF -- signed values, floats, enums, pointers, arrays and "
       "structs (bitfields included) all decode correctly, and a pointer is "
       "labelled with the function it points at. With no type information it "
       "falls back to inferring from size, and says outright that this is a guess.",
       {"symbol": {"type": "string"},
        "count": {"type": "integer", "default": 1,
                  "description": "Only meaningful when there is no DWARF type (read N consecutive elements)"},
        "hypothesis": {"type": "string", "description": "Optional: what hypothesis this observation is meant to test. Only a filled-in hypothesis feeds stuck detection -- when the same one keeps coming back you get told to change direction (measure the physical layer, for instance)."}},
       ["symbol"]),
    _t("list_threads",
       "List every Zephyr thread (name, priority, state, stack usage, entry "
       "point). Walks the `_kernel.threads` monitor list; offsets come from "
       "DWARF. **Works while halted** -- the shell's `kernel thread list` gives "
       "nothing after a halt (the shell thread is not running), and a halt is "
       "exactly when you most need to know where each thread is stuck. Stack "
       "usage is computed from the 0xAA fill that CONFIG_INIT_STACKS lays down; "
       "with that option off it returns null and explains why, rather than "
       "handing you a guessed number.",
       {"stack_usage": {"type": "boolean", "default": True,
                        "description": "Whether to compute stack usage. It has to read "
                                       "each thread's entire stack, so turning it off is "
                                       "much faster."},
        "hypothesis": {"type": "string", "description": "Optional: what hypothesis this observation is meant to test. Only a filled-in hypothesis feeds stuck detection -- when the same one keeps coming back you get told to change direction (measure the physical layer, for instance)."}},
       []),
    _t("write_var",
       "Write a variable by symbol name. Range and enum validity are checked "
       "against the DWARF type, and the value is read back afterwards to verify. "
       "A struct or array will not accept a single integer -- use write_mem.",
       {"symbol": {"type": "string"},
        "value": {"type": ["integer", "number", "boolean"]}},
       ["symbol", "value"]),
    _t("read_mem", "Read an arbitrary memory address.",
       {"addr": {"type": "integer"}, "length": {"type": "integer"},
        "width": {"type": "integer", "default": 4},
        "hypothesis": {"type": "string", "description": "Optional: what hypothesis this observation is meant to test. Only a filled-in hypothesis feeds stuck detection -- when the same one keeps coming back you get told to change direction (measure the physical layer, for instance)."}}, ["addr", "length"]),
    _t("write_mem", "Write to an arbitrary memory address.",
       {"addr": {"type": "integer"}, "data": {"type": "array",
        "items": {"type": "integer"}},
        "width": {"type": "integer", "default": 4,
                  "description": "Access width in bytes (1/2/4). RA peripheral registers do not support 8-bit access and J-Link performs it without an error, so a 2-byte register written as bytes goes out byte-swapped. Match the register's own width -- read_sfr/write_sfr do this for you."}},
       ["addr", "data"]),

    # --- Register layer ---
    _t("read_sfr", "Read a peripheral register by name and decode its bitfields, e.g. IIC0.ICSR2.",
       {"name": {"type": "string"},"hypothesis": {"type": "string", "description": "Optional: what hypothesis this observation is meant to test. Only a filled-in hypothesis feeds stuck detection -- when the same one keeps coming back you get told to change direction (measure the physical layer, for instance)."}}, ["name"]),
    _t("write_sfr",
       "Write a peripheral register by name. Takes either an integer value or "
       "individual bitfields. The register is always read back afterwards: when "
       "verified is false, look at readback and warning -- module stop or PRCR "
       "protection swallows a write silently, while read-only and w1c bits differ "
       "for perfectly normal reasons.",
       {"name": {"type": "string"}, "value": {"type": "integer"},
        "fields": {"type": "object"}}, ["name"]),
    _t("list_sfr", "List every register of a peripheral.",
       {"peripheral": {"type": "string"}}, ["peripheral"]),
    _t("read_core_regs", "Read the Cortex-M core registers (R0-R12, SP, LR, PC, XPSR...).",
       {"hypothesis": {"type": "string", "description": "Optional: what hypothesis this observation is meant to test. Only a filled-in hypothesis feeds stuck detection -- when the same one keeps coming back you get told to change direction (measure the physical layer, for instance)."}}),
    _t("decode_fault",
       "Read and decode CFSR/HFSR/MMFAR/BFAR and report the likely cause. Pure "
       "rules, no guessing. While halted it also attaches the fault site and the "
       "call stack.",
       {"max_frames": {"type": "integer", "default": 16,
                       "description": "How many call levels to attach. The handler always read this; it was missing from the schema, so asking for it was rejected and the cap was stuck at 16 (§8.44)."},
        "hypothesis": {"type": "string", "description": "Optional: what hypothesis this observation is meant to test. Only a filled-in hypothesis feeds stuck detection -- when the same one keeps coming back you get told to change direction (measure the physical layer, for instance)."}}),
    _t("backtrace",
       "Walk up the call chain from the current PC/SP/LR and return the function "
       "and file:line for each level. It really unwinds, using DWARF's "
       ".debug_frame (CFI) -- it does not scan the stack and guess -- and when it "
       "cannot go further it says where it got stuck. It crosses the Cortex-M "
       "exception boundary, so at the fault site you see the level that actually "
       "faulted rather than just the handler. Requires a halt first. "
       "Pass `thread` to look at that thread's stack as of when it was switched "
       "out -- what a blocked thread is waiting on is only visible this way.",
       {"max_frames": {"type": "integer", "default": 32},
        "thread": {"type": "string",
                   "description": "Optional: thread name or address (0x...). "
                                  "Omit to use the current context. Duplicate names "
                                  "are refused with the addresses listed; use "
                                  "list_threads to look them up."},
        "hypothesis": {"type": "string", "description": "Optional: what hypothesis this observation is meant to test. Only a filled-in hypothesis feeds stuck detection -- when the same one keeps coming back you get told to change direction (measure the physical layer, for instance)."}}),

    # --- Execution control layer ---
    _t("halt", "Halt the target. Note: halting changes timing, and peripherals keep running.", {}),
    _t("resume", "Resume execution.", {}),
    _t("step", "Single-step.", {}),
    _t("reset", "Reset the target.", {"halt_after": {"type": "boolean", "default": True}}),
    _t("bp_set", "Set a breakpoint. Returns the remaining quota -- the hardware resource is finite, so choices have to be made.",
       {"location": {"type": "string", "description": "symbol name or 0x address"}},
       ["location"]),
    _t("bp_clear", "Clear a breakpoint. Omit id to clear all of them.", {"id": {"type": "integer"}}),
    _t("bp_list", "List the breakpoints that are set and the remaining quota.", {}),
    _t("wp_set", "Set a watchpoint (stop when a variable is read/written). The quota is smaller, usually only 4.",
       {"symbol": {"type": "string"}, "access": {"type": "string",
        "enum": ["r", "w", "rw"], "default": "w"}}, ["symbol"]),

    # --- Build layer ---
    _t("build",
       "Run west build. On success the ELF is reloaded and the stage is rolled "
       "back to \"needs flashing\" -- the on-board firmware is stale from this "
       "moment on, so reading variables would only give you data that does not "
       "line up. On failure it returns the error lines and the memory footprint, "
       "not the whole output.",
       {"board": {"type": "string"},
        "app_path": {"type": "string", "description": "The application directory containing CMakeLists.txt"},
        "pristine": {"type": "boolean", "description": "Recommended true after changing prj.conf / an overlay"},
        "build_dir": {"type": "string"},
        "timeout_s": {"type": "number", "default": 900}},
       ["board", "app_path"]),
    _t("flash",
       "Run west flash. The probe is released automatically before flashing and "
       "reconnected afterwards with the original parameters -- while the MCP "
       "server holds the J-Link, west flash cannot get at the device.",
       {"runner": {"type": "string", "default": "jlink"},
        "build_dir": {"type": "string"},
        "timeout_s": {"type": "number", "default": 180}}),
    _t("read_devicetree",
       "Query the expanded zephyr.dts. Look up by node path, label or "
       "compatible; returns status / reg / properties and which dts file and "
       "line the node was defined at.",
       {"node_path": {"type": "string",
                      "description": "/soc/iic0@40053000 or iic0 or renesas,ra-iic"},
        "build_dir": {"type": "string"}}),
    _t("read_kconfig",
       "Query build/zephyr/.config and return every CONFIG containing the "
       "keyword. `# CONFIG_X is not set` counts as a hit, with the value shown as "
       "n -- \"explicitly turned off\" and \"not present in this build at all\" "
       "are two different things, and the latter comes back as an error.",
       {"pattern": {"type": "string"}, "build_dir": {"type": "string"}},
       ["pattern"]),
]}


@app.list_tools()
async def list_tools() -> list[Tool]:
    """Returned dynamically per current stage -- this is where gating happens."""
    allowed = stages.available_tools(SESSION.stage, SESSION.stage_overrides)
    return [ALL_TOOLS[n] for n in ALL_TOOLS if n in allowed]


# ---------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------

def ok(**kw) -> list[TextContent]:
    w = SESSION.stuck_warning()
    if w:
        kw["stuck_warning"] = w
    SESSION.save()
    return [TextContent(type="text",
                        text=json.dumps(kw, ensure_ascii=False, indent=2))]


def err(msg: str, **kw) -> list[TextContent]:
    """Every error carries "what you can do next" (ARCHITECTURE.md §8)."""
    return [TextContent(type="text", text=json.dumps(
        {"error": msg, **kw}, ensure_ascii=False, indent=2))]


_VAR_HEX_LIMIT = 128       # cap on the hex read_var returns (bytes)
_SHELL_QUIET_POLLS = 5     # consecutive silent polls before send_shell calls the channel drained
_SHELL_WRITE_STALLS = 50   # retries before giving up when the command will not go into the RTT down-buffer
_SHELL_DRAIN_MAX_S = 2.0   # cap on the pre-send drain: a channel that never goes quiet must not hang send_shell (§8.44)
_SHELL_ECHO_GRACE_S = 0.4  # how long to keep waiting after a prompt when the echo has not arrived yet

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _strip_ansi(s: str) -> str:
    """Zephyr's log carries color codes, and the shell prompt mixes in cursor
    movement codes as well.

    Without stripping them, every line the AI sees is wrapped in things like
    \\x1b[0m -- string comparisons fail, and the tokens are spent for nothing.
    """
    return _ANSI_RE.sub("", s)


def _detect_rtt_buffers(elf_path: str) -> dict[str, int] | None:
    """Read the log / shell buffer indices out of the .config next to the ELF.

    The .config sits in the same directory as the build artifacts, so there is
    no need to make the caller remember the layout -- firmware whose config
    changed while the parameter did not is exactly the kind of mistake that
    silently reads the wrong buffer.
    """
    cfg = Path(elf_path).parent / ".config"
    if not cfg.exists():
        return None
    found: dict[str, int] = {}
    for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
        for key, name in (("CONFIG_LOG_BACKEND_RTT_BUFFER=", "log_buffer"),
                          ("CONFIG_SHELL_BACKEND_RTT_BUFFER=", "shell_buffer")):
            if line.startswith(key):
                try:
                    found[name] = int(line.split("=", 1)[1].strip())
                except ValueError:
                    pass
    return found or None


def _hypo(a: dict) -> str | None:
    """Take the hypothesis the caller offered.

    This is the only source for stuck detection's condition B. It used to read
    only the underscored `_hypothesis`, and that name appears in no tool's
    schema -- the AI could not see it and could not pass it, so condition B
    never once had a chance to fire. The public name is `hypothesis`.

    No default, deliberately: when no hypothesis was actually offered the answer
    is None. A default label ("observe" or similar) makes condition B fire
    falsely every second call of the same kind -- measured, it happened.
    """
    h = a.get("hypothesis") or a.get("_hypothesis")
    return h.strip() if isinstance(h, str) and h.strip() else None


def _need_probe() -> Probe:
    if PROBE is None:
        raise ProbeError("Not connected yet. Call connect first.")
    return PROBE


def _need_elf() -> ElfInfo:
    if ELF is None:
        raise ElfError("No ELF loaded yet. Call connect and pass elf_path.")
    return ELF


def _check_args(name: str, args: dict[str, Any]):
    """Validate arguments against the tool's own inputSchema: err() if they
    fail, None if they pass.

    The schema is the single source of truth; no second list is kept alongside
    it -- two lists always drift apart.

    Both kinds are rejected, and for different reasons:

    - **A missing required argument**: unblocked, this turns into
      `KeyError: 'name'`, a message that points the caller somewhere entirely
      wrong.
    - **An unrecognized argument**: unblocked, it is silently dropped. Measured,
      `read_sfr(register=...)` did exactly this -- both problems happened at
      once, and the error message mentioned only one of them, wrongly.

    Underscore-prefixed keys pass through: `_hypothesis` is the internal
    compatibility name, deliberately absent from the schema.
    """
    tool = ALL_TOOLS.get(name)
    if tool is None:
        return None                      # the dispatch table handles unknown tools itself
    schema = tool.inputSchema or {}
    props = schema.get("properties") or {}
    required = schema.get("required") or []

    missing = [r for r in required if r not in args]
    unknown = [k for k in args if k not in props and not k.startswith("_")]
    if not missing and not unknown:
        return None

    parts = []
    if missing:
        parts.append(f"missing required argument(s): {', '.join(missing)}")
    if unknown:
        parts.append(f"unrecognized argument(s): {', '.join(unknown)}")

    # A misspelled name is by far the most common cause, so name the likely
    # correspondence outright -- listing only "what is accepted" leaves the
    # caller to do the matching.
    hint = None
    if unknown and missing:
        hint = (f"'{unknown[0]}' is not an argument of this tool, and the "
                f"required '{missing[0]}' was not given -- most likely the name "
                f"was simply typed wrong.")
    elif unknown:
        hint = ("These arguments are ignored, not quietly applied. Use one of "
                "the names below instead, or drop them.")
    else:
        hint = "Supply the required argument(s) and retry."

    return err(f"Bad arguments for tool '{name}': {'; '.join(parts)}.",
               hint=hint,
               accepts=sorted(props),
               required=list(required))


# `validate_input=False` is deliberate. mcp would run jsonschema first and
# produce messages shaped like
# `Input validation error: 'symbol' is a required property` -- no "what to do
# next", and it does not catch **extra** arguments either (measured,
# `read_sfr(register=...)` was silently dropped exactly that way). `_check_args`
# catches both and its messages carry guidance, so it is the single gate.
@app.call_tool(validate_input=False)
async def call_tool(name: str, args: dict[str, Any]) -> list[TextContent]:
    """The entry point for MCP `tools/call`.

    **This decorator was once attached to `_check_args`** (fixed 2026-08-27).
    The consequence: `tools/list` worked fine while every single `tools/call`
    returned `object NoneType can't be used in 'await' expression`, because mcp
    was awaiting the `None` returned by a synchronous function. Gating and
    HANDLERS were never reached at all -- and all 434 tests called
    `server.call_tool()` directly, so not one of them failed. **The whole test
    suite was verifying the layer beneath the transport.**
    `tests/offline/test_transport.py` goes through the real request handler now.
    """
    allowed = stages.available_tools(SESSION.stage, SESSION.stage_overrides)
    if name not in allowed:
        return err(
            f"Tool '{name}' is not available at the current stage ({SESSION.stage}).",
            hint="Pass the preceding stages with stage_verify first, or let them "
                 "through manually with stage_override.",
            current_stage=stages.describe(SESSION.stage),
        )
    bad = _check_args(name, args)
    if bad is not None:
        return bad
    # Every call also confirms the pump is still alive. If the host swaps in a
    # new event loop per call, the task created at connect time disappears with
    # the old loop (see _pump_start).
    if SESSION.connected and PROBE is not None:
        _pump_start()
    before = allowed
    try:
        return await HANDLERS[name](args)
    except (ProbeError, ElfError, SvdError, BuildError) as e:
        return err(str(e))
    except Exception as e:  # noqa: BLE001
        return err(f"Unexpected error: {type(e).__name__}: {e}")
    finally:
        await _announce_if_tools_changed(before)


async def _announce_if_tools_changed(before: set[str]) -> None:
    """If the visible tool set changed, tell the client to ask `tools/list` again.

    **Without this step D3 effectively does not exist** (measured 2026-08-27).
    A real client asks `tools/list` once after initialize and then uses its own
    cached copy -- and we were at the time declaring `tools.listChanged: false`
    in capabilities, which says outright "this list will not change". So the
    tools a stage advance unlocked **never existed as far as the client was
    concerned**, while everything looked fine on the server side: `tools/list`
    computed the right answer every time, only nobody was asking any more.

    Same shape as §8.28; the difference is that the last one was "the tests
    stopped below the transport" and this one is "the tests stopped below the
    client's behaviour" -- we verified that asking again yields more, and never
    verified that anything makes it ask again.

    Compare the before/after sets instead of intercepting a particular handler:
    `stage_verify` is not the only thing that moves the stage (`build` rolls it
    back to 1, `stage_override` punches a hole, `connect` / `disconnect` can
    change it too), and missing any one of them is a silent failure.
    """
    if stages.available_tools(SESSION.stage, SESSION.stage_overrides) == before:
        return
    try:
        await app.request_context.session.send_tool_list_changed()
    except LookupError:
        # No request context -- this is what tests calling call_tool() directly
        # look like. Not an error, just no client to notify.
        pass


# ---------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------

async def h_stage_status(a):
    return ok(stage=SESSION.stage, passed=SESSION.stage_passed,
              overrides=SESSION.stage_overrides,
              available_tools=sorted(stages.available_tools(
                  SESSION.stage, SESSION.stage_overrides)),
              **stages.describe(SESSION.stage))


async def h_stage_verify(a):
    sid = a["stage_id"]
    s = stages.BY_ID.get(sid)
    if s is None:
        return err(f"No such stage {sid}.", valid=sorted(stages.BY_ID))

    verifier = STAGE_VERIFIERS.get(s.key)
    if verifier is None:
        return err(f"Stage '{s.key}' has no automatic verifier.",
                   hint="What counts as passing this stage depends on the "
                        "project -- use stage_override and state your grounds.",
                   pass_condition=s.pass_condition)

    # **Ordering is checked after "does this stage have a verifier at all"
    # (§8.44).** Whether stage 8 has one is a permanent fact about stage 8;
    # the ordering is a transient fact about this session. Reporting the
    # transient one first sends the caller off to establish two stages and
    # only then tells them the thing they asked for does not exist.
    #
    # A stage cannot be established out of order. `stage_verify` is
    # in ALWAYS_AVAILABLE and verifiers call their handlers directly, so they
    # bypass the gating check in call_tool -- meaning a stage-4 verify really
    # could pass at stage 0 and land the session at stage 5, with _v_flash (the
    # only check that the firmware on the board is this ELF) never having run.
    # That contradicts G3, and it is also how `stage` reaches a value with no
    # basis behind it -- which _stage_provenance then reports as no_evidence
    # while blaming a hand-edited session.json.
    # Re-verifying an already-established stage stays allowed: that is how you
    # confirm a fact still holds.
    # An override is the other legitimate way to establish a stage -- that is
    # what it is for, and why `status` keeps `verified` and `overridden` in
    # separate columns. So the gap that matters is the stages below `sid` that
    # have neither passed nor been overridden.
    gap = [x for x in stages.STAGES
           if SESSION.stage <= x.id < sid and x.key not in SESSION.stage_overrides]
    if gap:
        return err(
            f"Stage {sid} ('{s.key}') cannot be verified yet: "
            + ", ".join(f"stage {x.id} ('{x.key}')" for x in gap)
            + (" has" if len(gap) == 1 else " have")
            + " not been established.",
            hint=f"Verify them in order, starting with stage_verify({gap[0].id}) -- "
                 "each one is what makes the next one's evidence mean anything, and "
                 "verifying the application before the firmware on the board has "
                 "been confirmed to be this ELF proves nothing about this build. "
                 "If a stage does not apply to this board (no GPIO to toggle, no "
                 f"bus wired up), say so with stage_override(stage_key=\"{gap[0].key}\", "
                 "reason=...) and this check will accept it.",
            current_stage=SESSION.stage,
            missing=[{"id": x.id, "key": x.key} for x in gap],
            next_to_verify=gap[0].id)


    passed, evidence, detail = await verifier(a.get("params") or {})

    if passed:
        if sid not in SESSION.stage_passed:
            SESSION.stage_passed.append(sid)
        SESSION.stage = max(SESSION.stage, sid + 1)
        SESSION.clear_attempts()   # so stuck detection does not fire across a stage boundary
    return ok(stage_id=sid, stage_key=s.key, passed=passed,
              evidence=evidence, detail=detail,
              new_stage=SESSION.stage, **stages.describe(SESSION.stage))


# ---------------------------------------------------------------
# Stage verifiers
#
# Design principle: a verifier should fail for exactly one reason.
# Self-verifiable evidence beats "it answered, so it passes" -- the latter
# carries a wrong premise all the way into the later stages.
# Each verifier returns (passed, evidence, detail).
# ---------------------------------------------------------------

def _kconfig_value(key: str) -> str | None:
    """Read one setting out of the .config sitting next to the ELF."""
    if not SESSION.elf_path:
        return None
    cfg = Path(SESSION.elf_path).parent / ".config"
    if not cfg.exists():
        return None
    prefix = f"{key}="
    for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith(prefix):
            return line[len(prefix):].strip()
    return None


_TS_RE = re.compile(r"\[(\d+):(\d+):(\d+)\.(\d+),(\d+)\]")


def _log_time(line: str) -> float | None:
    """Turn Zephyr's [HH:MM:SS.mmm,uuu] into seconds."""
    m = _TS_RE.search(line)
    if not m:
        return None
    h, mi, s, ms, us = (int(x) for x in m.groups())
    return h * 3600 + mi * 60 + s + ms / 1000 + us / 1_000_000


async def _v_probe(params):
    p = _need_probe()
    cpuid = p.read_u32(0xE000ED00)
    core = _decode_cpuid(cpuid)
    ok_ = not core.startswith("unknown")
    return ok_, (f"CPUID={cpuid:#010x} -> {core}" if ok_ else
                 f"CPUID={cpuid:#010x} does not map to any known Cortex-M core"), \
        {"cpuid": f"0x{cpuid:08X}", "core": core}


async def _v_flash(params):
    """Compare the actual contents of the on-board flash against the ELF.

    This is stronger than build_id: build_id only confirms "the ELF in my hand
    has not changed", while comparing memory confirms "what is running on the
    board is this ELF". The moment the symbol addresses disagree with the
    firmware, every subsequent read_var is garbage.
    """
    p, e = _need_probe(), _need_elf()
    addr, expected = e.flash_sample(256)
    actual = p.read_mem(addr, len(expected), width=4)
    if actual == expected:
        return True, (f"On-board flash matches the ELF ({len(expected)} bytes @ "
                      f"0x{addr:08X})"), {"addr": f"0x{addr:08X}",
                                          "bytes": len(expected)}
    first = next((i for i in range(len(expected)) if actual[i:i+1] != expected[i:i+1]), 0)
    return False, (
        f"On-board flash does not match the ELF; first difference at "
        f"0x{addr + first:08X} (ELF={expected[first]:#04x} "
        f"board={actual[first]:#04x}). "
        "Most likely this build was never flashed, or a different image was."
    ), {"addr": f"0x{addr:08X}", "first_diff": f"0x{addr + first:08X}"}


async def _v_clock(params):
    p, e = _need_probe(), _need_elf()
    sym = params.get("symbol", "SystemCoreClock")
    expect_raw = params.get("expect") or _kconfig_value(
        "CONFIG_SYS_CLOCK_HW_CYCLES_PER_SEC")
    if expect_raw is None:
        return False, ("No expected clock to compare against: .config has no "
                       "CONFIG_SYS_CLOCK_HW_CYCLES_PER_SEC and params.expect "
                       "was not given"), {}
    expect = int(expect_raw)
    s = e.symbol(sym)
    actual = int.from_bytes(p.read_mem(s.addr, 4, width=4), "little")
    detail = {"symbol": sym, "actual": actual, "expected": expect}
    if actual == expect:
        return True, f"{sym} = {actual:,} Hz, matching Kconfig", detail
    return False, (
        f"{sym} = {actual:,} Hz, but Kconfig expects {expect:,} Hz. "
        "A wrong clock setting throws off everything timing-related at once "
        "(UART baud, timers, delays) -- fix this before going any further."
    ), detail


async def _v_log(params):
    """A liveness verifier, not a wait for the boot banner.

    If the board has been running a while, `*** Booting Zephyr` was long since
    ground away by the ring buffer (measured: after an hour it is simply
    unreadable). So this looks at whether the timestamps advance instead --
    that proves the log channel is alive, and needs no reboot.
    """
    p = _need_probe()
    timeout_ms = params.get("timeout_ms", 1500)
    deadline = params.get("deadline_s", 6.0)
    gap = params.get("gap_ms", 1200) / 1000

    # **The question this verifier asks is "is the log channel alive", so it has
    # to look for progress across the whole observation window -- not compare
    # "the first read" with "the second read".** Two traps we walked into:
    #
    # 1. Sleeping once and concluding -- the firmware logs a line per second, so
    #    a window that misses the next tick gets an empty second read, calls it
    #    "the timestamps did not advance", and the message says "the target may
    #    be halted or hung". The board was perfectly fine and the next attempt
    #    passed. Measured 2 wrong out of 6.
    # 2. Once it polls instead, an empty **first** read (perfectly normal -- some
    #    other reader just drained the cursor) makes the whole "compare t2 with
    #    t1" shape unsound, and it fails every time.
    #
    # Accumulating every timestamp seen and checking max > min covers both
    # naturally.
    lines: list[str] = []
    stamps: list[float] = []
    waited = 0.0
    while True:
        chunk = json.loads(
            (await h_read_log({"timeout_ms": timeout_ms}))[0].text
        ).get("lines", [])
        lines += chunk
        stamps += [t for t in (_log_time(x) for x in chunk) if t is not None]
        if len(stamps) >= 2 and max(stamps) > min(stamps):
            break
        if waited >= deadline:
            break
        await asyncio.sleep(gap)
        waited += gap

    banner = any("Booting Zephyr" in x for x in lines)
    detail = {"lines": len(lines), "banner_seen": banner,
              "waited_s": round(waited, 2),
              "t_first": min(stamps) if stamps else None,
              "t_last": max(stamps) if stamps else None}

    # The halt check goes before every failure branch. If the target is halted,
    # "no log" and "the timestamps did not advance" have the very same cause,
    # and every suggestion below (check the CONFIG, check the buffer index)
    # points the wrong way -- and advice pointing the wrong way wastes more time
    # than no advice at all.
    if p.is_halted():
        return False, (
            "The target is halted, so there will be no new log"
            + (f" (timestamps stop at {max(stamps):.3f}s)" if stamps else "")
            + ". The log channel itself is fine -- this is not a config problem. "
              "To see the log, resume first; to inspect the state at the halt, "
              "use backtrace / read_var / read_sfr."
        ), {**detail, "halted": True}

    if len(stamps) >= 2 and max(stamps) > min(stamps):
        return True, (f"Log timestamps advanced {min(stamps):.3f}s -> {max(stamps):.3f}s"
                      + (" (the boot banner showed up too)" if banner else "")), detail
    if banner:
        return True, "Saw the *** Booting Zephyr boot banner", detail

    if not lines:
        return False, (
            f"Waited {waited:.1f}s and RTT delivered nothing at all. Check "
            "CONFIG_LOG_BACKEND_RTT=y, that the log buffer index is right, and "
            "that the firmware is really running."
        ), detail
    if not stamps:
        return False, (
            f"Got {len(lines)} lines but no Zephyr timestamps. "
            "Possibly the wrong RTT buffer, or the log format was changed."
        ), detail
    return False, (
        f"Waited {waited:.1f}s and saw only {len(lines)} lines, with timestamps "
        f"stopping at {max(stamps):.3f}s (the target is not halted). The "
        f"firmware's log rate may simply be lower than this window (widen "
        f"deadline_s), or the tick may have stopped -- list_threads shows the "
        f"latter."
    ), detail


async def _v_shell(params):
    """One missing response does not mean the shell is dead -- but if we
    retried, we say so.

    Measured (2026-08-27): in the scenario of `crash stack`, then reset, then
    climbing the stages again, the first command at this stage occasionally got
    no response at all, and the message said "check CONFIG_SHELL_BACKEND_RTT=y
    and the shell buffer index" -- pointing at config, while the config was
    right all along (the other 448 tests in the same run passed). 22 targeted
    reproduction attempts never reproduced it, so it is low-probability rather
    than deterministic.

    **Retrying is not hiding the problem: on success the evidence says which
    attempt answered.** A verifier's contract is to report self-verifiable
    evidence, and "passed on the 2nd try" and "passed on the 1st" are different
    facts -- folding them into one sentence washes the intermittency out, and
    the next person to see a sporadic failure will go re-check the config from
    scratch.
    """
    cmd = params.get("cmd", "kernel version")
    expect = params.get("expect", "Zephyr version")
    attempts = max(1, int(params.get("attempts", 2)))
    for n in range(1, attempts + 1):
        res = json.loads((await h_send_shell({"cmd": cmd}))[0].text)
        lines = res.get("lines", [])
        # Only "no response whatsoever" is worth retrying. A wrong response, or
        # one where send_shell already knows the reason (the target is halted),
        # is a definite failure and retrying just burns time.
        if lines or "error" in res or n == attempts:
            break
        await asyncio.sleep(params.get("retry_gap_s", 1.0))
    detail = {"cmd": cmd, "lines": lines, "attempts_used": n}
    if any(expect in ln for ln in lines):
        return True, (f"`{cmd}` returned something containing '{expect}': "
                      f"{lines[0] if lines else ''}"
                      + (f" (only answered on attempt {n})" if n > 1 else "")), detail
    if lines:
        return False, (
            f"`{cmd}` answered but without '{expect}'; got: {lines[:3]}. "
            "The command name may be wrong (Zephyr's is `kernel thread list`, "
            "not threads), or log output may be bleeding into the shell channel "
            "(see PROJECT_PLAN.md §2.2)."
        ), detail
    if "error" in res:
        # send_shell already knows the reason (the target is halted, say) --
        # use its wording rather than layering a guess on top.
        return False, res["error"], {**detail, "hint": res.get("hint")}
    return False, (
        f"`{cmd}` was sent {n} time(s) with no response at all. Check "
        "CONFIG_SHELL_BACKEND_RTT=y, the shell buffer index, and whether the "
        "shell thread is still alive"
        + (" (right after a reset or a fault the shell thread may not be up "
           "yet -- widen attempts / retry_gap_s and try again)" if n >= 2 else "")
        + "."
    ), detail


async def _v_gpio(params):
    """Pass by seeing the output data change across consecutive samples.

    Deliberately not tested by writing -- writing a GPIO could drive a pin with
    something attached to it.
    """
    if not SVD.loaded:
        return False, ("Reading PORT registers by name needs the SVD. "
                       "Pass svd_path at connect time."), {}
    p = _need_probe()
    ports = params.get("ports") or [f"PORT{i}" for i in range(10)]
    samples: dict[str, set[int]] = {n: set() for n in ports}
    # Keep why a port could not be read. Swallowing every SvdError meant "not
    # one PORT register resolved" came back as "no PORT's output data changed"
    # -- a message whose three suggested causes (firmware never toggles, PDR
    # not set to output, interval mismatch) all assume the registers were read
    # (§8.44). SVD.register() raises with candidates precisely so a miss can be
    # told apart from a miss-because-there-is-nothing-there.
    unresolved: dict[str, str] = {}
    for _ in range(params.get("samples", 8)):
        for n in ports:
            try:
                samples[n].add(SVD.read(p, f"{n}.PODR")["raw"])
            except SvdError as e:
                unresolved.setdefault(n, str(e))
        await asyncio.sleep(params.get("interval_ms", 300) / 1000)

    read_any = any(samples.values())
    if not read_any:
        # One reason, stated plainly -- this is not the "nothing toggled" case.
        one = next(iter(unresolved.values()), "")
        return False, (
            f"Not one of {', '.join(ports)} could be read, so nothing was "
            f"sampled and this says nothing about whether a GPIO toggles. "
            f"The SVD loaded does not name these registers: {one} "
            "Check that svd_path points at this part's SVD, and use list_sfr "
            "to see what the PORT peripherals are actually called here -- the "
            "naming differs between RA parts."
        ), {"unresolved": unresolved}

    changed = {n: sorted(v) for n, v in samples.items() if len(v) > 1}
    if changed:
        n, vals = next(iter(changed.items()))
        bits = sorted({i for i in range(16)
                       if any((v >> i) & 1 != (vals[0] >> i) & 1 for v in vals)})
        return True, (f"{n}.PODR changed; bits {bits} toggle between "
                      f"{[hex(v) for v in vals]}"), \
            {"changed": changed, "bits": bits}
    return False, (
        "No PORT's output data changed during sampling. Either the firmware "
        "never toggles a GPIO in the first place (in which case use "
        "stage_override and say so), or the pin direction was never set to "
        "output (read PORT<n>.PDR to check), or the sampling interval does not "
        "line up with the toggle period."
    ), {"sampled": {n: [hex(v) for v in sorted(s)] for n, s in samples.items()},
        # Some ports may still have been unreadable even when others were fine;
        # leaving that out makes a partial sample look like a complete one.
        **({"unresolved": unresolved} if unresolved else {})}


async def _v_bus(params):
    """Confirm the bus module is actually powered before talking about whether
    a device responds.

    In practice the commonest failure at this stage is not a missing ACK, it is
    the module sitting in module stop -- which reads every register back as all
    ones, and looks exactly like "every error flag is set".
    """
    periph = params.get("peripheral")
    if not periph:
        return False, ("A peripheral has to be named (IIC0 / SPI0, say). What "
                       "this stage targets depends on the project, and the tool "
                       "does not guess."), {}
    if not SVD.loaded:
        return False, ("Reading bus registers by name needs the SVD. "
                       "Pass svd_path at connect time."), {}
    try:
        regs = SVD.peripheral_registers(periph)
    except SvdError as e:
        # A verifier's contract is to return evidence, not to raise -- a
        # mistyped name is a definite "did not pass" plus a definite reason,
        # and should never turn into an "unexpected error".
        return False, str(e), {"peripheral": periph}
    p = _need_probe()
    r = SVD.read(p, regs[0])
    detail = {"peripheral": periph, "probe_register": r["name"],
              "value": r["value"]}
    if "warning" in r:
        return False, (
            f"{periph}'s {r['name']} reads {r['value']} (all ones), which means "
            f"the module is in module stop with no clock supplied. Enable the "
            f"peripheral in the devicetree and rebuild -- otherwise every flag "
            f"you read after this is fiction."
        ), detail
    return True, (f"{periph} is powered ({r['name']} = {r['value']}, not all "
                  "ones). Note this only proves the module is alive, not that "
                  "any device on the bus responds."), detail


async def _v_device(params):
    """Whether an external device really responds. **The caller sets the
    question; the tool only executes and compares.**

    What counts as passing here depends on the project (which chip, which ID
    register, what value to expect), and the tool should not guess -- but "does
    not guess" is not "cannot verify". `_v_bus` has had this shape all along:
    name no peripheral and it fails explicitly, saying what to name; name one
    and it goes and reads.

    `stage_override` will also get you past this stage, but **what that leaves
    behind is a sentence**: typing a sentence and actually verifying return
    identically shaped results -- precisely the shape this project keeps
    tripping over. What comes back here is evidence you can check yourself
    (what was read, what was expected, how it was read).
    """
    forms = [k for k in ("cmd", "register", "symbol", "address")
             if params.get(k) not in (None, "")]
    if len(forms) != 1:
        return False, (
            "Proving an external device responds requires naming **one** way to "
            "read it. Pick one of four: `cmd` (via the shell, e.g. "
            "`i2c read_byte i2c0 0x68 0x75`, where expect is a substring), "
            "`register` (an SVD register by name), `symbol` (a variable in the "
            "firmware -- the kind where a driver stashed the ID), `address` (a "
            "raw address, optionally with size). "
            + (f"This call gave {forms} at once, so there is no telling which "
               f"to verify." if len(forms) > 1
               else "This call gave none of them -- the tool will not pick a "
                    "register for you, because with the wrong one 'a value was "
                    "read' gets taken for 'the device responded'.")
        ), {"given": forms}

    if params.get("expect") in (None, ""):
        return False, ("Reading without comparing is not verification: `expect` "
                       "is required. cmd compares substrings, the rest compare "
                       "values (add `mask` to compare only some bits)."), \
            {"form": forms[0]}

    form = forms[0]
    try:
        if form == "cmd":
            res = json.loads((await h_send_shell({"cmd": params["cmd"]}))[0].text)
            if "error" in res:
                return False, res["error"], {"form": form, "cmd": params["cmd"]}
            text = "\n".join(res.get("lines") or [])
            want = str(params["expect"])
            detail = {"form": form, "cmd": params["cmd"],
                      "expect": want, "output": res.get("lines") or []}
            if not text:
                return False, (f"`{params['cmd']}` produced no output at all. "
                               "Confirm this command works in the shell first."), detail
            if want in text:
                return True, (f"`{params['cmd']}` output contains '{want}': "
                              f"{text.splitlines()[0][:80]}"), detail
            return False, (f"`{params['cmd']}` produced output but without "
                           f"'{want}'; what came back was: {text[:120]}"), detail

        want = _as_int(params["expect"])
        mask = _as_int(params["mask"]) if params.get("mask") is not None else None
        if form == "register":
            r = SVD.read(_need_probe(), params["register"])
            actual, src = r["raw"], f"{params['register']} = {r['value']}"
            extra = {"warning": r["warning"]} if "warning" in r else {}
        elif form == "symbol":
            res = json.loads((await h_read_var({"symbol": params["symbol"]}))[0].text)
            if "error" in res:
                return False, res["error"], {"form": form}
            v = res.get("value")
            if not isinstance(v, int):
                return False, (f"`{params['symbol']}` is not a scalar (read a "
                               f"{type(v).__name__}), so there is nothing to "
                               "compare against a number. Name a member inside "
                               "it, or use address instead."),                     {"form": form, "value": v}
            actual, src, extra = v, f"{params['symbol']} = {v}", {}
        else:
            addr = _as_int(params["address"])
            size = int(params.get("size", 4))
            actual = int.from_bytes(
                _need_probe().read_mem(addr, size, width=size if size in (1, 2, 4) else 4),
                "little")
            src, extra = f"0x{addr:08X} ({size} bytes) = 0x{actual:X}", {}
    except (SvdError, ProbeError, ElfError) as e:
        # A verifier must not raise: a mistyped name is a definite "did not
        # pass" plus a definite reason.
        return False, str(e), {"form": form}

    hit = (actual & mask) == (want & mask) if mask is not None else actual == want
    detail = {"form": form, "source": src, "actual": f"0x{actual:X}",
              "expect": f"0x{want:X}",
              "mask": f"0x{mask:X}" if mask is not None else None, **extra}
    if hit:
        return True, (f"{src}, matching the expected 0x{want:X}"
                      + (f" (comparing only the bits in mask 0x{mask:X})"
                         if mask is not None else "")), detail
    # When you can tell them apart, do not list possibilities. These three
    # readings have entirely different next steps, and folding them into one
    # paragraph makes the caller decide again -- with less information than we
    # have here.
    if actual == 0:
        tail = ("Read all zeros: most likely nothing is driving that line at "
                "all (the device is unpowered, the pins are not configured, or "
                "this address simply reads nothing).")
    elif actual in (0xFF, 0xFFFF, 0xFFFFFFFF):
        tail = ("Read all ones: on RA this usually means the module is in "
                "module stop (no clock supplied), or nobody on the bus is "
                "answering. Confirm the module is powered before talking about "
                "the device.")
    else:
        tail = ("The value is neither all zeros nor all ones, so the path is "
                "open and something really was read -- this looks more like the "
                "wrong address/register, or a device that is not the one "
                "expected.")
    return False, (
        f"{src}, but 0x{want:X} was expected"
        + (f" (mask 0x{mask:X})" if mask is not None else "")
        + ". " + tail
    ), detail


def _as_int(v) -> int:
    """A string like `0x68` has to work directly. JSON has no hexadecimal
    literals, and datasheets are written in hex throughout -- making the caller
    convert only adds one more place to get it wrong."""
    return int(v, 0) if isinstance(v, str) else int(v)


STAGE_VERIFIERS = {
    "probe": _v_probe,
    "flash": _v_flash,
    "clock": _v_clock,
    "log": _v_log,
    "shell": _v_shell,
    "gpio": _v_gpio,
    "bus": _v_bus,
    "device": _v_device,
    # app deliberately has no automatic verifier: the only generalizable shape
    # of "the application logic is correct" is "run this command, the output
    # must contain this string" -- and that is already send_shell. It has no
    # next stage to unlock either. Use stage_override and state your grounds.
}


async def h_stage_override(a):
    """Manually pass a stage.

    `available_tools()` **silently skips** a key it does not recognize
    (`BY_KEY.get` returns None and it continues). So without a guard,
    `stage_key="log_backend"` would be accepted, reported as a success, and
    unlock not a single tool -- after which the caller assumes gating is broken,
    or worse, that the tool never existed in the first place.

    Returning `unlocked` is the other half of the same thing. Overriding a stage
    that already passed adds nothing, and `available_tools` runs to two dozen
    entries; making the caller diff it to find out whether this call did
    anything is the same as not saying.
    """
    key = a["stage_key"]
    st = stages.BY_KEY.get(key)
    if st is None:
        import difflib
        near = difflib.get_close_matches(key, list(stages.BY_KEY), n=3, cutoff=0.4)
        return err(
            f"There is no stage '{key}', so this override would unlock nothing.",
            hint=("stage_key must be the stage's key -- not a tool name and not "
                  "a number."
                  + (f" The closest matches are: {', '.join(near)}." if near else "")),
            stages=[{"id": x.id, "key": x.key, "title": x.title}
                    for x in stages.STAGES])

    before = stages.available_tools(SESSION.stage, SESSION.stage_overrides)
    SESSION.stage_overrides[key] = a["reason"]
    after = stages.available_tools(SESSION.stage, SESSION.stage_overrides)
    unlocked = sorted(after - before)
    return ok(overridden=key, stage_id=st.id, title=st.title,
              reason=a["reason"], unlocked=unlocked,
              available_tools=sorted(after),
              note=(f"stage {st.id} ({st.title}) was already available, so this "
                    "override added no tools."
                    if not unlocked else None))


async def h_connect(a):
    global PROBE, ELF
    ELF = ElfInfo(a["elf_path"])
    PROBE = MockProbe() if USE_MOCK else JLinkProbe()
    try:
        return await _connect(a)
    except Exception:
        # When connect fails halfway, the global is left holding a probe that
        # was **constructed but never connected**. `_need_probe()` only checks
        # `PROBE is None`, so every later tool thinks it is still connected --
        # and worse, `status` raises straight out of `is_halted()`: the first
        # tool anyone calls when something goes wrong can no longer report
        # anything at all.
        # A failure must leave the state clean; same contract as
        # `_release_probe()`.
        _pump_stop()
        _release_probe()
        raise


async def _connect(a):
    global PROBE, ELF
    interface = a.get("interface", "SWD")
    info = PROBE.connect(a["device"], interface, a.get("probe_serial"))
    # Remember it: h_flash's reconnect reads SESSION.interface, and nothing
    # ever wrote it, so a JTAG session came back over SWD after a flash --
    # with an error out of the J-Link DLL that looks like broken wiring
    # (§8.44). Same reason SESSION.svd_path and probe_serial are stored.
    SESSION.interface = interface

    # D1: the RTT address comes from an ELF symbol; no scanning
    rtt_addr = ELF.rtt_control_block()
    PROBE.rtt_start(rtt_addr)

    if a.get("svd_path"):
        SVD.load(a["svd_path"])
    SESSION.svd_path = a.get("svd_path") or SESSION.svd_path

    # **Stage progress does not travel to another board.** `.gitignore` states
    # the principle for the same file: stage progress means "facts established
    # on this particular board, by hand -- not something you inherit."
    #
    # Three inconsistencies were already guarded (§8.37): ELF vs the firmware on
    # the board by `build_id`, ELF vs stage by dropping to 1 after a build, and
    # source vs ELF by `source_check`. This is the fourth, and it had no guard
    # at all -- connect overwrote `device` and `elf_build_id` and left `stage`
    # alone. Measured 2026-08-30: a session that had reached stage 8 on Target A
    # (Cortex-M4) was pointed at Target B (Cortex-M33) -- a different part
    # entirely -- and every tool stayed unlocked on the strength of evidence
    # gathered on the first board. Nothing said so.
    #
    # Stage 0 (probe/CPUID) is re-established by this very connect, so the drop
    # is to 1 -- the same level `build` uses, for the same reason.
    switched = None
    if SESSION.device and (SESSION.device != a["device"]
                           or SESSION.elf_build_id != ELF.build_id):
        was = SESSION.stage
        SESSION.stage = min(SESSION.stage, 1)
        # The evidence lists have to be pruned with it: leaving them makes
        # `status` report stages as verified for a board they were never
        # verified on, which is worse than the stage number alone.
        dropped_pass = [s for s in SESSION.stage_passed if s >= SESSION.stage]
        SESSION.stage_passed = [s for s in SESSION.stage_passed
                                if s < SESSION.stage]
        dropped_over = dict(SESSION.stage_overrides)
        SESSION.stage_overrides = {}
        SESSION.clear_attempts()
        switched = {
            "from_device": SESSION.device, "to_device": a["device"],
            "from_build_id": SESSION.elf_build_id, "to_build_id": ELF.build_id,
            "stage_was": was, "stage_now": SESSION.stage,
            "discarded_verified": dropped_pass,
            "discarded_overrides": dropped_over or None,
            "why": ("Stage progress is evidence about one particular board and "
                    "one particular ELF. This connect is to a different one, so "
                    "everything above stage 1 has to be established again -- "
                    "otherwise the tools stay unlocked on facts that were never "
                    "true here."),
        }

    SESSION.connected = True
    SESSION.device = a["device"]
    SESSION.probe_serial = info.get("probe_serial") or a.get("probe_serial")
    SESSION.elf_path = a["elf_path"]
    SESSION.elf_build_id = ELF.build_id
    SESSION.rtt_addr = rtt_addr

    # Detect the buffer layout from .config, so firmware whose config changed
    # does not end up read on the wrong channel
    detected = _detect_rtt_buffers(a["elf_path"])
    if detected:
        SESSION.log_buffer = detected.get("log_buffer", SESSION.log_buffer)
        SESSION.shell_buffer = detected.get("shell_buffer", SESSION.shell_buffer)

    # Arm vector catch by default. Remembering to turn it on afterwards is
    # already too late -- the firmware's fault handler clears CFSR.
    SESSION.catch_faults = a.get("catch_faults", True)
    vc = PROBE.arm_vector_catch(SESSION.catch_faults)

    # The RTT ring is not cleared by a reset, so what you read at connect time
    # is often left over from the previous firmware (measured: timestamps
    # jumping back from 01:12:58 to 00:00:25). Drain it into the ring first --
    # deliberately *not* discarded: discarding would also take out the boot
    # banner of a board that was just flashed and restarted. Put it in and
    # report how much there was, and let the caller judge.
    LOG_RING.mark_fresh()
    backlog = b""
    for _ in range(64):
        c = PROBE.rtt_read(SESSION.log_buffer, 4096)
        if not c:
            break
        backlog += c
    LOG_RING.append(backlog)
    _pump_start()

    # Ask the hardware for the quota, never hardcode it (a Cortex-M4 has only
    # 6 breakpoints, not 8)
    res = PROBE.detect_debug_resources()

    # On reconnect the breakpoints on the target are long gone; stale records
    # would make the quota arithmetic wrong
    SESSION.breakpoints = []

    single_buffer = SESSION.log_buffer == SESSION.shell_buffer
    return ok(**info, switched_target=switched,
              vector_catch=vc, debug_resources=res,
              rtt_backlog_bytes=len(backlog) or None,
              rtt_addr=f"0x{rtt_addr:08X}",
              elf_build_id=SESSION.elf_build_id,
              svd_loaded=bool(a.get("svd_path")),
              log_buffer=SESSION.log_buffer,
              shell_buffer=SESSION.shell_buffer,
              buffers_detected=bool(detected),
              note=("log and shell share one RTT buffer, so send_shell's "
                    "responses will bleed into the log. For a clean separation, "
                    "use the configuration in PROJECT_PLAN.md §2.2."
                    if single_buffer else None))


def _release_probe() -> str | None:
    """Release the probe, guaranteeing SESSION reflects that there is no
    connection any more.

    The probe's `disconnect()` does raise (USB yanked, DLL wedged). It used to
    go uncaught: the exception surfaced as an "unexpected error" while the pump
    was already stopped, `PROBE` was still set and `SESSION.connected` was still
    True -- so `status` reported "connected, pump stopped", the log stopped
    advancing, and nothing could say why. And there was **no way back**: every
    later disconnect raised the same exception in the same place, leaving only a
    process restart.

    Releasing the probe does not need the other side's consent. Report the
    failure honestly, but clean the state up unconditionally.
    """
    global PROBE
    p, PROBE = PROBE, None
    SESSION.connected = False
    if p is None:
        return None
    try:
        p.disconnect()
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}: {e}"
    return None


async def h_disconnect(a):
    _pump_stop()
    was = SESSION.connected or PROBE is not None
    e = _release_probe()
    return ok(disconnected=True, was_connected=was, probe_error=e,
              note=("The probe was released locally (you can connect again), but "
                    "whether the J-Link side really closed is unknown. If the "
                    "next connect or west flash cannot get the device, "
                    "replug the USB or restart the J-Link service."
                    if e else
                    None if was else
                    "There was no connection to begin with; this call did nothing."))


def _stage_provenance() -> dict:
    """Whether each stage was verified or let through by an override.

    `stage` is just a number; it cannot show how many of those stages were
    passed by typing a sentence. The next step differs completely: a verified
    stage can be reasoned from (its verifier returned self-verifiable
    evidence), an overridden one only means somebody claimed it -- folding them
    into one number makes "I confirmed" and "I assumed" the same thing, which is
    precisely the shape this project guards against everywhere else.

    `no_evidence` is the third case: the stage number is there with nothing
    backing it. The normal flow cannot produce it (`stage` only advances when a
    verifier passes), but session.json can be hand-edited, and we would not
    notice at load time. Listing it beats accepting it silently.
    """
    verified = sorted(set(SESSION.stage_passed))
    overridden = {k: SESSION.stage_overrides[k] for k in SESSION.stage_overrides}
    out = {"stage": SESSION.stage, "verified": verified,
           "overridden": overridden or None}
    gaps = [i for i in range(SESSION.stage) if i not in verified]
    if gaps:
        out["no_evidence"] = gaps
        out["note"] = (f"Stage(s) {gaps} left no grounds for passing -- not in "
                       "stage_passed and not an override. Most likely "
                       "session.json was edited, or stage was set directly.")
    return out


async def h_status(a):
    """The first tool anyone calls when something goes wrong -- so it must never
    fail itself.

    This used to be `p.is_halted() if p else None`. With the probe in a broken
    state (USB yanked, DLL wedged, a half-finished connect left behind) that
    raises outright, and so **the one tool that can answer "what is actually
    going on" answers with an exception**. The caller gets no stage, no pump
    state, no build_id -- it cannot even ask what is broken.

    Now the probe's failure is reported as a **field**. Same contract as
    `_release_probe()`'s `probe_error` (§8.34): reporting the situation honestly
    does not require refusing.
    """
    p = PROBE
    halted, probe_error = None, None
    if p is not None:
        try:
            halted = p.is_halted()
        except Exception as e:  # noqa: BLE001
            probe_error = f"{type(e).__name__}: {e}"
    out = {"connected": SESSION.connected, "device": SESSION.device,
           "halted": halted, "probe_error": probe_error,
           "log_ring": LOG_RING.stats(),
           "log_pump": "running" if _pump_alive() else "stopped",
           "log_pump_error": LOG_PUMP_ERROR,
           "stage": SESSION.stage, "stages": _stage_provenance(),
           "attempts": len(SESSION.attempts),
           "elf_build_id": SESSION.elf_build_id,
           "breakpoints_used": SESSION.bp_used("bp")}
    # A state file that could not be read is exactly the kind of thing status
    # exists to surface: without it, starting over at stage 0 is indistinguishable
    # from stage progress having silently vanished (§8.44).
    if SESSION.load_error:
        out["session_load_error"] = SESSION.load_error
    return ok(**out)


_PUMP_BUSY_S = 0.005     # just got data -- go straight back for more
_PUMP_IDLE_S = 0.05      # nothing there -- slow down rather than spin on J-Link bandwidth


async def _log_pump() -> None:
    """The only place that reads the log from hardware RTT.

    The up-buffer on the target is only as big as
    CONFIG_SEGGER_RTT_BUFFER_SIZE_UP (measured: 1024 bytes). With nobody
    draining it continuously, whatever the target emits between two MCP calls is
    simply overwritten -- which is also why reading inside read_log alone will
    not do.
    """
    global LOG_PUMP_ERROR
    while True:
        p = PROBE
        if p is None or not SESSION.connected or LOG_PUMP_PAUSED:
            await asyncio.sleep(_PUMP_IDLE_S)
            continue
        try:
            chunk = p.rtt_read(SESSION.log_buffer, 4096)
        except Exception as e:  # noqa: BLE001
            # Swallowing this is not an option. The pump has no caller to report
            # to, so keep the last error around for read_log / status to speak
            # -- otherwise the log just "stops all of a sudden", and that looks
            # like the firmware died.
            LOG_PUMP_ERROR = f"{type(e).__name__}: {e}"
            await asyncio.sleep(0.5)
            continue
        LOG_PUMP_ERROR = None
        if chunk:
            global LOG_LAST_DATA
            LOG_LAST_DATA = time.time()
            LOG_RING.append(chunk)
            await asyncio.sleep(_PUMP_BUSY_S)
        else:
            await asyncio.sleep(_PUMP_IDLE_S)


def _pump_alive() -> bool:
    """Whether the pump is really alive -- including whether the loop it is
    bound to still exists."""
    if LOG_PUMP is None or LOG_PUMP.done():
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return True          # outside a loop there is no way to tell; do not claim otherwise
    return LOG_PUMP.get_loop() is loop and not LOG_PUMP.get_loop().is_closed()


def _pump_start() -> None:
    """Make sure the pump is alive on **the current** event loop.

    `asyncio.create_task` binds to the loop that exists at creation time. If the
    host opens a new loop per call (tests using `asyncio.run` do exactly that,
    and other MCP hosts may too), the task created at connect time vanishes with
    the old loop -- while `Task.done()` is still False, `status` still reports
    "running", nobody is draining RTT, and the log stops at whatever batch
    arrived during connect. This kind of "looks fine" death is the hardest to
    find, so re-confirm before every use rather than only creating it at connect.
    """
    global LOG_PUMP
    if not _pump_alive():
        LOG_PUMP = asyncio.create_task(_log_pump())


def _pump_stop() -> None:
    global LOG_PUMP
    if LOG_PUMP is not None:
        LOG_PUMP.cancel()
        LOG_PUMP = None


_SILENCE_CHECK_S = 5.0     # only silence longer than this is worth spending a read to check the link


def _link_alive(p) -> tuple[bool, str]:
    """Confirm the probe-to-target path is still open, using a read that is
    guaranteed to succeed.

    Without this check, an empty read_log can only say "no new log" -- and that
    covers all four of: the target is fine but quiet, the target is halted, the
    firmware is not logging, and the link is simply dead. Reporting "no error
    messages" and reporting "no messages visible at all" are two different
    things.
    """
    try:
        v = p.read_u32(CPUID)
    except Exception as e:  # noqa: BLE001
        return False, (f"Link check failed: reading CPUID raised "
                       f"{type(e).__name__}: {e}. The probe-to-target link is "
                       "dead, so the silence does not mean the target is quiet. "
                       "Reconnect.")
    if v in (0, 0xFFFFFFFF):
        return False, (f"CPUID read back 0x{v:08X}, which is not a valid value "
                       "-- the link is dead. 'No log' here cannot be taken for a "
                       "quiet target. Reconnect.")
    return True, f"CPUID=0x{v:08X}; the probe-to-target link is healthy"


def _to_lines(raw: bytes, level_filter: str | None) -> list[str]:
    text = _strip_ansi(raw.decode(errors="replace"))
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if level_filter:
        lines = [ln for ln in lines if f"<{level_filter}>" in ln]
    return lines


async def h_read_log(a):
    _need_probe()
    max_bytes = a.get("max_bytes", 8192)
    lf = a.get("level_filter")

    # tail: look at history without moving the cursor. Whoever is monitoring
    # continuously uses this and never eats anyone else's data -- which is
    # exactly why this layer exists.
    if (n := a.get("tail")):
        lines = _to_lines(LOG_RING.peek(max_bytes), lf)[-n:]
        return ok(lines=lines, count=len(lines), consumed=False,
                  ring=LOG_RING.stats(), pump_error=LOG_PUMP_ERROR)

    cursor = a.get("cursor", "default")
    deadline = time.time() + a.get("timeout_ms", 2000) / 1000
    buf, dropped = b"", 0
    while True:
        chunk, drp = LOG_RING.take(cursor, max_bytes - len(buf))
        buf += chunk
        dropped += drp
        if len(buf) >= max_bytes or time.time() >= deadline:
            break
        # We have whole lines and there is nothing more for now -- no need to
        # sit out the rest of the timeout.
        if buf and not LOG_RING.pending(cursor):
            break
        await asyncio.sleep(0.02)

    lines = _to_lines(buf, lf)

    # When we come back empty-handed, separate "quiet" from "disconnected". One
    # extra read buys away an ambiguity that leads people to the wrong
    # conclusion.
    diagnosis = None
    if not lines and time.time() - LOG_LAST_DATA > _SILENCE_CHECK_S:
        p_ = _need_probe()
        alive, detail = _link_alive(p_)
        if alive and p_.is_halted():
            detail += ("; but the target is halted, and a stopped target of "
                       "course produces no new log.")
        # The link is fine, the target is running, and the log still does not
        # come -- there is a third case: the RTT session lost sync with the
        # control block, so the data went in but the host cannot read it out
        # (§8.35). `read_u32(CPUID)` reports "link healthy" for that case every
        # time, and the caller goes off suspecting the firmware stopped logging.
        # The control block can tell the truth itself.
        pending = p_.rtt_pending(SESSION.log_buffer)
        if alive and pending:
            detail += (f"; and the log's RTT up-buffer holds {pending} bytes "
                       "that were never read out -- the target IS logging, it is "
                       "the RTT session on the host side that is not delivering. "
                       "Reconnecting (disconnect -> connect) rebuilds it.")
        diagnosis = {"link_ok": alive, "detail": detail,
                     "rtt_pending_bytes": pending,
                     "silent_for_s": round(time.time() - LOG_LAST_DATA, 1)}

    SESSION.record(hypothesis=_hypo(a),
                   action="read_log", result=f"{len(lines)} lines",
                   state={"tail": lines[-3:]})
    return ok(lines=lines, count=len(lines), consumed=True, cursor=cursor,
              silence_diagnosis=diagnosis,
              pending_bytes=LOG_RING.pending(cursor),
              pump_error=LOG_PUMP_ERROR,
              # A cursor that fell far enough behind to lose data in the middle
              # must always be reported. A missing stretch of log that nobody
              # mentions turns "I saw no errors" into a wrong conclusion.
              dropped_bytes=dropped or None,
              dropped_warning=(
                  f"The cursor fell too far behind: {dropped} bytes in between "
                  f"were overwritten by newer data and that stretch of log is "
                  f"gone. Lower timeout_ms so reads happen more often, or raise "
                  f"the ring capacity (currently {LOG_RING.capacity} bytes)."
                  if dropped else None))


async def h_send_shell(a):
    global LOG_PUMP_PAUSED
    p = _need_probe()

    # The shell can only answer while the target executes. Halted, it sits out
    # the whole timeout and returns 0 lines -- and "no response" gets read as
    # "the shell is broken", which is entirely the wrong conclusion.
    #
    # Deliberately no auto-resume: symmetric with read_core_regs not
    # auto-halting -- changing the target's state is the caller's decision. And
    # a resume would run the target past the very point you halted to look at,
    # which may be unrecoverable.
    if p.is_halted():
        return err(
            "The target is halted, so the shell will not answer (the shell "
            "thread is not running).",
            hint="To use the shell, resume first. If you are inspecting the "
                 "state at the halt, use read_var / read_sfr / backtrace "
                 "instead -- those only give you the full picture while halted. "
                 "No auto-resume, deliberately: that would run the target past "
                 "the point you wanted to see.")

    ch = SESSION.shell_buffer
    # The pump only needs pausing when log and shell share a channel. Under two
    # buffers they are independent, and pausing would instead let this window's
    # log be overwritten on the target side.
    LOG_PUMP_PAUSED = (ch == SESSION.log_buffer)
    try:
        return await _send_shell(p, ch, a)
    finally:
        LOG_PUMP_PAUSED = False


def _is_echo(line: str, cmd: str) -> bool:
    """Whether this line is just the shell echoing the command back.

    The prompt is usually consumed during the drain phase, so the echo has a
    line to itself. But on the memory fallback (§8.35) the whole block arrives
    at once and the first line reads `rtt:~$ kernel version` -- comparing "the
    whole line equals the command" misses it, and the output gains a line of
    noise.

    Only the first line is stripped, and only when what remains after removing
    the prompt is **exactly** the command -- otherwise real output containing a
    `$` would be mistaken for an echo.
    """
    s = line.strip()
    if s == cmd.strip():
        return True
    return "$" in s and s.split("$", 1)[1].strip() == cmd.strip()


async def _send_shell(p, ch, a):

    # First drain what is left in the channel (the tail of the previous
    # command's output, the boot banner). A bare `while rtt_read()` is not
    # enough: the target may still be emitting slowly, and one empty read does
    # not mean it is empty -- measured, this shifts the whole set of responses
    # by one round (you get the previous command's output). It takes several
    # consecutive silent polls to count as drained.
    # **The drain needs its own deadline (§8.44).** Every non-empty read resets
    # `quiet`, so a channel that keeps talking -- a firmware logging in a tight
    # loop onto the shell buffer, a single-buffer configuration under load --
    # never reaches the exit condition, and `send_shell` hangs forever. Both
    # neighbouring loops are bounded; this one was not, and `timeout_ms` bounds
    # only the response read further down, so nothing above it capped this.
    # Draining is best-effort by nature: if it cannot be reached, say so in the
    # result rather than waiting for silence that is not coming.
    quiet = 0
    drain_deadline = time.time() + _SHELL_DRAIN_MAX_S
    drained = True
    # In a single-buffer configuration this channel *is* the log channel, and
    # the pump is paused for the duration -- so bytes dropped here are log
    # lines nobody will ever see again, with LOG_RING none the wiser and
    # `dropped_bytes` still reading 0 (§8.44). Feed them to the ring instead of
    # the floor. Under two buffers this is not the log channel and the pump is
    # still running, so there is nothing to keep.
    keep_for_log = (ch == SESSION.log_buffer)
    while quiet < _SHELL_QUIET_POLLS:
        if time.time() > drain_deadline:
            drained = False
            break
        chunk = p.rtt_read(ch, 1024)
        if chunk:
            if keep_for_log:
                LOG_RING.append(chunk)
            quiet = 0
        else:
            quiet += 1
        await asyncio.sleep(0.02)

    # The RTT down-buffer is tiny (Zephyr defaults to
    # CONFIG_SEGGER_RTT_BUFFER_SIZE_DOWN=16), so not fitting in one write is
    # normal. `rtt_write` reports how many bytes actually went in, and throwing
    # that return value away silently truncates the command -- measured,
    # `kernel thread list` (18 characters) was cut down to `kernel thread l`,
    # the target answered with an error nobody could parse, and the caller
    # assumed the command was misspelled.
    payload = (a["cmd"] + "\n").encode()
    sent = stalled = 0
    while sent < len(payload):
        n = p.rtt_write(ch, payload[sent:])
        if n:
            sent += n
            stalled = 0
        else:
            stalled += 1
            if stalled >= _SHELL_WRITE_STALLS:
                return err(
                    f"The command stalled after only {sent}/{len(payload)} "
                    f"bytes went out (the RTT down-buffer is jammed).",
                    hint="The target may not be reading the shell channel -- "
                         "confirm the shell thread is still alive (check "
                         "read_log for new messages, or go through "
                         "_kernel.threads). A long command makes it worse: the "
                         "down-buffer defaults to just 16 bytes, and "
                         "CONFIG_SEGGER_RTT_BUFFER_SIZE_DOWN can raise it.",
                    sent=sent, total=len(payload), cmd=a["cmd"])
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.2)
    deadline = time.time() + a.get("timeout_ms", 3000) / 1000
    buf = b""
    echoed = False
    prompt_since: float | None = None
    want = a["cmd"].strip()
    while time.time() < deadline:
        chunk = p.rtt_read(ch, 1024)
        if chunk:
            buf += chunk
            # The prompt has ANSI color codes woven through it and has to be
            # stripped before it can be recognized -- otherwise we never finish
            # early and sit out the full timeout every time
            text = _strip_ansi(buf.decode(errors="replace"))
            if not echoed and want and want in text:
                echoed = True
            at_prompt = text.rstrip().endswith("$")
            # A prompt only marks the end of the output **after we have seen our
            # own echo**.
            #
            # There is a lag between the drain phase and the target, so the
            # first thing read may be a prompt left over from the previous
            # round -- which used to end the loop immediately, leaving buf
            # holding nothing but a prompt, which becomes 0 lines once echo and
            # prompt are stripped, and the error message said "check
            # CONFIG_SHELL_BACKEND_RTT", pointing at a config problem. Measured;
            # it happened intermittently.
            if at_prompt and echoed:
                break
            if at_prompt:
                # A shell that does not echo has to be able to finish too: after
                # a prompt, wait a short while more and accept it if nothing new
                # arrives.
                prompt_since = prompt_since or time.time()
                if time.time() - prompt_since > _SHELL_ECHO_GRACE_S:
                    break
            else:
                prompt_since = None
        else:
            if prompt_since and time.time() - prompt_since > _SHELL_ECHO_GRACE_S:
                break
            await asyncio.sleep(0.05)

    text = _strip_ansi(buf.decode(errors="replace"))
    lines = [ln for ln in text.splitlines() if ln.strip()]
    # The first line is the shell echoing the command back and the last one is
    # the prompt; neither is output
    if lines and _is_echo(lines[0], a["cmd"]):
        lines = lines[1:]
    if lines and lines[-1].rstrip().endswith("$"):
        lines = lines[:-1]

    if not lines:
        # "Nothing was read" has two entirely different meanings and silence
        # cannot tell them apart: the target did not answer, or the target
        # answered and the host side did not receive it. The latter does happen
        # (§8.35) -- the response sits safely in the up-buffer while `rtt_read`
        # returns empty for 3.4 seconds straight.
        #
        # The way to tell does not go through the RTT channel: read the control
        # block's WrOff/RdOff directly. Which is exactly why it still works when
        # that channel is the thing that is broken.
        pending = p.rtt_pending(ch)
        if pending:
            return err(
                f"The target did answer -- it is the host side that did not "
                f"receive it. The shell's RTT up-buffer (index {ch}) holds "
                f"{pending} bytes that were never read out, while rtt_read kept "
                f"returning empty for the whole wait.",
                hint="Do not go changing CONFIG_SHELL_BACKEND_RTT or the buffer "
                     "index; the firmware is right. J-Link's RTT session "
                     "occasionally loses sync with the control block after a "
                     "target reset (§8.35); reconnecting "
                     "(disconnect -> connect) rebuilds it.",
                cmd=a["cmd"], pending_bytes=pending, buffer=ch)

    zero_line_note = None
    if not lines and pending is None:
        # **None is "we could not tell", not 0 (§8.44).** `rtt_pending` returns
        # None when the control block could not be read at all, and folding it
        # into the same branch as a real 0 turned "I have no idea whether the
        # target answered" into a confident empty success. That collapse is the
        # one thing the None return exists to prevent.
        zero_line_note = (
            "No output, and the shell's RTT control block could not be read "
            f"either, so whether the target answered is unknown -- an empty "
            f"result here is not evidence that it stayed silent. Check status "
            "for probe_error, and reconnect if the debug link is in a bad "
            "state; §8.35 covers the case where the answer is sitting in the "
            "up-buffer unread.")

    SESSION.record(hypothesis=_hypo(a),
                   action=f"send_shell({a['cmd']})",
                   result=f"{len(lines)} lines",
                   state={"cmd": a["cmd"], "tail": lines[-3:]})
    out = {"cmd": a["cmd"], "lines": lines, "count": len(lines), "buffer": ch}
    if zero_line_note:
        out["pending_unknown"] = True
        out["note"] = zero_line_note
    if not drained:
        # Say it rather than let it look like a clean run: an incomplete drain
        # means the leading lines may belong to whatever was already streaming.
        out["warning"] = (
            f"The channel would not go quiet within {_SHELL_DRAIN_MAX_S:.0f} s "
            "before this command was sent, so output from before it may be "
            "mixed in above. Usually the firmware is logging continuously onto "
            "the shell buffer -- check whether log and shell share one buffer "
            "(status reports both), and lower the log level or move the log to "
            "its own buffer if so.")
    return ok(**out)


# Types that are safe to write. A struct / array / union has no "single integer
# value" to speak of, and forcing one through means overwriting a chunk of
# structure with an integer -- the operation most likely to make every later
# inference wrong.
_WRITABLE_KINDS = {"base", "pointer", "enum"}


def _var_symbol(e: ElfInfo, name: str):
    """Get a variable's symbol, blocking the ones whose st_value is not an
    address.

    A thread-local variable's st_value is an offset within the TLS block.
    Measured, Zephyr's `errno` is STT_TLS with st_value = 0x4 -- which is the
    reset vector in the flash vector table. Reading it as an address hands you
    the vector table's contents as the variable's value (perfectly
    plausible-looking garbage); writing is worse: measured, it wrote the reset
    vector to 0 and the board would not boot at all.

    Really reading a TLS variable means getting the target thread's TLS pointer
    first and adding the offset, which requires knowing which thread we are in
    -- not supported today, so refuse explicitly rather than guess.
    """
    sym = e.symbol(name)
    if sym.is_tls:
        raise ElfError(
            f"'{name}' is a thread-local variable (STT_TLS, section "
            f"{sym.section}). Its st_value = 0x{sym.addr:X} is an offset within "
            "the TLS block, not an absolute address -- accessing it as one "
            "reads (or corrupts) completely unrelated memory, and measured, it "
            "destroys the flash vector table. Every thread has its own copy, so "
            "reading it requires the target thread's TLS pointer first; that is "
            "not supported today. To look at some thread's errno, find the "
            "thread with the shell's `kernel thread list` and then read its TLS "
            "block with read_mem.")
    return sym


async def h_list_threads(a):
    p, e = _need_probe(), _need_elf()
    out = thread_view.list_threads(p, e,
                                   stack_usage=a.get("stack_usage", True))

    names = [t.get("name") or t["addr"] for t in out["threads"]]
    cur = next((t.get("name") or t["addr"] for t in out["threads"]
                if t.get("is_current")), None)
    SESSION.record(hypothesis=_hypo(a),
                   action="list_threads",
                   result=f"{out['count']} threads, current={cur}",
                   state={"names": names, "current": cur,
                          "states": [t.get("state") for t in out["threads"]]})
    return ok(**out)


async def h_read_var(a):
    p, e = _need_probe(), _need_elf()
    sym = _var_symbol(e, a["symbol"])
    size = sym.size or 4
    count = max(1, int(a.get("count", 1)))

    type_note = None
    try:
        tdesc = type_db(e).describe(sym.name)
    except ElfError as ex:
        # Missing DWARF should not fail read_var outright -- the address and the
        # bytes are still useful.
        tdesc, type_note = None, str(ex)

    read_len = size
    if tdesc is None and count > 1 and size in (1, 2, 4, 8):
        read_len = size * count          # count only means anything without type info

    raw = p.read_mem(sym.addr, read_len)
    out: dict[str, Any] = {"symbol": sym.name, "addr": f"0x{sym.addr:08X}",
                           "size": size, "section": sym.section}

    if tdesc is not None:
        out["type"] = tdesc.get("name")
        if tdesc.get("underlying") and tdesc["underlying"] != tdesc.get("name"):
            out["underlying_type"] = tdesc["underlying"]
        out["type_kind"] = tdesc.get("kind")
        # read_mem has to be passed in for char* to resolve to a string (in the
        # shell command table, log source names and so on, the most important
        # field of the struct is a char*).
        out["value"] = type_db(e).decode(
            raw, tdesc, sym.addr,
            read_mem=lambda ad, ln: p.read_mem(ad, ln, width=1))
        if type_db(e).is_ambiguous(sym.name):
            out["ambiguous_type"] = (
                f"DWARF holds several different types all named '{sym.name}': "
                + ", ".join(type_db(e).variants(sym.name))
                + ". C's static variables are file-scoped, so different .c files "
                  "may share a name, while the symbol table keeps only one entry "
                  "per name -- the type used here may not be the one that really "
                  "belongs to this address, and the value may be wrong. Read the "
                  "raw bytes with read_mem to check for yourself.")
        # Say so when symtab and DWARF disagree. Both are contents of this same
        # ELF, so a mismatch means one side's assumption is wrong -- it is not
        # "close enough".
        tsize = tdesc.get("size")
        if tsize and tsize != size:
            out["size_mismatch"] = (
                f"The symbol table says {size} bytes, the DWARF type says "
                f"{tsize} bytes. Decoding used DWARF; a mismatch usually means "
                "the ELF in hand is not the one you think it is.")
        if count > 1:
            out["count_ignored"] = (
                "There is a DWARF type, so count was ignored -- the type "
                "already describes the length. To read an arbitrary range, use "
                "read_mem.")
    else:
        # Fall back to inferring from size. This is a guess, and it must be said.
        if size in (1, 2, 4, 8):
            out["value"] = decode_scalar(raw[:size], size)
        out["type"] = None
        out["type_unavailable"] = (
            (type_note or f"DWARF has no type information for the variable "
                          f"'{sym.name}'.")
            + " The value was inferred from its size and is treated as unsigned "
              "by default -- if it is really signed, a negative value shows up "
              "as a very large positive one.")

    SESSION.record(hypothesis=_hypo(a),
                   action=f"read_var({sym.name})",
                   result=str(out.get("value"))[:60],
                   # state has to carry both "what was looked at" and "what was
                   # seen": with only the value, reading two different variables
                   # that happen to hold the same number reads as "the state did
                   # not change".
                   state={"symbol": sym.name, "value": out.get("value")})

    # **Not named `hex`.** Sitting next to `value`, that name reads as "the
    # value in hexadecimal", and it is not -- it is the bytes as they lie in
    # memory, so on this little-endian target `value: 2654435761` came out as
    # `hex: "b179379e"` while the number is 0x9E3779B1. Read the wrong way it
    # is a plausible-looking wrong number, which is the failure this codebase
    # exists to prevent. Measured 2026-08-30: an agent reading the output cold
    # flagged it as surprising and had to work out the byte order itself.
    #
    # So the bytes say they are bytes, and the number gets its own hex.
    if isinstance(value := out.get("value"), int) and not isinstance(value, bool):
        out["value_hex"] = f"0x{value & ((1 << (8 * size)) - 1):0{2 * size}X}"

    # Dumping every byte of a large symbol (a stack, a buffer) floods the
    # context and carries almost no information.
    if len(raw) <= _VAR_HEX_LIMIT:
        out["raw_bytes"] = raw.hex()
    else:
        out["raw_bytes"] = raw[:_VAR_HEX_LIMIT].hex()
        out["raw_bytes_truncated"] = True
        out["hint"] = (f"raw_bytes shows only the first {_VAR_HEX_LIMIT} bytes "
                       f"of {len(raw)}, in memory order. For the rest, use "
                       f"read_mem with an explicit addr and length.")
    return ok(**out)


def _encode_for_write(value, tdesc: dict, size: int) -> bytes:
    """Turn a value into bytes according to its type, refusing anything out of
    range.

    This used to be a blanket `int(v).to_bytes(size, signed=False)`: negative
    and out-of-range values raised OverflowError and surfaced as an "unexpected
    error", while a wrong value that happened to fit was written silently. The
    range check here is not defensive programming -- it is what stops a wrong
    value from being written and looking like a success.
    """
    kind = tdesc.get("kind")
    enc = tdesc.get("encoding")

    if kind == "base" and enc == "float":
        v = float(value)
        if size == 4:
            return struct.pack("<f", v)
        if size == 8:
            return struct.pack("<d", v)
        raise ProbeError(f"Writing a {size}-byte float is not supported. Use write_mem.")

    if kind == "base" and enc == "boolean":
        return (1 if value else 0).to_bytes(size, "little")

    v = int(value)
    signed = enc in ("signed", "signed_char", "signed_fixed")
    if signed:
        lo, hi = -(1 << (size * 8 - 1)), (1 << (size * 8 - 1)) - 1
    else:
        lo, hi = 0, (1 << (size * 8)) - 1
    if not lo <= v <= hi:
        raise ProbeError(
            f"{v} is outside the range {lo}..{hi} of {tdesc.get('name')} "
            f"({size} bytes, {'signed' if signed else 'unsigned'}). "
            "Nothing was written -- truncated, it would be a wrong value that "
            "looks like a success.")

    if kind == "enum" and v not in (tdesc.get("enumerators") or {}):
        valid = ", ".join(f"{k}={n}" for k, n in
                          list((tdesc.get("enumerators") or {}).items())[:8])
        raise ProbeError(
            f"{v} is not a valid enumerator of {tdesc.get('name')}. Valid "
            f"values: {valid}. If you really mean to write an invalid one, use "
            "write_mem.")

    return v.to_bytes(size, "little", signed=signed)


async def h_write_var(a):
    p, e = _need_probe(), _need_elf()
    sym = _var_symbol(e, a["symbol"])
    size = sym.size or 4

    try:
        tdesc = type_db(e).describe(sym.name)
    except ElfError:
        tdesc = None

    note = None
    if tdesc is None:
        # With the type unknown, do the most conservative thing there is -- and
        # say plainly what was not checked.
        if size not in (1, 2, 4, 8):
            return err(f"{sym.name} is {size} bytes with no type information, so "
                       f"there is no telling how to write it.",
                       hint="Use write_mem and state the bytes explicitly.")
        v = int(a["value"])
        if not 0 <= v <= (1 << (size * 8)) - 1:
            return err(f"{v} does not fit in {size} bytes (with no type "
                       f"information, it can only be checked as unsigned).",
                       hint="If this is signed, encode it yourself with write_mem.")
        data = v.to_bytes(size, "little")
        note = "DWARF has no type for this variable, so no type check was done."
    else:
        if tdesc.get("kind") not in _WRITABLE_KINDS:
            return err(
                f"{sym.name} has type {tdesc.get('name')} "
                f"({tdesc.get('kind')}), which cannot be written with a single "
                f"integer.",
                hint="To change one member, look at the layout with read_var "
                     "first and then write that member's address with write_mem; "
                     "to overwrite the whole thing, assemble the bytes yourself.")
        size = tdesc.get("size") or size
        data = _encode_for_write(a["value"], tdesc, size)

    old_raw = p.read_mem(sym.addr, size)
    p.write_mem(sym.addr, data)
    back = p.read_mem(sym.addr, size)
    out: dict[str, Any] = {
        "symbol": sym.name, "addr": f"0x{sym.addr:08X}",
        "type": tdesc.get("name") if tdesc else None,
        "old_hex": old_raw.hex(), "wrote_hex": data.hex(),
        "readback_hex": back.hex(), "verified": back == data}
    if not out["verified"]:
        # Written but not readable back is usually read-only memory, a
        # peripheral with write conditions, or a wrong address. Reporting "it
        # was written" would build every later inference on a false premise.
        out["warning"] = (
            "The value read back differs from the one written. This may be "
            "flash / a read-only region, a peripheral register with write "
            "conditions (some bits are hardware-reserved or need unlocking "
            "first), or the wrong address.")
    if note:
        out["note"] = note
    if tdesc:
        out["value"] = type_db(e).decode(back, tdesc, sym.addr)
        if type_db(e).is_ambiguous(sym.name):
            out["ambiguous_type"] = (
                f"DWARF holds several different types all named '{sym.name}', so "
                "the range check may not have used the type that really belongs "
                "to this address.")
    return ok(**out)


async def h_read_mem(a):
    p = _need_probe()
    raw = p.read_mem(a["addr"], a["length"], a.get("width", 4))
    SESSION.record(hypothesis=_hypo(a),
                   action=f"read_mem(0x{a['addr']:08X}, {a['length']})",
                   result=raw[:8].hex(),
                   state={"addr": a["addr"], "hex": raw[:16].hex()})
    return ok(addr=f"0x{a['addr']:08X}", length=a["length"], hex=raw.hex(),
              hexdump=_hexdump(a["addr"], raw))


async def h_write_mem(a):
    # `width` was missing from the schema while ARCHITECTURE.md documented it
    # and read_mem accepted it, so every write went out at the default -- and
    # probe.write_mem falls through to memory_write8 whenever the length is
    # not a multiple of 4. That is the one access width RA peripherals do not
    # support, and J-Link performs it without complaint (§8.44).
    p = _need_probe()
    width = a.get("width", 4)
    if width not in (1, 2, 4):
        return err(f"width must be 1, 2 or 4 bytes, not {width}.",
                   hint="Use the register's own width. read_sfr reports it, "
                        "and write_sfr picks it for you.")
    p.write_mem(a["addr"], bytes(a["data"]), width=width)
    return ok(addr=f"0x{a['addr']:08X}", written=len(a["data"]), width=width)


async def h_read_sfr(a):
    d = SVD.read(_need_probe(), a["name"])
    SESSION.record(hypothesis=_hypo(a),
                   action=f"read_sfr({a['name']})",
                   result=d["value"],
                   state={"reg": d["name"], "raw": d["raw"]})
    return ok(**d)


async def h_write_sfr(a):
    return ok(**SVD.write(_need_probe(), a["name"],
                          a.get("value"), a.get("fields")))


async def h_list_sfr(a):
    regs = SVD.peripheral_registers(a["peripheral"])
    return ok(peripheral=a["peripheral"], count=len(regs), registers=regs)


async def h_read_core_regs(a):
    from .probe import CORE_REGS
    regs = _need_probe().read_core_regs()
    out = {k: f"0x{v:08X}" for k, v in regs.items()}
    missing = [r for r in CORE_REGS if r not in regs]
    if missing:
        # Unreadable is unreadable; do not stand in a 0 for it
        out["unavailable"] = missing
    SESSION.record(hypothesis=_hypo(a), action="read_core_regs",
                   result=f"PC={out.get('PC')}",
                   state={"pc": out.get("PC"), "sp": out.get("SP")})
    return ok(**out)


def _fault_location(frames: list[dict], trust_exception: bool = True) -> str | None:
    """The level that actually faulted.

    Frame 0 is the exception handler's entry point (Zephyr's `z_arm_*_fault`,
    written in assembly) and means nothing to the user. What really faulted is
    the first level past the exception boundary.

    `trust_exception=False` is for MSTKERR: stacking failed at that very moment,
    so the PC in the exception frame is garbage. Return None then -- reporting
    an address computed from bad data is worse than reporting nothing.

    MSTKERR ends two ways, and neither may report a location:

      (a) the exception frame is readable and the PC inside it is garbage
      (b) the exception frame is **unreadable at all**, and the unwinder stops
          at frame 0

    The old guard only caught the case where the exception frame existed, so (b)
    fell through to `frames[0]` -- that is, `z_arm_bus_fault`, the assembly
    entry of the exception handler. That address is always "right" and always
    meaningless, and the caller takes it for the fault site. Measured, a stack
    overflow landing on an unreadable PSP goes down exactly this path. When we
    cannot cross the exception boundary we know less, not more.
    """
    if not trust_exception:
        return None
    exc = next((x for x in frames if x.get("via") == "exception"), None)
    f = exc or (frames[0] if frames else None)
    if not f:
        return None
    where = f.get("function") or f["pc"]
    if f.get("file"):
        return f"{where} @ {f['file']}:{f['line']}"
    return where


def _backtrace(p, max_frames: int = 32, cfsr: int | None = None) -> dict:
    """Shared by backtrace and decode_fault. Assumes the caller already
    confirmed the halt.

    `cfsr` is passed only by decode_fault, and only because one of the frame
    checks cannot be judged without it: an INVSTATE fault *is* "the Thumb bit
    was clear", so its exception frame legitimately carries T=0. A plain
    backtrace has no fault to reason about and passes None, which makes that
    one check report itself as not applicable rather than silently pass.
    """
    di = debug_info(_need_elf())
    return di.unwind(p.read_core_regs(), p.read_u32, max_frames, cfsr=cfsr)


async def h_backtrace(a):
    p = _need_probe()
    if not p.is_halted():
        # Same reason as read_core_regs: the core registers are unreadable
        # while running, and there is deliberately no auto-halt -- that would
        # change the target's timing.
        #
        # Naming a thread needs the halt just as much, for a different but
        # equally hard reason: with the target running, the scheduler may switch
        # that thread in at any moment, and `callee_saved` and its stack change
        # halfway through the read -- what comes out is a mixture of two
        # moments, and a mixed-up call chain looks perfectly normal.
        return err("The CPU is running, so the call stack cannot be obtained.",
                   hint="Call halt first, and resume when you are done looking.")

    want = a.get("thread")
    max_frames = a.get("max_frames", 32)
    if not want:
        out = _backtrace(p, max_frames)
        SESSION.record(hypothesis=_hypo(a), action="backtrace",
                       result=f"{out['frame_count']} frames",
                       state={"frames": [f["pc"] for f in out["frames"]]})
        return ok(**out)

    e = _need_elf()
    node = thread_view.find_thread(p, e, want)
    info = thread_view.thread_info(p, e, node)

    # For the thread currently running, `callee_saved` holds the stale values
    # from **the last time it was switched out**. Decoding those gives a
    # syntactically complete, out-of-date call chain -- with no symptom at all.
    # The live registers are its actual state.
    if info.get("is_current"):
        out = _backtrace(p, max_frames)
        out["thread"] = info
        out["note"] = (
            f"'{info.get('name') or want}' is the thread that was running at the "
            "halt, so this walked the live core registers rather than "
            "callee_saved -- the latter holds stale values from the last time it "
            "was switched out.")
    else:
        regs, warns = thread_view.thread_registers(p, e, node)
        di = debug_info(e)
        out = di.unwind(regs, p.read_u32, max_frames)
        out["thread"] = info
        out["from"] = "callee_saved"
        if warns:
            out["warnings"] = warns

    SESSION.record(hypothesis=_hypo(a),
                   action=f"backtrace(thread={want})",
                   result=f"{out['frame_count']} frames",
                   state={"thread": info.get("name"),
                          "frames": [f["pc"] for f in out["frames"]]})
    return ok(**out)


async def h_decode_fault(a):
    p = _need_probe()
    out = decode_fault(p)
    out["vector_catch_armed"] = p.vector_catch_armed()
    out["halted"] = p.is_halted()
    # CFSR alone can say which kind of fault, never which line. While halted,
    # attach the location and the call stack as well -- only together do the two
    # amount to an actionable diagnosis.
    if out["halted"]:
        try:
            bt = _backtrace(p, a.get("max_frames", 16),
                            cfsr=int(out["cfsr"], 16))
            out["backtrace"] = bt["frames"]
            out["backtrace_stopped"] = bt["stopped_reason"]
            # A backtrace's line numbers are stated about a particular version
            # of the source. We only take the frames here, so this judgement has
            # to be carried across by hand -- and the fault site is exactly
            # where people most often come looking having edited but not rebuilt.
            out["source_check"] = bt.get("source_check")
            # MSTKERR means the hardware "failed while stacking the exception
            # frame" -- the R0..PC set on the stack is broken. Every level past
            # the exception boundary is untrustworthy. A stack overflow is
            # precisely this case: say nothing and what you see is a
            # syntactically correct, entirely wrong call chain.
            # STKOF is Armv8-M's word for the same thing (SP crossed
            # MSPLIM/PSPLIM). Recognize only MSTKERR and a stack overflow on an
            # M33 sails past the guard, with fault_location reporting an address
            # computed from the broken exception frame -- measured, 0xAAAAAAAA:
            # it looks like an address and points nowhere.
            stacking_failed = any(b.get("name") in ("MSTKERR", "STKOF")
                                  for b in out.get("active_bits", []))
            # **Ask the frame, not only the bit.** The bit says stacking hit a
            # limit; it does not say whether what is on the stack came from
            # the hardware. Measured on one part, one firmware, the same
            # CFSR: one overflow left a frame that unwound 16 correct levels,
            # another left bytes that could not be walked at all.
            # **Every boundary, not only the first (§8.44).** `unwind()`
            # appends one entry per exception boundary crossed, and a second
            # crossing is reachable -- a fault inside a handler, or a nested
            # exception. Reading only [0] meant an impossible frame further up
            # produced no warning at all while the frames past it were printed
            # as though they were sound.
            checks = bt.get("frame_checks") or []
            check = checks[0] if checks else None
            out["frame_check"] = check
            if len(checks) > 1:
                out["frame_checks"] = checks
            bad = [c for c in checks if c["impossible"]]
            impossible = bool(bad)
            check = bad[0] if bad else check
            out["fault_location"] = _fault_location(
                bt["frames"],
                trust_exception=not (stacking_failed or impossible))

            if impossible:
                # Suppressed on evidence rather than on a bit -- and this
                # branch fires even when the CFSR flagged nothing, because a
                # frame the hardware cannot have written yields an address
                # whatever the cause was. Measured: an Armv7-M MSTKERR scene
                # whose frame held no fill at all (stale live data, a RAM
                # address in the xPSR slot) was turned by the unwinder into
                # `tcp_recv @ tcp.c:541` -- a real function, a real file, a
                # real line, entirely invented.
                why = "; ".join(f["detail"] for f in check["failed"])
                out["backtrace_warning"] = (
                    f"The exception frame read at {check['frame_at']} cannot "
                    f"have been written by exception entry: {why} So the level "
                    f"marked via=exception, and every level after it, are "
                    f"untrustworthy: they describe a machine state that never "
                    f"existed -- even where they "
                    f"resolve to a real function and line. fault_location is "
                    f"withheld for that reason. What to look at here is the "
                    f"kind of fault and MMFAR, not the call chain.")
            elif stacking_failed:
                which = "STKOF" if any(
                    b.get("name") == "STKOF"
                    for b in out.get("active_bits", [])) else "MSTKERR"
                when = ("SP crossed MSPLIM/PSPLIM and the hardware stopped it "
                        "before stacking"
                        if which == "STKOF" else
                        "the hardware failed at the very moment it stacked the "
                        "exception frame")
                # The frame passed every invariant, and that is **not** a pass.
                # Saying so is the point: with CONFIG_INIT_STACKS off, what an
                # overflow runs into is stale data, and stale data left by an
                # earlier genuine frame satisfies all of these while describing
                # a different moment entirely. The checks can rule a frame out;
                # they cannot rule one in.
                extra = ("" if check is None else
                         " The frame that was read satisfies every "
                         "architectural invariant, which rules out the obvious "
                         "kinds of garbage but does not make it genuine -- "
                         "stale data from an earlier real exception passes the "
                         "same checks. See frame_check.")
                out["backtrace_warning"] = (
                    f"CFSR has {which}: {when}, so the R0..PC set on the stack "
                    "may not be what the hardware wrote. The level marked "
                    "via=exception and every level after it are untrustworthy "
                    "-- this is exactly what a stack overflow looks like. What "
                    "to look at here is the kind of fault and MMFAR, not the "
                    f"call chain.{extra}")
        except (ElfError, ProbeError) as e:
            # A failed backtrace should not take fault decoding down with it --
            # the CFSR part is still valid; just say plainly what is missing.
            out["backtrace_error"] = str(e)

    SESSION.record(hypothesis=_hypo(a), action="decode_fault",
                   result=out["cfsr"],
                   state={"cfsr": out["cfsr"], "loc": out.get("fault_location")})

    if out["cfsr"] == "0x00000000" and not out["vector_catch_armed"]:
        out["hint"] = ("CFSR is 0 and vector catch is not armed. If the log shows "
                       "a fault really did happen, then the firmware's handler "
                       "already cleared CFSR (write-1-to-clear). Reconnect with "
                       "catch_faults=true and reproduce it again.")
    return ok(**out)


def _pc_or_unavailable(p) -> str | None:
    """The PC as a string, or None when it could not be read.

    `read_core_regs().get("PC", 0)` fabricated 0x00000000 out of a partial
    read -- an address that looks entirely plausible and is the reset vector
    on RA, so nothing about it says "this is a placeholder" (§8.44).
    h_read_core_regs already gets this right, reporting unreadable registers
    as `unavailable`; these two did not. Unreadable is unreadable.
    """
    try:
        pc = p.read_core_regs().get("PC")
    except Exception:                                          # noqa: BLE001
        return None
    return None if pc is None else f"0x{pc:08X}"


async def h_halt(a):
    p = _need_probe()
    p.halt()                       # raises ProbeError if it did not stop; never fakes success
    return ok(halted=p.is_halted(),
              pc=_pc_or_unavailable(p),
              note="Peripherals keep running while halted, so a watchdog or a "
                   "comms link may time out. (On this board, measured, the "
                   "WDT/IWDT are instead frozen by the debug connection -- see "
                   "§8.14.)")


async def h_resume(a):
    p = _need_probe()
    p.resume()
    return ok(halted=p.is_halted())


async def h_step(a):
    p = _need_probe()
    p.step()
    return ok(pc=_pc_or_unavailable(p))


async def h_reset(a):
    p = _need_probe()
    halt_after = a.get("halt_after", True)
    p.reset(halt_after)
    # A reset clears DEMCR's vector catch bits. Without re-arming, the single
    # most common move -- "reset and reproduce it" -- is the very thing that
    # makes the fault uncatchable.
    rearmed = None
    if SESSION.catch_faults:
        rearmed = p.arm_vector_catch(True)
    # **Ask the target, do not echo the argument (§8.44).** `halted=halt_after`
    # reported what was requested, so a reset that did not achieve it read as
    # success -- the §8.19/§8.20 shape, and the one place the project's own
    # "after 'done', confirm the state really changed" rule was not applied.
    actual = p.is_halted()
    out = {"reset": True, "requested_halt": halt_after, "halted": actual,
           "vector_catch": rearmed}
    if actual != halt_after:
        out["warning"] = (
            f"reset(halt_after={str(halt_after).lower()}) was asked for, but "
            f"the core is {'halted' if actual else 'running'} afterwards. "
            + ("Something stopped it again immediately -- a breakpoint or "
               "watchpoint at the reset vector, or vector catch on a fault "
               "that happens during startup. Use bp_list to see what is "
               "armed, and decode_fault if you expect a fault."
               if actual else
               "The core did not stop. It may be held in reset by hardware, "
               "or the debug connection may have been lost -- check status "
               "and reconnect if probe_error is set."))
    return ok(**out)


def _resolve_addr(location: str) -> int:
    if location.startswith("0x"):
        return int(location, 16)
    addr = _need_elf().address(location)
    # Bit 0 of a function symbol is the Thumb flag, not part of the address.
    # Handing it straight to a breakpoint sets it at an odd address.
    return addr & ~1


async def h_bp_set(a):
    p = _need_probe()
    if SESSION.bp_used("bp") >= p.max_breakpoints:
        return err(f"The breakpoint quota is exhausted ({p.max_breakpoints} total).",
                   hint="Free one with bp_clear first. The hardware resource is "
                        "finite, so choices have to be made.",
                   current=[b.location for b in SESSION.breakpoints])
    addr = _resolve_addr(a["location"])
    handle = p.bp_set(addr)
    bp = Breakpoint(id=SESSION.alloc_bp_id(), location=a["location"],
                    addr=addr, kind="bp", handle=handle)
    SESSION.breakpoints.append(bp)
    return ok(id=bp.id, handle=handle, addr=f"0x{addr:08X}",
              remaining_slots=p.max_breakpoints - SESSION.bp_used("bp"))


async def h_bp_clear(a):
    p = _need_probe()
    bid = a.get("id")
    victims = [b for b in SESSION.breakpoints
               if bid is None or b.id == bid]
    if bid is not None and not victims:
        return err(f"There is no breakpoint with id={bid}.",
                   hint="Use bp_list to see which ones exist.",
                   current=[b.id for b in SESSION.breakpoints])

    # The breakpoint on the target really has to be cleared -- deleting the
    # record from the list is not enough, or the quota looks freed while the CPU
    # still stops in the same place.
    failed = []
    cleared = []
    for b in victims:
        try:
            (p.wp_clear if b.kind == "wp" else p.bp_clear)(b.handle)
            cleared.append(b)
        except Exception as e:  # noqa: BLE001
            failed.append(f"{b.id}({b.location}): {e}")

    # **Only drop the ones that really went (§8.44).** Removing the record for a
    # failed clear throws away `handle`, which is the only way to try again --
    # and it makes the quota below count a slot as free while the CPU still
    # stops at that address, which is the same "the record says done, the
    # hardware disagrees" shape this function's own comment warns about.
    gone = {b.id for b in cleared}
    SESSION.breakpoints = [b for b in SESSION.breakpoints if b.id not in gone]

    out = {"cleared": [b.id for b in cleared],
           "remaining_slots": p.max_breakpoints - SESSION.bp_used("bp"),
           "remaining_wp_slots": p.max_watchpoints - SESSION.bp_used("wp")}
    if failed:
        out["probe_errors"] = failed
        out["still_set"] = [b.id for b in victims if b.id not in gone]
        out["warning"] = (
            "Those are still armed on the target and still count against the "
            "quota -- the CPU will keep stopping there. The records were kept "
            "so bp_clear can be retried; if the probe is in a bad state, "
            "status reports probe_error and a reset or reconnect usually "
            "clears it.")
    return ok(**out)


async def h_bp_list(a):
    p = _need_probe()
    return ok(breakpoints=[{"id": b.id, "location": b.location,
                            "addr": f"0x{b.addr:08X}", "kind": b.kind}
                           for b in SESSION.breakpoints],
              used=SESSION.bp_used("bp"), total=p.max_breakpoints)


async def h_wp_set(a):
    p = _need_probe()
    if not p.is_halted():
        # J-Link only programs the DWT at the instant of `go`. Set while
        # running, you get a handle and a success report while DWT_FUNCTION
        # stays 0 -- the watchpoint never bites, with no symptom whatsoever.
        # Confirmed on hardware.
        return err("The CPU is running, so a watchpoint set now will not take effect.",
                   hint="Halt first, then set it; watching begins as soon as you "
                        "resume. (J-Link programs the DWT at the instant of the "
                        "resume, so setting one while running fails silently.)")
    if SESSION.bp_used("wp") >= p.max_watchpoints:
        return err(f"The watchpoint quota is exhausted ({p.max_watchpoints} total).",
                   hint="Watchpoints are a scarcer resource than breakpoints; "
                        "free one first.")
    addr = _need_elf().address(a["symbol"])
    handle = p.wp_set(addr, a.get("access", "w"))
    bp = Breakpoint(id=SESSION.alloc_bp_id(), location=a["symbol"],
                    addr=addr, kind="wp", handle=handle)
    SESSION.breakpoints.append(bp)
    return ok(id=bp.id, handle=handle, addr=f"0x{addr:08X}",
              access=a.get("access", "w"),
              remaining_slots=p.max_watchpoints - SESSION.bp_used("wp"))


# --- Build layer ---

_BUILD_TIMEOUT = 900.0    # a first build with pristine measures around 5 minutes
_FLASH_TIMEOUT = 180.0


def _resolve_build_dir(a) -> Path:
    """Explicit > what this session built > inferred from the ELF > cwd/build.

    **Inferring from the ELF is not a convenience.** Without it, a session that
    connected but never built falls back to `cwd/build` -- and under a
    freestanding layout (app in Documents, workspace in C:/zephyr) that path
    cannot exist, so the default use of `read_kconfig` **always fails**, even
    though connect was handed `elf_path` at the time and the information was
    there all along.

    Zephyr's artifact is always `<build_dir>/zephyr/zephyr.elf`, so two levels
    up is the build_dir. Infer only when it really has that shape -- guessing
    the wrong directory makes `read_kconfig` return another firmware's config,
    which is far worse than not finding the file.
    """
    if a.get("build_dir"):
        return Path(a["build_dir"]).resolve()
    if SESSION.build_dir:
        return Path(SESSION.build_dir).resolve()
    if SESSION.elf_path:
        elf = Path(SESSION.elf_path)
        if elf.parent.name == "zephyr":
            return elf.parent.parent.resolve()
    return Path("build").resolve()


def _invalidate_after_build(reason: str) -> dict:
    """Roll the stage back to "needs flashing".

    This is not caution, it is correctness: with a new ELF and an unchanged
    board, every subsequent read_var takes the new symbol addresses to the old
    memory layout -- a value comes back, the value is wrong, and nothing raises.
    flash is still available after the rollback to stage 1, and once flashed,
    stage_verify(1) rebuilds the facts stage by stage.
    """
    before = SESSION.stage
    SESSION.stage = min(SESSION.stage, 1)
    SESSION.stage_passed = [s for s in SESSION.stage_passed if s < 1]
    # **Overrides have to go as well (§8.44).** `available_tools()` unions in
    # every override's unlocks whatever the stage is, so leaving them behind
    # kept read_var/read_mem/list_threads visible while the stage said 1 --
    # the new ELF's symbol table read against firmware that has not been
    # flashed, which is the exact §8.20 failure this rollback exists to stop.
    # `_connect` already drops them on a device or build_id switch for the
    # same reason; a rebuild invalidates a claim about the old build just as
    # thoroughly.
    dropped = sorted(SESSION.stage_overrides)
    SESSION.stage_overrides = {}
    out = {"stage_was": before, "stage_now": SESSION.stage, "reason": reason}
    if dropped:
        out["overrides_dropped"] = dropped
        out["overrides_note"] = (
            "Those were claims about the previous build. State them again "
            "with stage_override if they still hold for this one.")
    return out


async def h_build(a):
    global ELF
    app = Path(a["app_path"]).resolve()
    if not (app / "CMakeLists.txt").exists():
        return err(f"{app} has no CMakeLists.txt, so it is not a Zephyr "
                   f"application directory.",
                   hint="app_path must point at the application itself (the one "
                        "with CMakeLists.txt and prj.conf).")

    bd = _resolve_build_dir(a)
    # build_dir comes before app: a freestanding app usually sits outside the
    # workspace, while the build directory is almost always inside it.
    top = building.west_topdir(bd, app)
    if top is None:
        return err("No west workspace (.west/ directory) found.",
                   tried=[str(bd), str(app), os.environ.get("ZEPHYR_BASE"),
                          str(Path.cwd())],
                   hint="Point build_dir at a build directory inside the "
                        "workspace, or set the ZEPHYR_BASE environment variable; "
                        "if the workspace was never created, run west init / "
                        "west update first.")

    args = ["build", "-b", a["board"], "-d", str(bd)]
    if a.get("pristine"):
        args += ["-p", "always"]
    args.append(str(app))

    rc, out = await building.run_west(
        args, top, float(a.get("timeout_s", _BUILD_TIMEOUT)))

    if rc != 0:
        return err(
            f"build failed (west returned {rc}).",
            errors=building.extract_errors(out),
            output_tail=building.tail(out),
            hint="Fix the topmost error first. If the same error keeps coming "
                 "back, the config most likely never took effect -- confirm the "
                 "CONFIG really got selected with read_kconfig, or that the "
                 "node's status is okay with read_devicetree, instead of editing "
                 "the source over and over.")

    SESSION.build_dir = str(bd)
    elf_path = bd / "zephyr" / "zephyr.elf"
    old_id = SESSION.elf_build_id
    reloaded = False
    if elf_path.exists():
        # A changed ELF has to be reloaded. Keeping the old ElfInfo means
        # reading the new firmware through the old symbol table -- wrong, with
        # no symptom.
        ELF = ElfInfo(str(elf_path))
        SESSION.elf_path = str(elf_path)
        SESSION.elf_build_id = ELF.build_id
        reloaded = True

    return ok(built=True, board=a["board"], app_path=str(app),
              build_dir=str(bd), pristine=bool(a.get("pristine")),
              footprint=building.extract_footprint(out),
              elf_path=str(elf_path) if reloaded else None,
              elf_build_id=SESSION.elf_build_id,
              elf_changed=reloaded and old_id != SESSION.elf_build_id,
              staging=_invalidate_after_build(
                  "the build produced a new ELF, so the on-board firmware is stale"),
              next_step="flash, then stage_verify(1) to compare what is on the "
                        "board against the ELF.")


async def h_flash(a):
    """west flash, handling the probe's hold on the device automatically at both
    ends.

    While pylink has the J-Link open, west flash cannot get the device -- and
    the error message comes from the J-Link DLL and looks like broken hardware.
    So this disconnects first, flashes, and reconnects with the same parameters
    (vector catch and SVD included), rather than asking the caller to remember
    any of it.
    """
    bd = _resolve_build_dir(a)
    if not (bd / "zephyr" / "zephyr.elf").exists():
        return err(f"There are no build artifacts in {bd}.", hint="Run build first.")

    top = building.west_topdir(bd)
    if top is None:
        return err("No west workspace (.west/ directory) found.",
                   tried=[str(bd), os.environ.get("ZEPHYR_BASE"), str(Path.cwd())],
                   hint="Point build_dir at a build directory inside the "
                        "workspace, or set the ZEPHYR_BASE environment variable.")

    was_connected = SESSION.connected and PROBE is not None
    release_error = _release_probe() if was_connected else None

    args = ["flash", "-d", str(bd), "--runner", a.get("runner", "jlink")]
    # The serial number must be passed to west. Our own path (pylink) refuses
    # when several probes are attached, but west is a separate process making
    # its own probe choice -- without the serial, the J-Link DLL picks for
    # itself again, and **this path writes**: pick wrong and the firmware goes
    # into another board.
    # A number is read by the jlink runner as a serial (-SelectEmuBySN).
    if SESSION.probe_serial:
        args += ["--dev-id", str(SESSION.probe_serial)]
    rc, out = await building.run_west(
        args, top, float(a.get("timeout_s", _FLASH_TIMEOUT)))

    reconnect: dict[str, Any] = {"was_connected": was_connected}
    if release_error:
        # Flash anyway -- the probe's software connection was released, so west
        # will most likely still get the device. But this has to be said out
        # loud: when it cannot get the device, the J-Link error message looks
        # like a hardware fault, while the real cause is right here.
        reconnect["release_error"] = release_error
    if was_connected and SESSION.device and SESSION.elf_path:
        try:
            await h_connect({"device": SESSION.device,
                             "elf_path": SESSION.elf_path,
                             "svd_path": SESSION.svd_path,
                             "interface": SESSION.interface,
                             "probe_serial": SESSION.probe_serial,
                             "catch_faults": SESSION.catch_faults})
            reconnect["reconnected"] = True
        except (ProbeError, ElfError, SvdError) as e:
            # The flash result still gets reported -- "flashed but could not
            # reconnect" and "the flash failed" are two entirely different
            # things and must never be conflated.
            reconnect["reconnected"] = False
            reconnect["error"] = str(e)

    if rc != 0:
        return err(
            f"flash failed (west returned {rc}).",
            errors=building.extract_errors(out),
            output_tail=building.tail(out),
            probe=reconnect,
            hint="Common causes: another program is holding the probe (RTT "
                 "Viewer / e2studio / Ozone), the board has no power, or the "
                 "runner is wrong. Make sure exactly one program is using the "
                 "J-Link.")

    # west returning 0 does not mean the CPU actually started. Measured, west
    # flash printed "Could not start CPU core. (ErrorCode: -1)" and still
    # returned rc=0 with the board sitting halted -- after which stage 3 says
    # "RTT delivered nothing at all, check CONFIG_LOG_BACKEND_RTT" and points at
    # a config problem. Say it plainly right here.
    out_lc = out.lower()
    complained = [ln.strip() for ln in out.splitlines()
                  if "could not start cpu" in ln.lower()
                  or "could not transfer jtag" in ln.lower()]
    # Check whenever we still hold the probe. If we could not reconnect,
    # running stays None -- that means "unknown", not "not running", and the two
    # must not be mixed.
    running = None
    if PROBE is not None:
        try:
            running = not PROBE.is_halted()
        except (ProbeError, Exception):     # noqa: B014
            running = None

    res: dict[str, Any] = {
        "flashed": True, "runner": a.get("runner", "jlink"),
        "build_dir": str(bd), "probe": reconnect,
        "output_tail": building.tail(out, 8),
        "next_step": "stage_verify(1) -- it compares the actual contents of the "
                     "on-board flash against the ELF, which is the only way to "
                     "prove what went in is the ELF you are holding.",
    }
    if running is not None:
        res["target_running"] = running
    if running is False or complained:
        res["warning"] = (
            "west reported success, but the target is **not executing**"
            + (f" (the flash output contained: {complained[0]})" if complained else "")
            + ". In this state every verification from stage 3 on will fail, and "
              "the message will say RTT has no data -- pointing at a config "
              "problem when the real cause is a CPU that never started. Run "
              "reset(halt_after=false) before continuing.")
    return ok(**res)


async def h_read_devicetree(a):
    bd = _resolve_build_dir(a)
    dts = bd / "zephyr" / "zephyr.dts"
    nodes = building.parse_dts(dts)
    target = a.get("node_path")
    hits = building.query_dts(nodes, target)
    if target and not hits:
        return err(f"The devicetree has no '{target}'.",
                   hint="You can look up by node path (/soc/iic0@40053000), by "
                        "label (iic0), or by part of a compatible "
                        "(renesas,ra-iic); with no argument it lists the "
                        "top-level nodes.",
                   total_nodes=len(nodes))
    # `zephyr.dts` is itself a build artifact: if a source file was edited but
    # not rebuilt, what comes back here is the tree **from before** the edit --
    # node contents and line numbers both stale, and no symptom.
    #
    # The question is asked about *this artifact*, not about the nodes this
    # query hit. Using the hit nodes would give the same zephyr.dts different
    # verdicts depending on the query, while `fresh` is an unscoped, active
    # guarantee -- which is a failure that looks like success.
    src, why = building.dts_inputs(bd)
    check = (source_freshness(dts, src) if src else
             {"verdict": "unknown", "checked": 0,
              "unchecked": [{"file": str(bd / "zephyr" / "zephyr.dts.d"),
                             "reason": why}]})
    return ok(query=target, total_nodes=len(nodes), matches=len(hits),
              nodes=hits, source_check=check,
              note="A status of disabled means Zephyr will not initialize it, so "
                   "the corresponding SFRs are most likely in module stop and "
                   "read back as all ones. Enabling it means editing the overlay "
                   "and rebuilding."
              if any(n["status"] != "okay" for n in hits) else None)


async def h_read_kconfig(a):
    cfg = _resolve_build_dir(a) / "zephyr" / ".config"
    if not cfg.exists():
        return err(f"{cfg} not found.",
                   hint="Run build first, or name the location with build_dir.")
    pat = a["pattern"].upper()
    hits: dict[str, str] = {}
    not_set: list[str] = []
    every: list[str] = []
    # `.config` is always UTF-8. Without an explicit encoding Windows reads it
    # as cp950, and a Kconfig string value can be anything -- a single comment
    # is enough to turn the whole query into a UnicodeDecodeError.
    for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line.startswith("CONFIG_"):
            k, _, v = line.partition("=")
        elif line.startswith("# CONFIG_") and line.endswith(" is not set"):
            # This line used to be skipped as a comment, and the consequence was
            # that "present but explicitly off" and "no such option at all"
            # returned the identical empty result. Measured, Target A's
            # `.config` has 878 lines of this shape -- asking for
            # `LOG_BACKEND_RTT_MODE_OVERWRITE` gave count=0, while the right
            # answer is "it is there, and its value is n".
            k, v = line[2:-len(" is not set")], "n"
        else:
            continue
        every.append(k)
        if pat in k.upper():
            hits[k] = v
            if v == "n":
                not_set.append(k)
    if not hits:
        return err(
            f"No CONFIG in `.config` contains '{a['pattern']}'.",
            hint="There are two possibilities and their next steps are entirely "
                 "different: a typo (compare against the candidates below); or "
                 "the option's dependencies are unmet, so it **does not appear "
                 "in this .config at all** -- for the latter, go to Kconfig and "
                 "find what it `depends on`; adding it straight to prj.conf does "
                 "nothing (it is silently ignored).",
            near=_kconfig_near(pat, every) or None,
            total=len(every), build_dir=str(cfg.parent.parent))
    return ok(pattern=a["pattern"], matches=hits, count=len(hits),
              not_set=not_set or None,
              note=(f"{len(not_set)} of these are `# ... is not set`, shown with "
                    f"the value n."
                    if not_set else None))


def _kconfig_near(pat: str, names: list[str]) -> list[str]:
    """Offer candidates. Fuzzy-matching the whole name is useless for a keyword
    query (the pattern is usually only a fragment), so try substring matching on
    the longest fragment first and fall back to difflib only when that finds
    nothing."""
    toks = sorted((t for t in pat.replace("CONFIG_", "").split("_") if len(t) >= 3),
                  key=len, reverse=True)
    for t in toks:
        hit = [n for n in names if t in n.upper()]
        if hit:
            return sorted(hit)[:8]
    import difflib
    return difflib.get_close_matches(
        pat if pat.startswith("CONFIG_") else "CONFIG_" + pat, names, n=5, cutoff=0.75)


def _hexdump(base: int, data: bytes, width: int = 16) -> str:
    out = []
    for i in range(0, len(data), width):
        chunk = data[i:i + width]
        hexs = " ".join(f"{b:02X}" for b in chunk)
        ascii_ = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        out.append(f"{base + i:08X}  {hexs:<{width * 3}} |{ascii_}|")
    return "\n".join(out)


HANDLERS = {
    "stage_status": h_stage_status, "stage_verify": h_stage_verify,
    "stage_override": h_stage_override,
    "connect": h_connect, "disconnect": h_disconnect, "status": h_status,
    "read_log": h_read_log, "send_shell": h_send_shell,
    "read_var": h_read_var, "write_var": h_write_var,
    "list_threads": h_list_threads,
    "read_mem": h_read_mem, "write_mem": h_write_mem,
    "read_sfr": h_read_sfr, "write_sfr": h_write_sfr, "list_sfr": h_list_sfr,
    "read_core_regs": h_read_core_regs, "decode_fault": h_decode_fault,
    "backtrace": h_backtrace,
    "halt": h_halt, "resume": h_resume, "step": h_step, "reset": h_reset,
    "bp_set": h_bp_set, "bp_clear": h_bp_clear, "bp_list": h_bp_list,
    "wp_set": h_wp_set,
    "build": h_build, "flash": h_flash,
    "read_devicetree": h_read_devicetree, "read_kconfig": h_read_kconfig,
}


async def _run() -> None:
    async with stdio_server() as (r, w):
        # `tools_changed=True` declares `tools.listChanged` in capabilities.
        # Without that declaration the client has every reason never to ask
        # tools/list a second time -- and this server's entire design (D3's
        # dynamic gating) rests on it asking again.
        await app.run(r, w, app.create_initialization_options(
            notification_options=NotificationOptions(tools_changed=True)))


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
