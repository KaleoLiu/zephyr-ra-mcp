# zephyr-ra-mcp architecture

Let an AI drive Zephyr firmware on a Renesas RA directly over MCP: read logs, read/write variables and SFRs, set breakpoints, control execution.

---

## 1. Goals and non-goals

### Goals

| # | Goal | How it is accepted |
|---|---|---|
| G1 | The AI gets at least as much information as a human with a debugger | Can read core regs, arbitrary memory, named SFRs, any symbol |
| G2 | The build -> flash -> observe -> modify loop needs no human in it | One full round with 0 manual operations |
| G3 | Ordering is enforced by the tools, not by prompt text | Until stage N passes, stage N+1's tools do not appear in the tool list |
| G4 | When stuck it stops and reports instead of circling forever | N rounds with no progress -> emit a diagnostic report unprompted |

### Non-goals (explicitly not done)

- No physical-layer problems (wiring, power, pull-ups) -- we only say "the signal points at hardware"
- No automatic patch application -- we only produce a diff for a human to review
- No non-RA platforms (the architecture leaves room, the first version does not do it)

---

## 2. Layering

```
┌─────────────────────────────────────────────────────────┐
│  MCP Client (Claude)                                    │
└────────────────┬────────────────────────────────────────┘
                 │ MCP protocol (stdio)
┌────────────────▼────────────────────────────────────────┐
│  server.py        tool registration / dispatch / gating │
├─────────────────────────────────────────────────────────┤
│  stages.py        bring-up stage state machine          │
│  session.py       connection state / attempt history    │
├─────────────┬─────────────┬─────────────┬───────────────┤
│ probe.py    │  elf.py     │  svd.py     │  build.py     │
│ J-Link      │ symbols     │ SFR defs    │ west wrapper  │
│ (pylink)    │ (pyelftools)│ (cmsis-svd) │               │
└─────────────┴─────────────┴─────────────┴───────────────┘
                 │
         ┌───────▼────────┐
         │ Target board   │
         │ (J-Link OB)    │
         └────────────────┘
```

### What each module owns

| Module | Responsibility | Key dependency |
|---|---|---|
| `probe.py` | J-Link connection, RTT, memory, registers, breakpoints | `pylink-square` + the J-Link DLL |
| `elf.py` | symbol -> address/type, locating `_SEGGER_RTT`, line-number mapping | `pyelftools` |
| `svd.py` | SFR name -> address, bitfield decoding | `cmsis-svd` / Renesas SVD |
| `build.py` | `west build` / `west flash`, parsing build output | subprocess |
| `session.py` | connection handle, stage progress, attempt history | -- |
| `stages.py` | bring-up ordering and the gating decision | -- |
| `server.py` | MCP tool definitions, argument validation, error translation | the `mcp` SDK |

---

## 3. Core design decisions

### D1 -- The RTT control block address comes from the ELF, not from a scan

`pylink.rtt_start()`'s auto-detection is unreliable on some Cortex-M parts (you have to set a search range first).

We have `zephyr.elf`, so look the symbol up directly:

```python
addr = elf.symbol_address("_SEGGER_RTT")
jlink.rtt_start(addr)
```

Deterministic -- no retries, no guessing. This is the structural advantage of holding the build output, over what an RTT Viewer can do.

Knowing where the control block lives brought one benefit we did not expect: **when J-Link's RTT channel breaks, we can still read that data.** Measured (§8.35): after a target reset the DLL's RTT session occasionally stops delivering entirely, while `pBuffer[RdOff:WrOff]` is sitting perfectly intact in the target's RAM -- an ordinary memory access brings it back. `JLinkProbe.rtt_read` therefore has a fallback, and it only engages when we can prove the DLL is stuck (consecutive empty reads past a threshold, and the control block says there is data).

**This does not mean switching to memory unconditionally.** That would be re-implementing all of RTT ourselves, which is a different design decision; the current position is "the DLL is the primary path, bypass it only when we can prove it is broken".

### D2 -- SFRs are accessed by name, never by raw address

An AI writing `0x40053000` is easy to get wrong and impossible to self-check. Instead:

```
read_sfr("IIC0.ICSR2")  →  { value: 0x08, fields: { NACKF: 1, RDRF: 0, ... } }
```

The address and the bitfields come from the SVD, and **the decode is a table lookup, not an inference**. That is what makes the AI's output machine-verifiable.

### D3 -- Stages are enforced through tool availability, not through prompt text

`list_tools()` returns dynamically based on `session.stage`. Before the GPIO stage passes, the I2C-related tools do not exist in the tool list.

An AI cannot skip what it cannot see.

**This decision has two halves, and doing only the first half is the same as doing nothing (§8.30).** The first half is "answer according to the current stage when asked"; the second is "say so when the list changes" -- after initialize, the client asks `tools/list` exactly once, and without a notification it is holding stage 0's 8 tools forever. So `_run()` must declare `tools.listChanged`, and `call_tool` must call `send_tool_list_changed()` whenever the visible set changes. Measured with it declared `false`: every computation on the server side was correct, and the 17 unlocked tools did not exist at all as far as the client was concerned.

### D4 -- All state is concentrated in a single Session

MCP calls are stateless between each other. The connection handle, the stage, and the attempt history all hang off `Session` and are persisted to `.zephyr-ra-mcp/session.json`, so a dropped connection can be resumed.

### D5 -- The stop-loss mechanism is built in

`Session.attempts` records each round's "hypothesis -> action -> result". When it detects a repeated hypothesis, or N consecutive rounds with no state change, tools such as `read_log` attach a `stuck_warning` to their return and suggest escalating to a human.

---

## 4. Tool interface definitions

### 4.1 Connection layer

| Tool | Arguments | Returns |
|---|---|---|
| `connect` | `device`, `elf_path`, `probe_serial?`, `interface=SWD` | `{connected, core, rtt_addr, elf_build_id}` |
| `disconnect` | -- | `{ok}` |
| `status` | -- | `{connected, halted, stage, pc, attempts}` |

### 4.2 Observation layer

| Tool | Arguments | Returns |
|---|---|---|
| `read_log` | `timeout_ms=2000`, `max_bytes=8192`, `level_filter?` | `{lines[], truncated, stuck_warning?}` |
| `send_shell` | `cmd`, `timeout_ms=3000` | `{response, ok}` |
| `read_var` | `symbol`, `count=1` | `{symbol, addr, type, value}` |
| `write_var` | `symbol`, `value` | `{ok, old, new}` |
| `read_mem` | `addr`, `length`, `width=4` | `{addr, data[], hexdump}` |
| `write_mem` | `addr`, `data[]`, `width=4` | `{ok}` |

### 4.3 Register layer

| Tool | Arguments | Returns |
|---|---|---|
| `read_sfr` | `name` (e.g. `IIC0.ICSR2`) | `{value, fields{}, description}` |
| `write_sfr` | `name`, `value` \| `fields{}` | `{ok, old, new}` |
| `list_sfr` | `peripheral` | `{registers[]}` |
| `read_core_regs` | -- | `{r0..r12, sp, lr, pc, xpsr, msp, psp, control}` |
| `decode_fault` | -- | `{fault_type, cfsr_fields, faulting_addr, likely_cause}` |

`decode_fault` is a pure table-driven rule engine; no LLM involved.

### 4.4 Execution-control layer

| Tool | Arguments | Returns |
|---|---|---|
| `halt` / `resume` / `step` | -- | `{halted, pc, function, file_line}` |
| `reset` | `halt_after=true` | `{ok}` |
| `bp_set` | `location` (symbol \| file:line \| addr) | `{id, addr, remaining_slots}` |
| `bp_clear` | `id?` (omit to clear all) | `{ok, cleared}` |
| `bp_list` | -- | `{breakpoints[], used, total}` |
| `wp_set` | `symbol`, `access` (r/w/rw) | `{id, remaining_slots}` |

**Resource limits must be visible**: `remaining_slots` comes back every time, so the AI knows it has to make trade-offs. The quota is not tabulated per part -- it is read from `FP_CTRL` / `DWT_CTRL` at `connect` time, because it genuinely differs between chips: measured 6 BP / 4 WP on Target A against the customary 8, and 8 BP / 4 WP on Target C. A hardcoded 8 would have handed out a seventh breakpoint that the hardware never armed.

### 4.5 Build layer

| Tool | Arguments | Returns |
|---|---|---|
| `build` | `board`, `app_path`, `overlay?`, `pristine=false` | `{ok, errors[], warnings[], elf_path}` |
| `flash` | `runner=jlink` | `{ok}` |
| `read_devicetree` | `node_path?` | `{node, status, reg, pinctrl}` |
| `read_kconfig` | `pattern` | `{matches{}}` |

### 4.6 Flow layer

| Tool | Arguments | Returns |
|---|---|---|
| `stage_status` | -- | `{current, passed[], next, available_tools[]}` |
| `stage_verify` | `stage_id` | `{passed, evidence, next_stage}` |
| `stage_override` | `stage_id`, `reason` | `{ok}` -- for manual release |

---

## 5. Bring-up stage definitions

Every stage should have as close to a single possible failure cause as we can get -- that is the precondition for the loop converging.

| # | Stage | Verification action | Passing condition | Tools unlocked |
|---|---|---|---|---|
| 0 | `probe` | Connect to J-Link, read CPUID | CPUID matches the expected core | connection layer |
| 1 | `flash` | build + flash blinky | flash succeeded and PC is near `main` | build layer |
| 2 | `clock` | Read the SystemCoreClock variable | value matches the devicetree setting | -- |
| 3 | `log` | RTT receives the boot message | `*** Booting Zephyr` received | full observation layer |
| 4 | `shell` | `kernel version` gets a response | response is non-empty | `send_shell` |
| 5 | `gpio` | blinky LED state changes | reading the PORT register shows a toggle | GPIO tools |
| 6 | `bus` | I2C/SPI bus scan | at least one device ACKs | full register layer |
| 7 | `device` | Read a WHO_AM_I-style ID register | value matches the datasheet | execution-control layer |
| 8 | `app` | Application logic | user-defined | everything |

Stages 0-4 are a fixed sequence; 5 onward is configured per project profile.

---

## 6. State model

```python
Session = {
  "connected": bool,
  "device": str,
  "elf_path": str,
  "elf_build_id": str,        # detect a new build, so we never use stale symbols
  "rtt_addr": int,
  "stage": int,
  "stage_passed": [int],
  "attempts": [
    {
      "ts": iso8601,
      "hypothesis": str,       # the hypothesis the AI declared
      "action": str,
      "result": str,
      "state_hash": str        # used to detect "nothing changed at all"
    }
  ],
  "breakpoints": [...],
}
```

Persistence location: `<project>/.zephyr-ra-mcp/session.json`

**`elf_build_id` matters**: symbol addresses move after a rebuild, and if the session's ELF and the firmware on the board disagree, every value read is garbage. Compare it after every `connect` and every `flash`.

---

## 7. Stuck detection

```
stuck (any one holds):
  A. 3 consecutive attempts share the same state_hash
  B. the same hypothesis appears >= 2 times
  C. attempts within one stage > 8
```

Once triggered, tools append this to their return:

```json
{
  "stuck_warning": {
    "reason": "same_hypothesis_repeated",
    "tried": ["...", "..."],
    "suggestion": "The signal points at the hardware layer. Suggest probing the SCL/SDA waveforms with a scope to confirm the pull-ups."
  }
}
```

It does not force an abort, but it makes "time to change direction" explicit.

---

## 8. Error-handling principles

| Situation | Behaviour |
|---|---|
| J-Link not connected | Report it plainly, do not retry |
| RTT block not found | Report that the ELF has no `_SEGGER_RTT` -> point at needing `CONFIG_USE_SEGGER_RTT` |
| symbol does not exist | Return the 3 closest candidates (so the AI does not guess names over and over) |
| SFR name does not exist | Same as above, list every register in that peripheral |
| BP budget exhausted | Return the in-use list explicitly, require freeing one first |
| RTT called while the target is halted | Auto-resume or report an explicit error (configuration decides) |

**Principle: every error carries "what you can do next", never just a failure.**

---

## 9. Implementation order

```
Phase A  probe.py connection + read_log      ← seeing a Zephyr log counts as success
Phase B  elf.py + read_var / read_mem
Phase C  svd.py + read_sfr / decode_fault
Phase D  execution control (halt/bp/wp)
Phase E  stages.py gating + stuck detection
Phase F  build.py closed loop
```

Phase A is enough to demo. Everything up to E can be developed and tested with a mock probe, with no hardware.

---

## 10. Open questions

To be decided during implementation; no answer is assumed at this stage:

1. How strict each stage's `passed` criterion should be (scanning the device counts as passing vs. only reading the correct ID counts)
2. The actual stuck thresholds (3 / 2 / 8 are the initial guesses and need calibrating against real runs)
3. SVD source: whether the coverage of the files Renesas publishes is sufficient, and how to fill the gaps when it is not
4. RTT behaviour while halted: auto-resume or error out
