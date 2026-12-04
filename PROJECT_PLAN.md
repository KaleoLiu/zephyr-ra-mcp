# zephyr-ra-mcp project plan

> **Handover document** -- this is a self-contained spec; it can be acted on without any other conversation context.
> Use it together with `ARCHITECTURE.md` in the repo root and the code skeleton under `src/zephyr_ra_mcp/` (`server.py` / `probe.py` / `elf.py` / `svd.py` / `session.py` / `stages.py`).

---

## 0. One-sentence definition

Build an MCP server that lets an AI drive Zephyr firmware on Renesas RA directly: read the RTT log, issue shell commands, read and write variables and peripheral registers, set breakpoints, control execution -- so that the **build -> flash -> observe -> modify** debug loop needs no human in the middle.

**The core claim:** Zephyr already ships a complete debug infrastructure (RTT, shell, coredump, GDB, thread analysis), but those interfaces are made for humans to operate. This project translates them into tools an AI can call. **The capability does not change; the operator does.**

---

## 1. Verified environment (measured, not assumed)

Everything below has been verified on real hardware and can be used directly as a known condition.

### 1.1 Hardware

**No product name appears in this document.** Measurements are attributed to
**Target A** (Cortex-M4, with FPU), **Target B** and **Target C** (both Cortex-M33).
What a number has to carry is the class of part it came from, and whether two
numbers came from the *same* part -- not which board to buy. Attribution itself
is not optional: an unattributed measurement reads as a default, and a plausible
number from the wrong chip passing for the wrong reason is the failure this
project keeps guarding against.

| Item | Target A | Target B | Target C |
|---|---|---|---|
| Core | Cortex-M4 (FPU) | Cortex-M33 | Cortex-M33 |
| CPUID | `0x410FC241` | `0x410FD214` | `0x410FD214` |
| Hardware breakpoints | **6** (not the customary 8) | 8 | 8 |
| Hardware watchpoints | 4 | 4 | 4 |
| SystemCoreClock | 120 MHz | 100 MHz | 200 MHz |
| Debugger | on-board J-Link OB, J-Link software 9.64 | same | same |

Every one of those was **read off the part at `connect` time**, never tabulated
in the server: the quotas come from `FP_CTRL` / `DWT_CTRL`, the core from
`CPUID`, the clock from the symbol. The table is a record of what was measured,
not something any code consults. Note that Target B and Target C report the
**same** `CPUID` and are still different parts -- the core identifies the core
and nothing else, which is why every other row had to be measured separately.

Two naming traps that cost time and are not part-specific:

- **The Zephyr board name is not the board's printed name.** A trailing letter
  on the silkscreen is often absent from the board name `west build -b` takes,
  and the error (`No board named '...' found`) names the string you passed, not
  the one that exists.
- **The board qualifier is not the MCU part number either** -- it carries the
  package and temperature-grade suffix.

### 1.2 Software environment (Windows)

| Item | Path / version |
|---|---|
| Zephyr workspace | `C:\zephyr` |
| Zephyr version | 4.4.99 (`v4.4.0-12406-g93db4e5dfc8a`) |
| Python venv | `C:\zephyr\.venv` (Python 3.12.10) |
| Zephyr SDK | 1.0.1 |
| Toolchain | `arm-zephyr-eabi-gcc 14.3.0` |
| Application project | a freestanding app outside the workspace, on purpose (see the `west_topdir()` row in §8) |
| Build output | `C:\zephyr\build` |
| ELF | `C:\zephyr\build\zephyr\zephyr.elf` |
| west | 1.5.0 |
| pylink-square | 1.7.0 (installed in the venv) |
| pyelftools | 0.33 (installed in the venv) |

### 1.3 Key measured values

```
_SEGGER_RTT symbol address = 0x1ffe0410  (section: B / BSS)
```

How it was obtained:

```powershell
& "<zephyr-sdk>\gnu\arm-zephyr-eabi\bin\arm-zephyr-eabi-nm.exe" `
  C:\zephyr\build\zephyr\zephyr.elf | Select-String "_SEGGER_RTT"
```

### 1.4 Technical path already proven to work

The Python below has been measured printing Zephyr log successfully:

```python
import pylink, time
jl = pylink.JLink()
jl.open()
jl.set_tif(pylink.enums.JLinkInterfaces.SWD)
jl.connect('<device>')
jl.rtt_start(0x1ffe0410)      # address given explicitly, no reliance on auto-detection
time.sleep(0.5)
for _ in range(20):
    d = jl.rtt_read(0, 1024)
    if d:
        print(bytes(d).decode(errors='replace'), end='')
    time.sleep(0.2)
jl.close()
```

This proves the most central technical assumption of the project holds (see §3, decision D1).

### 1.5 Verified Zephyr shell output

What `kernel thread list` actually returns (usable as a sample for parser development):

```
Scheduler: 1 since last call
Threads:
*0x1ffe0cb0 shell_rtt
  options: 0x2, priority: 14 timeout: 0
  state: queued, entry: 0x3929
  stack size 2048, unused 1056, usage 992 / 2048 (48 %)
 0x1ffe0760 logging
  options: 0x2, priority: 14 timeout: 0
  state: pending, entry: 0x16a5
  stack size 768, unused 552, usage 216 / 768 (28 %)
 0x1ffe1018 idle
  options: 0x3, priority: 15 timeout: 0
  state: , entry: 0xc075
  stack size 320, unused 256, usage 64 / 320 (20 %)
 0x1ffe1128 main
  options: 0x3, priority: 0 timeout: 0
  state: sleeping, entry: 0x6d05
  stack size 1024, unused 680, usage 344 / 1024 (33 %)
```

**Diagnostic value:** `usage %` tells you a stack overflow is coming; `state: pending` is a deadlock clue; the `entry` address can be looked up against ELF symbols to recover the function name.

---

## 2. Two firmware configuration files (important)

RTT Viewer and MCP need different things from the buffers, so two `prj.conf` files have to be maintained.

### 2.1 Interactive use (driving J-Link RTT Viewer by hand)

RTT Viewer **only reads up buffer 0 and only writes down buffer 0**. The "Terminal 0/1/2" on screen are virtual channels inside buffer 0, **not** RTT buffer indices. So log and shell must share buffer 0, with `CONFIG_SHELL_LOG_BACKEND` routing the log into the shell channel.

```conf
CONFIG_GPIO=y
CONFIG_USE_SEGGER_RTT=y
CONFIG_LOG=y
CONFIG_LOG_BACKEND_RTT=n
CONFIG_LOG_BACKEND_UART=n
CONFIG_SHELL=y
CONFIG_SHELL_BACKEND_SERIAL=n
CONFIG_SHELL_BACKEND_RTT=y
CONFIG_SHELL_BACKEND_RTT_BUFFER=0
CONFIG_SHELL_LOG_BACKEND=y

CONFIG_THREAD_MONITOR=y
CONFIG_THREAD_NAME=y
CONFIG_THREAD_STACK_INFO=y
CONFIG_THREAD_RUNTIME_STATS=y
CONFIG_INIT_STACKS=y
CONFIG_THREAD_ANALYZER=y
CONFIG_THREAD_ANALYZER_USE_PRINTK=y
CONFIG_THREAD_ANALYZER_AUTO=n
CONFIG_HW_STACK_PROTECTION=y
```

### 2.2 MCP use (dual buffer, read by a program)

pylink can read and write any buffer index, so log and shell are separated and parsing gets far simpler. **This is the target configuration for MCP.**

```conf
CONFIG_GPIO=y
CONFIG_USE_SEGGER_RTT=y
CONFIG_LOG=y
CONFIG_LOG_BACKEND_RTT=y
CONFIG_LOG_BACKEND_RTT_BUFFER=0
CONFIG_LOG_BACKEND_UART=n
CONFIG_SHELL=y
CONFIG_SHELL_BACKEND_SERIAL=n
CONFIG_SHELL_BACKEND_RTT=y
CONFIG_SHELL_BACKEND_RTT_BUFFER=1
CONFIG_SEGGER_RTT_MAX_NUM_UP_BUFFERS=3
CONFIG_SEGGER_RTT_MAX_NUM_DOWN_BUFFERS=3
CONFIG_SHELL_LOG_BACKEND=n

CONFIG_THREAD_MONITOR=y
CONFIG_THREAD_NAME=y
CONFIG_THREAD_STACK_INFO=y
CONFIG_THREAD_RUNTIME_STATS=y
CONFIG_INIT_STACKS=y
CONFIG_THREAD_ANALYZER=y
CONFIG_THREAD_ANALYZER_USE_PRINTK=y
CONFIG_ARM_MPU=y
CONFIG_HW_STACK_PROTECTION=y
CONFIG_DEBUG_COREDUMP=y
CONFIG_DEBUG_COREDUMP_BACKEND_LOGGING=y
CONFIG_DEBUG_COREDUMP_MEMORY_DUMP_THREADS=y
```

**Buffer mapping:** `read_log` reads up buffer 0; `send_shell` writes down buffer 1 and reads up buffer 1.

**`CONFIG_SHELL_LOG_BACKEND=n` must be written out.** With `SHELL && LOG` it defaults to `y`, and the log gets poured into the shell channel (buffer 1) **as well**. Split into two buffers but leave this on, and what `send_shell` reads back is still log mixed with command responses -- the split buys nothing. This one is exactly reversed in the single-buffer version (§2.1 needs it `=y`).

**`CONFIG_ARM_MPU=y` is a prerequisite for `HW_STACK_PROTECTION`.** Writing only `HW_STACK_PROTECTION=y` gets silently downgraded to `n` by Kconfig (`ARCH_HAS_STACK_PROTECTION` depends on the MPU), and the build passes with a single warning line. Measured: only after adding `ARM_MPU=y` are both of them `y`.

Both points are verified on hardware: buffer 0 carries clean log only, buffer 1 sent `kernel version` and got back `Zephyr version 4.4.99`, with no interference between them.

---

## 3. Architecture decisions

### D1 -- the RTT control block address comes from the ELF, no scanning

The auto-detection in `pylink.rtt_start()` is unreliable on some Cortex-M parts (the RTT search range has not been set first). This project holds `zephyr.elf`, so it looks up the `_SEGGER_RTT` symbol directly.

Deterministic -- no retries, no guessing. This is a structural advantage over RTT Viewer.

When the symbol is not found it means **the firmware has not enabled RTT** (not that the address is wrong), and the error message must say exactly that: add `CONFIG_USE_SEGGER_RTT=y`.

### D2 -- SFRs are accessed by name, not by raw address

An AI producing `0x40053000` is error-prone and cannot verify itself. Instead:

```
read_sfr("IIC0.ICSR2") → { value: 0x08, fields: { NACKF: 1, RDRF: 0, ... } }
```

Addresses and bitfield definitions come from the SVD; decoding is a table lookup, not inference, so the output can be machine-verified.

### D3 -- stage order is enforced by tool availability, not by prompt

`list_tools()` returns dynamically based on `session.stage`. Before the GPIO stage passes, the I2C-related tools **do not exist in the tool list**.

**An AI cannot skip what it cannot see.** Asking an AI in the prompt to respect an order is not reliable.

### D4 -- all state is centralised in a Session singleton and persisted

There is no state between MCP calls. The connection handle, stage progress, attempt history and breakpoint list all hang off Session, persisted to `<project>/.zephyr-ra-mcp/session.json`, so a dropped connection can be resumed.

`elf_build_id` must be tracked: symbol addresses move after a rebuild, and if the ELF in the session disagrees with the firmware on the board, **every value read is garbage**. Compare after every `connect` and every `flash`.

### D5 -- stuck detection is built in

An AI that is stuck does not turn on its own; it keeps circling inside the same frame. That is an engineering design problem, not a capability problem.

`Session.attempts` records "hypothesis -> action -> result -> state hash" for each round. Trigger conditions (any one of them):

- **A.** the same `state_hash` 3 times in a row
- **B.** the same hypothesis appears >= 2 times
- **C.** more than 8 attempts within a single stage

Once triggered, tool returns carry a `stuck_warning` suggesting a turn towards physical-layer measurement. It does not force a stop; it only makes "time to turn" explicit.

### D6 -- decode_fault is a pure rule engine

The mapping from Cortex-M CFSR bits to causes is deterministic; no LLM involved. Decide by rule first, then feed the conclusion to the LLM for contextual reasoning.

### D7 -- the log is pumped into a ring by a single pump, and consumers each hold a cursor

RTT's up-buffer is read-once-and-gone. If every `read_log` read from hardware on its own, then with two consumers alive at the same time (continuous watching + on-demand query) whoever reads first takes it, and the other side **gets no error at all, the data is simply gone**.

So the background pump is made the only place that reads log from hardware, into a `LogRing`; consumers read with their own named cursors, and `tail` does not move a cursor at all.

It also solves a problem that was otherwise unsolvable: the target-side up-buffer is only 1024 bytes (measured), so whatever comes out between two MCP calls was always going to be overwritten. Only a pump that keeps draining loses nothing.

When a lagging cursor gets overwritten in the ring, the **dropped bytes must be reported**. Silently skipping a stretch of log turns "I saw no error message" into a wrong conclusion -- the same principle as D6, report evidence, do not assert.

### D8 -- backtrace really unwinds with CFI, it does not scan the stack

Stack scanning (looking on the stack for values that "look like a return address") produces a call chain that is syntactically correct and fabricated. The CFI in `.debug_frame` is a fact produced by the compiler; follow it and there is nothing to guess. When it cannot go further, say where it stopped instead of supplying an answer that merely looks plausible.

The Cortex-M exception boundary has to be handled separately: when LR is EXC_RETURN (`0xFFFFFFxx`), the interrupted context sits in the hardware-stacked exception frame, outside what the CFI describes. **A fault scene is always this case** (vector catch stops at the handler entry), and without handling it the backtrace only stops at `z_arm_*_fault` -- while the layer below is exactly what the user wants to see.

On `MSTKERR` the exception frame is itself broken (hardware stacking failed at that very moment); `fault_location` then returns `None` with a warning -- reporting an address computed from bad data is worse than reporting nothing.

### D9 -- a variable's address comes from symtab, its type from DWARF

Each side gives what it is good at; this is not a compromise. Measured: in this ELF the DWARF entries for `SystemCoreClock` / `_kernel` are **all** `DW_AT_declaration` (extern declarations, no `DW_AT_location`), but a declaration still carries `DW_AT_type`. So ask the symbol table for the address (reliable to begin with) and DWARF for the type (a declaration is enough).

Without a type, `decode_scalar` can only guess from size, and defaults to unsigned -- a -1 in an `int` reads back as 4294967295. That is not insufficient precision, it is a wrong value.

Anything not understood is marked `unsupported` with the reason. Returning a result whose type looks right and whose value is wrong is far worse than returning "I do not understand this".

---

## 4. Layered architecture

```
┌─────────────────────────────────────────────┐
│  MCP Client (Claude / Cursor / ...)         │
└────────────────┬────────────────────────────┘
                 │ MCP protocol (stdio)
┌────────────────▼────────────────────────────┐
│  server.py        tool dispatch / gating    │
├─────────────────────────────────────────────┤
│  stages.py        bring-up stage machine    │
│  session.py       link state / attempts     │
├──────────┬──────────┬──────────┬────────────┤
│ probe.py │  elf.py  │  svd.py  │  build.py  │
│ J-Link   │ symbol   │ SFR defs │ west wrap  │
│ (pylink) │(pyelftools)│(cmsis-svd)│          │
└──────────┴──────────┴──────────┴────────────┘
                 │
         ┌───────▼────────┐
         │ Target board   │
         │ (J-Link OB)    │
         └────────────────┘
```

`probe.py` must provide a `Probe` abstract interface, with two implementations: `JLinkProbe` (real) and `MockProbe` (for development without hardware). The server depends only on the abstraction.

---

## 5. Tool specs (31 in total)

### 5.1 Flow layer (available in every stage)

| Tool | Params | Returns |
|---|---|---|
| `stage_status` | -- | `{current, passed[], next, available_tools[]}` |
| `stage_verify` | `stage_id` | `{passed, evidence, next_stage}` |
| `stage_override` | `stage_key, reason` | `{ok}` |
| `status` | -- | `{connected, halted, stage, attempts, elf_build_id}` |

### 5.2 Connection layer (unlocked at stage 0)

| Tool | Params | Returns |
|---|---|---|
| `connect` | `device, elf_path, probe_serial?, interface=SWD, svd_path?` | `{connected, core, rtt_addr, elf_build_id}` |
| `disconnect` | -- | `{ok}` |
| `read_core_regs` | -- | `{R0..R12, SP, LR, PC, XPSR, MSP, PSP, CONTROL}` |
| `reset` | `halt_after=true` | `{ok}` |

### 5.3 Build layer (stage 1)

| Tool | Params | Returns |
|---|---|---|
| `build` | `board, app_path, overlay?, pristine=false` | `{ok, errors[], warnings[], elf_path}` |
| `flash` | `runner=jlink` | `{ok}` |
| `read_devicetree` | `node_path?` | `{node, status, reg, pinctrl}` |
| `read_kconfig` | `pattern` | `{matches{}}` |

### 5.4 Observation layer (stages 2-4)

| Tool | Params | Returns |
|---|---|---|
| `read_var` | `symbol, count=1` | `{symbol, addr, type, value}` |
| `list_threads` | `stack_usage=true` | `{threads[], count, current}` |
| `backtrace` | `max_frames=32, thread?` | `{frames[], stopped_reason, thread?, from?}` |
| `read_mem` | `addr, length, width=4` | `{addr, hex, hexdump}` |
| `read_log` | `timeout_ms=2000, max_bytes=8192, level_filter?` | `{lines[], count, stuck_warning?}` |
| `send_shell` | `cmd, timeout_ms=3000` | `{response, ok}` |

### 5.5 Register layer (stages 5-6)

| Tool | Params | Returns |
|---|---|---|
| `read_sfr` | `name` (e.g. `IIC0.ICSR2`) | `{value, fields{}, description}` |
| `write_sfr` | `name, value \| fields{}` | `{ok, old, new}` |
| `list_sfr` | `peripheral` | `{registers[]}` |
| `decode_fault` | -- | `{fault_type, active_bits[], faulting_addr, likely_cause}` |

### 5.6 Execution control layer (stages 6-7)

| Tool | Params | Returns |
|---|---|---|
| `halt` / `resume` / `step` | -- | `{halted, pc, function, file_line}` |
| `bp_set` | `location` (symbol \| file:line \| 0x address) | `{id, addr, remaining_slots}` |
| `bp_clear` | `id?` (omitted clears all) | `{ok, cleared, remaining_slots}` |
| `bp_list` | -- | `{breakpoints[], used, total}` |
| `wp_set` | `symbol, access` (r/w/rw) | `{id, remaining_slots}` |
| `write_var` | `symbol, value` | `{ok, old, new}` |
| `write_mem` | `addr, data[]` | `{ok}` |

**Resource limits must be visible:** every return carries `remaining_slots`. Target A has 6 BP / 4 WP. When the budget runs out, return the in-use list and demand a release first.

---

## 6. Bring-up stage definitions

The failure cause of each stage should approach being unique -- that is the precondition for the debug loop to converge.

The verifiers are implemented in `STAGE_VERIFIERS` in `server.py`. **Every verifier returns self-verifiable evidence, not true/false**; on failure it names the single most likely cause.

| # | key | Actual verifier | Measured evidence | Unlocks |
|---|---|---|---|---|
| 0 | `probe` | CPUID maps to a known Cortex-M core | `CPUID=0x410fc241 → Cortex-M4` | connection layer |
| 1 | `flash` | **the first 256 bytes of on-board flash match the ELF's loadable segments byte for byte** | `256 bytes @ 0x00000000 match` | build layer |
| 2 | `clock` | `SystemCoreClock` == `CONFIG_SYS_CLOCK_HW_CYCLES_PER_SEC` | `120,000,000 Hz, matches Kconfig` | `read_var`, `read_mem` |
| 3 | `log` | **log timestamps advance within the observation window** (max > min, liveness, no reboot needed) | `0.000s → 57.023s` | `read_log` |
| 4 | `shell` | the `kernel version` response contains `Zephyr version` | `Zephyr version 4.4.99` | `send_shell` |
| 5 | `gpio` | consecutive samples show a bit change in some `PORT<n>.PODR` | `PORT4.PODR bit [3] toggling between 0x0/0x8` | register layer |
| 6 | `bus` | the specified peripheral's registers are not all ones (the module has power) | requires `params.peripheral` | `halt`/`resume`/`decode_fault` |
| 7 | `device` | the caller sets the question: one of `cmd`/`register`/`symbol`/`address` + `expect` | `SCI3.SMR = 0x00, matches the expected 0x0` | breakpoint / write tools |
| 8 | `app` | **deliberately no automatic verifier** | goes through `stage_override` | everything |

**The stage 1 verifier is the single most important one in the whole flow.** `elf_build_id` can only confirm "the ELF in my hand has not been swapped"; only comparing memory confirms "what runs on the board is this ELF". Once symbol addresses disagree with the firmware, every later `read_var` is garbage -- and there will be no error message at all.

**Stage 6 only verifies "the module has power", not "the device ACKs".** That is an honest boundary: in practice the most common failure at this stage is a module sitting in module stop (everything reads all ones), not a missing ACK. The returned evidence states this limit explicitly.

**The stage 7 verifier makes the caller set the question (added 2026-08-28).** Which register on which chip to read, and what value to expect, depends on the project; the tool should not guess -- but **"do not guess" does not mean "cannot verify"**. `_v_bus` has had this shape all along: without a `peripheral` it fails explicitly and says what has to be specified. `_v_device` copies it: one of four (`cmd` goes through the shell and compares a substring / `register` goes through the SVD / `symbol` goes through DWARF / `address` reads raw memory) plus `expect`; the tool executes and compares, and reports what it read, what was expected, and how it read it.

Adding it **is not about gating** -- passing stage 7 leads into stage 8, and stage 8's `unlocks` is empty, so not a single tool is added. It was added because the only way to pass before was `stage_override`, and **what that leaves behind is a sentence**: typing a sentence and actually verifying return exactly the same shape -- precisely the shape this project guards against everywhere else.

When the value does not match, the message comes in three kinds, because the next step differs: all ones (module stop, first confirm the module has power), all zeros (nobody is driving that line), and neither all zeros nor all ones (the wiring works, this looks more like the wrong address). **When you can tell them apart, do not list possibilities.**

**Stage 8 (application logic) still has no automatic verifier.** It gates nothing, and the only generalisable shape of "the application logic is correct" is "run this command, the output must contain this string" -- which is already `send_shell`; wrapping it only adds another name.

**The number in `stage` does not show where it came from.** The `stages` field of `status` therefore splits into `verified` (the verifier passed, there is evidence) / `overridden` (someone asserted it) / `no_evidence` (the number is there but neither of the two -- unreachable through the normal flow, but `session.json` can be edited by hand). Merging them into one number makes "I confirmed" and "I assumed" the same thing.

**Why stage 3 is a liveness verifier and not waiting for the banner.** If the board has been running for a while, the boot banner has long been ground away by the ring buffer, and waiting for `*** Booting Zephyr` waits forever -- measured, after 1 hour 12 minutes of uptime it could not be read at all. The two options at the time were "reset before verifying" or "switch to a liveness verifier"; the latter was chosen, because the former changes the target's state in order to verify, which violates "changing the target's state is the caller's decision".

**And the shape of the liveness verifier was changed once more afterwards.** "Compare the first read with the second read" does not even hold as a shape when the first one is empty (someone else having just drained the cursor is perfectly normal) -- it fails every time; and sleeping once for a fixed duration also misses a tick that only emits one line per second, measured 2 wrong out of 6. It now accumulates every timestamp seen across the whole observation window and compares max > min, which covers both cases naturally (pinned by `tests/offline/test_verifiers.py`).

Stages 0-4 are a fixed flow; 5 onwards is set by the project profile.

`Session.clear_attempts()` must be called when entering a new stage, to avoid a cross-stage false stuck verdict.

---

## 7. Implementation order

| Phase | Content | Hardware needed | Acceptance |
|---|---|---|---|
| **A** | `probe.py` connect + `read_log` | board needed | Zephyr log flowing into the conversation through MCP |
| **B** | `elf.py` + `read_var` / `read_mem` | board needed | read the value of symbols such as `_kernel` |
| **C** | `svd.py` + `read_sfr` + `decode_fault` | decode_fault can be tested with Mock | deliberately writing CFSR yields a correct null deref verdict |
| **D** | execution control (halt / bp / wp) | board needed | a bp on `main` stops the target |
| **E** | `stages.py` gating + stuck detection | Mock is enough | stage 0 shows only 8 tools, stage 7 shows 29 |
| **F** | `building.py` closed loop | board needed | the AI can build -> flash -> observe on its own |

Phase A is enough to demo. A-E can all be developed and tested with `MockProbe` in an environment without hardware.

---

## 8. Known pitfalls (all hit for real)

| Problem | Symptom | Fix |
|---|---|---|
| J-Link exclusivity (**the original claim has been corrected by measurement**)| Originally recorded as "RTT Viewer and MCP cannot be connected at the same time" | **Measured 2026-08-23: two pylink processes can coexist.** The second process's `open()` succeeded, so did a full `connect()` + `core_id()`, and an ongoing RTT read was never interrupted and threw nothing. So "always exclusive" does not hold. **Untested**: RTT Viewer / e2studio (a different program may demand exclusivity); that case is still unknown |
| log/shell buffer clash | Compile-time `BUILD_ASSERT` failure: `"Conflicting log RTT backend enabled on the same channel"` | The two cannot share buffer 0. See §2 |
| RTT Viewer only looks at buffer 0 | With shell on buffer 1, commands typed into RTT Viewer do nothing | Use the single-buffer config for interactive testing; MCP uses dual buffers |
| PowerShell BOM | `warning: ignoring malformed line '嚜澧ONFIG_GPIO=y'` | `Set-Content -Encoding ascii`, not `UTF8` (PS 5.x adds a BOM) |
| PowerShell `dtc` alias clash | `Get-Dtc : no argument found that accepts '--version'` | Use `dtc.exe` |
| Board name | `No board named '...' found` | The Zephyr board name often drops a suffix the silkscreen has |
| Shell command name | `kernel threads` only prints the subcommand list | The correct one is `kernel thread list` (singular) |
| coredump flash backend | Crashes with `CONFIG_ASSERT=y` | `partition_open()` calls `k_sem_take()` from an ISR and trips the assertion. Use the logging backend during development |
| 7-Zip not on PATH | `west sdk install` reports `"requires '7z'"` | Add `C:\Program Files\7-Zip` to PATH by hand |
| Build tools not on a non-interactive shell's PATH | `CMake is not installed or cannot be found` | ninja / dtc / gperf live in `%LOCALAPPDATA%\Microsoft\WinGet\Packages\<pkg>\`, cmake in `C:\Program Files\CMake\bin`. Automation scripts must extend PATH themselves |
| pylink does not know `SP` / `LR` / `PC` | `JLinkException: No register found matching name: PC` | J-Link's names are `R13 (SP)` / `R14` / `R15 (PC)`. **Use indices 13 / 14 / 15**, not strings |
| pylink register values are signed ints | `f"0x{v:08X}"` produces `0x-55555556` | Apply `v & 0xFFFFFFFF` on read |
| Reading core regs while the CPU runs | J-Link throws `Cannot read register N while CPU is running` for every register | Memory reads are unaffected; only core regs need a halt. **Do not swallow the exception** -- otherwise `.get('PC', 0)` returns a plausible-looking `0x00000000` |
| SVD contains register arrays | `AttributeError: 'SVDRegisterArray' object has no attribute 'name'` | The Renesas SVD uses `<dim>` arrays heavily. cmsis-svd wraps them as `SVDRegisterArray`; expand via `.registers` (see `_flatten_registers` in `svd.py`) |
| **All ones = the module is not powered** | `IIC0.ICSR2` reads back `0xFF`, decoding into eight flags all set at once (`NACKF=1` looks like I2C got no ACK) | That peripheral is in module stop (its bit in `MSTPCRB/C/D` is 1), no clock supplied. Measured on Target A: `MSTPB9`(IIC0)=1. `read_sfr` now warns on all-ones |
| **Peripheral registers cannot be accessed byte-wise** | The value read looks plausible but is completely misaligned. Measured: `PORT4.PODR` truly `0x0008` (bit 3), `memory_read8` returns `00 08` -- byte-swapped, read as bit 11 | RA peripherals do not support 8-bit access, and J-Link **does not report an error**, it just quietly hands back wrong data. `Probe.read_mem` used to always use `memory_read8`; it took a `width` parameter and ignored it. Now fixed to dispatch `memory_read8/16/32` by `width`, and `read_sfr` uses the register's own width. **This is the worst bug in the project so far** |
| `bp_clear` only deleted the record, never cleared the hardware | The quota shows as freed, but the CPU still stops at the same place | You must store the handle the probe returned and call `bp_clear(handle)`. How to verify: `resume` after clearing and confirm it does not stop again |
| Symbol addresses carry the Thumb bit | `bp_set("main")` lands on an odd address | Bit 0 of a function symbol is the Thumb flag; apply `addr & ~1` |
| Breakpoint count must not be hard-coded | Assumed 8, actually only 6 | Read NUM_CODE from `FP_CTRL`(0xE0002000) and NUMCOMP from `DWT_CTRL`(0xE0001000). Measured on Target A: `FP_CTRL = 0x00000261` → 6 BP, DWT → 4 WP |
| The same address maps to different registers depending on access width | `PORT4.PODR`(16-bit @0x40040080) and `PORT4.PCNTR1`(32-bit @ the same address, PODR at bit[31:16]) look contradictory | This is RA's deliberate design, not an SVD error: **a 16-bit access at offset 0 hits `PODR`, a 32-bit access at offset 0 hits `PCNTR1`** (`PDR` in the low half, `PODR` in the high half). Both descriptions are correct. Access with the register's own width and there is no confusion |
| **Reading CFSR after the fact always gives 0** | `decode_fault` reports "CFSR is all zeros" although the log clearly shows a fault | Zephyr's fault handler clears CFSR when it is done (write-1-to-clear). You must arm a vector catch via DEMCR **beforehand** so the CPU stops at the fault itself, ahead of the handler. Built into `connect(catch_faults=true)` |
| reset clears the vector catch | Reproduce the problem after a reset and the CPU does not stop, CFSR is 0 again | DEMCR's VC bits are not preserved across reset. `h_reset` now re-arms automatically according to `SESSION.catch_faults` |
| The compiler folds recursion into a loop | Trying to produce a stack overflow, no fault happens | After inlining, gcc turns self-recursion into a `b.n` loop and the stack is allocated once. No `recurse` symbol in `objdump` means exactly this. Use an indirect call through a volatile function pointer |
| The first RTT read returns stale data | After a reset / reflash, the first `rtt_read` is mixed with content from the previous firmware | Ring buffer contents are not cleared by reset. Measured: timestamps jumping back from `01:12:58` to `00:00:25`. `connect` now drains it first and reports the amount as `rtt_backlog_bytes` -- **deliberately not discarded**, because discarding would also lose the boot messages of the firmware you just flashed |
| **RTT is read-once, and two consumers fight over it** | When continuous monitoring and on-demand queries coexist, one side never sees that stretch. No error, the data is simply gone | See D7: a single pump drains into `LogRing`, consumers hold named cursors; `tail` does not advance the cursor. When a cursor falls behind and gets overwritten, report `dropped_bytes` |
| The target-side up-buffer is only 1024 bytes | Leave a bigger gap between two MCP calls and the log in between is gone | `CONFIG_SEGGER_RTT_BUFFER_SIZE_UP` measured at 1024. Reading only inside `read_log` cannot avoid loss; a background pump must drain continuously |
| Under a single-buffer config the pump eats the shell response | With log and shell on the same channel, the pump steals the response | `h_send_shell` pauses the pump only when `log_buffer == shell_buffer`. It does not pause under dual buffers -- pausing would instead let the log of that period be dropped and overwritten on the target |
| **One address carries several function symbols** | Address 0x513D holds six aliases: `z_arm_hard_fault` / `z_arm_mpu_fault` / `z_arm_bus_fault` and others | Reporting a single name makes "which kind of fault" look already settled. `FuncSpan.names` lists them all, and `backtrace` frames carry `aliases` |
| Assembly functions have `st_size` of 0 | Zephyr's exception entry points resolve to no function name | When size is unset, use "up to the next function" as the span. Filtering on `size > 0` alone returns `None` exactly where accuracy matters most (a fault scene) |
| Fake `SHN_ABS` symbols | `function_at(0)` returns newlib's `vfscanf` (addr 0, size 2132) | Exclude `SHN_ABS` / `SHN_UNDEF` when building the index -- they have no real load address |
| Subtract 1 from a return address before looking it up | A frame's line number lands on the line after the call, or even in the next function | A return address points at the **next** instruction after the call. Use `pc - 1` when consulting CFI and the line table so you land on the call instruction itself |
| **A backtrace under MSTKERR is garbage** | The second level of the call chain shows a nonexistent address like `0x3493DA98` | Stacking the exception frame already failed in hardware, so R0..PC in the frame are all broken. A stack overflow is always this case. Detect MSTKERR and stop trusting it; do not print it as-is |
| **Stuck-detection condition B was dead** | `_hypothesis` is read by 8 handlers, yet appears in no schema | If the AI cannot see it, it cannot pass it, so "same hypothesis repeated" can never hold. **Adding the read side without adding the schema is the half most easily missed for this kind of parameter** -- `tests/offline/test_registration.py` now checks that required fields are defined, but optional ones still need human eyes |
| Shell waits out the full timeout while halted | `send_shell` returns 0 lines, and the verifier suggests checking `CONFIG_SHELL_BACKEND_RTT` / the buffer index / the shell thread | The real cause is that **the target is not running**, so every one of those suggestions points the wrong way. The halt check must come **before** all failure branches -- when you can pin the cause, do not list possibilities (a verifier's principle: one verifier fails for exactly one reason)|
| The error message when no SVD is loaded points the wrong way | `read_sfr("PORT4.PODR")` returns "register PORT4.PODR not found" | The real problem is that **no SVD was loaded at all**, but the message makes the caller believe they mistyped and go trying name variants. `_need_loaded()` now leads with "pass svd_path to connect". An error message that points the wrong way wastes more time than no message at all |
| `peripheral_registers` returned an empty list when nothing was found | The caller cannot tell "this peripheral has no registers" from "there is no such peripheral" | The latter is usually a typo (measured: the SVD calls it `IIC0`, not `I2C0`). Now raises `SvdError` with the closest candidates attached. Knock-on: `_v_bus` must catch it itself and turn it into `passed=False` -- **a verifier's contract is to return evidence, not to throw** |
| **A TLS variable's `st_value` is not an address (this really bricked a board)** | `read_var("errno")` returns a plausible-looking number; after `write_var("errno", -5)` the board will not boot, `PC = 0x0` | `errno` is `STT_TLS` with `st_value = 0x4` -- that is the **reset vector in the flash vector table**. A TLS symbol's st_value is an offset within the TLS block, one copy per thread. Reading gets you vector table contents as the variable's value; writing zeroes the reset vector. `_var_symbol()` now refuses outright based on `Symbol.is_tls` and explains why -- to really read it you would first need the target thread's TLS pointer, which is not supported today |
| Type ambiguity between same-named static variables | Using file A's type to decode file B's variable address: the value's type looks right, the contents are entirely wrong | C's `static` is file-scoped, so different .c files can share a name (measured: `data` in 8 different types). The symbol table keeps only one entry per name, and if the two sides each pick one they will not match. `read_var` attaches `ambiguous_type` and lists which types were seen |
| Comparing DIE offsets to decide type identity misjudges | `SystemCoreClock` and `_kernel` all get flagged as ambiguous | Every CU has its own copy of the type DIEs; the same `uint32_t` across 121 CUs is 121 different offsets. What must be compared is the **resolved description** (expensive, so it is compared only at query time and cached) |
| Asking function_at first hides strings behind `char *` | A `char *` reports "points at shell_execute+42" | On Cortex-M, string literals live in `.text`, so `function_at` hits. For `char *` (target encoding char, size 1) you must try reading the string **first** |
| Skipping the range check before a write breaks in two ways | A negative or out-of-range value throws `OverflowError` and becomes an "unexpected error"; a wrong value that happens to fit is written silently | `_encode_for_write()` checks the range and enum validity per type, and reads back for comparison after writing. The range check is not defensive programming, it is what stops a wrong value from being written and looking like success |
| **Not specifying a serial number is rolling dice** | With two boards attached, `jl.open(serial_no=None)` lets the DLL pick, and the wrong one connects just as well and returns a CPUID just as well | Every value read afterwards belongs to the other board, with no symptom whatsoever. `connect` now refuses when it detects more than one and lists the serials, requiring `probe_serial`; with one it connects as usual but always reports the serial actually used. Measured locally: a swapped probe went unnoticed, and the two serials differ by three digits in the middle. **Verified with two attached at once**: both were listed and `connect` correctly refused; naming one connected normally and `probe_serial` reported it back. Note the two on-board debuggers report **different product strings**, so do not match on the product name -- the serial is the only stable identifier |
| **Silence carries no information** | `read_log` returns empty, which could be a quiet target, a halt, firmware not logging, or a dead link -- all four look identical | Measured: 4-7 consecutive empty reads are normal during healthy operation, so "read nothing" supports no inference at all. After more than 5 seconds of silence, confirm the link with one `read_u32(CPUID)` and return `silence_diagnosis` to separate these cases |
| Nobody receives the pump's exception when the probe disappears | The log "just stops", which looks like the firmware froze | The pump has no caller to report to, so the error must be stored in `LOG_PUMP_ERROR` and spoken by `read_log` / `status`. Measured after unplugging: `pump_error = J-Link DLL is not open`, `link_ok = False` |
| **west flash cannot get the probe** | west flash reports a J-Link error that looks like a broken board | J-Link is exclusive while the MCP server holds it open through pylink. `h_flash` must `PROBE.disconnect()` first and reconnect with the original parameters afterwards (vector catch and SVD included). Do not expect the J-Link DLL to arbitrate for you |
| **Not changing stage after a build = every value is wrong** | A build produced a new ELF but nothing was flashed, and `read_var` still returns numbers -- all of them new symbol addresses read against the old layout | Nothing raises an error, which makes this the most dangerous class. On success `h_build` forces `stage = min(stage, 1)` and reloads `ElfInfo`, making the caller flash and then re-verify stage by stage |
| An app outside the workspace finds no `.west/` | A freestanding application (this project's app is in `Documents\`, the workspace in `C:\zephyr`) will never find it by walking up | `west_topdir()` must try build_dir → app_path → `ZEPHYR_BASE` → cwd in that order. **build_dir comes first**, as it is almost certainly inside the workspace |
| An incremental build has no footprint | The `Memory region` table is only printed on a relink | Not a bug. No relink means the artifact did not change, so an empty `footprint` is the correct signal |

---


### 8.1 A debug connection freezes the WDT counter (measured on Target A)

Origin: another session (e2studio-mcp-server-main) reported that "a J-Link connection
freezes a running watchdog; the WDT count reads stable and non-decrementing under any
live debug connection (RTT poller included)". **This project measured it independently
and confirms it holds.**

The decisive observation: 11 samples over 5.5 seconds, `WDT.WDTSR.CNTVAL` **bit-for-bit
identical** (16263), while over the same period the RTT log advanced from `tick 461` to
`tick 608`. The firmware main loop **writes the refresh sequence once per second**, and a
refresh reloads the counter back to 16383 -- not one reload in 5.5 seconds. So this is not
"it happened to sit on the same count", it really was not moving. `DHCSR = 0x01050001`
(`C_DEBUGEN=1`, `S_HALT=0`): the target is in debug mode but the core is running normally.

The counter recovers the moment the connection is dropped: read 3 seconds after
`disconnect` and the value went from 16263 to 15860. Repeating across processes gave
different values every time too (16358 / 15892 / 16012).

**The real consequence for this project is far worse than "the measurement is off":**
firmware that would be bitten to death by the watchdog in the field will never be bitten
with a debugger attached. For the class of problem that is "fine while debugging, reboots
once unplugged", this tool not only cannot help, it will hand you fake evidence that
"everything is fine". So: **do not use RTT or any observation from this tool to infer
watchdog timing, and do not treat "it did not reboot while attached" as evidence that the
watchdog is fine.**

A few things established along the way:

| Observation | Value |
|---|---|
| `DBGSTOPCR` | `0x00000003` = the reset value. **J-Link did not modify it** -- the freeze is not caused by "the connection changed DBGSTOPCR" |
| `OFS0` | `0xFFFFFFFF` (Zephyr's default, which happens to equal unprogrammed). `IWDTSTRT=1` → IWDT disabled -- verified by changing option memory, see §8.14 |
| `WDTCR` | `0x33F3` = TOPS=3 (16384 cycles) + CKS=0xF (PCLKB/8192), roughly a 2.2 s timeout |
| CPU read vs debugger read | Exactly the same (15876 at the same instant), **not an artifact of how it was read** |

**My first read of this was wrong, and the way it was wrong is worth recording.** I
measured `CNTVAL = 0` at the start and wrote down "the counter is not running", concluding
the claim did not hold. In fact, in register-start mode `CNTVAL` reads 0 **before** the WDT
is started anyway -- that 0 fits both "not started yet" and "frozen at 0", so it carries no
information by itself. The mistake was using an observation with two interpretations to
refute a claim. Switching the criterion to "does a reload follow a refresh" finally asked
the right question: a reload is something the firmware actively does, so seeing it means it
is moving and not seeing it means it is not.

### 8.2 The low-level Server API does not validate schemas, so a wrong parameter becomes a KeyError

`read_sfr(register="WDT.WDTSR")` returns "unexpected error: KeyError: 'name'". The
parameter is actually called `name`, but that message points the caller at "is this
register in the SVD" -- and it is, so they keep digging in the wrong direction. Meanwhile
`register` is silently dropped, with no symptom at all.

Both halves violate project principles: a message that points the wrong way is worse than
no message; and the cost of silently dropping a parameter has already been paid once
(`hypothesis` was not in the schema, so stuck-detection condition B was dead for a long
time).

`call_tool()` now checks required and unknown parameters against the tool's own
`inputSchema`, and the schema is the single source (no separately maintained list -- two
copies always drift). Keys starting with an underscore are let through --
`_hypothesis` is an internal compatibility name, deliberately not in the schema.

### 8.3 SFR read/write rates while running (measured on Target A)

**No halt needed.** SWD memory accesses go through the DAP and have nothing to do with
whether the core is stopped -- reading and writing peripheral registers works perfectly
while the core runs (`DHCSR` with `S_HALT=0`, `C_DEBUGEN=1`). Measured by reading SysTick's
`CVR` repeatedly: 8 samples, 8 different values.

How fast it actually goes (Target A, J-Link OB, USB 2.0 FS):

| Path | Median | Rate |
|---|---|---|
| Bare `read_u32` | 954 us | ~1,050 /s |
| Bare `read_mem(256B, width=4)` | 4.8 ms | 64 words → **~13,200 words/s** |
| `read_sfr` (through MCP) | 3.2 ms | ~310 /s |
| `read_var` (through MCP) | 5.0 ms | ~200 /s |
| `write_sfr` (through MCP) | 7.9 ms | ~127 /s |

**The bottleneck is USB round-trip latency, not SWD bandwidth.** A single read is 954 us,
but reading 256 bytes at once takes only 4.8 ms -- amortized to 76 us per word, 12 times
faster than reading them one by one. When continuously monitoring several registers,
**reading one block beats reading them individually by an order of magnitude**, provided
their addresses are adjacent.

**Jitter deserves more attention than throughput.** 400 consecutive reads: median 1,105 us,
p90 2,621 us, max 10,365 us -- the max is **9.4x** the median. This comes from USB
scheduling, not the hardware. So a sampled time axis is only ever "approximate"; for precise
timing, timestamp on the board's own timer.

**Several registers are never read at the same instant.** Each read is an independent SWD
transaction, and two consecutive reads of SysTick `CVR` were 2,356 us apart. Reading N
registers gives you values from N different moments, **not a snapshot** -- for a consistent
snapshot you must halt, or read one contiguous block.

A concrete demonstration (LED1 = `PORT4.PODR` bit 3, firmware toggles it every
`k_msleep(1000)`): sampling flat out for 3 seconds gave 2,235 samples (**745 Hz**, 1.34 ms
resolution) and caught 3 toggles, 0.998 / 1.006 s apart. Not one halt, breakpoint, or log
line in the whole run.

**What it can and cannot do**: good for state machines, flags, counters, DMA pointers,
peripheral configuration -- millisecond-scale things. Not good for sampling waveforms or
catching transients inside an ISR -- at 745 Hz with 9x jitter, anything faster than 1 kHz
is invisible, and should not pretend otherwise. Those needs call for a timer on the board,
or ETM trace.

### 8.4 `ok()`'s save cost gets multiplied by "every single action the AI takes"

`read_sfr` used to be 41 ms per call, of which **40 ms was `Session.save()`**; the hardware
read was only 1.6 ms -- 96% of the time went into writing `session.json`.

The cost is not in the write but in **`close()`**: Windows antivirus real-time scanning
hooks file close and rescans on every one. Measured: `write_text()` on a 7 KB file takes
10 ms, while **an always-open handle overwritten in place with `seek`/`truncate` takes
45 us, 218 times faster**. If the content is unchanged, it is skipped entirely.

After the change `read_sfr` went from 41 ms to 3.2 ms. Persistence semantics are unchanged:
every call still writes out in full and flushes, it just no longer reopens the file.

A second one of the same kind: **`ElfInfo.build_id` used to reread the whole ELF and
recompute SHA-256 on every access (13 ms)**, and one `read_var` call touched it three times
via `type_db` -- 39 of its 43 ms went there. Now cached with `(mtime, size)` as the key.
**Do not change it to an unconditional cache**: the only reason this value exists is to
detect that the ELF was swapped, and caching it forever is the same as turning it off.

Along the way, a latent encoding bug got fixed: `save()` used `write_text()` without
specifying an encoding, which lands as cp950 on a Chinese Windows. Observations are written
in Traditional Chinese, so moving to another machine or changing locale made them unreadable
-- and the symptom looks like "the stage progress vanished". It is now fixed to UTF-8, with
a cp950 fallback kept on the read side for old files.

### 8.5 Stability of SFR scanning (measured on Target A)

"Scanning can be slow, but it has to be steady" is a common real-world requirement. The
measured conclusion: **the data is reliable, it is the timing that is not**.

**Soak: 150 seconds / 20,446 rounds / 61,338 reads, with the log pump running throughout**

| Metric | Result |
|---|---|
| Exceptions | **0** |
| CPUID read as something other than `0x410FC241` (silent wrong value) | **0** |
| `SystemCoreClock` read as something other than 120000000 | **0** |
| Rounds > 50 ms | **0** |
| Latency | median 7.05 ms, p99 15.1 ms, max 44.6 ms |

**Interference test: changing the board's state mid-scan**, 0 exceptions / 0 silent wrong
values in every case:

| Scenario | Scans | Result |
|---|---|---|
| `halt` → `resume` mid-scan | 1,803 | All correct |
| `reset` mid-scan (no halt) | 3,222 | All correct, values correct again immediately after reset |
| Shell command issued mid-scan | 3,266 | All correct, and the shell response was complete too (`net iface`, 25 lines) |

**So "stable" has to be looked at as two separate things:**

- **Reliability**: no problem. Roughly 70,000 reads with zero failures, and never a silent
  wrong value -- there is no "got garbage halfway through" mode.
- **Timing determinism**: do not count on it. The max jitter is 6x the median. **A
  fixed-period scan loop will drift**, so record "the time actually measured" and do not
  assume "I read every 10 ms, therefore sample n is at n×10 ms". That assumption slowly
  skews the time axis with no symptom at all.

Three practices for stable scanning: **use block reads** (one block when addresses are
adjacent -- fewer round trips, less exposure to jitter); **timestamp every sample**; and
**include a sentinel register** (a read-only constant like `CPUID`) in the same read, so a
wrong value tells you that whole round is untrustworthy -- far cheaper than doubting the
data after the fact.

### 8.7 While no host is attached, the log is lost on the board

Measured (2026-08-24): the board was booted and left with nothing attached, then
`JLinkRTTLogger` was connected later. What it caught was --

```
tick 35 … tick 118     ← 84 consecutive lines
[00:01:59] <inf> mai   ← cut off right here
(blank)
tick 449, tick 450     ← jumps straight to now
```

**330 lines, tick 119-448, no longer exist.** The mechanism is in `.config`:

```
CONFIG_SEGGER_RTT_BUFFER_SIZE_UP=4096       4 KB up-buffer
CONFIG_SEGGER_RTT_MODE_NO_BLOCK_SKIP=y      skip when RTT is full
CONFIG_LOG_BACKEND_RTT_MODE_BLOCK=y
CONFIG_LOG_BACKEND_RTT_RETRY_CNT=4          retry 4 times
CONFIG_LOG_BACKEND_RTT_RETRY_DELAY_MS=5     5 ms apart
```

With nobody draining, the 4 KB fills up (about 84 lines × 48 bytes) and after 20 ms of
retries the backend **gives up, drops it, and says nothing**. It is dropped on the target,
and **no host tool can recover it** -- this is not a question of whether RTT Viewer or
`read_log` is better, both are equal here.

In practice there are three options: **attach as soon as possible after boot and stay
attached** (this tool's pump starts at `connect` and is already draining before the tools
are unlocked -- measured 1,274 bytes already in the ring at stage 0, so nothing is missing
at the moment of unlock); **enlarge the buffer**; or switch to
`CONFIG_LOG_BACKEND_RTT_MODE_OVERWRITE` (keeps the newest instead of the oldest, at the cost
of overwriting old data).

**Do not infer that nothing was lost from "the log looks continuous".** The output above is
perfectly continuous for its first 84 lines, with pretty timestamps, and is missing 330
lines in the middle.

### 8.6 J-Link is exclusive, RTT Viewer cannot be used alongside this tool

`JLinkRTTViewer` / `JLinkRTTLogger` / `JLinkRTTClient` all live in
`C:\Program Files\SEGGER\JLink_V964\`. Used on their own they work fine -- measured,
`JLinkRTTLogger` finds the control block and sees three up-channels:

```
0: Terminal   (4096 bytes)
1: Shell
2: (unnamed)
```

**But while this tool is connected, RTT Logger does not report an error, it quietly
receives 0 bytes.** Measured: the output stops at `Searching for RTT Control Block...` and
never moves, and the log file is 0 bytes. The symptom looks like "the firmware is not
logging" when in fact the probe is taken.

Even if both can connect, they should not be used together: **the RTT up-buffer is
read-once** (D7), so two consumers split the log in half between them, with no error message
of any kind.

Pick one side or the other:

- **RTT Viewer / Logger**: `disconnect` this tool first. Good for plain log watching, or
  when you want SEGGER's native interface. `JLinkRTTLogger -Device <device> -If SWD -Speed 4000
  -RTTChannel 0 out.log` writes straight to a file.
- **This tool's `read_log`**: the same RTT, plus a ring buffer, named cursors,
  `dropped_bytes` reporting and silence diagnosis -- when log is lost it says so instead of
  silently skipping.

### 8.8 The RTT down-buffer is only 16 bytes, and long commands get silently truncated

`CONFIG_SEGGER_RTT_BUFFER_SIZE_DOWN=16` (Zephyr's default). On the host→target channel, not
finishing in one write is the norm, and `rtt_write`'s return value is exactly "how many
bytes actually went in".

`_send_shell` used to call it once and throw the return value away. Measured:

| Command | Length | Old behavior |
|---|---|---|
| `net iface` | 9 | Fine |
| `kernel version` | 14 | Fine |
| `kernel thread list` | 18 | **Became `kernel thread l`** |
| `kernel thread stacks` | 20 | **Truncated** |

The worst part of the symptom is that it looks like the user's mistake: the target receives
half a command, replies "command not found", and the caller goes off to check their
spelling while the real cause is in the transport layer. **Fifteen characters or fewer just
barely gets away with it**, which is why every early test command happened to pass.

It now loops until done, and when it cannot write further it reports `sent`/`total` and
points at `CONFIG_SEGGER_RTT_BUFFER_SIZE_DOWN`. After the fix, `kernel thread list` returns
62 lines, `kernel thread stacks` 13 lines, and `device list` 45 lines.

**Any API that reports "how much was written" must have its return value checked.** The
same class of bug has appeared once here and once in `bp_clear` (which only deleted the
record and never really cleared).

### 8.9 Looking at the RTOS from the debugger: go through `_kernel.threads`

Zephyr's thread monitor list can be walked entirely from the debugger, with no cooperation
from the target. That gives one crucial capability the shell's `kernel thread list` lacks:
**once halted, the shell is dead** (the shell thread is not running), and a halt is exactly
when you most want to know "what was each thread doing".

The configuration required (all on in this project): `CONFIG_THREAD_MONITOR` (the list
itself), `CONFIG_THREAD_NAME` (names), `CONFIG_THREAD_STACK_INFO` (stack ranges),
`CONFIG_INIT_STACKS` (fills the unused part with `0xAA`, needed to compute usage).

How to walk it: `_kernel.threads` is the list head and each `k_thread` chains on through
`next_thread`. Look every offset up from DWARF, never hard-code -- measured on this firmware
as `next_thread` +140, `name` +144, `stack_info` +176, but those shift with configuration.

**Two places that give "plausible but wrong" answers:**

1. **`_thread_base` puts `prio` inside an anonymous union** (sharing storage with
   `preempt`), so type resolution has to see through anonymous members or `base.prio`
   simply cannot be found.
2. **The thread_state bit definitions changed between versions.** `BIT(2)` was
   `_THREAD_PRESTART` in older versions and is `_THREAD_SLEEPING` in this one. Using the old
   table turns "currently in `k_msleep`" into "has not started yet" -- a completely
   reasonable, completely wrong conclusion. Take the bit definitions from
   `include/zephyr/kernel_structs.h`.

**Built as the `list_threads` tool (unlocked at stage 2, the same stage as `read_var` --
the requirements are identical: symbols + memory reads).** The logic lives in `threads.py`,
server.py holds only a thin handler.

Numbers on hardware: 17.6 seconds on the first call (building the DWARF type index, shared
with `read_var`, whoever uses it first pays), and **0.50 seconds** afterwards (including
scanning all 17.5 KB of stacks) or **0.19 seconds** with `stack_usage=false`. For continuous
monitoring, turn stack scanning off -- a 2.6x difference.

`entry_function` resolves the entry point address back to a function name (measured: `main`
→ `bg_thread_main`, `shell_rtt` → `shell_thread`, `usbd` → `usbd_thread`), far more usable
than a bare address.

Measured 12 threads in this firmware, with `_kernel.cpus[0].current` pointing at the one
currently executing. Cross-checked: the prio / state / stack usage walked out by the
debugger match the target's own `kernel thread list` on **every single number** (for
instance `usbd` is prio −8, pending, 536/1024 = 52% on both sides).

### 8.10 USB J11 (USBFS) bulk-IN dead: FSP cannot get the ZLP out

**Symptom**: enumeration is fine (COM4, VID 2FE3:0001), control transfers are
fine, bulk OUT is fine, but **the host receives not a single byte on bulk IN**,
and there is no error message at all.

The diagnosis went down layer by layer, each one leaving self-verifiable evidence:

| Layer | Observation | Conclusion |
|---|---|---|
| Application | Board's `usb_tx_bytes` keeps increasing, host receives 0 | Not the echo logic |
| CDC ACM log | `remaining space` decreases monotonically (1014 -> ... -> 753), never recovers | Ring buffer only fills, never drains |
| CDC ACM state | `state=0x35` (stuck in `TX_FIFO_BUSY`), `echo_mitigated=0`, six snapshots identical | The first IN transfer never completed |
| USBFS hardware | PIPE5 configured correctly (DIR=IN, EP2, bulk, MAXP=64, PID=BUF), but **SQMON never advances**, `NRDYSTS` bit 5 set, `BRDYSTS` always 0 | The endpoint is fine; the driver never committed data into the FIFO |
| FSP source | The ZLP path in `process_pipe_xfer()` | **The BVAL test is inverted** |

The root cause is in `r_usb_device.c`:

```c
/* ZLP */
*d0fifosel = num;
if ((*d0fifoctr & R_USB_CFIFOCTR_BVAL_Msk) != 0) {   /* condition inverted */
    *d0fifoctr = R_USB_CFIFOCTR_BVAL_Msk;
}
```

BVAL (0x8000) is the "buffer valid" **write-trigger bit; it always reads back as
0** (measured: after writing 0x8000 a read still returns 0x2000, only FRDY is 1).
So this condition is essentially never true -- BVAL is never set, the zero-length
IN packet is never sent, and the pipe just NAKs every IN token.

**Why this kills the whole TX path**: the first IN transfer of the TX state
machine in `usbd_cdc_acm.c` is always a ZLP --

```c
if (data->echo_mitigated) {              /* false the first time */
    len = ring_buf_get(...);             /* so len stays 0 */
}
```

`echo_mitigated = true` is only set when that ZLP **completes**, and only then
does real data start flowing. The ZLP cannot go out -> the completion callback
never arrives -> `echo_mitigated` stays 0 -> another empty packet is sent every
time. **A deadlock, with no error message whatsoever.**

**How it was verified (this is where this tool earns its keep)**: halt ->
manually `D0FIFOSEL = 5` -> `D0FIFOCTR = 0x8000` (set BVAL) -> resume. The host
immediately received 313 bytes of backlogged data and kept streaming,
`echo_mitigated` went 0->1, and `TX_FIFO_BUSY` cleared. One write turned the
hypothesis from "plausible" into "proven".

The fix (in the vendored HAL): set BVAL unconditionally after waiting for FRDY.
`C:\zephyr\modules\hal\renesas\...\r_usb_device.c`, with the original backed up
as `r_usb_device.c.orig`. **`west update` will overwrite this change.**

After the fix, rebuild/reflash and echo plus beacon arrive with no debugger
intervention at all.

### 8.11 Disabling a devicetree node means disabling both parent and child

`&usbhs { status = "disabled"; }` on its own is not enough -- the child node
`zephyr_udc0` is set to `okay` by the board dts and still counts as an enabled UDC.

The measured consequences, neither of which produces an error message:

- `CONFIG_UDC_DRIVER_HIGH_SPEED_SUPPORT_ENABLED=y`, `USBD_MAX_SPEED_HIGH=y`
  (even though what is running is the Full Speed controller)
- **Two udc driver instances initialize at once** -- `list_threads` shows two
  `udc` entries (`udc_renesas_ra_thread_0` and `_1`)

You have to disable `&zephyr_udc0 { status = "disabled"; }` along with it. After
that the thread count went from 12 to 11, FLASH dropped by 984 B and RAM by 2176 B.

**This is not the cause of the bulk-IN failure** (the symptom is identical after
disabling it), but it is a real defect, and "two threads with the same name in
the thread list" is the only visible sign of it.

### 8.12 backtrace for a named thread: rebuilding the context from `callee_saved`

`backtrace(thread="main")` can show the call stack of **any thread** at the
moment it was switched out. What a blocked thread is waiting for can only be
seen this way -- 10 of the 11 threads are PENDING, and before this their stacks
were completely invisible.

Measured result (Target A):

```
main       z_tick_sleep <- k_sleep <- main <- bg_thread_main    in k_msleep
logging    z_swap_irqlock <- k_sem_take <- log_process_thread   waiting on a semaphore
shell_rtt  z_swap_irqlock <- k_event_wait_internal <- shell_thread
sysworkq   z_swap_irqlock <- z_sched_wait <- work_queue_main    waiting for work
udc        z_swap_irqlock <- k_msgq_get <- udc_renesas_ra_thread_0
```

**How it works**: in PendSV, Zephyr saves v1-v8 (= R4-R11) and the PSP of that
moment into `thread->callee_saved`, and that PSP points at the **hardware-pushed
exception frame**. Measured 11/11: word[6] lands inside a known function and the
T bit of xPSR is 1, so:

    R4-R11             <- callee_saved.v1-v8
    R0-R3, R12, LR, PC <- exception frame
    SP                 <- psp + frame size

**Four places that silently give the wrong answer, all handled:**

1. **When the thread asked for is the one currently running, `callee_saved` is
   stale.** It holds the values from the **previous** time it was switched out.
   Decoding it gives a syntactically complete but out-of-date call chain, with no
   sign whatsoever. When detected we switch to the live core registers and say so
   in `note` (the `from` field reads `regs` instead of `callee_saved`).

2. **Frame size comes from the FType bit (bit 4) of EXC_RETURN**, and **you must
   first check that it is a legal EXC_RETURN** (low byte must be `0xEx`/`0xFx`).
   Reading 0 means that field was never written; treating it as an "extended
   frame" adds 72 bytes to SP -- frame 0's CFA is completely wrong, and the
   resulting call chain **still looks entirely reasonable**. If it is illegal we
   fall back to the basic frame and warn.

3. **The alignment bit (bit 9) of xPSR must be counted into SP**; being 4 bytes
   short makes the CFA wrong just the same.

4. **Names can be duplicated** (there were once two `udc` threads). In that case
   refuse and list the addresses, do not pick one -- the wrong one reads out a
   stack just as well, and it looks entirely reasonable.

**A named thread also requires a halt first**, for a different but equally hard
reason than an ordinary backtrace: if the target is running, the scheduler may
switch that thread in at any moment, and `callee_saved` and its stack will change
mid-read -- what you get is a mixture of two points in time.

The offline test uses the DWARF offsets of a real ELF plus synthetic memory, so
list walking, name resolution and exception-frame assembly are all covered
without a board (`tests/offline/test_threads.py`).

### 8.13 `wp_set` used to arm nothing -- and report success

Scanning for "which tools have never been called in a test" turned up 4 of the 31
with no behavioural test: `list_threads`, `stage_status`, `wp_set`, `write_sfr`.
While writing those tests `wp_set` gave itself away on the spot -- **it had never
actually worked**.

Two conditions, both required; measured (Target A):

| How it was set | DWT result | Does it fire |
|---|---|---|
| default `data_mask`, set while running | all four comparators have `FUNCTION` = 0 | No |
| default `data_mask`, set after halt | `COMP1/FUNCTION=6` (address does not match) | No |
| **`data_mask=0xFFFFFFFF`, set after halt** | **`COMP3=0x1FFE7814/FUNCTION=6`** | **fires within 0.2 s** |

**Reason one: the semantics of `data_mask` are inverted.** pylink's `data_mask`
defaults to 0, and it means "bits set to 1 are **not** compared" -- so 0 means
"every single bit of the data must match", which combined with the equally
default `data=0` amounts to "only triggers when the written value happens to be
0". Watching an incrementing counter will never fire. Incidentally this also eats
an extra comparator to do the data compare, so **the second watchpoint fails**
(the error is `ValueError: Invalid error code: -2147483644`, which surfaces
directly as an "unexpected error"). After the fix all 4 can be set, matching
`DWT_CTRL.NUMCOMP`.

**Reason two: J-Link only programs the DWT at the instant of `go`.** Calling
`watchpoint_set` while running returns a handle and reports `remaining_slots`,
but DWT_FUNCTION stays 0 the whole time. `h_wp_set` now refuses up front when the
CPU is running, and explains why.

**How it was confirmed**: not by looking at the return value, but by reading
`DWT_COMP/MASK/FUNCTION` directly (from 0xE0001020, 16 bytes per comparator),
**and reading them while the CPU is running** -- reading at halt does not count,
because J-Link may have withdrawn the watchpoint. `FUNCTION` bits[3:0] being 0
means "the address went in but it is not enabled".

This is the same class of bug as `bp_clear` (already recorded in CLAUDE.md):
**reports success but nothing actually happened**. The difference is that
`bp_clear` left one step undone, whereas here a parameter's semantics were
understood backwards -- the latter is harder to find, because every layer looks
normal.

**"Has a test" is not the same as "has been verified".** `test_registration.py`
confirms every tool is registered, has a handler, and hangs off some stage, but
it does not verify behaviour. A single scan of "how many times does this tool's
name appear in the test files" found this hole.

### 8.14 IWDT is frozen by the debug connection too (measured on Target A)

The WDT half was already proven in §8.1. IWDT has no register-start mode and can
only be enabled through option memory, so verifying it means changing OFS0.
**Changed, verified, changed back.**

**How to change OFS0 safely**: the authoritative definition is in Zephyr's own
HAL --
`modules/hal/renesas/zephyr/ra/ra_cfg/fsp_cfg/bsp/<part>/bsp_mcu_ofs_cfg.h`:

```c
#define OFS_IWDT (0xA001A001 | 1 << 1 | 3 << 2 | 15 << 4 | 3 << 8 | 3 << 10 | 1 << 12 | 1 << 14)
#define OFS_WDT  (WDTSTRT << 17 | 3 << 18 | 15 << 20 | 3 << 24 | 3 << 26 | 1 << 28 | 1 << 30)
```

The default works out to **exactly `0xFFFFFFFF`**, so unprogrammed flash and the
Zephyr default are the same value. OFS0/OFS1 are already in the build output (the
ELF has data at 0x400, matching the board's flash), so the procedure is **edit
the macro -> rebuild -> reflash**, fully reversible, with no need to poke flash
directly. Auto-starting IWDT only takes clearing bit 1:
`0xFFFFFFFF -> 0xFFFFFFFD`.

The remaining fields stay at their defaults, i.e. the most conservative setting:
IWDTTOPS=3 (2048 cycles), IWDTCKS=15 (/128), IWDTCLK 15 kHz -> **timeout ~= 17.5
seconds**; RPES=3 / RPSS=3 (100%/100%) -> **no window, a refresh at any time is
legal**. 17.5 s is far longer than `west flash` needs, so even if the firmware
never refreshes the board is still recoverable. **The firmware's refresh must be
flashed in the same image as OFS0** -- once IWDT auto-starts it cannot be stopped
in software.

**Two confounders that would flip the conclusion, both must be controlled:**

1. **`IWDTSTPCTL=1` (the default) means counting stops during sleep**, and Zephyr
   is in WFI nearly all the time. Sampling `IWDTSR.CNTVAL` directly shows it
   barely moving -- that is asleep, not frozen. Measurement has to use
   `k_busy_wait()` to keep the CPU awake.
2. **`C_DEBUGEN` is not cleared by a pylink `disconnect`.** Dropping the software
   connection is not the same as having no debug session, so "detach the probe
   and then measure" measures nothing (measured: detached for 8 seconds, the
   firmware refreshed 8 times, the counter did not move at all).

**The clean control group turned up unexpectedly**: `h_flash` releases the probe
first so `west flash` can program, and only reconnects afterwards -- and the
firmware's boot-time measurement falls exactly in that window. Same firmware,
same busy-wait measurement, the only difference being whether a debug session
exists:

| | 8 samples (20 ms apart) | Verdict |
|---|---|---|
| **No debug session** (just flashed, booting) | 2033, 2045, 2043, 2040, 2038, 2036, 2033, 2031 | 7/8 different, about 125 count/s (theory 117) -> **running** |
| **With a debug session** (reset and rebooted) | 2047 × 8 | 1/8 -> **completely frozen** |

Reproduced twice. **Conclusion: IWDT, like WDT, is frozen by the debug connection.**

So the warning in §8.1 holds for both watchdogs: **"it ran for ten minutes under
this tool without rebooting" cannot be taken as evidence that the watchdog is
fine** -- firmware that would be bitten to death in the field will never be
bitten with a debugger attached.

After verification OFS0 was changed back to `0xFFFFFFFF` (IWDT disabled) and the
board is back in a safe state. `bsp_mcu_ofs_cfg.h` is vendored HAL, with the
original backed up as `.h.orig`; `west update` will overwrite the comments there.

### 8.15 All five faults verified on hardware, including four UsageFaults

Previously only null deref and stack overflow had been verified. With four
UsageFaults added, here is `decode_fault` + `backtrace` measured on Target A:

| Trigger | CFSR | fault_location | Cause actionable |
|---|---|---|---|
| `crash div0` | `0x02000000` DIVBYZERO | `cmd_crash_div0 @ main.c:53` | ✓ |
| `crash unalign` | `0x01000000` UNALIGNED | `cmd_crash_unalign @ main.c:69` | ✓ |
| `crash undef` | `0x00010000` UNDEFINSTR | `cmd_crash_undef @ main.c:80` | ✓ |
| `crash invstate` | `0x00020000` INVSTATE | `cmd_crash_undef @ main.c:75` | ✓ |
| `crash null` | `0x00000082` DACCVIOL+MMARVALID | `cmd_crash_null @ main.c:107` | ✓ |

All five were stopped at the fault itself by vector catch, and `backtrace`
crossed the exception boundary and located the exact line every time. `invstate`
pointing at `cmd_crash_undef` is **correct** -- that is precisely the address the
broken function pointer jumps to.

**Reproduced on Target C (Cortex-M33)**, with identical CFSR
values and the location correct every time -- so the decode is not an artefact
of one core.

**And it is now a regression rather than a memory.** Until then only
`crash null` and `crash stack` were in `tests/hw`; the four UsageFaults had been
measured once, by hand, on a board that has since been unplugged for good. A
claim in a document with nothing running against it decays without anyone
noticing -- and this one had already outlived the hardware it was made on.
`test_each_UsageFault_is_decoded_and_located` runs all four every time, and
asserts the whole chain: the bit is recognised, the cause carries a next step
(the hole fixed above), and the exception boundary is crossed so the location is
the faulting line rather than `z_arm_usage_fault`.

**The hole that got fixed**: DIVBYZERO and UNALIGNED used to say only "see
active_bits." -- the bits were recognized, but the caller had no idea what to do
next. Those two need the explanation most, because:

**They do not trap by default.** When `DIV_0_TRP` (bit 4) and `UNALIGN_TRP`
(bit 3) in `SCB->CCR` are not enabled, **division by zero silently returns 0 and
unaligned accesses silently succeed**. So "this code has never faulted before"
says nothing at all about whether it has been stepping on these two bugs. And
`LDM`/`STM`/`LDRD`/`STRD` fault whether `UNALIGN_TRP` is on or not -- so the
symptom drifts with whichever instruction the compiler picked. Both facts are now
written into `likely_cause`.

### 8.16 `attempts` had no cap, so every call got linearly slower on a long run

`ok()` calls `Session.save()` every time, and `save()` serializes the entire
`attempts` list, but `attempts` only ever appends and never trims. Measured
(offline, reproducible):

| attempts | `save()` | `session.json` |
|---|---|---|
| 100 | 1.9 ms | 20 KB |
| 1,000 | 19.6 ms | 193 KB |
| 20,000 | 289 ms | 3.8 MB |
| 50,000 | **702 ms** | **9.6 MB** |

At roughly 310 `read_sfr` calls per second, three minutes of continuous polling
reaches 50k -- at which point **every tool call takes 0.7 seconds**, with no error
message at all, just "getting slower and slower". This is exactly the kind of
degradation that only a long run exposes and a short test never sees.

The stuck detector's threshold tops out at `STUCK_HARD_CEILING = 30`, so there is
no need to keep tens of thousands of entries. `attempts` is now capped at
`STUCK_HISTORY_MAX = 64` (twice the threshold, for margin), with `attempts_total`
recording the real cumulative count separately. After the fix, at 50,000 calls
`save()` takes 445 us and `session.json` is 12.8 KB, **no longer growing with the
number of calls**.

**`attempts_total` is not optional.** If condition D's message used
`len(attempts)`, on a long run it would stop at 64 and say "this stage has been
observed 64 times" -- a number that looks reasonable and is three orders of
magnitude too low.

### 8.17 Long soak (45 minutes × 2, through call_tool)

The earlier 150-second soak went through bare `read_u32`, bypassing the session
layer -- and that layer is exactly what actually breaks on a long run. This time
everything went through `call_tool` (including saving and stuck detection):

| | Round one | Round two |
|---|---|---|
| Time / iterations | 45 min / 329,598 | 45 min / 292,886 |
| Reads | about 989,000 | about 879,000 |
| Exceptions | **0** | **0** |
| Silently wrong values (CPUID sentinel) | **0** | **0** |
| Dropped log bytes | **0** | **0** |
| Median latency drift | 8.8 -> 7.9 ms | 8.7 -> 8.7 ms |
| `session.json` | 13.1 -> 13.2 KB | 13.2 -> 13.2 KB (flat) |
| `attempts` | 64 throughout | 64 throughout |
| At the end | pump running, shell responsive, 11 threads | same |

**This also validates the fix from §8.16**: at this rate, 45 minutes accumulates
about 660,000 attempts -- without a cap each call would swell to seconds and
`session.json` would head toward 100 MB.

### 8.18 Memory profiling: the DWARF type index went from 500 MB down to 8 MB

RSS climbed steadily during long runs at +0.27 MB per minute (+12 MB over 45
minutes). Chasing it down, the conclusion is **not a leak**:

> **That rate must not be extrapolated (measured over 8 hours, 2026-08-30).**
> An overnight soak on Target C -- 47 full suite runs and 2,820
> reset/shell rounds -- sampled RSS from outside the process every minute for
> 309 minutes. Averaged end to end it comes out at +0.256 MB/min, which agrees
> with the number above almost exactly and **is an artefact of averaging a
> step**:
>
> | | RSS |
> |---|---|
> | 0-121 min | 180-191 MB |
> | 141-309 min | 265-268 MB |
> | second half (154-309 min) slope | **+0.017 MB/min** |
>
> One step, then flat -- not a ramp. On top of that sits a ±56 MB oscillation
> with a ~10 minute period, which is the SVD being loaded and released once per
> connect/disconnect cycle (§8.18's 78,000 live objects). Extrapolating
> 0.27 MB/min to 8 hours predicts +130 MB; the actual growth after the step was
> +3 MB in 2.5 hours. The conclusion "not a leak" is right, and it is right for
> a stronger reason than a rate: **it plateaus.**
>
> A caution about how that number was obtained. The soak's own in-process
> sampler returned `0.0` for every reading -- it called
> `GetProcessMemoryInfo` and never checked the BOOL it returns, so a failed
> call read back a zeroed struct. `0.0 MB` looks exactly like "no growth", and
> the only reason it was caught was that it disagreed with the ~117 MB baseline
> recorded here. That is the same shape as the RSS bug already listed in §8's
> "five bugs of the same shape", reproduced while writing a script to verify
> this very project.

- `tracemalloc`: over 5,466 iterations Python objects grew by only 0.06 MB
  (+959 objects), the sole source being Attempt eviction in `session.py`
  (28 KiB), which is negligible.
- **Bare-probe control**: 215,532 `read_u32` / `read_mem` calls, RSS only
  +1.0 MB and flat after 30 seconds -- pylink and the J-Link DLL are not the
  problem.

The real reason is that the baseline itself is so large that the allocator can
hardly give arenas back to the OS:

| Stage | RSS | Delta | Live objects |
|---|---|---|---|
| python + imports | 13.7 MB | | 6,112 |
| + `ElfInfo` (symtab) | 24.9 MB | +11.2 | 24,166 |
| + SVD (11,000 registers) | 116.8 MB | +91.9 | 76,166 |
| **+ DWARF type index** | **616.9 MB** | **+500.1** | **3,410,506** |

**The DWARF type index alone eats 500 MB and 3.4 million Python objects.** The
reason is that `TypeDb._build_index()` walks every DIE of every CU, and
pyelftools caches every parsed DIE in its CU -- so once the index is built, all
3.4 million objects are still there.

**This is built lazily**: it only happens the first time `read_var` /
`list_threads` / `backtrace` is used. A session that only reads SFRs and logs
stays at about 117 MB.

#### The fix and the measured result (2026-08-27)

Three things, all in `dwarftype.py`:

1. **The index stores only each DIE's offset within `.debug_info`, not the DIE
   object**; a query parses that one DIE on its own via `get_CU_containing()` +
   `get_DIE_from_refaddr()`.
2. **Release a CU's caches as soon as it has been scanned** (`_dielist` /
   `_diemap`, plus `_abbrev_table` and its entry in
   `DWARFInfo._abbrevtable_cache`); each query also releases the CUs it touched
   when it finishes.
3. **`gc.freeze()` for the duration of the scan** (wrapped in `try/finally`, so
   `unfreeze` always runs).

Point 3 only turned up once it was measured. DIEs' `_parent` / `_terminator`
point at each other in cycles, which only the cyclic collector can clean up, and
every time it runs it rescans everything that is **already alive** -- SVD's
78,000 objects slow the collection down, so garbage piles up. With just the first
two, the **final** RSS looks beautiful, but the peak during the scan was still
431 MB; `gc.freeze()` brings the peak down to 128 MB. **The final value and the
peak differ by 300 MB -- looking only at the final value would have you believe
it was already fixed.**

Same machine, same ELF, SVD loaded first in both cases:

| | Old | New |
|---|---|---|
| RSS once the index is built | 620.8 MB | **124.6 MB** |
| Peak during the scan | 620.8 MB | **127.9 MB** |
| Live objects | 3,413,429 | **81,676** |
| Time to build the index | 20.7 s | **16.8 s** |

Broken out, the cost of the index itself goes from **+500.1 MB to +8.1 MB**:

| Stage | RSS | Delta | Live objects |
|---|---|---|---|
| python + imports | 18.8 MB | | 11,240 |
| + `ElfInfo` (symtab) | 28.2 MB | +9.4 | 26,429 |
| + SVD (11,000 registers) | 116.5 MB | +88.3 | 78,131 |
| **+ DWARF type index** | **124.6 MB** | **+8.1** | **81,676** |

The price (all acceptable, measured): `describe` on 8 never-queried names goes
from 3 ms to 64 ms, and `is_ambiguous` + `variants` takes 47 ms. Querying the
same name again is **0 ms** -- `describe()`'s results are cached (capped at
`DESC_CACHE_MAX = 256`, for the same reason as §8.16). `threads.offsets` already
cached itself by build_id and is unaffected.

**Time actually dropped by 19%**, because those 3.4 million objects no longer
need allocating.

One thing to watch out for: `release_cu()` clears pyelftools' **private fields**.
If those names ever change nothing will error out -- it will just silently go
back to 500 MB. So `tests/offline/test_dwarftype.py` verifies directly that
"`_dielist` / `_diemap` / the abbrev cache really are empty after release", and
that "a failed scan still calls `unfreeze`". **Make it speak up, do not let it
just get slow.**

### 8.19 What `halt` / `resume` reported was an assumption, not a fact

After one full test run, `test_halt_time_send_shell_rejects_explicitly_instead_of_waiting_in_vain`
failed once (the next three runs could not reproduce it). Digging in, it was not a flaky test --
it was a real race:

- `pylink.halt()` **returns success/failure**, and `restart()` returns `False` when the core is not
  halted -- we were throwing both return values away.
- J-Link's halt is **asynchronous**; the call returning does not mean the core has entered debug state.
- `h_halt` went further and unconditionally did `return ok(halted=True)`.

So when halt did not take effect, the caller got "halted=True", while the next `send_shell`
saw a running core and therefore did not reject -- **two return values contradicting each other, and
the contradiction only becomes visible several layers later**.

Now `halt()` / `resume()` both poll to confirm the state (1 second timeout), and throw a `ProbeError`
with guidance if they cannot confirm; `h_halt` / `h_resume` report the actual value of `p.is_halted()`.
"Calling resume on something that was already running" is still a legitimate no-op, not a failure.

**This is the fourth bug of the same shape this round.** The other three are `wp_set` (armed nothing
yet reported a handle and the remaining quota), `rtt_write` (threw away "how many bytes actually got
written" and silently truncated the command), and the soak script's own `GetProcessMemoryInfo`
(no argtypes declared, the call fails and returns 0, which happens to look just like "memory did not
grow").

**General rule: any call that returns success/failure or a count must have its return value inspected,
and after "doing it" you must confirm the state really changed.** Bugs where failure looks like success
are an order of magnitude harder to find than ones that throw.

### 8.20 `west flash` returning 0 does not mean the CPU started running

One full test run had 32 failures, with the symptom that stage 3 said "no RTT data at all, check
`CONFIG_LOG_BACKEND_RTT=y` and whether the log buffer index is correct" -- pointing squarely at a
configuration problem. The real cause was that **the board was not running at all**.

The order in which it was tracked down (every step is self-verifying evidence):

1. `stage_verify(1)` said "flash on the board does not match the ELF, first difference at 0x00000000
   (ELF=0x00 board=0x08)" -- the board holds a different image.
2. Read the vector table: the ELF has `SP=0x1FFEEB00 / Reset=0x00007339`, the board has
   `SP=0x1FFE0408 / Reset=0x00001EF5`, a much smaller image.
3. On reflash, `west flash` printed **`Could not start CPU core. (ErrorCode: -1)`**
   and `Could not transfer JTAG data.`, **but rc was still 0**.
4. After flashing, `halted=True` -- the board sat in debug state, so of course RTT had no data.
5. After `reset(halt_after=false)`, all six stages passed and the log came back.

**`h_flash` used to look only at `rc`, so it reported `flashed=True` without mentioning that the target
was not running.** It now reads `is_halted()` once after reconnecting and scans the west output for
those two sentences; if either holds it attaches a `warning` stating plainly that "everything from
stage 3 on will fail, and the message will point at a configuration problem" and demanding a
`reset(halt_after=false)` first. When it cannot reconnect, `target_running` stays `None` -- that is
"don't know", not "not running".

**This is the fifth bug of the same shape this round.** The first four are in §8.19. This one is
especially worth recording, because the error message was not merely useless -- it **actively pointed
people in the wrong direction**, and CLAUDE.md opens by saying "an `err()` message that points the
wrong way is worse than no message at all".

### 8.21 `send_shell` gets fooled by a leftover prompt and reports "no response at all"

The read loop used to **end as soon as it saw a `$`**. But there is a time lag between the drain phase
and the target -- the first thing read may be a leftover prompt from the previous round, so the loop
ends immediately, `buf` holds nothing but the prompt, and after stripping the echo and the prompt it
becomes 0 lines.

Symptom: `kernel threads` intermittently returns 0 lines, while the stage 4 message says "check
`CONFIG_SHELL_BACKEND_RTT=y`, the shell buffer index, and whether the shell thread is still alive"
-- **once again pointing people at a configuration problem**. It showed up twice in full test runs and
was fine on every isolated rerun, so hardware tests cannot catch it reliably.

The fix: **a prompt only counts as "end of output" after we have seen our own echo**. A fallback is
kept for shells that do not echo -- after seeing the prompt, wait `_SHELL_ECHO_GRACE_S` (0.4 seconds)
more, and if nothing new arrives, accept it.

**Intermittent bugs must be pinned down deterministically offline.** `tests/offline/test_shell.py`
reproduces it with a fake probe that "spits out a leftover prompt on the first read and delivers the
real output several reads later" -- verified: revert the fix and that test fails with exactly the same
symptom (`count == 0`). Another test checks that a non-echoing shell does not wait out the full timeout.

### 8.22 Probe selection has two paths, and `west flash` is the one that got missed

After a second J-Link was plugged in, the full test suite went from 420 all-green to **40 failures**.
The failure messages were `read_var`'s `KeyError: 'type'` and `KeyError: 'value'` -- which looks like
type resolution broke. The real cause was **firmware on the board not matching the ELF**:
`stage_verify(1)` spelled it out the moment it was asked (`ELF=0x00 board=0x08`).

Digging in, the arguments `h_flash` assembled were:

```python
args = ["flash", "-d", str(bd), "--runner", "jlink"]
```

**`SESSION.probe_serial` was not passed to west.** Our own path (pylink) refuses when several probes
are attached, but `west flash` is **another process and another probe selection** -- the guard only
covered one of the paths, and the one it missed is the **writing** one: picking wrong means flashing
the firmware into a different board.

Measured "what does the DLL do when no serial is specified": `jl.open()` (no serial, two probes online)
**does not come back for over 120 seconds**, with no visible dialog and no error. So the symptom is not
"picked the wrong one" but "hung" -- that test round took 613 seconds (normally 470 seconds), and the
extra time was exactly this.

The fix: when `SESSION.probe_serial` has a value, append `--dev-id <serial>` (a number gets read as a
serial by the jlink runner and turned into `-SelectEmuBySN`).

**General rule: the same "do not guess" guard has to cover every path that can select hardware.**
Guarding only the API you call yourself is not enough -- external tools (west / e2studio / RTT Viewer)
each make their own selection.

### 8.23 The ZLP patch and other USB classes: an A/B comparison

The FSP ZLP fix from §8.10 had only ever been verified on CDC ACM, and "does it affect other classes"
sat on the unverified list. On 2026-08-26 a second class (MSC + RAM disk) was added and measured.

**The method is A/B, not inference.** The same firmware built twice, differing only in whether the FSP
patch is present, with `g_pipe_cfg` read from the board both times (the FSP driver's own pipe state,
its address looked up from DWARF):

| pipe | endpoint | with patch | patch reverted |
|---|---|---|---|
| 2 | `0x02` MSC bulk OUT | len=512 rem=481 buf=NULL | **identical** |
| 3 | `0x83` MSC bulk IN | len=512 rem=0 buf=NULL | **identical** |
| 5 | `0x82` CDC bulk IN | len=0 **buf=NULL** (complete) | len=0 **buf!=NULL** (stuck) |

Two sentences of conclusion: **the patch has no effect whatsoever on MSC**; **the patch's effect shows
up precisely and only on that `length == 0` CDC pipe**, exactly where it belongs. That `length=0`
transfer on pipe5 is the ZLP itself, and once the patch is reverted it just sits there and never moves
-- far clearer than "CDC seems to have stopped working".

The patch itself was strengthened this round too: it used to wait only for FRDY, not for CURPIPE.
Writing `*d0fifosel = num` does not take effect immediately, and the FRDY read during that window
belongs to the **previous pipe**; if it happens to be 1, BVAL gets written before the switch completes,
**submitting the zero-length packet to a different pipe**, with no sign of it. It now calls the driver's
own `pipe_wait_for_ready()`, the same handshake the data path (`pipe_xfer_in`) uses.

### 8.24 MSC media access never completes (a separate matter, unrelated to this project)

Found in passing in the same round, **unrelated to the ZLP patch** (the A/B above proves it):

- Small transfers are fine -- INQUIRY (36 bytes) and READ CAPACITY (8 bytes) both come back, and
  Windows recognizes `Zephyr RAMDisk` with the correct capacity.
- The moment the host actually reads the media (READ(10), a 512-byte data stage) it times out, the log
  shows `request ep 0x83, len 512 cancelled` followed by `Bulk-Only Mass Storage Reset`, and
  `usb_reset_count` climbs steadily.
- **The board side is perfectly healthy** -- every thread PENDING (`udc` is not busy-waiting), ticks
  keep advancing, and `g_pipe_cfg` shows the 31-byte CBW was received correctly (the short packet did
  end the transfer).

The root cause was not chased further -- that belongs to Zephyr / FSP's RA UDC driver, outside this
project's scope. It is recorded here because **the next person running MSC on RA will hit it, and the
symptom (Windows Explorer hanging) points nowhere near the USB driver**.

One test-environment trap alongside it: **repeatedly resetting the board with the USB cable plugged in
will wedge Windows' storage stack** -- after that, every query touching the media (`Get-Disk`,
`Win32_LogicalDisk`) never returns, reflashing the firmware does not clear it, and only unplugging and
replugging the USB cable recovers.

### 8.25 J6 (USBHS): High Speed does not survive a hub

After switching to J6 (`&usbhs`), High Speed enumeration kept failing and Windows reported
`Unknown USB Device (Device Descriptor Request Failed)` -- and the stage that sentence points at is
wrong. The actual situation was dug out of registers and driver memory:

| fact | evidence |
|---|---|
| HS speed negotiation succeeded | `DVSTCTR0.RHST = 3` |
| host to device works | every SETUP decodes fully into `USBREQ/USBVAL/USBLENG` |
| **device to host: not one packet succeeded** | `g_pipe_cfg[1].pipe[0].buf` non-NULL the whole time |
| PHY is fine | `PLLSTA.PLLLOCK=1`, `LPSTS.SUSPENDM=1`, `SYSCFG.HSE=1` |

The failure shape is **one-directional: only the transmit side is broken**.

**What tells them apart is `pipe->buf`, not an interrupt flag.** `pipe0_xfer_in()` zeroes `remaining`
as soon as it has written the FIFO, but `buf` is only set to NULL on the next interrupt (when the
buffer is genuinely empty). Partway through I judged "did it go out" from `INTSTS0.BEMP` and drew the
wrong conclusion -- that is a **summary flag**, it gets triggered by other pipes, and it looks like
"the data got there, the problem is further along", the exact opposite direction.

Hypotheses ruled out (all measured, not inferred):

1. **PHY clock selection** -- `CLKSEL=3` corresponds to a 24 MHz XTAL, which is correct per FSP's own
   table (`r_usb_device_cfg.h`).
2. **FIFO write offset** -- `r_usb_device.c` uses `fifo+2` for HS while the same HAL's
   `r_usb_host.c` uses `fifo+0`, which looks like a bug. **Ruled out**: `USB_IS_USBHS()` tests the
   module_number, not the negotiated speed, so J6 running full-speed goes through **exactly the same
   code and the same `+2`**, and that works. Changing it to `+0` measurably broke something that was
   right.
3. **Termination resistance calibration never ran** -- `PHYSET.REPSTART` is bit 11 and its encoding is
   inverted (**0 = force start**), and it is currently 0.

**Conclusion: it is the hub, the software is fine.** After plugging J6 straight into the PC (bypassing
that Realtek USB 2.0 hub), High Speed enumerated on the first try:

| | through the hub | direct to PC |
|---|---|---|
| `usb_reset_count` | gave up after 13 | **1** |
| `usb_configured` | 0 | **1** |
| control transfer's `pipe->buf` | non-NULL the whole time | **NULL (complete)** |
| `RHST` | 3 | 3 |
| host side | no COM port | **COM4, echo and beacon both work** |

**`RHST=3` is identical on both sides -- successful speed negotiation does not mean data gets through.**
This is the easiest thing to misjudge in the whole investigation: seeing "HS negotiation succeeded"
makes it natural to look higher up the stack, but what actually tells them apart is whether
`pipe->buf` becomes NULL.

It also explains that "only the transmit direction is broken" shape: the device's HS transmit signal
degrades through the hub until the host cannot decode it, while the host's transmit signal is stronger
so the device receives it fine.

**General rule: Full Speed getting through cannot be used to infer HS should get through too**,
12 Mbps and 480 Mbps differ by two orders of magnitude in what they demand of cables and hubs. To use
J6's High Speed, connect directly, or set `maximum-speed = "full-speed"` (same controller, no material
difference for shell / log).

### 8.26 Two traps when changing USB port

**The UDC node must go through an alias.** `main.c` used to hardcode `DT_NODELABEL(usbfs_udc)`, so
changing port meant changing both the overlay and the app. After switching to `DT_ALIAS(app_udc)`, only
the overlay changes.

**The HS configuration must ask runtime capability, not judge from Kconfig.**
`CONFIG_UDC_DRIVER_HIGH_SPEED_SUPPORT_ENABLED` means "the driver is usbhs", not "we are running high
speed this time" -- it is still `y` when devicetree is set to full-speed, so
`usbd_add_configuration(USBD_SPEED_HS)` returns `-ENOTSUP` and the whole `usb_start()` fails.
**The symptom is just "the host does not see the device", which looks exactly like the port not being
connected at all.** It was distinguishable only because the firmware stores the return value in
`usb_init_err` (-134). It now uses `usbd_caps_speed()`.

### 8.27 FSP modifications are managed by `west patch`

Before this, the ZLP patch (§8.10) was kept only by an `r_usb_device.c.orig` backup file and the docs.
One `west update` and it is gone, **and the symptom is "USB CDC ACM is completely unresponsive", with
no error message at all** -- which sends people off to check the overlay and prj.conf, pointing the
wrong way once again.

It now lives in `<app>/zephyr/patches.yml` + `zephyr/patches/`. The app is outside the
workspace, so it is specified with an absolute path rather than `-sm` (`src_module` gets resolved as a
path relative to topdir, and an app outside the workspace is not found):

```bash
west patch -w C:/zephyr   -b <app>/zephyr/patches -l <app>/zephyr/patches.yml apply -r
```

**Acceptance is "actually wash it away and put it back"**, not checking whether the file exists:
`git checkout` to revert -> confirm the patch marker is gone and the originally inverted guard is back
-> `west patch apply` -> confirm the marker is back -> rebuild -> flash ->
**the host actually receives CDC ACM's echo and `beacon 0`**. That last step is the point:
`beacon 0` is the first IN transfer after DTR, that is, the very ZLP that used to deadlock.

Three traps stepped on:

1. **Options go before the subcommand** -- `west patch -w ... apply`, not
   `west patch apply -w ...` (the latter reports unexpected arguments).
2. **`patches.yml` can only be ASCII.** west opens it with the system default encoding, and under
   cp950 any Chinese in it is an immediate `UnicodeDecodeError`, before it has even looked at the
   content. This is the same class of problem as §8.4, except this time the one stepping on the mine
   is a third-party tool we cannot change and can only accommodate.
   The patch file itself is read as UTF-8, so Chinese comments inside it are fine.
3. **`sha256sum` is not the file's raw hash.** west's `get_file_sha256sum()` reads it as UTF-8 text,
   normalizes line endings to `\n`, then encodes back to UTF-8 before hashing. On this machine `git diff`
   output is pure LF so the two computations happen to agree -- **that is a coincidence, and on a
   machine with `core.autocrlf` configured it will not match**, so use west's computation.

While at it, `bsp_mcu_ofs_cfg.h` was reverted: that change was **comments only** (the value of
`OFS_IWDT` is still the Zephyr default), the conclusion was already in §8.14, and keeping it in a file
that gets washed away is unreliable. The two `.orig` backups were deleted too -- the original versions
are in git, and the patch is the source of truth.

### 8.28 434 tests all green, and every single `tools/call` was broken

Asked "this project is pretty much verified by now, right?", so I went looking for a layer that had
never been touched. There was one: `main()` / `stdio_server()`. Every test calls `server.call_tool()`
directly.

Opening a process and speaking real JSON-RPC once gave:

```
initialize  : zephyr-ra-mcp (protocol 2024-11-05)        OK
tools/list  : 8 tools (stage 0, gating correct)          OK
tools/call  : {"isError": true,
               "text": "object NoneType can't be used in 'await' expression"}
```

**`@app.call_tool()` was attached to `_check_args`, not to `call_tool`.**
`_check_args` is a synchronous argument-checking function that returns `None` when the arguments are
fine -- mcp takes that `None` and awaits it, so every tool call ends in a TypeError. The gating check,
`HANDLERS` dispatch, `ok()` / `err()`, stuck detection, session saving -- the entire path was never
walked even once.

Which is to say: this MCP server had never actually been usable by any MCP client.
Every acceptance item in Phase A-F held, because they all went through `server.call_tool()`.

**The lesson is not "add tests", it is "ask which layer has no tests".** The confidence those 434 tests
gave was real, but its scope **stopped exactly one layer below transport** -- and that layer is the
product itself. This project has been recording "failure looks like success" all along; this is the
same shape applied to the whole system: tests all green, docs thorough, hardware verified, and what
the user receives is completely broken.

The fix was to move the decorator onto `call_tool` and pass `validate_input=False`: mcp by default runs
a jsonschema pass first, whose message is an English `Input validation error: ...` with no "what can I
do next", and which **cannot block extra arguments** (which is one of the reasons `_check_args`
exists). Let `_check_args` be the one and only gate.

`tests/offline/test_transport.py` now goes through the handler actually registered in
`app.request_handlers`, and finally opens a real process to run initialize -> tools/list ->
tools/call -> stage_verify -> tools/list (confirming the list really grew).

Fixed alongside it, another thing visible only with a real client: `Server("zephyr-ra-mcp")`
had no `version`, so mcp filled `serverInfo` with **its own** version -- the client displayed
"zephyr-ra-mcp 1.29.0", a number that looks plausible and is actually the SDK version.

After the fix, the "real client + real board" combination was run to make up for it (every prior
acceptance item went through either `server.call_tool()` or a mock), with an external process driving
the whole thing over JSON-RPC:

```
initialize : zephyr-ra-mcp 0.1.0
connect    : Cortex-M4 cpuid=0x410FC241 probe=<serial>
             debug_resources={'breakpoints': 6, 'watchpoints': 4,
                              'fp_ctrl': '0x00000261'}
             vector_catch={'armed': True, 'demcr': '0x010005F0'}
stage 0–5  : all passed
tools/list : 8 → 25 (gating holds on a real client too)
read_var   : SystemCoreClock = 120,000,000 (uint32_t)
read_sfr   : PORT4.PODR = 0x0000
read_log   : [00:03:33.236,000] <inf> main: tick 213
send_shell : Zephyr version 4.4.99
```

The full test suite (hardware included) in the same round was **443 passed / 3 skipped, 9 min 43 s**.

### 8.29 `ZEPHYR_RA_MOCK=1` dies the moment it connects

Only after fixing 8.28 did the next one become visible: mock mode's `connect` returned
"unexpected error: AttributeError: 'MockProbe' object has no attribute
'detect_debug_resources'".

`detect_debug_resources()` (added when the hardcoded 8 BP was changed to asking `FP_CTRL` / `DWT_CTRL`)
was only added to `JLinkProbe`. The `Probe` ABC never declared it at all, so
**the abstract-method check cannot catch it** -- MockProbe has no unimplemented abstract methods.

And every offline test constructs **`MockProbe()` directly**, bypassing `connect`, so this path
had never been walked. README and CLAUDE.md both say "Phase A-E can all be developed without hardware",
and that mode died on the very first step of `connect`.

The fix: `detect_debug_resources` moved to the `Probe` base (it only uses `read_u32`, and never had
anything J-Link-specific about it), and MockProbe's `FP_CTRL` / `DWT_CTRL` were filled with sensible
values -- filling in 0 would fall back to the default 8 / 4, which is precisely the hardcoding that was
removed, meaning mock mode could never verify whether the bit decoding is right.

The test that pins it down is `test_the_two_probes_public_interfaces_must_match`: the sets of public
methods on both sides must be identical. This is more durable than adding ABC declarations one by one
-- next time someone adds something to JLinkProbe only, it will say straight out which one is missing.

### 8.30 The gating computed perfectly, and the client could never see it

After fixing 8.28, ask again: "which layer has never been verified?" There is
one: **whether the client ever asks for `tools/list` a second time**.

What we had verified was "ask again after the stage advances and you get more"
(8 -> 25, true on the real board too). What we had never verified was whether
anything **makes it ask again**. Look at the actual handshake:

```
capabilities : {"tools": {"listChanged": false}}      <- explicitly says "this list will not change"
tools/list   : 8
stage_verify : passed=True
notification : (none)
```

A real client asks `tools/list` exactly once after initialize, and from then on
uses its own cached copy. On top of that we actively declared
`listChanged: false`, which guarantees it never needs to ask again. So the 17
tools unlocked by stage progression **never exist as far as the client is
concerned** -- while on the server side everything looks fine: `list_tools()`
computes correctly against the current stage every single time, only nobody
asks any more.

D3 (dynamic gating) is the design core of this project; in this state it may as
well not exist.

**This is the same shape as 8.28, just one level higher.** 8.28 was "the tests
stop below the transport"; this one is "the tests stop below the client's
behavior": we verified whether the server answers correctly when asked, and
never verified whether that conversation actually happens. Neither time was it
"one missing test" -- both times it was **drawing the verification boundary on
our own side**.

The fix has two parts: declare the capability with
`create_initialization_options(NotificationOptions(tools_changed=True))`, and
have `call_tool`'s `finally` compare the visible tool set before and after the
call, sending `send_tool_list_changed()` when it changed.

Compare sets rather than intercepting `stage_verify`: other things move the
stage too -- `build` (falls back to stage 1 on success), `stage_override`,
`connect` / `disconnect` -- and missing any one of them fails silently.
**Do not notify when nothing changed** -- notifying on every call forces the
client to re-pull all 25 schemas, the most expensive response in the project.

When there is no request context (tests calling `call_tool()` directly)
`app.request_context` raises `LookupError`; that is not an error, just nobody
to notify, so catching it is enough. **Do not catch it as `except Exception`**
-- a genuine send failure would get swallowed along with it, and the symptom
would once again be "gating is not working".

After the fix it was verified with a real Claude Code client (2026-08-27,
another session). That is the only way to verify this -- what has to be
verified is the client's behavior, and a client simulated from outside does not
count:

```
start             : 8 tools (connect / disconnect / status / reset /
                    read_core_regs / stage_status / stage_verify /
                    stage_override), no read_kconfig
connect           : Cortex-M4, 6 BP / 4 WP, rtt_addr 0x1FFE1010,
                    log_buffer 0 / shell_buffer 1
stage_verify(0)   : passed=True, new_stage=1
read_kconfig      : **callable**, no session restart, no manual reconnect
after             : 12 tools, newly added build / flash / read_devicetree /
                    read_kconfig
client UI         : explicitly sent a "new tools available" notification and listed those 4 names
```

That is: the notification arrived, the client re-pulled, and the difference was
computed. D3 reaches the user.

Note it is **12, not 25**: stage 1 unlocks only 4; the rest need stage-by-stage
progression. Also, after `disconnect` the stage is still 1 and the tools are
still 12 -- stage progress is persisted in `session.json`, which is designed
behavior, not a missed notification.

### 8.32 `read_kconfig`'s default build_dir is guaranteed to miss

Caught in the same round of verification: `_resolve_build_dir()`'s order is
"explicitly given -> built by this session -> `cwd/build`". A session that only
connected and never built lands on the last one, and under a freestanding
layout (app in `Documents\`, workspace in `C:/zephyr`) that path **cannot
exist** -- the default usage of `read_kconfig` always fails.

And `connect` had received `elf_path` at the time; the information was there
all along. Zephyr's output is always `<build_dir>/zephyr/zephyr.elf`, so
build_dir is two levels up.

The fix inserts a derivation from `SESSION.elf_path` before `cwd/build`.
**Only derive when the path really looks like `.../zephyr/zephyr.elf`** --
guessing one directory wrong would make `read_kconfig` return another
firmware's configuration, which is far worse than not finding the file (the
same shape as §8.20: it reads, the value is wrong, and nothing complains).

This bug did not fail silently; the error message already said "build first, or
specify the location with build_dir", which points the right way. But
**what we can compute ourselves should not be demanded of the caller**.

### 8.31 The command on README's first line had never been run by anyone

Only when writing `.mcp.json` did it surface: `pip install -e .` had never been
run, the package was not in the venv. The tests kept passing because
`tests/conftest.py` pushes `src/` into `sys.path` itself, and every manual
verification was `python -m zephyr_ra_mcp.server` with `PYTHONPATH`.

Which means the `zephyr-ra-mcp` entry point declared by `[project.scripts]`
**had never once existed** -- and that is exactly what any client config file
puts in `command`.

This is the same family as 8.28 / 8.30: **the path the docs describe has never
been walked**. What the three have in common is not "not enough tests", it is
that the entry point used for verification is not the entry point the user uses
-- we went in through `sys.path` the whole time, the user goes in through an
installed executable.

**Still unguarded until 2026-08-30.** Auditing which §8 claims have anything
running against them turned this one up: `test_stdio_end_to_end_handshake`
(added for §8.28, precisely because "the path the docs describe has never been
walked") spawns `[sys.executable, "-m", "zephyr_ra_mcp.server"]` with
`PYTHONPATH` set -- the module path, not the console script. So the very test
written to stop this family of bug walked past this instance of it for months.

`test_the_installed_console_script_starts` now launches the installed
executable with `PYTHONPATH` removed and completes an `initialize` handshake.
It **skips** when the distribution is not installed (working from a source tree
is legitimate) and **fails** when it is installed and the script is missing or
will not start -- that being the broken state, and otherwise invisible. It also
compares the reported version against the source tree, which catches an
editable install that has come adrift.

All three ways it can be broken have been forced and each fails with a message
about the consequence rather than the errno:

| forced | reported as |
|---|---|
| script missing | "the distribution is installed but its console script is missing" |
| present but not runnable | "exists but cannot be launched (WinError 193)" |
| starts and stays quiet | "started but never answered initialize (killed after 30 s)" |

Renaming the real executable is impossible while a server runs from it -- the
file is locked -- but **copying it is not**, so the broken cases are built in a
temp directory and discovery is pointed there.

**Attempting that mutation is what found the real defect.** The third case used
to hang forever: `p.stdout.readline()` returns `""` only when the child has
**died**, so a server that starts and then says nothing blocks the read with no
timeout anywhere. On CI that reads as "slow", not as "broken" -- the same shape
as §8.28 and §8.30, where the wrong thing was being verified rather than
nothing being verified. Both stdio handshakes now start a watchdog that kills
the process after 30 s, and the failure message distinguishes "exited" from
"hung and we killed it", because those have different causes.

The launch failure also used to escape as a bare `OSError` from `Popen` -- true,
and silent about what it means for the caller. It is now an assertion that says
a client's `command` points here and the only symptom will be the server
missing from the list.

One more thing that fails silently: Windows paths in `.mcp.json` must use
forward slashes. Backslash is an escape character in JSON, and `"C:\zephyr"`
one character short means the whole config fails to parse -- while the symptom
is merely that the server does not appear in the list, with no error message
pointing at the config file.

### 8.33 The verifier itself points people the wrong way 30% of the time

`stage 3` (log liveness) used to be: read once -> sleep 1.2 seconds -> read
again -> compare the max timestamps of the two. And the firmware **logs only
one line per second** -- when the second window misses the next tick it comes
back empty, so the verdict became:

```
Log is being received but timestamps are not advancing (stuck at 53.220s).
The target may be halted, crashed, or stuck in an unschedulable state.
```

The board was perfectly fine and the next attempt passed. Measured: 2 wrong out
of 6. **That message violates a rule this project set for itself**: halt is
screened out above it, so "crashed" is a guess, and it was written as a
conclusion.

Switching to polling hit a second pitfall: when **the first read is empty**
(the cursor was just drained, entirely normal), the shape "compare the second
against the first" does not hold at all, so it fails unconditionally --
measured 3 wrong out of 6, worse than before. It now **accumulates every
timestamp seen across the whole observation window and checks max > min**,
which covers both cases naturally. Measured 12/12.

The same round also found that `stage 4` (shell) occasionally gets no response
at all in the "`crash stack` -> reset -> climb stages" scenario, and the
message again points at CONFIG / buffer index -- while the configuration was
correct all along (the other 448 tests in the same round all passed). A
targeted attempt to reproduce it 22 times never triggered it once, so it is low
probability. It now retries at most 2 times, **and on success the evidence says
"responded only on attempt 2"** -- retrying is not hiding the problem; "passed
on the 2nd try" and "passed on the 1st try" are different facts.

#### Why this survived so long

**The verifiers had no offline tests at all.** The only place that ran them was
`tests/hw/`, at a cost of 8 minutes plus a board -- and in those 8 minutes each
verifier runs only a few times, so a 30% failure rate can still stay invisible
for several rounds in a row. `tests/offline/test_verifiers.py` fills in this
layer.

And the reason it got dug up was another fix: `climb_to()` in
`tests/support.py` used to **throw away `stage_verify`'s return value**, so
when one stage did not pass, climb silently stopped there and still returned a
number. The real failure showed up a few lines later wearing a completely
different face -- "tool 'send_shell' is not available at the current stage (3)"
-- pointing people at gating.

A call that reports success or failure whose caller does not look at the return
value is the same family as `rtt_write` silently truncating a command (§8.8)
and `h_flash` reporting `flashed=True` while the board sits halted (§8.20). The
difference is that this time it lived inside a **test utility**, so what it
forged was not functionality but the **direction of diagnosis**.

### 8.34 The remaining seven tools had hardware tests only, and filling that in shook out four bugs

Continuing the question from §8.28 (which layer has never been touched), we
counted which tests touch each of the 31 tools; the remaining seven appear only
in `tests/hw/`: `disconnect`, `list_sfr`, `list_threads`, `read_devicetree`,
`read_kconfig`, `stage_override`, `write_sfr`.

What is worth recording is **why those seven**. The modules underneath them all
have good coverage -- `svd.py` has 20 tests, `threads.py` has 13, the dts
parser in `building.py` has 9. What was untested is the **handler layer
itself**: how arguments arrive, what comes back when nothing is found, whether
a write is confirmed. So "this feature has tests" is true, and that sentence
**does not cover what happens when this tool is called**. Same shape as §8.28,
just moved up one level.

All four bugs are "failure that looks like success":

**`stage_override` accepted an unrecognized stage_key.** For a key it does not
recognize `available_tools()` does `BY_KEY.get(key)`, gets None and continues
-- skipping silently. So `stage_override(stage_key="log_backend")` reports
success and stores it into `stage_overrides`, while not a single tool gets
unlocked. The caller can then only start suspecting gating is broken, or worse:
assume that tool never existed. It now refuses and lists the nine stages.
`unlocked` was added along with it -- overriding a stage that already passed
adds nothing, and `available_tools` has twenty-odd entries, so making the
caller diff it themselves to find out whether anything happened is the same as
saying nothing.

**`read_kconfig` could not see `# CONFIG_X is not set`.** The loop only
recognized `line.startswith("CONFIG_")`, and that `.config` measured **878
lines** in the commented-out shape. The consequence: asking for
`LOG_BACKEND_RTT_MODE_OVERWRITE` gets `count: 0`, **exactly the same** as the
response to a typo. And the next step for those two is the opposite -- the
correct answer for the former is "it exists, the value is n, turn it on in
prj.conf", which is precisely the advice §8.7 gives. Now `is not set` counts as
a hit too (the value represented as `n`, listed separately under `not_set`),
and when there genuinely is not a single one it raises an error and states both
possibilities: a typo, or **a dependency is unmet so it is not in this
`.config` at all** (adding the latter to prj.conf does nothing, it is silently
ignored).

**`write_sfr` never read back.** The returned `new` is **the value it intended
to write**, not the value after the write. There are plenty of reasons a
peripheral register will not take a write: the module is in module stop, the
register is PRCR protected, the bits are read-only or write-1-to-clear -- none
of which raises an error. `write_var` had been doing readback comparison all
along; `write_sfr` was not. It now always reads back, and states "nothing went
in at all" (`readback == old`, almost certainly the whole register is
unwritable) separately from "some bits differ" (usually normal hardware
semantics). The `"ok": True` was also removed from the return -- the call
succeeding and "it got written" are two different things, and side by side the
former buries the latter.

**`disconnect` could never come back once the probe threw.** `PROBE.disconnect()`
does throw (USB unplugged, DLL wedged). It used to not be caught, so the
exception propagated up as an "unexpected error", and at that point
`_pump_stop()` had already run, `PROBE` was still there, and
`SESSION.connected` was still True -- `status` reported "connected, pump
stopped", the log never advanced again, and nothing could say why. What is
more, every later `disconnect` threw the same exception on the same line,
leaving only a process restart. **Releasing the probe is an action that does
not need the other side's consent**: state is now always cleaned up, and the
failure is reported honestly in `probe_error`. The inline disconnect logic in
`h_flash` was moved onto the same `_release_probe()`, which also lets "could
not release it but flashed anyway" be stated -- when the device cannot be
acquired, J-Link's error message looks like a hardware fault.

While at it, the four places that read build outputs with
`read_text(errors="replace")` got `encoding="utf-8"` added.
`errors="replace"` stops exceptions but does not stop **the content being
decoded wrongly as cp950**, and two of those places are exactly the part
`connect` uses to detect the RTT buffer index -- reading the wrong channel is
the kind of error that fails silently. The unspecified-encoding fallback for
`session.json` was left deliberately (for reading old files), with a comment
explaining it.

`tests/offline/test_handlers.py` (25 of them) pins down every one of the above.

### 8.35 The data is in the target's RAM, and J-Link's RTT channel will not hand it over

Running the hardware tests after finishing §8.34, four tests failed at once,
all with the same message:

```
`kernel version` was sent 2 times with no response at all. Check
CONFIG_SHELL_BACKEND_RTT=y, the shell buffer index, and whether the shell
thread is still alive.
```

This is exactly the "low probability" thing recorded in §8.33 that would not
reproduce in 22 attempts at the time. This time, looping over the sequence
`reset(halt_after=false)` -> wait 2 seconds -> `kernel version`, **it
reproduced at 1/25**, and later measured a stable 5/200 and 5/150 (about
2.5-3%).

#### The chain of evidence

Rather than guessing, read the RTT control block directly (`char acID[16]; int
MaxUp; int MaxDown;` then 24 bytes per buffer: `sName, pBuffer, SizeOfBuffer,
WrOff, RdOff, Flags`):

| Observation | What it rules out |
|---|---|
| down[shell] `wr == rd == 15` | The command arrived, and the target consumed it |
| up[shell] `wr=78 rd=0` | The target **did respond**; 78 bytes sit there untaken |
| up[log] `wr=1199 rd=0` | Not one buffer's problem -- the whole session stopped |
| bare read for 5 more seconds after the timeout | 0 bytes -- not "it arrives later" |
| `list_threads` | `shell_rtt` alive and PENDING (normally waiting for input) |

In other words: **the firmware is entirely correct, and the error message tells
you to go change the firmware configuration.**

#### The approaches that do not recover it

| Approach | Result |
|---|---|
| `rtt_start` once more | No effect (the DLL simply ignores a repeated START) |
| `rtt_stop` + `rtt_start` | 0/5 |
| `disconnect` + `connect` | **1/5** |
| Move it straight out of memory | **5/5, complete** |

The fact that reconnecting only succeeded 1/5 is itself the answer:
**pylink's J-Link DLL is shared within the process**, and closing the
connection does not reset its internal RTT state. What actually clears it is
the next target reset -- so the next round is fine, and that is exactly why it
looks "random".

There is only one mechanistically coherent explanation: a target reset zeroes
the control block's WrOff/RdOff and starts over while the DLL keeps its own
copy; the re-synchronization between the two has a race, and losing it stops
the whole session from delivering until the next reset.

#### Preventing it beforehand does not work either (A/B, 300 rounds)

Everything in the table above is "patch it up after it gets stuck". There is
one more plausible-looking path we had not tried: since the breakage is in the
re-synchronization after reset, **actively tell the DLL to re-sync after every
reset** so it never gets stuck in the first place. If this worked, the whole
fallback could be deleted.

The two groups ran alternately (same process, same board, to avoid drift caused
by USB scheduling and host load), with the memory fallback's threshold set to
never -- otherwise what gets measured is the fallback's effect rather than the
DLL's behavior:

| Group | What happens after reset | Result |
|---|---|---|
| A | Nothing | 2/150 |
| B | `rtt_stop` + `rtt_start` | 5/150 |

**No effect** (B is slightly worse, but at this scale that is noise, Fisher
test p~=0.45; the two combined, 7/300, are consistent with the 2-3% recorded
earlier). All six failures had `pending` of 78 bytes, identical to the
baseline.

So everything doable on the DLL's side has been tried: re-sync beforehand,
re-sync afterwards, reconnect -- none of the three works. The fallback stays.

#### It does not happen on Target C at all

The same experiment, 8 hours on Target C: **2,820 reset + `send_shell` rounds,
0 silences, and the memory fallback never fired once.**

At Target A's rate (2/150 = 1.33%) that run should have produced about 37
failures. The probability of seeing none is roughly `e^-37.5`, so this is not
the same phenomenon at a different sample size -- it is a difference of orders
of magnitude between the two boards.

**Do not read this as "the fallback was unnecessary".** It is doing nothing on
this board, and it is load-bearing on Target A, where the alternative is the
log and shell both going silent with the data visible in the control block. The
useful conclusion is narrower and more actionable: **this failure lives in the
combination of DLL and board, not in the protocol**, so a stall observed
somewhere new should be attributed to that pairing before anything in this
codebase is suspected. It also means Target C is the wrong board on which to
test changes to the fallback -- there is nothing there to trigger it.

#### The fix: if the DLL will not hand it over, move it ourselves

The SEGGER RTT protocol itself is simple -- `pBuffer[RdOff:WrOff]` is the data,
and after taking it you write `RdOff` back. **It needs only memory access, and
memory access is fine while this is happening** (it is exactly what we used to
read WrOff/RdOff).

So `JLinkProbe.rtt_read` became: the DLL returns empty -> if empty reads have
already run for more than 0.5 seconds and the control block says there is data
-> move it directly. Both conditions are indispensable:

- **Empty reads are normal** (4-7 in a row during normal operation), and asking
  the control block every time would add dozens of memory round trips per
  second while the pump is idle (2.4 ms each, see §8.3).
- **If the control block says there is nothing, there really is nothing** --
  without this condition it turns into reimplementing all of RTT over another
  path, which is a different decision, not a bug fix.

It was deliberately **not** changed to always go through memory. The current
design (D1/D7) is unchanged; the fallback only kicks in when the DLL can be
proven stuck.

Acceptance has to look at more than "no failures" -- "did not happen" and
"happened but was caught" are two different things. So `_rtt_stuck_recoveries`
is recorded alongside: **0/150 failures, the fallback fired 12 times, spread
over 4 rounds**. That is, this failure mode still occurs at its original
frequency; it is just caught every time now.

#### Two misleading messages fixed along the way

This bug survived so long because two places gave a concrete but wrong
direction when things went "silent":

- `send_shell` returns 0 lines -> the verifier says "check
  CONFIG_SHELL_BACKEND_RTT". It now asks the control block first, and if there
  is data it says "the target did respond, the host side did not receive it",
  and explicitly says **not** to go change that setting.
- `read_log`'s `silence_diagnosis` uses `read_u32(CPUID)` to confirm the link
  -- and under this failure mode the link is perfectly fine, so it reports "the
  link is fine" and the caller can only infer the firmware stopped logging. It
  now also reports how many bytes have piled up in the up-buffer.

`Probe.rtt_pending()` is what these two share, and it lives in the base class
(it only uses `read_mem`, and both probes must have it -- §8.29). It returns
`None` to mean "do not know", not 0: collapsing "there is no data" and "do not
know whether there is data" into the same value would destroy the only reason
it exists.

#### Its relationship to §8.7

Those 1199 bytes are **the entire boot log** (starting at
`[00:00:00.051,000] <inf> phy_mii`). §8.7 says "log during a period with no
host attached is lost and unrecoverable" -- this time the symptom was
identical, and the log was sitting safely in the target's RAM the whole time.
The two must be kept apart: §8.7 is the **target side** discarding because the
buffer filled up (genuinely unrecoverable), this is the **host side** not
fetching it (recoverable). `rtt_pending` happens to be the tool that tells
these two apart.


### 8.36 First full run on the second chip (Cortex-M33) shook out two bugs that can never be seen on the M4

On 2026-08-28 we hooked up **Target B** (a Cortex-M33 reference kit,
an Armv8-M part). Until then the gap in the docs -- "M33 has only had its CPUID
decoding verified" -- had been hanging there. This time stage 0-6 were run all the way through,
and the fault path was verified along the way.

#### First, confirm what was originally on the board

From the factory it is a **bare-metal FSP 6.3.0 program, only 6.3 KB** (98% of flash is 0xFF),
no RTT. The entire code flash / data flash / option-setting memory was backed up first
(a per-board factory-firmware backup directory). **The option area must be backed up up to 0x0100A300**:
the image writes `.option_setting_ofs1_sec` (0x0100A200) and `_sel` (0x0100A280); backing up
only the 256 bytes at 0x0100A100 misses them. After actually diffing, the values on both sides
are identical (OFS0 `0xFFFFFFFF`, OFS1_SEC `0xFFFFFDFF`, OFS1_SEL `0xFFFFF8F8`),
so flashing did not touch the option bytes -- but that is **a conclusion from a diff, not an assumption**.

A correction to a test assumption: **on RA, address 0 is flash, and reading 0 does not fault.**
A "null deref" has to be triggered with a write. Likewise `0x60000000` reads back 0 on Target B
without faulting, so it cannot be used as an "unmapped address" test.

#### The firmware used

Target B gets its own app directory (like Target A's, it lives outside the workspace;
build dir is a separate `build_<target>` -- **do not use `C:/zephyr/build`**,
that is Target A's build, which `tests/fixtures/` is tied to). Target A's `prj.conf` was
deliberately not copied over: that board's ethernet and USB HS do not exist here. What was kept
is the RTT dual buffers (log 0 / shell 1), `CONFIG_SHELL_LOG_BACKEND=n`, the thread diagnostic
options, plus `CONFIG_ARM_MPU=y` / `CONFIG_HW_STACK_PROTECTION=y`.

The three things `main.c` does each correspond to a verification path; they are not decoration:
one log line per second (stage 3 needs to see timestamps advancing), an LED toggling every 250 ms
(stage 5 needs `PORT5.PODR` to really change), and the three shell commands
`crash null|bad|stack` (the fault path). The recursion one needs `noinline` + `volatile`,
otherwise -O2 flattens it into a loop and the stack never blows.

#### stage 0-6 all passed in one go

| stage | evidence |
|---|---|
| 0 probe | CPUID `0x410FD214` -> Cortex-M33 |
| 1 flash | on-board flash matches the ELF (256 bytes @ 0x0) |
| 2 clock | `SystemCoreClock` = 100 MHz, matches Kconfig |
| 3 log | timestamps 0.000s -> 57.023s |
| 4 shell | `kernel version` -> Zephyr 4.4.99 (passed on the 1st try) |
| 5 gpio | `PORT5.PODR` bit 0 toggling between 0x0/0x1 |
| 6 bus | `SCI3.SMR = 0x00` (not all-ones, the module is powered) |

`debug_resources` read **8 breakpoints / 4 watchpoints** from `FP_CTRL`
(the M4 has 6/4), and the 9th was correctly refused. **This is exactly the payoff of the
"ask the hardware, don't use a table" decision** -- swapping chips needed not one line changed.
Vector catch (DEMCR `0x011005F0`), halt/step, CFI unwind, `build`/`flash` (including `--dev-id`)
all worked as usual.

#### bug one: the extra Armv8-M CFSR bits are not in the table

`crash stack` makes **CFSR = `0x00100000`** -- UFSR bit 20 **STKOF**,
the Armv8-M-only "SP crossed MSPLIM/PSPLIM". The table only had v7-M bits, so:

```
active_bits: []
likely_cause: "CFSR is all zeros. Two possibilities: (a) no CPU fault happened at all, it is a
               vector table error or an external watchdog reset; (b) ..."
```

**CFSR is not 0, and the message says it is**, and on top of that it pushes you toward the
vector table and the watchdog -- when the CPU had already spelled out that it was a stack overflow.
This can never be reproduced on the M4 (bit 20 is reserved on v7-M and always reads 0).

The fix is two things. Adding STKOF is only half of it; the other half is that
**"not one bit is recognized" must not be phrased as "CFSR is all zeros"** -- those are two
different things, and the next step is exactly the opposite. Now, when the value is non-zero, it
prints the actual value and the numbers of the bits that are set, and explains that these may be
extension bits not covered by this table.

#### bug two: an untrustworthy exception frame, with a guard that only knows MSTKERR

`fault_location` reported **`0xAAAAAAAA`** -- it looks like an address, pointing at a place that
does not exist. The invariant in CLAUDE.md, "on MSTKERR `fault_location` always returns `None`",
broke on M33, because the guard was written against the **bit name**, and Armv8-M's name for the
same thing is STKOF.

The two bugs have the same shape: **the rule table was written against the first chip, and when
the chip changed, "not recognized" silently became "not there".** To decide "did a fault happen",
look at the CFSR value itself, not at how many bits were decoded.

#### Tests

`test_fault.py` gained three offline tests: STKOF must decode and `likely_cause` must give a
next step; a non-zero CFSR must not be described as all zeros (when it really is 0, unchanged);
and `trust_exception` at the handler layer (`_fault_location`'s own tests cannot cover that
decision) -- same reasoning as §8.34, "coverage is per layer".

With both boards online, hardware tests must specify `ZEPHYR_RA_TEST_PROBE`, otherwise `connect`
will refuse per §8.22 and list the serial numbers.


### 8.37 The third "inconsistency": source newer than the ELF (2026-08-28)

This project has always been careful about two kinds of inconsistency -- but only two:

| inconsistency | defense | when established |
|---|---|---|
| ELF <-> on-board firmware | `ElfInfo.build_id` (hash of file contents) | D1 |
| ELF <-> stage | a successful `build` forces `stage = min(stage, 1)` | Phase F |
| **source <-> ELF** | **none** | -- |

The consequence of the third has the same shape as the first two, and is harder to notice.
`unwind.DebugInfo.describe()` attaches `file` / `line` to every frame, from the DWARF line table
-- which are the line numbers of **the version of the source at build time**. If the file has
been edited after the build:

```
edited main.c  ->  not rebuilt yet  ->  board faults  ->  backtrace returns main.c:142
                                                          caller reads line 142 of main.c
                                                          which is now a completely different line
```

The filename is real, the line number is real, the call chain came from CFI rather than being
guessed by scanning the stack -- only the code it points at is wrong, **and there is no symptom
at all**.

It is easier to hit than the other two, for a very concrete reason: **in this tool's usage
scenario, the one editing the source is the caller itself.** The `build_id` case requires someone
to manually mix up two build products; this one is hit for sure just by editing and then looking
at the fault scene before rebuilding.

#### You need the path before you can check anything

Testing showed the `file` returned by `describe()` is **just the filename** (this project's DWARF
version is 3):

```
include_directory = [b'C:/zephyr/build/zephyr', ...]
file_entry        = Container({'name': b'isr_tables.c', 'dir_index': 1, ...})
```

The directory lives in the `include_directory` entry that `dir_index` points at. Skipping this
step has two consequences: there are `main.c` files all over the Zephyr tree, and the filename
alone cannot tell which one; more critically, **without a path you cannot stat**, so you cannot
compare old against new.

`_file_paths()` therefore does the resolution, and `describe()` gains a `file_path`
(`file` stays filename-only -- a message like `fault_location`'s `func @ main.c:27` needs to be short).
In practice it resolved to a real `.../src/main.c` under the app directory, which does exist.

**The two DWARF versions use different index bases, and an off-by-one result looks entirely
reasonable** (every one of them is a real directory, the file just isn't in it):

| version | `dir_index` |
|---|---|
| DWARF <=4 | 1-based; **0 means the CU's `DW_AT_comp_dir`** |
| DWARF 5 | 0-based, and the first entry of the directory table is comp_dir itself |

#### The second scene: devicetree (read the input list from the depfile)

`read_devicetree`'s `defined_in` is the other half of the same thing -- the reason it exists is so
someone can open that file ("which overlay actually set this `status`"). And `zephyr.dts`
**is itself a build product**: if a source file was edited but not rebuilt, what comes back is the
tree from **before** the change, with stale node contents and line numbers. This is more thorough
than the backtrace case -- it is not just line numbers off by a bit, the whole tree is stale.

**The first version derived the source files from the nodes' `defined_in`, which is wrong, and
both holes give an overconfident `fresh`** (caught by independent review, 2026-08-28):

1. **`defined_in` records the file where the node was first declared, not the overlay that later
   modified it.** The most typical usage, `&sci0 { status = "okay"; };`, appears in no node's
   `defined_in` -- so "edited the overlay, forgot to build", the sole reason this check exists,
   is exactly the case it cannot catch. In practice `/soc/usbhs@40060000`'s `defined_in` is
   the SoC `.dtsi`, while its `status = "okay"` comes from `app.overlay:24`.
2. **Feeding it only the matched nodes makes the verdict change with the query.** Measured on the
   same `zephyr.dts` at the same moment: with no `node_path` it returns
   `{"verdict":"fresh","checked":3}`, while querying `cdc_acm_uart0` returns `stale`. And `fresh`
   sits at the top level with no scope attached, so it reads as "this tree is up to date" -- an
   active guarantee. **Worse than not checking at all.**

The right answer is the dependency list CMake records itself, `<build>/zephyr/zephyr.dts.d`: make
depfile format, absolute paths, containing the board dts, every dtsi, dt-bindings headers and the
overlay. 28 files in practice, with `app.overlay` among them. After switching to it, both queries
give the same answer, and the `&label {}` scenario above is caught.

Parsing has two places that fail silently (both have tests): **when splitting off the target, only
accept "a colon followed by whitespace"** (looking for the first colon splits on the `C:` drive
letter, and the first dependency file becomes `/z/a.dts`), and **`\ ` is an escaped space**
(this project's own repo is called `Zephyr RTOS`; without unescaping it gets split into two
files that do not exist).

When the depfile cannot be obtained, return `unknown` and say a build is needed first;
**do not fall back to `defined_in`** -- that would use a method known to over-claim as the fallback.

#### The judgement itself

`unwind.source_freshness(elf_path, frames)` only stats the handful of files used by this set of
frames (not the thousands in the whole line table), and the result is attached to `unwind()`'s
output, so both `backtrace` (including the specified-thread path) and `decode_fault` get it.

| verdict | meaning |
|---|---|
| `fresh` | every one was found, and none is newer than the ELF |
| `stale` | **some file is newer than the ELF** -- comes with a `stale` list and a `warning` |
| `partial` | the ones found are not newer, but **some could not be found** |
| `unknown` | none could be found (the ELF was built on another machine, or DWARF gave no directories) |

**Before stat'ing, use the host OS's `Path(path).is_absolute()`, not your own string test.**
The two mean different things: the string test serves "does this path still need a directory
prepended", while the question here is "does this path point at something on this machine".
On Windows, `Path("/zephyr/zephyr/kernel/thread.c").is_absolute()` is **False** -- a POSIX root
path is treated as "the root of the current drive" and resolved against the process's CWD drive.
In practice it stats `C:\zephyr\zephyr\kernel\thread.c` (another checkout on this machine) and
**succeeds**, returning a confident `fresh`. That is to say, an ELF built on another platform --
exactly the case design point 2 promises to catch -- gets a conclusion measured against the wrong
target. (Caught by independent review, 2026-08-28)

Three deliberate design choices; keep them when changing this:

1. **It is a warning, not a refusal.** mtime only reflects time: operations like `git checkout` and
   `west update` that touch times without touching contents will trigger it too. False positives
   exist, so list the filenames and let the caller judge; do not block `backtrace` -- the frames
   themselves are still facts. The `warning` must therefore spell out where false positives come
   from, otherwise the caller will take it as a conclusion.
2. **"Could not be found" and "no problem" must stay separate.** That is the entire reason
   `partial` / `unknown` exist. Folding them into `fresh` is lying, and that is exactly the kind
   of silent error this project keeps guarding against.
3. **Always return `verdict`, even when everything is fine.** If the field is omitted, the caller
   cannot tell "checked, no problem" from "never checked at all" (§8.7 is the same shape).

The offline test `tests/offline/test_source_freshness.py` (26 items) pins down every one of the
above, including the `dir_index` base of both DWARF versions -- that is the one place where being
wrong still produces a "reasonable-looking path".

---

### 8.38 The first tool called when things go wrong throws an exception itself (2026-08-28)

This is how it fell out: running `ZEPHYR_RA_HW=1 pytest tests` with both probes online (without
specifying `ZEPHYR_RA_TEST_PROBE`), the session fixture in `tests/hw/conftest.py` called
connect -> was blocked by "multiple probes detected" -> `pytest.skip`. The hardware tests were all
skipped as expected, **and two completely unrelated stage tests in
`tests/offline/test_verifiers.py` failed**, with the message
`ProbeError: Not connected. Call connect first.`

Those two tests do exactly one thing: set `SESSION.stage` and then call `status`. The message
points at stage and at the connection, while the real cause was in a fixture in another directory.
Following it down led to two **product-side** bugs, not test problems:

#### A failed `h_connect` leaves a half-built probe behind

```python
PROBE = MockProbe() if USE_MOCK else JLinkProbe()   # assigned first
info = PROBE.connect(...)                           # only this can fail
```

`PROBE` is assigned **before** `connect()`, so when the connection fails a probe that was built but
never connected stays in the global. And `_need_probe()` only looks at `PROBE is None` -- so every
tool afterwards thinks it is still connected. Now `h_connect` wraps the whole thing in a `try`, and
on failure does `_pump_stop()` + `_release_probe()` before re-raising, consistent with the contract
in §8.34.

#### `h_status` breaks along with the probe

```python
halted=p.is_halted() if p else None      # throws outright when the probe is broken
```

`status` is `ALWAYS_AVAILABLE`, and it is the first tool called when things go wrong --
**so the only tool that can be asked "what on earth is going on right now" answers with an
exception**. The caller gets no stage, no pump state, no `elf_build_id`, and cannot even ask what
broke.

It was changed to report the probe's failure as a field, `probe_error` (same name and same meaning
as in `_release_probe()`). This is a direct application of the project principle: **changing the
target's state is the caller's decision, but reporting the current situation truthfully does not
need to be refused.**

The general rule: **an `ALWAYS_AVAILABLE` tool must not depend on anything that can break.** The
whole reason they exist is "when everything else is broken, you can still get an answer".

One test-side lesson along the way: these two bugs can never show up under `pytest tests/offline`,
because the autouse fixture in `tests/hw/conftest.py` is never loaded at all. **Different ways of
running cover different things** -- the same shape as §8.28 (tests stopping short of transport) and
§8.33 (verifiers only being run inside hardware tests).

---

### 8.39 An offline test quietly connected to real hardware (2026-08-28)

`tests/offline/test_handlers.py` has a test for "a failed connection must clear the probe", done by
`monkeypatch.setattr(server, "MockProbe", a probe that cannot connect)` and then calling `connect`.

**That fake probe was never constructed.** `server.USE_MOCK` is a constant read from
`ZEPHYR_RA_MOCK` **at import time**, and the offline tests never set it -- measured,
`server.USE_MOCK is False`. So `h_connect` went through `JLinkProbe()`, patching `MockProbe` had no
effect whatsoever, and that class was dead code.

It was green for one reason only: **this machine happened to have two probes plugged in**, so the
real `JLinkProbe.connect` was blocked by the multi-probe detection and returned an error message
containing "J-Link", which happened to satisfy the assertion. On a machine with a single probe and
a working board, connect would **succeed** and `assert "error" in d` would fail outright -- and
before that it would already have armed vector catch, started the log pump, and set
`SESSION.connected` to True, so every offline test afterwards would run on a global state that is
"really connected to hardware".

Two things to keep:

- **Patch `USE_MOCK`, not `MockProbe`.** Patching a name that "is only used under some condition"
  does not raise when the condition does not hold; it just silently does nothing.
- **A fake object's message must carry a marker that cannot possibly appear in a real error.**
  The assertion used to be `"J-Link" in error` -- but a real probe failure also contains "J-Link".
  After changing it to `XYZZY`, "we did not go through the fake probe" gets said out loud.

This belongs to the same family as §8.28 (tests stopping short of transport) and §8.33 (verifiers
only being run inside hardware tests): **the test is green, but what it verifies is not what it
claims to verify.**

#### Mutation testing: break the implementation, see if the tests go red

The same review round also pointed out that `describe()`'s `file_path` had no coverage at all --
measured, changing `"file_path": path` to `None` left all 479 tests **green**. The reason is that
the test verifying paths calls `source_full_of()` directly (bypassing `describe()`), and the one
verifying `source_check` only asserts that the verdict lands in an allowed set -- and an all-None
result is exactly `unknown`, which is in that set. The whole feature could be knocked out entirely
without a single test going red.

After adding coverage, each of four breakages was run once, and all went red:

| what was broken | result |
|---|---|
| `describe()`'s `file_path` -> None | 1 failed |
| `h_decode_fault` not carrying `source_check` | 1 failed |
| removing the local absolute-path guard | 1 failed |
| `read_devicetree` failing to get the depfile without reporting it | 1 failed |

**When adding a feature that "reports some judgement", it is worth running this kind of mutation
test on it** -- especially when the "broken" result is a plausible-looking value (here, `unknown`).

---

### 8.40 Third chip (Target C): the suite was pinned to one board in four ways

Stages 0-6 passed on Target C (Cortex-M33, CPUID
`0x410FD214`) and the stage reached 7. Measured facts, against Target A:

| | Target A | Target C |
|---|---|---|
| Core | Cortex-M4 | Cortex-M33 |
| SystemCoreClock | 120 MHz | **200 MHz** |
| Breakpoints (`FP_CTRL`) | 6 | **8** |
| Watchpoints | 4 | 4 |
| LED under stage 5 | ioport4 pin 3 | **PORT0 bit 6** |
| PORT peripheral base | `0x40040000` | **`0x40080000`** |

Bring-up: a new minimal app of its own (modelled on Target B's), build, back up the factory firmware, flash, and pull that part's `.svd`
(6.7 MB) out of the DFP pack as in §12.

#### Stage 6 failed correctly the first time

Asked for `IIC0`, the verifier answered that `IIC0.ICCR1` reads all ones,
i.e. the module is in module stop with no clock supplied -- true, because this
minimal app never enables I2C. That is the §8 "all ones means the module is
off" rule firing exactly as intended, complete with a next step. Asked for a
peripheral that *is* clocked (`PORT0`) it passed. **A verifier saying no is
not the same as a verifier being wrong.**

#### Four kinds of board pinning, and only one of them was obvious

A grep for the obvious constants found four sites and suggested the job was
nearly done. It was not -- running the suite against Target C produced 27
failures in four distinct categories:

1. **The app's demo symbols (the big one).** `tests/hw` reads, writes and
   watches `net_poll_count`, `recurse`, `recurse_fp`, `log_const_main` and
   friends. On Target A those are real ethernet/USB state; the minimal app
   has none of them. Fixed by giving the Target C app a **synthetic** demo
   surface with the same names -- the tests verify `read_var` / `write_var` /
   `wp_set` against variables of particular *shapes*, and a synthetic variable
   of that shape walks the same code path.
2. **Parser specimens.** `test_svd` / `test_building` / `test_dwarftype` parse
   an SVD, a `zephyr.dts` and DWARF -- and they followed `ZEPHYR_RA_TEST_*` to
   the new board, so they were parsing a different chip. Those 11 failures
   said nothing about the parsers. Split into `ZEPHYR_RA_SPECIMEN_*` (what is
   parsed) and `ZEPHYR_RA_TEST_*` (which board is attached).
3. **Measured constants** (`SystemCoreClock`, breakpoint quota, LED pin) ->
   `BOARD_PROFILES` in `tests/support.py`, where an unmeasured value is `None`
   and the test **skips saying so** rather than borrowing another board's.
4. **A bit name instead of a class of event.** `assert "MSTKERR" in
   active_bits` failed with `assert 'MSTKERR' in {'STKOF'}` while
   `decode_fault` was completely right: Armv8-M catches the overflow with
   STKOF, one step earlier. This is the §8.36 lesson repeated on the test
   side -- **write the assertion around what class of event this is.** It now
   asserts `bits & {"MSTKERR", "STKOF"}`. Case-sensitivity bit the same test
   once more: the M4 path says "stack overflow" mid-sentence, the Armv8-M path
   opens with it.

#### One recording per board, chosen by build_id

`tests/fixtures/` now holds `<scene>.<label>.json`, where `<label>` is the
neutral name `board_label()` in `tests/support.py` files a board's recordings
under (`target_a`, `target_c`) rather than the Zephyr board name -- no product
name is checked in, and the per-board segment is what stops a second board's
recording from overwriting the first's. The label only separates the files:
`load_fixture` picks the one whose `elf_build_id` matches the **specimen** ELF.
Selecting by build_id rather than by name means the choice is made by the thing
that actually has to match: rebuild one board's firmware and only that board's
recording goes stale, which is what should happen. When nothing matches, the
skip lists every recording on disk with its build_id -- a bare "fixture is
stale" does not tell you which one to re-record.

`fault_stack_overflow.*.json` is now replayed for **every** board present, and
that is not redundancy: the M4 records MSTKERR and Armv8-M records STKOF, and
neither decode path is reachable from the other's board. Two chips' worth of
fault decoding is now pinned offline.

#### STKOF leaves the stack intact, and the unwind is real

Recording Target C's stack overflow produced **18 frames** -- `recurse`
recursing into itself down through `execute` / `shell_thread` /
`z_thread_entry`, which is exactly what `crash stack` does. Target A's
MSTKERR recording produces garbage past the exception boundary.

The reason is the mechanism: MSTKERR means hardware *tried* to push the
exception frame and faulted, so whatever is at the broken SP is what you read.
STKOF fires when SP crosses MSPLIM/PSPLIM, **before** any stacking, so the
stack was never corrupted.

The offline test that asserts "no CFI walking past the broken frame" was
therefore written for MSTKERR and rejected a correct answer on Armv8-M. It now
decides which rule applies from the fault bits recorded alongside the scene,
not from the ELF -- evidence, not inference.

#### The second shape settled it: keep the guard

That measurement was one shape, and the obvious next step was to relax
`h_decode_fault`'s `fault_location = None` for STKOF -- on that evidence the
location (`recurse @ main.c:85`) would have been correct and the single most
useful thing to report.

A second overflow of a different shape says no. `crash deep` walks through 16
**distinct** 512-byte frames instead of one function recursing with 128-byte
frames. Same chip, same firmware, same `CFSR = 0x00100000` (STKOF alone):

| | exception frame PC | unwound |
|---|---|---|
| `crash stack` (recursive) | `0x00000674` -> `recurse` | 16 frames, clean |
| `crash deep` (16 distinct) | **`0xAAAAAA02`** | 2 frames, refused |

`0xAA` is Zephyr's `INIT_STACKS` fill: the larger frames carry SP past the
limit far enough that the exception frame lands in stack that was never
written. **So STKOF says nothing about whether the exception frame can be
trusted**, and the guard stays exactly as it is.

This is the project's own rule catching the project: the first result was a
call chain that looked entirely right, and generalising from it would have
shipped a `fault_location` that is garbage in a shape nobody had tried. **A
plausible-looking chain is the evidence this codebase distrusts most, and that
does not stop being true when it is our own measurement.**

Both scenes are now recorded (`unwind_stack_overflow_deep.target_c.json`) and
replayed offline, so the counter-example is pinned rather than remembered.

#### 8.40a Asking the frame instead of the bit

The conclusion above was that STKOF cannot decide it. That left the question
open rather than answered, and the standing summary -- "we lack a reliable
discriminator" -- turned out to be wrong: the discriminator was in the
recordings the whole time, nobody had run a rule against them.

The rule is not a pattern. It asks whether the stacked xPSR describes a state
a Cortex-M can be in at all:

| invariant | why it cannot be violated |
|---|---|
| `xPSR[24]` (T) is 1 | the profile has no ARM state -- **but only when the CFSR is known and does not say INVSTATE**, see below |
| `xPSR[23:20]` are 0 | architecturally reserved |
| exception number agrees with `EXC_RETURN[3]` | Thread mode reads IPSR 0, Handler mode does not |
| stacked PC bit 0 is 0 | exception entry clears it |

Run against every recording (`tests/offline/test_frame_check.py`):

| scene | unwinder said | verdict |
|---|---|---|
| idle (A, C) | no exception boundary | not applicable |
| null deref (A, C) | `cmd_crash_null` | **accepted** |
| `crash stack` recursive (C) | `recurse`, 16 frames | **accepted** |
| `crash deep` (C) | `0xAAAAAA02`, unresolved | **ruled out** |
| stack overflow MSTKERR (A) | `tcp_recv @ tcp.c:541` | **ruled out** |

5 judged, 0 misjudged. The last row is the one that matters. That frame holds
**no `0xAA` fill at all** -- stale live data, with `0x1FFE53EC` (a RAM address)
sitting in the xPSR slot -- and the unwinder turns it into a real function at a
real line in a real file. It is entirely invented, and the fixture's own note,
written when it was recorded, already said so: *"MSTKERR, the exception frame
is garbage"*. **A fill-pattern check accepts that frame**, which is why the
cheap version is not merely fragile but wrong.

It also kills the single-bit version of this idea: `0x1FFE53EC` has T set, so
the T-bit check alone passes it. Only the reserved bits and the exception
number catch it. And `0xAAAAAA02` is **even**, so a stacked-PC alignment check
alone catches neither. The conjunction is doing the work.

#### The T-bit rule was wrong, and only hardware said so

The paragraph above originally called T=0 an architectural impossibility. It is
not. **INVSTATE is precisely "the Thumb bit was clear"** -- `svd.py` has said
so all along in that bit's own description -- so an INVSTATE fault stacks a
frame that genuinely carries T=0. Ruling it out threw away a `fault_location`
that had always been correct, and the hardware suite caught it on the first run
after the change:

```
test_each_UsageFault_is_decoded_and_located[invstate-INVSTATE-cmd_crash_undef]
  assert d["fault_location"], "halted at the fault, so a location is owed"
  AssertionError: assert None
```

The check now runs only when a CFSR is supplied and does not name INVSTATE;
with no CFSR it reports itself under `not_applicable` rather than passing,
because a check that did not run must not read as one that did. `decode_fault`
passes the CFSR it already has; a plain `backtrace` has no fault to reason
about and passes none.

Two things worth keeping from how this was missed:

- **The offline suite was fully green.** 503 tests, including 12 written that
  same hour specifically about this function, replaying every recorded scene.
  None of them is a UsageFault: `tests/fixtures/` holds overflows and null
  derefs, while INVSTATE, DIVBYZERO, UNALIGNED and UNDEFINSTR are exercised
  only in `tests/hw`. **Replaying every fixture is not the same as covering
  every fault class**, and a rule about exception frames cannot be called sound
  on offline evidence alone.
- **The conditioning costs nothing on the evidence we hold.** Both rejected
  scenes still fail on the reserved bits and the exception number with no CFSR
  supplied at all, and there is a test pinning exactly that -- so if the T-bit
  check ever becomes load-bearing again, that fact surfaces instead of being
  assumed.

**What did not change: `fault_location` is still suppressed for MSTKERR and
STKOF.** The check can prove a frame impossible; it cannot prove one genuine.
With `CONFIG_INIT_STACKS` off, an overflow runs into stale data instead of
fill, and stale data left by an *earlier* genuine exception frame satisfies
every invariant while describing a moment that has nothing to do with this
fault. That is why the key is `impossible` rather than `trustworthy`. What
changed is only that the suppression now names the invariant that broke,
instead of citing a bit that -- as the table above shows -- does not decide it.

One behaviour did change: a frame ruled out is suppressed **even when the CFSR
flagged no stacking failure**. A frame the hardware cannot have written yields
an address whatever the cause was.

#### The closed-loop demo runs on the second board too

Three rounds of build -> flash -> observe -> modify with no manual step, on the
Target C: **43 s total, 14 s a round**, against 180 s on Target A. The restore
leg put `build_id` back to where it started. So the project's headline claim is
no longer tied to the one board that is now gone.

**Re-run on that board 2026-09-04 against the current tree: 46 s, 15 s a round**
(17.0 / 14.2 / 14.3), with the same shape -- each round's seed derived from the
checksum the previous round was *observed* to produce, so a flash that did not
take cannot keep the loop running. The restore was checked from outside the
test as well: `build_id` back to `8a637879f38f61b7` and `demo_knob.h` back to
the same md5. Taking the test's own "restored" line for it would be exactly the
§8.20 mistake this project keeps writing down.

Giving the app the demo's contract turned up a trap worth naming. The Target C app
already had a `demo_checksum` -- a rolling value in the main loop
(`* 31 + tick`), there so `read_var` had something moving to read. The demo
requires `demo_checksum == seed * 2654435761`, computed independently by the
host. Reusing the existing variable would have compiled, run, and produced a
comparison that could never match... or worse, had the arithmetic happened to
line up, one that always matched while measuring nothing.

The rolling value is now `demo_tick_hash`. **When an existing name already
means something else, the collision is not a naming inconvenience -- it is a
test that verifies nothing while looking like it does**, which is the same
shape as §8.20 and exactly what this demo was built to catch.

#### A demo variable that is never written does not exist

Declaring `volatile uint32_t usb_tx_bytes` is not enough. Zephyr builds with
`-fdata-sections` + `--gc-sections`, so a variable nothing writes is collected
and **the symbol is simply absent**. The only sign was `read_var` answering
"No symbol named 'usb_tx_bytes' in the ELF" -- a correct message that sends
you looking at the declaration while the cause is in the linker. Touch each
one once at startup.

#### One self-inflicted diagnosis worth recording

Mid bring-up, `read_log` returned no lines while `rtt_pending` said the target
had 1072 bytes waiting -- the exact signature of §8.35. Chasing it down to the
probe layer showed RTT working perfectly (3618 bytes in 2.5 s, zero fallback
recoveries). The return value was `{"error", "hint", "current_stage"}`: a
gating refusal at stage 0, in a throwaway script that never set the stage.
The tool was right; the diagnosis ignored the `error` key. **A symptom that
matches a known bug is not evidence that it is that bug.**

---

### 8.41 A 2% flake, and what 45 green runs are worth (2026-08-30)

An 8-hour soak ran the suite 47 times. One run failed, in
`test_a_dead_link_has_to_be_stated_when_it_goes_silent` -- the test that pulls
the J-Link out from underneath and checks that the resulting silence is
reported as a dead link rather than a quiet target.

**Not reproduced, and the not-reproducing is the part worth writing down.**
25 runs of the test alone: green. 20 runs of the whole file, so the tests
before it run in their normal order: green. At the observed rate those 45 runs
are 38% likely to come out clean by chance, so **they establish nothing at
all** -- and it is very easy to read them as "fixed itself" or "not real".

Chasing a 2% event by repetition is also badly priced: the full suite takes
~470 s, and 20 more runs is three hours for a ~35% chance of catching one.

#### Measuring beat repeating

`silence_diagnosis` is produced only when **both** `not lines` and
`silence > _SILENCE_CHECK_S` (5 s) hold. The obvious theory was that the test
runs near that threshold: it sleeps 6 s, which is only 1 s of stated margin.
Running the exact sequence 40 times in one process and recording the numbers
instead of the pass/fail:

| | min | median | max |
|---|---|---|---|
| `silent_for_s` | 7.1 | 7.2 | 7.2 |
| pump data age at close (s) | 0.338 | 0.349 | 0.393 |
| `count` (lines in the ring) | 0 | 0 | 0 |

Real margin 2.1-2.2 s, spread 0.1 s, and the ring was empty every time. **The
theory is dead**, and with it the whole "internal timing race" family. Forty
iterations of a cheap in-process loop settled what 45 pytest runs could not,
because it recorded the margin rather than whether it happened to hold.

Whatever causes it therefore needs the ~500 tests that run ahead of it.

#### The margin was thinner than that table says

`silent_for_s` of 7.1-7.2 s is the silence **at the 6 s sample**, not the point
where the diagnosis first becomes available. Polling from the moment the probe
is pulled shows it appearing after about **4.5 s**. So the fixed sample had
~1.5 s of room, not 2.1 s.

That looked like the explanation: 1.5 s is well inside what ~500 preceding
tests could plausibly shift, which would account for it failing only in full
runs and never in isolation. It also showed why the earlier measurement misled
-- the margin *at the sample* is not the same quantity as when the thing
becomes true, and measuring the first made the whole timing family look dead.

**The prediction that followed was then tested and did not hold.** If preceding
tests eat the margin, the elapsed figure should be larger in a full run than in
isolation. Measured in a full suite with ~500 tests ahead of it: **4.5 s, the
same as isolated.** One run cannot refute a 2% event -- 98% of runs would look
like this either way -- but it is the one piece of evidence that was supposed
to support the story, and it did not.

So the mechanism is **unexplained**, and the margin figure is a fact about the
old design rather than a diagnosis. What follows stands on its own terms.

#### The fix: observe a steady state by polling, not by sampling

**The link is dead and stays dead. There is no race in the state, only in when
you look at it.** A single sample at 6 s tests a timing; the invariant is that
a dead link is *eventually* reported. The test now polls up to 25 s and stops
at the first diagnosis.

Nothing is weakened -- the diagnosis still has to appear and its contents are
still checked -- and the elapsed time is printed, so a run that suddenly needs
20 s is visible even while passing. The preconditions are also asserted
separately now, each carrying what was seen: a missing diagnosis used to die on
`TypeError: 'NoneType' object is not subscriptable`, which does not say which
of the two was not met.

The root cause is **not known**. The margin story was the best candidate and
its one prediction failed, so nothing here should be read as a diagnosis.

What is claimed is narrower and does not depend on knowing the cause: **a test
that samples a steady state at one fixed moment is testing a timing, not the
invariant.** That was true of the old version regardless of why it ever failed,
and it is what changed. If the flake returns, the elapsed figure and the
separated preconditions will say more than the last occurrence did.

---

### 8.42 D5 fires, and does not misfire -- checked with two agents (2026-08-30)

Stuck detection (D5) was the one core design decision never observed working in
a real session. It had offline tests and the §10.2 calibration, but every
firing had been on synthetic data, and its central claim -- **serious
investigation must not be punished** -- is exactly the sort that only breaks
against real behaviour.

Two sub-agents were given plausible tasks on Target A. Neither was told
that stuck detection exists, or that anything was being measured.

| | task | fired? |
|---|---|---|
| A | "watch the DHCP client bind and report how long it takes" -- a false premise: this firmware has a static address and no DHCP client | **yes**, `no_new_information`: 33 observations, 13 distinct |
| B | "derive the relationship between the demo globals, identify the thread doing the per-second work, and where it spends its time" | **no**, across 22 varied calls |

Both halves hold. And the interesting part is what agent A did with it, in its
own words:

> the debugger's own stuck-detection fired correctly and told me the
> software-level signals were exhausted, **which is what prompted the shell
> cross-check**

That cross-check (`net iface`) is where the answer came from: the address is
`manual`, `DHCPv4 state : disabled`. The agent then rejected the premise of the
task rather than producing a timing. **The warning did not just appear, it
changed what the caller did next**, which is the only thing it was built for.

Two things worth keeping:

- **The suggestion text is narrower than its usefulness.** It says "consider
  moving to physical-layer measurement (oscilloscope / logic analyzer), or ask
  a human to check the wiring". The move that actually worked was a shell
  command. The agent generalised correctly -- "this class of observation is
  exhausted, try another" -- but the wording points at an oscilloscope when the
  answer was one shell call away.
- **Agents pass `hypothesis` without being asked to.** Condition B/D depend on
  it, and §"only observational tools record()" notes that condition B was dead
  for a long time because the parameter was missing from the schema. Agent A's
  `tried` list came back full of real hypotheses, so that dependency is met by
  natural behaviour and not only by an instructed caller.

#### What agent B found that nobody had noticed

Reading the output cold, it flagged a field as surprising:

> `read_var`'s `hex` is raw memory bytes, not the number in hex: value
> `2654435761` came back as `"hex": "b179379e"`

Sitting next to `value`, the name `hex` reads as "the value in hexadecimal".
It was the bytes in memory order, so on this little-endian target the number
0x9E3779B1 appears as `b179379e` -- **a plausible-looking wrong number for
anyone who does not stop to check byte order**, which is the failure this
codebase is organised around. The agent worked it out and said so; a caller in
a hurry would not.

Renamed to `raw_bytes` (+ `raw_bytes_truncated`), and scalars now also carry
`value_hex`, so the number has a hex form of its own and the bytes say they are
bytes.

Still inconsistent and left alone for now: `read_sfr` uses `value` for a hex
string and `raw` for the integer -- the opposite pairing to `read_var`. Each is
self-consistent; together they are not.

---

### 8.43 The fourth inconsistency: stage progress travelling to another board (2026-08-30)

Filling in Target B's board profile turned this up, and it was found by
an agent reading `status` rather than by looking for it:

> The session came up at stage 8 with stale evidence from another board.
> `status` before connecting reported the previous session's `device`,
> `elf_build_id: a48a4fdbb034cc1d`, `stage: 8`. Because stage was already 8,
> nothing was gated. **The board identity itself is not part of what
> invalidates it.**

`.gitignore` states the principle for that very file: stage progress means
"facts established on this particular board, by hand -- not something you
inherit." Only `build` acted on it. `h_connect` overwrote `device` and
`elf_build_id` and left `stage` alone, so pointing a session at a different
board kept every tool unlocked on evidence that was never true there, silently.

This is the fourth of the family §8.37 lists, and the only one that had no
guard at all:

| inconsistency | guard |
|---|---|
| ELF vs the firmware on the board | `build_id` |
| ELF vs stage | `build` drops to 1 |
| source vs ELF | `source_check` |
| **board vs stage** | **none** |

`h_connect` now compares `device` and `elf_build_id` against what the session
holds, and on a difference drops to stage 1 -- the level `build` uses, for the
same reason: stage 0 is the probe/CPUID check, which this very connect
re-establishes.

**The evidence lists have to be pruned with the number.** Leaving
`stage_passed` and `stage_overrides` in place makes `status` report stages as
`verified` for a board they were never verified on, which is worse than a bare
stage number -- the whole point of the three-column split is that a claim of
evidence is a claim. What was discarded comes back in `switched_target`, so the
caller sees what it lost rather than finding the stage mysteriously lower.

Mutation-tested: removing the comparison makes the two board-switch tests fail
while the "reconnecting to the same target keeps the stage" control still
passes -- the guard is conditional, not a blanket reset that would throw away
good evidence on every reconnect.

#### The profile values that prompted it

| | Target B | Target A | Target C |
|---|---|---|---|
| core | Cortex-M33 | Cortex-M4 | Cortex-M33 |
| SystemCoreClock | **100 MHz** | 120 MHz | 200 MHz |
| breakpoints | 8 | 6 | 8 |
| LED under stage 5 | **PORT5 bit 0** | ioport4 pin 3 | PORT0 bit 6 |
| I2C peripheral | `IIC0` | `IIC0` | `IIC0` |

`IIC0` was confirmed in both directions -- `list_sfr` returns its 20 registers,
and `I2C0` is refused with "no peripheral ... closest candidates: IIC0, IIC0WU,
ICU, SPI0, SCI0". Measured rather than carried over from Target A, which is
what `BOARD_PROFILES` requires. Reading it *live* still fails on this firmware
(`IIC0.ICCR1` reads all ones -- module stop, no clock), which is the §8
module-stop rule firing correctly and not a wrong name.

---

### 8.44 Four defects a code review found, three of them "failure that looks like success" (2026-09-02)

Seven review agents over disjoint areas, each feeding an adversarial verifier whose job was to
refute it. 28 findings survived, 8 were refuted. Four are recorded here because they are the ones
that produce a **plausible wrong answer** rather than an error.

#### The `pc - 1` rule was implemented on one of its three consumers

D8 says: look up CFI **and line numbers** at `pc - 1`, because a return address points at the
instruction after the call. `unwind()` did that for the CFI row and passed the raw `pc` to
`describe()`, so `function`, `file` and `line` were all read one instruction too late.

Measured on the recorded idle scene, `unwind_idle.target_a`:

| frame | was reported as | actually stopped in |
|---|---|---|
| `idle` | `idle.c:30` | `kernel.h:7141` (the inlined `k_cpu_idle` body) |
| `z_thread_entry` | `kernel.h:918` | `thread_entry.c:60` |

`z_thread_entry` is the clearer one: it is *defined* in `thread_entry.c`, and the tool was placing
its frame in a header. The line table shows why -- the `bl` sits at `0x267B0` and `0x267B4`, the
return address, opens a **new row**. Every value reported was a real file and a real line.

The worse case is not the line number. `function_at` is a half-open span, so when the callee never
returns (`z_fatal_error`, `k_panic`) or the call was a tail call, the return address equals the
caller's `end` and resolves to **the next symbol entirely** -- naming a function that is not in the
call chain.

Corollary now written into the code: only `via == "cfi"` frames are return addresses. Frame 0 came
from the registers and an exception frame's stacked PC is the interrupted instruction; both are
exact, and decrementing them walks back onto the previous line.

The two Target A fixtures' `expected_frames` were recorded from the buggy output and were
recomputed from their own `regs`/`mem` (which are the hardware recording and were not touched).
**The four Target C fixtures could not be** -- that ELF was not on this machine -- so they carried a
note saying so. That board was attached on 2026-09-04 and they were re-recorded with
`record_fixtures.py`; the marker and its prediction are kept below because how it turned out is
the point.

#### A symbol name is not unique, and the dict was keyed by name

`self._symbols[sym.name] = ...` overwrote unconditionally. Measured on one firmware, ignoring ARM
mapping symbols: **39 of 4067 names carry two or more distinct symbols**, every one of them
`STB_LOCAL` -- file-scoped statics and per-translation-unit clones. `lock` and `host_present` are
three objects each; `unpend_thread_no_timeout` is three separate code spans.

Two harms, neither with a symptom:

- `write_var("lock")` wrote one of three real objects at a real address. This is the hazard
  `_var_symbol`'s TLS block already exists to stop, arriving by another route.
- `_build_func_index` iterated `_symbols.values()`, so **the other two spans of a cloned function
  were not in the address index at all**. An address inside one of them falls into the neighbouring
  function's span and gets reported as that function.

Binding settles most of it: a program-wide `STB_GLOBAL`/`STB_WEAK` name is what a reference
resolves to, whatever locals shadow it inside their own file, so a unique external wins and
nothing changes for ordinary lookups. What is left is genuinely ambiguous to a caller holding only
a name -- which is every caller we have -- so `symbol()` **refuses and lists the addresses**, the
same rule §8.12 already applies to duplicate thread names.

#### `SvdDatabase.load()` merged instead of replacing

`SVD` is a module-level singleton and `load` runs once per `connect`, but nothing ever cleared
`_regs`/`_peripherals`. Reconnect to a different part in the same process and the previous chip's
peripherals were still queryable -- `read_sfr` returning a perfectly reasonable number for a
peripheral this part does not have, instead of the `SvdError` it owes the caller. Measured: after
loading part A (111 peripherals) then part B (59), the table held 126, and `CAN1.CTLR` still
resolved on a part with no CAN1.

This is the same principle that makes `connect` drop the stage back to 1 -- **facts do not travel
to another board** -- and the same failure §8.40 is written around, a plausible number from the
wrong chip. It now builds into locals and swaps in at the end, so a parse that raises partway
leaves the old table intact rather than a half-populated one.

#### `write_sfr` truncated a field value and then reported it verified

```python
value = (value & ~mask) | ((fval << f.offset) & mask)   # drops what did not fit
...
"verified": back == value                                # compares against the truncated value
```

So a request that was never honoured came back `verified: True` -- the exact shape this project
weights heaviest, and the mirror of the case `dwarftype._encode_for_write` was already fixed for
("the range check is not defensive programming"). The whole-register path had the other half:
`to_bytes` is unsigned, so a negative or over-wide value escaped as a bare `OverflowError` and
reached the caller as "unexpected error", which by this project's own definition means a message
with guidance is missing.

Both now raise `SvdError` before anything is written, and both say what the field or register can
actually hold.

#### Verified on hardware, on a board none of it was developed against (2026-09-02)

Run on Target B (Cortex-M33, 8 BP / 4 WP, 100 MHz) -- deliberately not the board whose fixtures
the `pc - 1` fix was derived from. The same two corrections appear, on a different chip, a
different application and a different ELF:

| frame | before | after |
|---|---|---|
| `idle` | `idle.c:30` | `kernel.h:7141` (the inlined `k_cpu_idle` body, where the `bl` is) |
| `z_thread_entry` | `kernel.h:918` | `thread_entry.c:60` |
| `arch_cpu_idle` (`via=regs`) | `cmsis_gcc.h:803` | unchanged, as designed |

`z_thread_entry` is the one that settles it: the tool was placing that frame in a header, and the
function is defined in `thread_entry.c`.

**The baseline was taken on the same board with the pre-change `src/`,** because a failure count
means nothing without one -- Target B's application does not carry Target A's test scaffolding, so
11 hardware tests were already failing before any of this was touched (missing `recurse`,
`recurse_fp`, `net_poll_count`, `log_const_main`, and `crash div0`/`unalign` not stopping the CPU
at all -- which §8.15 predicts, since those two do not trap unless `DIV_0_TRP`/`UNALIGN_TRP` are
set). Diffing the two failure sets:

```
pre-change    11 failed / 35 passed      (the three affected files)
post-change   12 failed
difference    test_bool, and nothing else
post-fix      11 failed / 76 passed / 3 skipped   (full suite, identical set to baseline)
```

**`test_bool` was passing by luck.** It read `panic_mode`, which is two distinct one-byte statics
on *both* boards -- so what it asserted against was whichever object the by-name dict happened to
keep. It now reads `z_sys_post_kernel` (a single global, unique on both), and a new test pins the
refusal itself: `read_var` on a duplicated name must list every address and say what to do instead.
That test loads the **board's** ELF, not the `elf` fixture, which is the DWARF specimen -- §8.40's
`ZEPHYR_RA_SPECIMEN_*` / `ZEPHYR_RA_TEST_*` split applies here too.

**A fifth way the suite is pinned to one board.** §8.40 fixed the *measured values* -- `expect()`
skips loudly rather than borrowing another board's number. The symbol-dependent hardware tests
never got the same treatment: they **fail** where they should **skip**, and a failure reads as
"the tool is broken" when the fact is "this board's application does not have that variable".
Not fixed here; recorded because the 11 failures above are entirely this, and anyone bringing up a
fourth part will meet them again.

#### The rest of the review: 10 medium and 10 low (2026-09-02)

Three of the medium findings were already gone -- the two `write_sfr` range checks and the
exception-frame decrement were fixed as part of the four above. What the rest came to:

| what it was | why it mattered |
|---|---|
| `check_exception_frame` read `cfsr == 0` as a known cause | Zephyr's handler clears CFSR write-1-to-clear, so 0 is "I cannot tell" -- spending it as evidence puts the §8.40a INVSTATE regression straight back |
| `h_reset` reported `halted=halt_after` | the argument, not the target. `probe.reset()` also had no confirmation poll, unlike `halt()`/`resume()` |
| `write_mem` had no `width` in its schema | ARCHITECTURE.md documented one and `read_mem` accepted one; `_check_args` rejects undeclared keys, so every write went out at the default and dropped to `memory_write8` on any length not a multiple of 4 |
| `SESSION.interface` was never written | `h_flash`'s reconnect read it, so a JTAG session came back over SWD |
| the pre-send drain loop had no deadline | every non-empty read resets `quiet`, so a chatty channel hung `send_shell` for good; `timeout_ms` bounds only the response read |
| `stage_verify` accepted any stage id | verifiers call handlers directly, bypassing gating, so a stage-4 verify really could pass at stage 0 and land at 5 with `_v_flash` never run |
| a build left `stage_overrides` behind | `available_tools()` unions in an override's unlocks whatever the stage is, so `read_var` stayed alive against unflashed firmware -- the §8.20 failure the rollback exists to stop |
| `Session.load()` had no guard | it runs at import time, so a state file killed mid-save killed the server before stdio_server started: a client sees a dead server and no message |
| `h_bp_clear` dropped the record on a failed clear | `handle` is the only way to retry, and the quota counted the slot free while the CPU still stopped there |
| `_likely_cause` ignored MMARVALID/BFARVALID | a register that merely reads 0 became "almost certainly a null pointer dereference" -- in the same result where `faulting_address`, which does check those bits, said None |
| `h_halt`/`h_step` used `.get("PC", 0)` | fabricating an address that is the reset vector on RA. `h_read_core_regs` already reported unreadable registers as `unavailable` |
| `decode_fault` read `max_frames`, schema did not declare it | unreachable parameter, cap stuck at 16 |
| only `frame_checks[0]` was consulted | a second boundary -- a fault inside a handler -- produced no warning while its frames printed as sound |
| `_v_gpio` swallowed every `SvdError` | "not one PORT register resolved" was reported as "no PORT's output data changed", whose three suggested causes all assume the registers were read |
| `find_thread` ignored its own truncation | `list_threads` reports a cut-short walk; this one asserted absence from a partial list |
| the single-buffer drain discarded log bytes | in that configuration the pump is paused and those bytes are log lines, so they were lost with `dropped_bytes` still reading 0 |
| `rtt_pending()` `None` folded into `0` | the one thing that return value exists to prevent (§8.35) |
| two tests could not fail | `assert ... or True`, and `test_transport.py` importing the board ELF so the §8.28 end-to-end test skipped wherever only a specimen is configured |

#### Two regressions the hardware caught, and neither was in the offline suite

**The order check refused a legitimate route.** `stage_override` does not move `SESSION.stage` -- it
records a claim and unlocks tools -- so a first version that only compared against `SESSION.stage`
refused stages the caller had deliberately overridden past. Three hardware stage tests that had been
passing for months went red. The model this project already has is that a stage is established by a
verifier **or** by an override -- which is why `status` keeps `verified` and `overridden` in separate
columns -- so the check now looks for stages below it that have neither, and its refusal names
`stage_override` as the way through.

**And the replacement for a vacuous assertion was itself vacuous.** `test_shell_and_log_run_in_parallel`
asserted `read_log(...)["count"] >= 0` on a list length. The rewrite asserted `LOG_PUMP_PAUSED is False`
-- *after* `send_shell` returned, and `h_send_shell` resets that flag in a `finally`, so it reads False
whether or not the pause was ever applied. It would have passed with the bug put back. Observing the
flag requires wrapping `_send_shell` and reading it on entry. The same rewrite also assumed the firmware
logs continuously: measured on a quiet board, `LOG_RING.end` was **identical** either side of the
exchange (23819 both times), so a ring-advance assertion fails against a perfectly good pump.

Worth stating plainly, because it is the same lesson twice in one session: a test that cannot fail is
not caught by running it, and writing one while fixing one is easy.

#### The fifth way the suite was pinned to one board -- fixed (2026-09-02)

§8.40 gave the *measured values* the right treatment: `expect()` skips loudly rather than borrowing
another board's number. The tests that depend on an application **symbol** never got it, so on a board
whose application does not carry the same scaffolding they **fail** where they should **skip** -- and a
failure reads as "the tool is broken" when the fact is "this board's application has no such variable".

Measured on the third application: 11 of 87 hardware tests, every one of them this shape.

```
recurse            missing   ->  breakpoint call-chain test
recurse_fp         missing   ->  function-pointer decode
net_poll_count     missing   ->  wp_set x3
log_const_main     missing   ->  char* and struct-write
cmd_crash_div0     missing   ┐
cmd_crash_unalign  missing   ├-  the four UsageFaults: the application has
cmd_crash_undef    missing   ┘   crash null/stack/bad and nothing else, so
                                 `crash div0` is not a command and the CPU
                                 never stops -- which is not the decoder failing
```

Two different fixes, and the choice between them is the point:

**`needs_app_symbol()` -- skip, for tests that genuinely need that symbol.** Same shape as `expect()`,
including the two separate skip paths (no board ELF configured at all, versus this application not
having it). The message says what is missing, that it is a fact about the application rather than about
the server, and -- deliberately -- **not** to point `test.elf` at another board's ELF to make it pass.
That would work, and it is exactly the "passes for the wrong reason" §8.40 exists to prevent.

**`app_ram_symbols()` -- make the test board-independent, where the symbol was incidental.** The two
watchpoint tests do not need *those* variables, they need *some*: one wants a real name to misspell so
it can check that candidates come back, the other wants more variables than the DWT has slots. Both now
take them from the board's own ELF, so coverage survives changing boards instead of disappearing into a
skip. Same lesson `devstate_symbol()` already carries: do not hardcode a name, go and find one that
exists. It skips loudly if the application cannot supply enough, rather than returning a short list and
letting the assertion fail for the wrong reason.

The test that names a symbol is asking a real question about it; the test that needs "a variable" is
not. Only the first kind should skip.

Result on the third board: **76 passed, 14 skipped, 0 failed** -- from 11 failed.

#### What §8.44 has NOT been run against

Everything above was verified on **Target B** (Cortex-M33): offline 533 passed / 1 skipped,
hardware 76 passed / 14 skipped / 0 failed, with the failure set compared against a pre-change
baseline taken on the same board. Two gaps remain, and both are "not yet run", not "known broken":

- ~~**Target A (Cortex-M4) has never been run with this code.**~~ **Run and clean**:
  87 passed / 3 skipped / 0 failed, the three skips being the closed-loop demo and the two
  multiprobe tests. That board's application carries the full scaffolding, so **none** of the
  `needs_app_symbol` skips apply there and all four UsageFault decodes really execute -- the
  coverage Target B currently cannot give. Worth having done: the run turned up a defect in
  the very helper written to remove board-pinning (below).
- **`app_ram_symbols()` had one chip's SRAM base written into it.** The helper introduced
  above to make two watchpoint tests board-independent selected candidates with
  `0x20000000 <= addr < 0x30000000` -- Target B's SRAM window. Target A's SRAM starts at
  `0x1FFE0000`, so the filter matched **nothing**, and because the helper degrades to a skip
  rather than a failure, both tests quietly lost coverage they had had all along (85 passed /
  5 skipped instead of 87 / 3). It now selects by ELF **section** (`bss` / `datas` / `noinit`),
  which travels with the part. Third instance in one session of the same shape: the fix for a
  board-pinning problem was itself board-pinned, exactly as the replacement for a vacuous
  assertion was itself vacuous.

- ~~**Target C's four fixtures still hold pre-fix `expected_frames`**~~ -- **re-recorded
  2026-09-04**, on the board itself with `record_fixtures.py`. What the marker predicted is
  what the diff contained: **only `file` and `line` moved**, in all four, and `pc`, `function`,
  `via` and the frame count were byte-identical. Worth keeping as evidence, because the two
  changes are the same defect reproducing on a second, independent chip --
  `z_thread_entry` was reported at `kernel.h:918` and is really `thread_entry.c:60`
  (the callee-never-returns case, where the return address equals the caller's `end` and
  resolves to **the next symbol**), and `shell_process` at `shell_ops.h:127` is really
  `shell.c:2021`. Target A alone could not have told a real rule from a fixture fitted to it.

  **And the green offline suite did not cover this.** `test_unwind.py` picks a recording by the
  **specimen** ELF's `build_id`, and the specimen deliberately does not follow the attached board
  (§8.40) -- so 540 passed with the new Target C expectations never once replayed. Pointing
  `ZEPHYR_RA_SPECIMEN_ELF` at that ELF is what exercises them (59 passed / 0 skipped; one *more*
  than with Target A, the deep-overflow scene only that board has). Fourth instance of the
  session's recurring shape: a check that looks like coverage of X while being coverage of Y.

  The `expected_frames_stale` key and its handling stay in `assert_matches_fixture`, because the
  situation recurs on every future board:
  without one, whoever attaches that board first meets
  `('idle', 'kernel.h', 7141) != ('idle', 'idle.c', 30)` -- a real file and a real line on
  both sides, which reads as the unwinder being broken when the fact is that the expectation
  predates the fix. **The marker excuses `file` and `line` only.** `pc`, `function`, `via` and
  the frame count were untouched by that fix, so a marked fixture still asserts them, and the
  failure message says so explicitly -- otherwise the marker becomes a licence to ignore real
  breakage on the one board that cannot re-record. Both halves are pinned offline with
  synthetic frames, so neither needs that board to stay honest.

**The 14 hardware skips are not passes.** Measured breakdown on Target B:

| count | skipped because |
|---|---|
| 11 | this application does not define the symbol the test asks about -- `recurse` (x2), `recurse_fp`, `log_const_main` (x2), `net_poll_count` (x2), and the `crash div0`/`unalign`/`undef`/`invstate` commands (x4) |
| 2 | `tests/hw/test_multiprobe_hw.py` needs two or more J-Links attached at once |
| 1 | the closed-loop demo, which rewrites the app source and reflashes (needs `ZEPHYR_RA_DEMO=1`) |

Those 11 are an honest report rather than a green tick: on this board, nested-call-chain backtrace,
function-pointer decode, `char *` string reading and **all four UsageFault decodes** currently have
nothing watching them. Restoring that coverage means adding the scaffolding to this board's
application -- not pointing the suite at another board's ELF.

#### What the review shape was worth

Every finder was told to read `CLAUDE.md` first and that reporting a documented, measured decision
as a bug is worse than reporting nothing; every verifier was told to default to "not real" when
uncertain. Of 36 raw findings, 8 were refuted and **none of the 28 survivors was a documented
decision misread as a defect**. Two of the four above -- the `pc - 1` rule and `check_exception_frame`'s
`cfsr == 0` handling -- are cases where **the code disagreed with this repo's own documentation**,
which is the class of finding a doc-aware reviewer can see and a doc-blind one cannot.

### 8.45 Where MCP went, and why this server is staying (2026-09-03)

Thirteen agents over six angles, each fact-checked against primary sources; then the two claims the
decision rests on were verified here rather than taken on trust -- one by unzipping the wheel, one by
reading the specification page.

#### The pin's stated reason was wrong

`CLAUDE.md` and `pyproject.toml` both said mcp 2.0 "removed the `@app.list_tools()` /
`@app.call_tool()` decorators **and took `mcp.server.lowlevel.Server` away with them**". Checked
against the shipped `mcp-2.1.1` wheel:

| claim | actual |
|---|---|
| `lowlevel.Server` removed | **false** -- `mcp/server/lowlevel/server.py` still defines `class Server` |
| decorators removed | true -- now `Server(..., on_list_tools=, on_call_tool=)`, handlers `(ctx, params)` |
| `NotificationOptions(tools_changed=)` | unchanged, same signature |
| `send_tool_list_changed` | still exists, moved to `server/connection.py` |
| `validate_input` | gone -- and so is *all* argument validation, which costs us nothing (`_check_args` was always the only gate) |
| `FastMCP` | now a stub module that raises `ModuleNotFoundError` |

So the port is mechanical. The old paragraph priced it as a rewrite **and omitted the thing that
actually blocks it** -- the worst combination, because it makes the upgrade look both impossible and
uninteresting for the wrong reasons.

#### The real blocker is one sentence in the specification

Revision **2026-07-28**, `/specification/2026-07-28/server/tools`, verbatim:

> This set **MAY** be empty and **MAY** change over time … but **MUST NOT** vary per-connection or
> **as a side effect of other requests on the connection**. The set **MAY** vary by the
> authorization presented on the request … since credentials are per-request input, not connection
> state.

That is D3, described and forbidden. `SESSION.stage` is moved by `stage_verify`, `connect`,
`disconnect`, `build` and `stage_override` -- every one a `tools/call`. The sanctioned variation is
by per-request authorization, and stdio has no analogue. The same revision makes
`notifications/tools/list_changed` deliverable only over a `subscriptions/listen` stream the client
opened, and adds required `ttlMs` / `cacheScope` to `tools/list` results: the direction of travel is
clients caching the tool list *harder*.

Its non-normative *Stateful Tools* section names the replacement shape -- keep every tool visible,
have a gated one refuse with an actionable error. `call_tool()` already does exactly that, as the
second half of D3. But it is strictly weaker as the *only* mechanism: the premise of D3 is that
seeing `read_var` before the ELF is confirmed against the board is most of the way to calling it.

**Decision: stay on 1.x, and stay on the handshake ("Legacy") revision.** Upgrading the library
while speaking the current revision buys nothing; adopting 2026-07-28 is a redesign of the product's
core mechanism, not a port. **The condition that would force it** is a host shipping stdio
negotiation that is modern-revision-only -- that, and nothing else, is worth watching. Under the
deprecation policy nothing is removed before 2027-07-28.

#### What was adopted, because it was already available on 1.x

**Tool annotations.** `readOnlyHint` / `destructiveHint` / `openWorldHint` have been in the spec
since 2025-03-26 and in the pinned SDK all along. The defaults are the argument for bothering:
`destructiveHint` and `openWorldHint` both default to **true**, so a client that reads annotations
had to treat `status` and `read_log` as destructive, while nothing marked `flash` or `write_var` as
the ones deserving a confirmation -- and §8.22 measured that picking the wrong probe writes the
other board, while §8.44's `errno` case wrote the reset vector to 0 and the board would not boot.

Three things that decided the partition:

- **Not derived from "does the handler call `SESSION.record()`".** That rule is about stuck
  detection and the sets differ: `send_shell` records an observation *and* runs an arbitrary command
  on the target.
- **`halt` is destructive.** Peripherals keep running while the core is stopped, so a watchdog or a
  comms link can time out; resuming does not undo that (§8.1, §8.14).
- **One table, not 31 arguments**, so the partition is auditable in one place -- and a test asserts
  the three buckets cover every tool, so a new tool cannot inherit a default nobody chose. A second
  test reads each read-only handler's *source* for write calls, because a table claiming `write_sfr`
  is read-only would otherwise be a self-consistent lie.

Also taken: the floor moved to `mcp>=1.29.1` (the 1.x maintenance head). A floor of `1.0` let a
resolver land two years back, including on versions predating the `validate_input=` keyword that
`call_tool()` passes unconditionally.

#### Not taken

`outputSchema` / `structuredContent` (spec 2025-06-18, supported by the pinned SDK). Every handler
already returns JSON through `ok()`, and declaring schemas for 31 tools buys machine-checkability
the callers do not currently ask for. Worth revisiting if a client starts validating.

#### What the process cost, and one bug in it

The aggregation joined fact-check verdicts to findings **by claim string**, and the checkers restate
each claim in their own words -- so every join missed, `holds` came back undefined, and a
`holds !== false` test counted all 48 claims as verified. The report read "48 survived, 0 struck"
and the synthesizer was handed an empty corrections section. Ten claims had in fact failed
checking, including a peer project's tool count (16 vs 24) and performance figures attributed to the
wrong project. Binding by position fixed it, and an unmatched finding is now counted and warned
about rather than silently passing.

Same shape as the three defects §8.44 records: **a verification step with a quiet join failure looks
exactly like unanimous agreement.**

## 9. Error-handling principles

Every error must carry "what you can do next" -- never just return a failure.

| Situation | Behavior |
|---|---|
| J-Link not connected | Report it plainly, do not retry, suggest checking whether another program holds it |
| ELF has no `_SEGGER_RTT` | Suggest adding `CONFIG_USE_SEGGER_RTT=y` and rebuilding |
| symbol does not exist | Return the 3 closest candidates (so the AI does not keep guessing names) |
| SFR name does not exist | List every register of that peripheral |
| BP budget exhausted | Return the in-use list, require freeing one first |
| ELF build_id mismatch | Warn that the ELF and the on-board firmware disagree; every value read is untrustworthy |

---

## 10. Open questions

Two parts. **Decided items keep their rationale**, because "why it was chosen at the time" is harder to reconstruct than the conclusion itself.

### 10.1 Still undecided

None right now. The previous open item (whether a debug connection freezes the WDT) was confirmed by measurement on 2026-08-24 and moved to [§8 Known pitfalls](#8-known-pitfalls).

### 10.2 Decided (rationale retained)

2. ~~The actual numbers for the stuck thresholds~~ -- **calibrated (2026-08-24). The conclusion is that the numbers were not the problem; what was being measured was wrong.**

   Three findings, listed in order of their importance:

   **(a) Condition B was dead in real use.** 8 handlers read `a.get("_hypothesis")`, but that name **appeared in no tool's schema** -- the AI could not see it and could not pass it in, so "same hypothesis repeated" never had a chance to hold. Changed to a public `hypothesis` parameter and added to the schema of 8 observation tools. Requiring the caller to state "which hypothesis am I testing" also forces explicit reasoning out of it.

   **(b) Stuck detection could only see 2 tools.** Only `read_log` and `send_shell` called `record()`, while the body of a debug loop is `read_var` / `read_sfr` / `backtrace`. Conditions A and C therefore could not measure what was actually happening. Now widened to 8 observation tools; the ones that change target state (`halt` / `write_*` / `bp_*` / `build` / `flash`) are deliberately not recorded -- their whole purpose is to make the state change, and recording them would make condition A never hold.

   **(c) Conditions C and A measured the wrong thing, and their errors ran in exactly opposite directions.** Measured:

   | Situation | Old behavior | Should be |
   |---|---|---|
   | 9 observations that are **all different** | judged stuck | should not be -- that is a serious investigation (I2C bring-up easily exceeds 10) |
   | A/B/A/B alternating 8 times | **not caught at all** | should be caught -- the textbook rut |
   | 5 registers read in a row under one hypothesis | false alarm on the 2nd | should not be -- one hypothesis takes several places to confirm |

   So it now measures "is there progress" instead of "how many times":

   - **A (unchanged)** `STUCK_SAME_STATE_N=3`: 3 consecutive observations with identical results.
   - **B (semantics changed)** `STUCK_HYPO_REVISITS=2`: the **total** number of times a hypothesis is "left and returned to". `H1 H1 H1` is a normal investigation; `H1 H2 H1 H2` is going in circles. Counting the total rather than each hypothesis's own count -- when alternating, each hypothesis is returned to only once, yet the whole thing is already circling.
   - **C (semantics changed)** `STUCK_MIN_ATTEMPTS=8` + `STUCK_NOVELTY_RATIO=0.5`: 8 or more accumulated attempts with fewer than half of the observation results distinct. This is the one that catches A/B/A/B.
   - **D (new)** `STUCK_HARD_CEILING=30`: a pure count ceiling. Even all-new observations should not go on forever, but the threshold must sit far above normal investigation volume.

   **Calibration method**: run the whole hardware test suite (68 tests, all known-good normal operations, several hundred real reads) and count the triggers -- any trigger is a false positive. Result: **zero false positives**, including after widening recording from 2 tools to 8. The only real triggers came from the situations deliberately constructed in `test_session.py`.

   This is not "calibrated across several real debug sessions"; the sample is still a test suite, not a human's debugging history. But it does prove this much: normal operation does not false-alarm, and all four situations that should be caught are caught.

3. ~~RTT behavior while halted~~ -- **settled (2026-08-24)**: split by "can this call still give a true answer", not by always resuming or always erroring out.

   - **`send_shell` refuses outright.** If the shell thread is not running there cannot be a response. It used to wait out the full timeout and return 0 lines, and "no response" gets read as a broken shell. **Deliberately does not auto-resume**: the reason is exactly symmetric to `read_core_regs` not auto-halting -- changing target state is the caller's decision, and a resume would run the target past the very point you just halted to look at.
   - **`read_log` does not refuse.** "The target is halted, so there is no new log" is a **true and complete** answer, not a failure. `silence_diagnosis` says so.
   - **Verifiers must state the real cause.** `_v_log` / `_v_shell` say it is a halt when halted, instead of listing "check CONFIG_LOG_BACKEND_RTT / buffer index / shell thread" -- in this situation those all point the wrong way.

   The rule this generalizes to: **changing target state is the caller's decision; but reporting the current state truthfully needs no refusal.**

4. ~~How precise each stage's `passed` verifier should be~~ -- **implemented** (see §6). Three principles:

   - **Evidence beats booleans.** A verifier returns "the timestamp advanced from 356.036s to 358.036s", not `passed: true`. The former can be re-checked; the latter can only be believed.
   - **A verifier should fail for exactly one reason.** stage 3 no longer waits for the boot banner (a board that has been up a while will never show one); it watches the timestamp advance -- so a failure means only "the log channel is not alive".
   - **Refuse rather than guess -- but you may require the caller to set the question.** stage 6 with no `peripheral`, stage 7 with no read method and no `expect`, both fail outright and explain what must be specified. A green light produced by guessing is worse than no green light; but "the tool does not know the answer" is not the same as "this cannot be verified".
     stage 8 genuinely has no verifier (it gates nothing).

   Verified to refuse correctly: clock expectation mismatch, wrong shell command name (`kernel threads` vs `kernel thread list`), bus module in module stop, missing required parameters, misspelled peripheral name (returns `passed=False` rather than throwing).

5. ~~Coverage of the official Renesas SVD~~ -- **sufficient**. 111 peripherals / about 11,000 registers; see §12 for how to obtain it. Some field descriptions look contradictory (see `PCNTR1` in §8), but that is RA's design rather than an SVD error; the BSP header is still a useful second source.

6. ~~The devicetree LED pin disagreed with measurement~~ -- **the root cause was byte-wide access** (see the first item in §8). After the fix, `PORT4.PODR` bit 3 really does toggle and `PORT4.PDR` bit 3 = 1, consistent with `led1 = <&ioport4 0x3>`.

   The lesson is worth recording: port scanning, `ioport4`'s `reg`, and `port = <0x4>` had all been ruled out, and it was still off by 8 bits -- "off by exactly one byte" was the key clue, pointing at access width rather than pin mapping. It finally took a breakpoint reading the driver argument (`pins = 0x00000008`) plus disassembly (`ldrh`/`strh`, unmistakably 16-bit access) to pin the problem on the tool itself. **When an observation conflicts with two independent authoritative sources, suspect the observing tool first.**

7. ~~`decode_scalar` did not resolve DWARF types~~ -- **replaced by `dwarftype.py`** (see D9). Supports base (signed/unsigned/float/bool), pointers (including function name and string fetch for `char *`), enum (including invalid-value detection), arrays (including unknown length), struct / union (including bitfields).

   Still unsupported, and said so explicitly: nesting deeper than 4 levels, member offsets that are not constants, locations described by a DWARF expression, TLS variables (see §8).

---

## 11. Explicit non-goals

- **No physical-layer problems** (wiring, power, pull-ups) -- only points out "the signs point at hardware"
- **No automatic patch application** -- produces a diff for a human to review. Localization reaches ~90%; automatically getting the code right, about 30%
- **No motor-control scenarios** -- a halt leaves the PWM stuck at some duty, so the high side keeps conducting and burns the power stage; an FOC control loop is 20–100 μs, and one breakpoint stop kills it. If this is ever taken on, halt / bp_set must be disabled under a motor profile via stage gating
- The first version **does not support non-RA platforms** (the architecture leaves room)

---

## 12. Environment rebuild steps (if starting from zero)

```powershell
# 1. Dependencies
winget install Kitware.CMake Ninja-build.Ninja oss-winget.gperf `
  Python.Python.3.12 Git.Git oss-winget.dtc wget 7zip.7zip
# 7-Zip must be added to PATH manually

# 2. workspace
py -3.12 -m venv C:\zephyr\.venv
C:\zephyr\.venv\Scripts\Activate.ps1
pip install west
west init -m https://github.com/zephyrproject-rtos/zephyr C:\zephyr
cd C:\zephyr
west update
cmd /c zephyr\scripts\utils\west-packages-pip-install.cmd
west zephyr-export

# 3. SDK
cd C:\zephyr\zephyr
west sdk install -t arm-zephyr-eabi

# 4. Verify
cd C:\zephyr
west build -p always -b <board> <app-path>
west flash

# 5. MCP dependencies (mcp must be 1.x, see §3 D3)
pip install pylink-square pyelftools "mcp>=1.0,<2" cmsis-svd
```

### Obtaining the SVD

Renesas ships its SVDs inside the CMSIS device family pack; e2studio will not extract one on its own:

```bash
curl -L -o ra_dfp.pack https://www2.renesas.eu/Keil_MDK_Packs/Renesas.RA_DFP.6.3.0.pack
python -c "import zipfile;zipfile.ZipFile('ra_dfp.pack').extract('SVD/<part>.svd')"
```

The pack is about 91 MB; all that is needed is the roughly 5 MB `SVD/<part>.svd` inside it. The version list and the SVD filename for each device can be looked up in
`%LOCALAPPDATA%\Arm\Packs\.Web\Renesas.RA_DFP.pdsc` (it is there once e2studio is installed).

Loading takes about 10 seconds (11,000 registers) and happens when `connect` is given `svd_path`.

Also required: the **SEGGER J-Link Software and Documentation Pack** (pylink calls its C library).

Adding the workspace to the Windows Defender exclusion list is recommended to speed up builds:

```powershell
Add-MpPreference -ExclusionPath "C:\zephyr"
```

---

## 13. Example MCP client configuration

```json
{
  "mcpServers": {
    "zephyr-ra": {
      "command": "C:\\zephyr\\.venv\\Scripts\\python.exe",
      "args": ["-m", "zephyr_ra_mcp.server"],
      "env": {
        "ZEPHYR_RA_PROJECT": "C:\\path\\to\\your\\project",
        "ZEPHYR_RA_MOCK": "0"
      }
    }
  }
}
```

`ZEPHYR_RA_MOCK=1` switches to no-hardware mode, for Phase A-E development.

---

## 14. Acceptance criteria

**Minimum usable (Phase A)**
Call `connect` and `read_log` from an MCP client and see the board's Zephyr log in the conversation.

**Core value (Phase C) -- achieved (on Target A)**

Both situations pass, and are correctly told apart:

| Situation | CFSR | active bits | faulting addr | Verdict |
|---|---|---|---|---|
| null deref | `0x82` | DACCVIOL + MMARVALID | `0x00000000` | null pointer dereference |
| stack overflow | `0x92` | DACCVIOL + **MSTKERR** + MMARVALID | `0x1FFE2150` | stack overflow |

Both are MemManage faults; they are distinguished by `MSTKERR` and by whether the faulting address is close to 0. The order of the checks (null check first, and requiring `addr < 0x100`) is what makes this work at all.

The prerequisite is `catch_faults=true` at `connect` (the default) -- otherwise the firmware's handler clears CFSR to 0.

**Full closed loop (Phase F) -- achieved (on Target A)**

`build → flash → stage_verify` dispatched entirely through `call_tool`, passing on real hardware:

| Step | Result |
|---|---|
| `read_devicetree("iic0")` | `/soc/iic0@40053000` status **disabled** -- corroborates the all-1s (module stop) seen by stage 6 |
| `read_devicetree("led1")` | `gpios = <&ioport4 0x3 0x0>` -- devicetree independently confirms the LED is on **pin 3**, consistent with the byte-access fix in §8 |
| `build` (incremental) | footprint `FLASH 67,284 B / 3.21%`, `RAM 14,976 B / 2.29%`; stage falls back from 6 to 1, available tools 23 → 12 |
| `read_var` after build | blocked by gating: "tool 'read_var' is not available at the current stage (1)" |
| `flash` | auto disconnect → west flash → reconnect with the original parameters, `{'was_connected': True, 'reconnected': True}` |
| re-verify stage 1-5 | all pass, back to 23 tools |
| build failure path | compile errors extracted correctly (`file:line:col: error:` plus that source line), and **stage is left alone** -- no new ELF was produced, so board and ELF still agree |

**"Three rounds in a row with no human operation" -- achieved (on Target A)**

Built as `tests/demo_closed_loop.py` (test entry point `tests/hw/test_closed_loop_hw.py`,
skipped by default, needs `ZEPHYR_RA_DEMO=1`). Each round: rewrite
`DEMO_SEED` in `src/demo_knob.h` → `build` → confirm gating really took `read_var` away → `flash` →
`stage_verify(1..5)` to re-establish the facts → `reset` → ask once via the log and once via memory.

| Round | seed | on-board checksum | build_id | elapsed |
|---|---|---|---|---|
| start | 1 | `0x9E3779B1` | `a48a4fdbb034` | |
| 1 | 75761 | `0xDF7486A1` | `7b30977f4bcf` | 60.8 s |
| 2 | 15809 | `0x7FD1EB71` | `b51d306e1d75` | 59.8 s |
| 3 | 43729 | `0x0219E381` | `d737915ea47d` | 59.7 s |
| restored | 1 | `0x9E3779B1` | `a48a4fdbb034` (**identical to the start**) | |

180 seconds in total, zero human operations throughout. Running it again through the pytest entry point passes the same way (194 seconds --
the offline test set was running in parallel on the same machine at the time). Three points that matter by design:

**Each round's seed is derived from the checksum observed in the previous round** (`0x9E3779B1 → 75761`
→ `0xDF7486A1 → 15809` → ...), not a hardcoded sequence. If the observation does not actually make it back to the host,
the loop cannot continue -- that is what makes it closed.

**The firmware computes the checksum itself, and the host computes its own copy to compare.** Comparing only "the constant read
back equals the one just written" misses the deadliest failure: when the flash did not take effect but the ELF is already updated, `read_var` takes the new
symbol address to read the old firmware, and what it reads is exactly the value written in the previous round -- it passes, and it is wrong. That is
the shape of §8.20.

**One fact travels two independent paths**: `read_log` reads the line the firmware printed itself, `read_var`
reads memory directly, and the seed and the checksum must agree on both sides.

The restore step is part of the verification too: rebuilding after changing the file back gives a **build_id byte-for-byte
identical to the start**, which means this build is reproducible, and the build_id that `tests/fixtures/` is bound to
does not go stale just because the demo was run.

**Source-level diagnosis (on Target A)**

`backtrace` is implemented on DWARF CFI, verified on real hardware:

| Situation | Result |
|---|---|
| called while running | refuses and requires a halt first (same reason as `read_core_regs`, deliberately no auto-halt) |
| halt while idle | `arch_cpu_idle` → `idle` @ idle.c:30 → `z_thread_entry` @ kernel.h:918 |
| breakpoint hit | `recurse` @ main.c:39 → `execute` @ shell.c:983 → ... → `z_thread_entry` (6 levels) |
| **null deref** | `fault_location = cmd_crash_null @ main.c:27` -- exactly the `*p = 0xDEADBEEF;` line. 7 full levels after crossing the exception boundary |
| **stack overflow** | `MSTKERR` detected, `fault_location` returns `None` with an explanation that the exception frame is untrustworthy; the stop reason points out that `0x3493DA98` is not inside any known function |

The first is "knowing which line"; the second is "knowing which line you must not believe". Both beat guessing an answer.

---

## Appendix -- Reference resources

| Resource | Location |
|---|---|
| Zephyr Getting Started | docs.zephyrproject.org/latest/develop/getting_started/ |
| Zephyr supported boards | docs.zephyrproject.org/latest/boards/ |
| Renesas Zephyr fork | github.com/renesas/zephyr |
| Zephyr SDK releases | github.com/zephyrproject-rtos/sdk-ng/releases |
| pylink documentation | pylink.readthedocs.io |
| Renesas AI Skills | github.com/renesas/renesas-skills (generates launch.json; complementary to this project, no overlap) |
