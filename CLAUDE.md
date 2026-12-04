# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

`zephyr-ra-mcp` — an MCP server that lets an AI drive Zephyr firmware on Renesas RA directly (RTT log, shell, variable/SFR read and write, breakpoints, execution control). The goal is a build → flash → observe → modify loop that needs no human in it.

Code comments and documentation are all in English. Keep using that language.

Throughout these documents, measurements are attributed to **Target A** (Cortex-M4), **Target B** and **Target C** (both Cortex-M33). Product names are deliberately not recorded: what a number needs to carry is which class of part it came from, and whether two numbers came from the *same* part — not which board to buy. Attribution itself is not optional, though. An unattributed measurement reads as a default, and "a plausible number from the wrong chip passes for the wrong reason" is the failure this project keeps guarding against.

Three documents, three jobs. Read the matching one before changing anything:

| Document | Contents |
|---|---|
| [PROJECT_PLAN.md](PROJECT_PLAN.md) | Measured hardware/environment numbers, the specs of all 31 tools, the traps we fell into. **Source of truth** |
| [ARCHITECTURE.md](ARCHITECTURE.md) | The reasoning behind design decisions D1–D5, the state model, the stuck-detection rules |
| [README.md](README.md) | Phase progress table |

## Layout

```
src/zephyr_ra_mcp/     server.py probe.py elf.py svd.py session.py stages.py building.py logring.py unwind.py dwarftype.py
*.md                   repo root: README / CLAUDE / ARCHITECTURE / PROJECT_PLAN
pyproject.toml         src-layout, setuptools auto-discovery, no packages setting needed
```

Modules import each other relatively (`from . import stages`); the entry point is `zephyr_ra_mcp.server:main`.

## Common commands

```bash
pip install -e .
ZEPHYR_RA_MOCK=1 python -m zephyr_ra_mcp.server   # no-hardware mode
```

The environment lives in `C:\zephyr\.venv` (mcp 1.29.0, pylink-square 1.7.0 and pyelftools are all installed; `server.py` imports fine).

**`mcp` must stay on 1.x — and the reason is the *specification*, not the SDK.**

The previous version of this paragraph said 2.0 "took `mcp.server.lowlevel.Server` away". **That is
false**, and it mattered: it priced the upgrade as a rewrite while omitting the one thing that
actually blocks it. Checked against the shipped `mcp-2.1.1` wheel: `mcp/server/lowlevel/server.py`
still defines `class Server`, `NotificationOptions(tools_changed=...)` is unchanged, and
`send_tool_list_changed` still exists (moved to `server/connection.py`). What did change is
registration — `@app.list_tools()` / `@app.call_tool()` became constructor keywords
`Server(..., on_list_tools=, on_call_tool=)` with handlers taking `(ctx, params)` — plus
`FastMCP` → `MCPServer` (the old module is now a stub that raises) and the removal of
`validate_input` along with **all** argument validation, which costs us nothing because
`_check_args` was already the only gate.

So the SDK port is mechanical. The blocker is one sentence in spec revision **2026-07-28**
(`/specification/2026-07-28/server/tools`), quoted verbatim:

> This set **MAY** be empty and **MAY** change over time … but **MUST NOT** vary per-connection or
> **as a side effect of other requests on the connection**.

That is D3, described and forbidden. Our tool set is moved by `stage_verify`, `connect`,
`disconnect`, `build` and `stage_override` — every one of them a `tools/call`, i.e. exactly "a side
effect of other requests on the connection". The one sanctioned variation is by *authorization
presented on the request*, and stdio has no analogue. The same revision adds required `ttlMs` /
`cacheScope` on `tools/list` and makes `notifications/tools/list_changed` deliverable only to
clients that opened a `subscriptions/listen` stream — the whole direction of travel is clients
caching the tool list harder, which is the opposite of what D3 needs.

**So: do not upgrade to chase the SDK.** Upgrading the library while still speaking the older
revision buys nothing; adopting 2026-07-28 requires redesigning the product's core mechanism, not
porting it. The sanctioned replacement shape is in that revision's non-normative *Stateful Tools*
section: keep every tool visible and have a gated one refuse with an actionable error — which
`call_tool()` already does, and which is strictly weaker, because the whole premise of D3 is that
seeing `read_var` before the ELF is confirmed is most of the way to calling it.

**The condition that would force a move** is a host shipping stdio negotiation that is
modern-revision-only. That is the one thing worth watching; nothing in the deprecation policy
removes anything before 2027-07-28.

Real hardware additionally needs the SEGGER J-Link Software and Documentation Pack (pylink calls its C library; it is not pure Python).

```bash
pytest                    # offline, about 1 minute
ZEPHYR_RA_HW=1 pytest     # plus the ones that need a board attached
```

There is no lint setup. Tests are split into `tests/offline/` (no board needed) and `tests/hw/` (board needed);
see [tests/README.md](tests/README.md).

An `err()` message that **points the wrong way is worse than no message at all**. Two measured cases:
with no SVD loaded we said "register X not found" (the caller goes hunting for a typo), and
`peripheral_registers` returned an empty list on a miss (you cannot tell "no registers" from "no such
peripheral"). When a query API finds nothing it must raise and offer candidates, not return an empty value.

**Changing target state is the caller's decision; reporting the situation truthfully needs no refusal.** `read_core_regs`
does not halt for you and `send_shell` does not resume for you (it refuses while halted and explains why), but `read_log`
does not refuse while halted — "the target is stopped, so there is no new log" is a true and complete answer. The verifiers work the same way:
the halt check in `_v_log` / `_v_shell` goes **before** every other failure branch. When you can establish the reason, do not list
possibilities.

**Verifiers (`STAGE_VERIFIERS`) must not raise.** The contract is to return self-verifying evidence; a misspelled name
is one clear "did not pass" plus one clear reason, and turning it into an "unexpected error" makes the caller think the tool is broken.
That is why `_v_bus` catches `SvdError` itself.

**When touching anything unwind-related, watch `tests/fixtures/`.** Those are recordings of a real fault
scene (core registers plus every address the unwinder actually read), keyed to `elf_build_id`. Rebuild
and you must re-record (`python tests/record_fixtures.py`, board required), otherwise the offline tests
skip rather than fail — which is losing coverage silently.

## Architecture notes

### The only state lives in server.py

`server.py` has four globals at the top: `SESSION`, `PROBE`, `ELF`, `SVD`. MCP calls are stateless; everything that has to survive across calls hangs off `Session` and is persisted to `$ZEPHYR_RA_PROJECT/.zephyr-ra-mcp/session.json`.

**This means stage progress survives a process restart.** If you are testing gating behaviour and tools suddenly multiply, check that json first — deleting it resets everything. On load, `connected` is always forced back to `False`.

### Every tool declares what it does to the target

`READ_ONLY_TOOLS` / `DESTRUCTIVE_TOOLS` in `server.py` drive `_t()`'s `ToolAnnotations`.
**The defaults are why this is not optional**: `destructiveHint` and `openWorldHint` both default to
*true* in the spec, so without the table a client that reads annotations treats `status` and
`read_log` as destructive, and nothing distinguishes `flash` and `write_var` — the two the project
has actually been burned by (§8.22 wrote the wrong board, §8.44's `errno` case wrote the reset
vector to 0).

Three rules when adding a tool:

- **Do not derive it from "does the handler call `SESSION.record()`".** That rule is about stuck
  detection, and the sets differ: `send_shell` records an observation *and* runs an arbitrary
  command on the target.
- **Classify it, or the test fails.** The three buckets must cover every tool; a new one cannot
  quietly inherit a default nobody chose. The third bucket is deliberate — mutating but undone by
  another tool here (`bp_set`/`bp_clear`, `resume`/`step`).
- **`halt` is destructive.** Peripherals keep running while the core is stopped, so a watchdog or
  comms link can time out, and resuming does not undo that (§8.1, §8.14).

`test_a_tool_that_writes_the_target_is_never_marked_read_only` checks each read-only handler's
*source* for write calls, because a table asserting `write_sfr` is read-only would otherwise be a
self-consistent lie.

### Adding a tool means changing three places

Miss any one of them and the tool is either permanently invisible or blows up (`tests/offline/test_registration.py`
catches it, but look properly anyway):

1. `ALL_TOOLS` in `server.py` (the schema)
2. `HANDLERS` in `server.py` (the `h_*` async function)
3. some `Stage.unlocks` in `stages.py` (otherwise gating filters it out forever)

`call_tool()` uses each tool's own `inputSchema` to reject missing and unknown arguments. The low-level Server
API validates nothing, and without that check `read_sfr(register=...)` becomes `KeyError: 'name'` —
a message that points the caller at the SVD (the wrong way) while the misspelled argument is silently dropped. **The schema is the
single source**; do not maintain a second parameter list anywhere. Keys starting with an underscore are let through
(`_hypothesis` is an internal name kept for compatibility).

### The transport layer needs its own tests (§8.28)

`@app.call_tool()` was once attached to `_check_args` instead of to `call_tool`. The result:
`tools/list` worked perfectly, and **every single `tools/call` returned
`object NoneType can't be used in 'await' expression`** — mcp `await`ing the
`None` returned by a synchronous function. Gating, `HANDLERS`, `ok()`/`err()` — that whole path was never
walked once, which means this server had never actually been usable by a client at all.

And all 434 tests were green at the time, because **every one of them called `server.call_tool()` directly**.
`tests/offline/test_transport.py` was therefore changed to go through the handler actually registered in
`app.request_handlers`, and to spawn a real process that runs initialize → tools/list → tools/call.
**Do not write a new check that only calls `call_tool()` and count it as coverage.**

`validate_input=False` is deliberate: mcp's default jsonschema messages are in English,
carry no "what can I do next", and do not reject extra arguments. `_check_args` is the one and only gate.

`Server()` must be passed `version=__version__`, otherwise `serverInfo` reports the mcp SDK's own
version number.

### The two Probes must expose the same public interface (§8.29)

`detect_debug_resources` was once added to `JLinkProbe` only, with no declaration on the `Probe` ABC —
so the abstract-method check could not catch it, and `ZEPHYR_RA_MOCK=1` died on the very first step of
`connect` with an AttributeError. Every offline test instantiates `MockProbe()` directly and never goes through `connect`,
so not one of them went red.

Anything that only needs `read_u32` belongs on the base class, not on a subclass. What pins this down is
`test_both_probes_must_expose_the_same_public_api` — identical public method sets on both sides, which is more
durable than adding ABC declarations one at a time.

### Gating is the core of the design, not decoration (D3)

`list_tools()` returns dynamically based on `SESSION.stage`, and `call_tool()` checks again. Using the low-level `Server` API instead of FastMCP is entirely for this — do not switch to FastMCP's static registration for convenience.

`ALWAYS_AVAILABLE` (the stage_* tools plus status) is present at every stage.

**And the client must be actively notified (§8.30).** Computing it correctly is worthless on its own: after initialize the client
asks `tools/list` exactly once, and we were at one point still declaring `tools.listChanged: false`, i.e. promising
it never needed to ask again — the 17 tools unlocked by a stage did not exist for it, ever, while the server side looked perfectly fine.
`_run()` must pass `NotificationOptions(tools_changed=True)`, and `call_tool`'s
`finally` compares the before and after sets and calls `send_tool_list_changed()` when they differ.

**Compare the sets; do not intercept `stage_verify`.** Other things move the stage too: `build` (back to 1),
`stage_override`, `connect`/`disconnect`. If nothing changed, do not notify, or every call forces the client to
re-fetch the whole schema. With no request context, catch only `LookupError`; catching
`except Exception` would swallow genuine send failures along with it.

### "Overridden" and "verified" must not be the same number

`stage` is just a number; you cannot see from it how many of those stages were talked past with one `stage_override` sentence.
The next step differs: a verifier leaves self-verifying evidence behind, an override leaves someone's
claim behind. That is why `status`'s `stages` is split into three columns: `verified` / `overridden` /
`no_evidence`.

The third column exists for "the stage number got there without leaving any basis". The normal flow cannot reach it (`stage`
is only advanced by a passing verifier), but `session.json` can be hand-edited, and on load we would not notice
— listing it is better than accepting it silently.

### An `ALWAYS_AVAILABLE` tool must not depend on anything that can break (§8.38)

`status` is the first tool called when something goes wrong, so it must not be able to fail itself. It used to do
`halted=p.is_halted() if p else None`, which raised outright when the probe was broken — **the only tool that can
answer "what on earth is going on right now" answered with an exception**, so you could not even get the stage or pump state.
Now a probe failure is reported as a `probe_error` field (same name, same meaning as in `_release_probe()`).

The other half of the same catch: **a failed `h_connect` must clear the probe.** `PROBE` is assigned before
`connect()` runs, so a failed connection leaves behind a probe that was constructed but never connected, and
`_need_probe()` only looks at `PROBE is None` — every tool afterwards believes we are still connected.

### Patching a name that is only reached when a condition holds fails silently (§8.39)

`server.USE_MOCK` is a constant read from `ZEPHYR_RA_MOCK` at import time, and the offline tests
never set it — so `monkeypatch.setattr(server, "MockProbe", fake_probe)` **does nothing at
all**, and `h_connect` goes through the real `JLinkProbe`. You have to patch `USE_MOCK` along with it.

One offline test therefore quietly went and talked to real hardware, and was green — for the single reason that this machine
happened to have two probes plugged in. **A fake object's error message must carry a marker that could never appear in a real error**, otherwise
"we did not go through the fake one" never gets said out loud.

### The test suite has a board profile, and an unmeasured value is not a default (§8.40)

`BOARD_PROFILES` holds what was **measured on each board** -- core, breakpoint
quota, SystemCoreClock, LED pin. **It is not checked in**: `tests/support.py`
only does `_LOCAL.get("profiles") or {}`, so the shipped value is an empty
dict, and the real profiles live in the gitignored `tests/local_config.json`
(copy `tests/local_config.example.json` and edit; the `profiles` keys are
Zephyr board names, and every path, part number and device name resolves the
same way -- environment variable first, then that file, then nothing). Adding
a board means editing that file, **not** `support.py`. `expect(key)` reads the
profile and **skips loudly** rather than borrowing another board's number, and
it has two separate skip paths -- **no profile for this board at all** (which
is what a fresh machine hits, because `BOARD` is `""` there) and **this key
not measured on it yet**. Keeping them apart matters: the first is "you have
not configured this machine", the second is "go and measure it", and a
plausible number from the wrong chip passing for the wrong reason is the
failure this project keeps guarding against.

Two more separations that came out of bringing up a third chip:

- **`ZEPHYR_RA_SPECIMEN_*` vs `ZEPHYR_RA_TEST_*`.** `tests/offline` parses
  specimens (DWARF / SVD / `zephyr.dts`); `tests/hw` talks to the board under
  test. They shared one set of variables until Target C, where pointing the
  whole suite at the new board made 11 parser tests fail about PORT4 living at
  a different address. A specimen only has to keep existing on disk.
- **Assert the class of event, not the bit name.** `assert "MSTKERR" in
  active_bits` broke on Armv8-M, which catches the overflow as `STKOF` one
  step earlier -- the §8.36 lesson, repeated on the test side.
- **`tests/fixtures/` holds one recording per board** (`<scene>.<label>.json`,
  e.g. `unwind_idle.target_a.json`), picked by `elf_build_id` so that
  rebuilding one board only stales that board's set. The label comes from
  `support.board_label()` -- the profile's `label` key, falling back to the
  board name -- so a **filename never carries a product name**; all it has to
  do is stop two boards' recordings from overwriting each other, and which
  board it was is settled by `elf_build_id`, not by the name. Re-record with
  `record_fixtures.py` rather than filing one by hand under the Zephyr board
  name. The fault fixtures are replayed for every board present, which
  is what pins both the MSTKERR and the STKOF decode path offline.

**STKOF is not just MSTKERR by another name, and it is not the opposite
either.** Measured on one chip, one firmware, the same `CFSR = 0x00100000`:
a recursive overflow left the exception frame intact and unwound 16 correct
frames, while an overflow through 16 distinct 512-byte frames left
`0xAAAAAA02` (INIT_STACKS fill) and could not be walked at all. **So the bit
tells you nothing about whether the frame can be trusted** -- `fault_location`
stays suppressed for both, and rules written around MSTKERR do not
automatically transfer. §8.40 has the table; both scenes are recorded and
replayed offline so the counter-example cannot be forgotten.

**Ask the frame instead of the bit (`check_exception_frame`).** The bit still
tells you nothing, but the frame itself does: the stacked xPSR has to satisfy
things a Cortex-M cannot violate — T set (there is no ARM state, **except under INVSTATE, whose whole definition is that the Thumb bit was clear** — so that one check is applied only when the CFSR is known and says otherwise), reserved
[23:20] zero, and an exception number that agrees with EXC_RETURN's mode. It
**rules frames out; it never rules one in**, which is why the key is called
`impossible` and not `trustworthy`: with `CONFIG_INIT_STACKS` off an overflow
runs into stale data, and stale data left by an earlier genuine frame passes
every check while describing a different moment. `fault_location` therefore
stays suppressed for MSTKERR/STKOF as before — what changed is that the
reason is now the specific invariant that broke.

**Do not replace this with a check for the `0xAA` fill.** That was the obvious
idea and it is not merely fragile, it is wrong on a scene we have: the M4
MSTKERR recording carries **no fill at all** (stale live data, with a RAM
address in the xPSR slot), and the unwinder turns it into `tcp_recv @
tcp.c:541` — real function, real file, real line, entirely invented. A fill
check waves that through. Measured across all recorded scenes: 3 accepted
(both null-deref plus the recursive overflow), 2 ruled out, 0 misjudged.

**And the offline suite being green did not make it right.** The first version
called T=0 impossible outright, passed every offline test, and then lost a
correct `fault_location` on hardware the moment `crash undef` ran — because
**no recorded scene is a UsageFault**. `tests/fixtures/` holds overflows and
null derefs; INVSTATE, DIVBYZERO, UNALIGNED and UNDEFINSTR live only in
`tests/hw`. A rule about exception frames therefore cannot be declared sound
from the offline suite alone, however many scenes it replays.

### Every handler should go through ok() / err()

`ok()` automatically attaches `stuck_warning` (when triggered) and saves the session; bypassing it loses both stuck detection and persistence.

An `err()` message must carry "what you can do next" — this is a project-wide principle, and the messages on `ProbeError` / `ElfError` / `SvdError` follow it too. Those three exceptions are caught by `call_tool()` and turned into clean errors; anything else becomes an "unexpected error", which means a message with guidance is missing and should be added.

### Reading and writing SFRs while running works, but do not pretend it is faster than it is (§8.3)

No halt needed — SWD goes through the DAP and has nothing to do with whether the core is stopped. The measured ceiling over MCP is
~310 `read_sfr`/s and ~127 `write_sfr`/s, and **the bottleneck is USB round-trip latency, not
SWD bandwidth**: reading 256 bytes at once amortizes to 76 us per word, 12 times faster than reading them one by one.
When addresses are adjacent, read the whole block with `read_mem`; do not loop over `read_sfr`.

Two things will make your conclusions wrong: **peak jitter is 9.4x the median** (USB scheduling), so a sampled
time axis is only "approximate"; and **several registers cannot be read at the same instant** (2.4 ms between two consecutive reads),
so reading N registers gives you values from N moments, not one snapshot. For precise timing, use the board's own timer.

### SFR scanning: the data is reliable, the timing is not (§8.5)

Roughly 70,000 measured reads (with halt / resume / reset / shell going on at the same time): **0 exceptions,
0 silently wrong values**. Reliability is not the problem.

Timing is. Peak jitter is 6x the median, and **a fixed-period scan loop will drift**.
Record the time you actually measured; do not compute "sample n = n × period". For long scans, read a
sentinel register alongside (a read-only constant like `CPUID`); if its value is wrong you know that whole round
is untrustworthy.

### Failure that looks like success: five bugs of the same shape this round

`wp_set` armed nothing yet reported a handle and remaining quota (§8.13); `rtt_write` threw away
"how many bytes actually went in" and silently truncated commands (§8.8); `halt` unconditionally reported
`halted=True` (§8.19); the API measuring RSS returned 0 on failure, which looked like "no growth".

The fifth was `h_flash`: `west flash` printed `Could not start CPU core` and still returned
`rc=0`, so we reported `flashed=True` while the board sat halted — and then stage 3 would say
"no RTT data, check CONFIG_LOG_BACKEND_RTT", **actively pointing the human the wrong way**
(§8.20). It now confirms `is_halted()` and scans west's output, attaching a warning that asks for a
`reset(halt_after=false)` first.

**General rule: any call that returns a success flag or a count must have its return value inspected, and after "done" you must
confirm the state really changed.** `halt()` / `resume()` now poll to confirm and raise a `ProbeError` with guidance when they fail;
`h_halt` / `h_resume` report the actual state instead of an assumption.

### Always look at what `rtt_write` returns (§8.8)

The down-buffer defaults to 16 bytes, so not fitting in one write is normal. Writing once and dropping the return value
silently truncates commands — measured, `kernel thread list` (18 characters) became
`kernel thread l`, the target answered "command not found", and the caller goes off checking spelling.
**Up to 15 characters happens to be fine**, which is why every early test command passed by accident.
`_send_shell` now loops until everything is written, and reports `sent`/`total` when it cannot make progress.

### USB J11 needs a local FSP modification (§8.10)

The ZLP path in FSP's `r_usb_device.c` has the BVAL test backwards (BVAL is a write trigger and always
reads back 0, so the `!= 0` guard can never hold), and zero-length IN packets never go out.
CDC ACM's first IN transfer happens to be a ZLP, so the whole TX path deadlocks with no error message.
**Fixed, and handed to `west patch` to manage** (`<app>/zephyr/patches.yml`).
Run it once after a `west update` and it goes back on:

```bash
west patch -w C:/zephyr -b <app>/zephyr/patches -l <app>/zephyr/patches.yml apply -r
```

Three traps we fell into: **the options go before the subcommand**; **`patches.yml` can only be ASCII**
(west opens it with the system default encoding, and under cp950 any non-ASCII text means an immediate UnicodeDecodeError,
before it has even looked at the contents); and **`sha256sum` is not the file's raw hash** — west reads it as
UTF-8 text, normalizes line endings, and encodes back to UTF-8 before hashing.

**The patch has no effect on other classes, and that was verified A/B (§8.23).** The same firmware built twice
differing only in whether the patch was applied, reading FSP's own `g_pipe_cfg` off the board: the state of MSC's two pipes was
**identical**, while CDC's `length == 0` pipe held onto `buf` and never let go once the patch was reverted.
The effect appears exactly where it should and nowhere else. One unrelated thing worth recording because you will hit it:
**MSC on RA times out as soon as the host actually reads the medium** (§8.24).

`&usbhs { status="disabled" }` must also disable `&zephyr_udc0` (§8.11),
otherwise both UDC instances initialize — and the only symptom is two `udc` entries in `list_threads`.

### A backtrace for a named thread has four places where it goes wrong silently (§8.12)

`backtrace(thread="main")` rebuilds the context from when the thread was switched out, using `callee_saved`
(v1–v8 + psp), with psp pointing at the hardware-pushed exception frame. Four things can be wrong with no symptom at all:

1. **For the thread currently running, `callee_saved` is stale** — you must use the live core
   registers instead (the `from` field says which kind it was).
2. **`arch.mode_exc_return` must be validated first** (the low byte must be `0xEx`/`0xFx`).
   Reading 0 means "never written", not "extended frame"; treating it as an extended frame overshoots SP by 72 bytes.
3. **xPSR bit 9 (the alignment pad) must be counted into SP.**
4. **Names can be duplicated** — refuse and list the addresses; do not pick one.

All three of those situations produce a call chain that **looks entirely plausible**, which is the hardest kind of error to spot.

### For RTOS state go through `_kernel.threads`; do not rely on the shell alone (§8.9)

**Once you halt, the shell is dead** — and that is exactly the moment you most need to know what each thread is
doing. Done as `list_threads` (stage 2, logic in `threads.py`). Offsets always come
from DWARF, never hardcoded — turn `CONFIG_THREAD_NAME` off and the `name` field disappears,
shifting every subsequent field's offset forward.

Two places that give a plausible but wrong answer: `_thread_base.prio` sits inside an **anonymous union**
(type resolution has to see through it); and **the thread_state bits changed between versions** — `BIT(2)`
used to be PRESTART and is now SLEEPING, so the wrong table turns "currently in k_msleep" into
"not started yet". `include/zephyr/kernel_structs.h` is the authority.

### Log produced while no host is attached is lost and cannot be recovered (§8.7)

A 4 KB up-buffer plus `NO_BLOCK_SKIP` plus a backend that retries 4×5 ms and then gives up. Measured: boot the board,
leave it unattached, connect later, and you see only the earliest 84 lines and then a jump straight to now — the 330 lines in
between were dropped on the target and no host tool can get them back.

**Do not infer "nothing was lost" from "the log looks continuous"**: those first 84 lines were perfectly continuous with
beautiful timestamps, and 330 lines were missing right after. Either attach early and stay attached, or enlarge the buffer
or switch to `LOG_BACKEND_RTT_MODE_OVERWRITE`.

### J-Link is exclusive; RTT Viewer cannot be open at the same time (§8.6)

While this tool is connected, `JLinkRTTLogger` **does not report an error, it silently receives 0 bytes** —
which looks like firmware that is not logging. To use the SEGGER-side tools, `disconnect` first.
Even if both could connect you should not run them together: the RTT up-buffer is gone once read, so two consumers
split the log in half each, with no symptom whatsoever.

### The DWARF type index: none of the three pieces can be removed (§8.18)

The index is built lazily — a session that only reads SFRs and the log stays at about 117 MB, and the first
`read_var` / `list_threads` / `backtrace` is what pays for it (about 17 seconds). That cost used to be
**+500 MB / 3.4 million objects**; it is now **+8 MB / 3.5 thousand**. Three things get you there:

1. **The index stores DIE offsets, not DIE objects**, and parses that one DIE at query time.
2. **Release a CU's DIEs and abbrev cache as soon as it has been scanned**, and release whatever a query touched once it is done.
3. **`gc.freeze()` for the duration of the scan** (wrapped in `try/finally`).

Point 3 is the one most easily mistaken for redundant: with the first two done, **the RSS at the end already looks beautiful**, but
the peak during the scan was still 431 MB — DIE parent/terminator pointers form cycles that only the cyclic collector can clear,
and every time it runs it rescans SVD's 78,000 live objects. **Looking only at the final value makes you think it is fixed.**

`release_cu()` clears pyelftools' private fields; if they get renamed nothing raises, we just quietly
go back to 500 MB. That is why the tests assert directly that "after the release it really is empty" and that "a failure still unfreezes".

The price is re-parsing on every query, so `describe()`'s results are cached, and **the returned dict
must be treated as read-only**; the cache has a limit (`DESC_CACHE_MAX`) for the same reason as §8.16.

Over a long run, RSS growing +0.27 MB per minute **is not a leak** (tracemalloc confirms no Python objects
accumulate, and 210,000 reads on a bare probe cost only +1 MB) — it is the allocator not returning arenas.
**And that rate must not be extrapolated**: measured over 8 hours it is one step (180→265 MB at around the
two-hour mark) and then flat — the second half's slope is +0.017 MB/min, not +0.27. The ±56 MB swing on top
is the SVD loading and releasing once per connect. Extrapolating the per-minute figure predicts +130 MB over
a night; the real growth after the step was +3 MB in 2.5 hours (§8.18).

### `attempts` must have a cap (§8.16)

`ok()` saves every time, and saving serializes the entire `attempts` list. With no cap the cost grows linearly with the
number of calls — measured at 50,000 entries: 0.7 seconds per tool call and a 9.6 MB `session.json`,
**with no error message at all, just getting slower and slower**. It is now capped at
`STUCK_HISTORY_MAX = 64` (the stuck-detection threshold maxes out at 30, leaving 2x headroom).

**The real count has to be recorded separately in `attempts_total`.** If condition D's message uses
`len(attempts)` it stops at 64, stating a number that looks plausible and is three orders of magnitude too low.

### DIVBYZERO and UNALIGNED do not trap by default (§8.15)

With `DIV_0_TRP` / `UNALIGN_TRP` in `SCB->CCR` off, division by zero silently returns 0 and
an unaligned access silently succeeds — **"it never faulted before" does not mean it was never hit**. Meanwhile
`LDM`/`STM`/`LDRD` fault regardless, so the symptom drifts with whatever instruction the compiler picked.
All five faults (including the four UsageFaults) have been verified on hardware, and `likely_cause` gives a
next step for every one.

### On a different chip, "not recognized" silently becomes "not there" (§8.36)

A stack overflow on M33 gives `CFSR = 0x00100000` — UFSR bit 20 **STKOF**
(SP crossing MSPLIM/PSPLIM), which **only exists on Armv8-M**. With only the v7-M bits in the table,
the decode came out as `active_bits: []` while the message said "CFSR is all zero, maybe no CPU
fault happened at all", pushing the human off to check the vector table and the watchdog. It can never be reproduced on M4.

Two invariants therefore have to be maintained together:

- **To decide whether there was a fault, look at the CFSR value, not at how many bits decoded.**
  When it is non-zero but unrecognized, say so explicitly and print the actual value and the bit numbers.
- **Write `fault_location`'s guard around "what class of event is this", not around bit names.**
  Recognizing only `MSTKERR` means an M33 stack overflow passes the guard and reports an address computed from a
  broken exception frame (measured: `0xAAAAAAAA`).

Two related things on RA that will invalidate test assumptions: **address 0 is flash, so reading 0 does not fault**
(a "null deref" has to be a write), and **`0x60000000` reads back 0 without faulting either**.

### The two caches on the hot path: do not remove them (§8.4)

`ok()` calls `Session.save()` every time, so its cost is multiplied by every single action the AI takes.
Saving uses **an always-open handle overwritten in place** rather than `write_text()` — the cost is in `close()`
(the antivirus hooks its real-time scan onto file close). That change made it 218x faster and dropped `read_sfr` from 41 ms to 3.2 ms.
Saving is pinned to **UTF-8** (leaving the encoding unspecified landed cp950 files that another machine could not read back, and the symptom
looked like lost stage progress).

`ElfInfo.build_id` is cached with `(mtime, size)` as the key. **Do not change it to an unconditional cache** —
the only reason this value exists is to detect an ELF that does not match the firmware on the board, and caching it forever is the same as turning it off.

### Read back after writing an SFR, and clean up the state even when the probe will not let go (§8.34)

Filling in these seven hardware-test-only tools shook out four bugs of the same shape. When touching these paths, keep the following:

**`write_sfr` always reads back.** The `new` it returns is the value we intended to write; what actually happened is in
`readback` / `verified`. Module stop, PRCR protection, read-only or w1c bits will all make a write fail
silently. "Nothing went in at all" (`readback == old`) and "some bits differ" must be stated separately
— the latter is usually normal hardware semantics. The return **deliberately has no `"ok": True`**: the call succeeding and
the value going in are two different things, and put side by side the first would drown out the second.

**And it range-checks before it writes (§8.44).** `verified` compares the readback against `value`, so a field
value that did not fit used to be masked down silently and then compared against the **truncated** composite —
reporting `verified: True` for a request that was never honoured. The whole-register path had the mirror problem:
`to_bytes` is unsigned, so a negative or over-wide value escaped as a bare `OverflowError` and reached the caller
as "unexpected error". Both raise `SvdError` before anything is written, and say what the field or register
actually holds. Same reasoning as `dwarftype._encode_for_write` — the range check is not defensive programming.

**`SvdDatabase.load()` replaces the table; it does not merge (§8.44).** `SVD` is a module-level singleton and
`load` runs once per `connect`. Accumulating meant that after reconnecting to a different part the previous
chip's peripherals were still queryable — `read_sfr` answering with a perfectly plausible number for a peripheral
this part does not have, instead of the `SvdError` it owes the caller. It is the same principle that makes
`connect` drop the stage back to 1: facts do not travel to another board. Build into locals and swap in at the
end, so a parse that raises partway leaves the old table intact rather than a half-populated one.

**`stage_override` must reject stage_keys it does not recognize.** `available_tools()` quietly skips keys it
does not know, so without a check you report success while not a single tool was unlocked. The returned
`unlocked` is the other half of the same thing — overriding a stage that already passed adds nothing, and if you do not say so
the caller has to diff twenty-odd entries themselves.

**`read_kconfig` must be able to see `# CONFIG_X is not set`.** That `.config` has 878 lines
of that shape, measured. Miss them and "explicitly disabled" and "no such option at all" return exactly the same
empty result, while the next step for the two is opposite. When it genuinely cannot be found, raise and spell out the second possibility: **an unmet
dependency means it is not in this `.config`**, and adding it to prj.conf will be silently ignored.

**Releasing the probe does not need the other side's consent.** `_release_probe()` guarantees `PROBE = None` and
`connected = False`, and the probe's exception comes back in `probe_error`. It used not to catch: the pump had already
stopped while `connected` was still True, `status` reported "connected, pump stopped", and every subsequent
disconnect threw the same exception, leaving no option but restarting the process. `h_disconnect` and `h_flash`
go through the same path.

Always read build outputs with `encoding="utf-8"`. `errors="replace"` stops the exception but does not stop
the content from being decoded wrong as cp950 — and `connect` detecting the RTT buffer index is exactly a read of `.config`.

### When RTT reads nothing, ask the control block; do not trust the silence (§8.35)

Measured 5/150: after the target resets, the J-Link DLL's RTT session stops delivering entirely —
the log and shell channels both cut out at once, while the data sits happily in the target's RAM
(`up[log] wr=1199 rd=0`). **`rtt_stop`+`rtt_start` does not recover it, and reconnecting only
worked 1/5** (pylink's DLL is shared within the process, and closing the connection does not reset its internal RTT
state); reading memory directly got everything back 5/5.

`JLinkProbe.rtt_read` therefore has a fallback: only when the DLL returns empty **and** the empty reads have run for over 0.5 seconds
**and** the control block says there is data does it move `pBuffer[RdOff:WrOff]` directly and write RdOff back.
All three conditions are required — empty reads are normal (4–7 in a row when everything is fine), and asking the control block every time
would add dozens of memory round trips per second to an idle pump.

**Do not change it to always go through memory.** That is a different design decision (equivalent to reimplementing RTT ourselves),
not the scope of this bug fix.

**And do not try "re-attach proactively after every reset" again.** It was tested A/B, 150 rounds each:
doing nothing 2/150, re-attaching beforehand 5/150 — no effect (§8.35). Before, after, and reconnect were all tried;
the DLL side cannot be recovered, so that fallback cannot be deleted.

`Probe.rtt_pending()` lives on the base class (it only needs `read_mem`). **It returning `None` means
"unknown", not 0** — collapsing "there is no data" and "we do not know whether there is data" into one value
destroys the only reason it exists. `send_shell` returning 0 lines and `read_log`'s
`silence_diagnosis` must both consult it before concluding: under this failure mode `read_u32(CPUID)`
always reports "the link is fine", while the correct answer is "the host side is not fetching".

Keep this separate from §8.7: there the **target-side** buffer filled up and discarded (genuinely unrecoverable),
here the **host side** is not fetching (recoverable). The symptoms are identical.

### The Probe abstraction

`server.py` depends only on the `probe.Probe` abstraction; the implementations are `JLinkProbe` (pylink) and `MockProbe`. Phases A–E can all be developed with no hardware, and a new probe capability has to be implemented on both sides.

### The RTT address comes from the ELF (D1)

`elf.rtt_control_block()` looks up the `_SEGGER_RTT` symbol instead of using `pylink`'s auto-scan (unreliable on some Cortex-M parts). A missing symbol means the firmware does not have RTT enabled, and the error message must say that — not merely "not found".

`ElfInfo.build_id` is a hash of the file contents, used to detect an ELF that does not match the firmware on the board — when they disagree, every value you read is garbage.

## Verified on hardware (Target A, Cortex-M4)

Phase A passed: `ElfInfo` → `_SEGGER_RTT = 0x1FFE0410` → `JLinkProbe.connect(<device>)` → CPUID `0x410FC241` (Cortex-M4) → RTT log read successfully. `SystemCoreClock` read back 120 MHz. Dual-buffer separation is verified too: buffer 0 carries only clean log, and `kernel version` sent on buffer 1 came back `Zephyr version 4.4.99`.

**`read_core_regs()` now requires a halt first.** J-Link cannot read core registers while the CPU is running, and the old version swallowed the exception so `.get('PC', 0)` returned `0x00000000` — a value that looks plausible and does not exist. It now raises `ProbeError` and explains that you must halt first. Deliberately not halting for you: that would change the target's timing.

Two pylink traps were fixed at the same time (details in PROJECT_PLAN.md §8): `SP`/`LR`/`PC` are not legal names (use indices 13/14/15), and the returned values are signed ints (need `& 0xFFFFFFFF`).

Phase B has passed end to end as well (dispatched through `call_tool`, with gating in effect): `read_var("SystemCoreClock")` → 120,000,000; `read_mem(0x0, 16)` read the vector table; `send_shell("kernel version")` → `Zephyr version 4.4.99`.

**Do not hardcode the RTT buffer index.** `connect` auto-detects `CONFIG_LOG_BACKEND_RTT_BUFFER` and `CONFIG_SHELL_BACKEND_RTT_BUFFER` from the `.config` next to the ELF and stores them in `SESSION.log_buffer` / `SESSION.shell_buffer`; both `read_log` and `send_shell` read those two values. Firmware changing its configuration while we read the wrong channel is exactly the kind of error that fails silently.

**`send_shell` must not treat the prompt as end-of-output until it has seen the echo (§8.21).**
Stopping at the first `$` gets you fooled by an old prompt left over from the flush phase — `buf` contains
only the prompt, stripping echo and prompt leaves 0 lines, and the message says "check CONFIG_SHELL_BACKEND_RTT",
pointing the human at a configuration problem. It is intermittent on hardware, so it is pinned offline with a fake probe.

**Before sending a command, `send_shell` must wait for the channel to be silent several times in a row before calling it flushed.** `while rtt_read(): pass` alone is not enough — the target may still be dribbling output, and measured, that shifts responses by one whole round (you get the previous command's output).

**Phase C's core value acceptance has been met.** Both null deref and stack overflow can be identified correctly and told apart from each other (details in PROJECT_PLAN.md §14).

**`decode_fault` is useless without vector catch.** Zephyr's fault handler clears CFSR when it is done (write-1-to-clear), so reading afterwards always gives 0. `Probe.arm_vector_catch()` uses DEMCR to stop the CPU at the fault itself, before the handler; `connect` arms it by default (`catch_faults=true`), and `reset` re-arms automatically according to `SESSION.catch_faults` (DEMCR's VC bits do not survive a reset). Preserve this invariant when touching that path.

**The SVD lives at `svd/<part>.svd`** (about 5 MB, extracted from the Renesas RA DFP pack; how to obtain it is in PROJECT_PLAN.md §12). Loading takes about 10 seconds for 11,000 registers across 111 peripherals, and happens in `connect(svd_path=...)`. It is a vendor file, so licensing has to be checked before making this repo public.

**Passing the right `width` to `read_mem` / `write_mem` is a correctness issue, not an optimization.** RA's peripheral registers do not support 8-bit access, and J-Link's `memory_read8` does not report an error, it silently returns byte-swapped data (measured: `PORT4.PODR`, true value `0x0008`, read as `0x0800`, turning bit 3 into bit 11). `read_u32` is fixed at width=4 and `read_sfr` uses the register's own width. **Do not revert the access path to always using `memory_read8`.**

Related but different: the same address hits different registers depending on access width (a 16-bit read of `0x40040080` is `PODR`, a 32-bit read of the same address is `PCNTR1`). That is RA's design, and both SVD descriptions are correct.

**With a debugger attached the WDT does not bite — and that manufactures false evidence, not merely imprecise measurements.** Measured (§8.1):
over 5.5 seconds the `WDT.WDTSR.CNTVAL` bits were completely unchanged, while the log over the same period went from `tick 461` to `tick 608`,
and the firmware writes a refresh every second (a refresh reloads to 16383; not once did that happen). `DHCSR` showed
`C_DEBUGEN=1`, `S_HALT=0`: the core running, the watchdog frozen. So **"it ran ten minutes under this tool
without rebooting" cannot be taken as evidence that the watchdog is fine** — firmware that would be bitten to death in the field
will never be bitten with a debugger attached. To judge whether the counter is moving, look at **whether a refresh reloads it**, not at
whether `CNTVAL` is 0: in register-start mode it reads 0 before start anyway, and that 0 is equally consistent with
"not started yet" and with "frozen". It carries no information.

**IWDT gets frozen the same way (§8.14).** OFS0 was changed, measured, and changed back. To rerun it:
the authoritative definition is in `modules/hal/renesas/zephyr/ra/ra_cfg/fsp_cfg/bsp/<part>/bsp_mcu_ofs_cfg.h`,
clearing bit 1 i.e. `0xFFFFFFFF → 0xFFFFFFFD`, reversible (OFS0 is in the build artifacts anyway).
Two confounders that must be controlled: **`IWDTSTPCTL=1` stops the count during sleep** (Zephyr is in WFI
nearly all day, so measurement has to use `k_busy_wait` to stay awake), and **pylink's `disconnect`
does not clear `C_DEBUGEN`** (dropping the software connection is not the same as having no debug session). The clean control group
is a boot-time measurement in the window between `west flash` finishing and us reconnecting.

Other SFR traps (details in PROJECT_PLAN.md §8): **all ones means the module is off** (module stop; `read_sfr` already warns, and do not trust the field decode); SVD register arrays have to be expanded (`_flatten_registers`).

**`SESSION.record()`'s `hypothesis` may be `None`.** When no real hypothesis was offered, pass `None` (get it with `_hypo(a)`) rather than a default label, otherwise stuck detection produces false positives.

**Stuck detection measures "is there progress", not "how many times did you try".** The calibration process is in PROJECT_PLAN §10.2.
When changing the rules, keep the following: serious investigation (seeing something new every time) must not be punished; A/B/A/B alternation must be caught;
reading several places under one hypothesis is normal. **Only observational tools should `record()`** —
recording anything that changes target state makes "the state did not change" impossible to ever hold.

When adding an observational tool, remember to add `hypothesis` to its schema. Add the reading side without the schema
and that parameter effectively does not exist for the AI (measured: condition B was dead for a long time because of exactly this).

**`wp_set` has two conditions that fail silently (§8.13): `data_mask` must be
`0xFFFFFFFF`, and it must be set while halted.** pylink's `data_mask` default of 0
means "every bit of the data must match", which together with the default `data=0` means "only triggers when the written value is 0";
and J-Link only programs the DWT at the moment of `go`, so setting one while running gets you a handle
while `DWT_FUNCTION` stays 0. Both cases report success. **To verify whether a watchpoint took
effect, read `DWT_COMP/FUNCTION` (from 0xE0001020) and read it while running.**

Phase D has also passed on hardware: `halt`/`step` advance the PC correctly, `bp_set` hits by symbol and reads the arguments, the quota correctly refuses the 7th, and `wp_set` works.

**`bp_clear` must actually call the probe to clear it, not merely delete the record in `SESSION.breakpoints`.** It used to do only the latter — the quota looked freed, but the CPU still stopped in the same place. `Breakpoint.handle` exists for exactly this. How to test: after clearing, `resume` and confirm it does not stop again.

**Symbol addresses must have the Thumb bit masked off** (`addr & ~1`). Bit 0 of a function symbol is the Thumb flag, not part of the address, and taking it straight to a breakpoint sets it at an odd address. `_resolve_addr` handles this.

**Phase F has passed on hardware (2026-08-23).** `building.py` adds `build` / `flash` / `read_devicetree`,
and build → flash → re-verifying stages 1–5 runs entirely through `call_tool`. This layer has two invariants whose violation raises nothing:

**After a successful `build`, the stage must be pushed back to 1.** With a new ELF against old firmware, `read_var` still returns numbers — all of them new
symbol addresses read against an old memory layout: readable, wrong, and nothing anywhere complains. `h_build` therefore forces
`stage = min(stage, 1)` and reloads `ElfInfo`, making the caller flash and then rebuild the facts stage by stage. **A failed build leaves the
stage alone** — no new ELF was produced, so board and ELF still agree.

**The probe must be released before `flash`.** pylink holds J-Link exclusively, so `west flash` cannot get the device, and the error message
comes from the J-Link DLL and looks like broken hardware. `h_flash` disconnects itself → flashes → reconnects with the original arguments (including vector catch
and the SVD, which is why `SESSION.svd_path` must be stored). A successful flash that cannot reconnect must be reported separately from a failed flash; they are two different things.

**Look for the workspace starting from build_dir, not from app_path.** A freestanding application outside the workspace is a normal
layout (this project's app is under `Documents\` and the workspace is `C:\zephyr`), and walking up from the app looking for `.west/` is guaranteed to fail.
`west_topdir()` tries build_dir → app_path → `ZEPHYR_BASE` → cwd in that order.

`read_devicetree` does not write its own DTS parser: every node in `zephyr.dts` is preceded by
`/* node '<path>' defined in <file>:<line> */`, so we reuse that path directly and get the provenance for free.

Build output returns only the error lines and the footprint, not the whole thing — throwing back several hundred lines just burns tokens. An empty footprint on an incremental
build is correct (nothing was re-linked, so the artifacts did not change), not a bug.

### The closed-loop demo: this project's own claim (already run on hardware)

`tests/demo_closed_loop.py` runs three consecutive rounds of build → flash → observe → modify with zero manual
operations, measured at 180 seconds on Target A and **43 seconds on Target C**
(14 s a round; re-run against the current tree 2026-09-04 at 46 s / 15 s a round) — so the claim
no longer rests on one board.
**The next round's seed is derived from the checksum observed in this round**
— if the observation does not genuinely come back to the host, the loop cannot keep running.

Both apps carry the contract. **Watch for a name collision when adding it to a new app**: the second app already
had a `demo_checksum` (a rolling `* 31 + tick` value for `read_var` to watch), and the demo requires
`demo_checksum == seed * 2654435761`. Reusing it would compile and run while verifying nothing — the rolling
value is now `demo_tick_hash` (§8.40).

It relies on two things inside the app (one `src/` per target): `demo_knob.h`, which is a single line
`#define DEMO_SEED` (the demo overwrites the whole file rather than doing a regex substitution on main.c), and
`demo_compute()` in main.c (computes a checksum, prints one log line). **The checksum is not decoration**:
comparing only "the constant read back equals the one just written" would miss the case where the flash did not take effect but the ELF was already updated —
`read_var` takes the new symbol address into old firmware and reads exactly the value written in the previous round (the §8.20
shape). The host has to compute its own copy independently and compare.

When it finishes it restores `demo_knob.h` and rebuilds / reflashes (`finally`), and the restored
**build_id is byte-for-byte identical to the starting point** — so `tests/fixtures/` does not go stale because of this.
The test entry point skips by default; it needs `ZEPHYR_RA_DEMO=1`.

### There is exactly one place that reads the log from hardware (D7)

`_log_pump` is the only caller of `rtt_read(SESSION.log_buffer, ...)`, feeding into `LOG_RING`;
`read_log` reads from the ring. **Do not move it back to reading hardware directly in a handler for convenience** — the RTT up-buffer
is gone once read, two consumers fight over it, and there is no error at all, the data is just missing.

`connect` starts the pump, `disconnect` stops it. `h_flash` disconnects in the middle, and the pump seeing `PROBE is None`
idles until it comes back; no special handling needed.

`read_log(tail=N)` does not advance the cursor and is for continuous monitoring; the default named cursors (`cursor`) each read their own position.
When a lagging cursor causes the ring to overwrite, `dropped_bytes` must be reported — silently skipping a stretch of log turns
"I saw no error message" into a wrong conclusion.

`LOG_PUMP_PAUSED` is only used by `send_shell` when `log_buffer == shell_buffer` (single-buffer configuration).
**Do not pause the pump in a dual-buffer setup**: the log from that interval gets dropped and overwritten on the target (the up-buffer is only
1024 bytes, measured).

An exception caught by the pump must not simply be swallowed — it has no caller to report to. The error goes into `LOG_PUMP_ERROR`
and is said out loud by `read_log` and `status`, otherwise the log just "suddenly stops", which looks like firmware that has stopped moving.

**With several probes attached, do not guess.** `jl.open(serial_no=None)` lets the J-Link DLL pick one,
and the wrong one connects just as well and reads CPUID just as well — every value afterwards comes from a different board,
with no symptom at all. `JLinkProbe.connect` refuses when it detects several and lists the serial numbers. With one it connects as usual,
but always reports the serial number it actually used (`probe_serial`) and stores it in SESSION.

**J6 (USBHS) High Speed does not get through a hub (§8.25).** Straight into the PC it worked first time;
through a hub it gave up after 13 resets. **`RHST=3` (HS negotiation succeeded) is identical in both cases —
negotiating successfully does not mean data gets through.** What actually distinguishes them is whether the driver's `pipe->buf` becomes
NULL; **do not judge by `INTSTS0.BEMP`**, which is an aggregate flag that other pipes can trigger, and going by it
gets you the exactly opposite conclusion of "the data went out, the problem is further down". Corollary: **Full Speed getting through
does not let you infer HS should get through too** — 12 Mbps and 480 Mbps differ by two orders of magnitude in what they demand of the cable. Changing ports has two more traps: the UDC node has to go through
`DT_ALIAS(app_udc)`, and **HS configuration has to ask `usbd_caps_speed()`, not judge by
`CONFIG_UDC_DRIVER_HIGH_SPEED_SUPPORT_ENABLED`** (that Kconfig means
"the driver is usbhs", not "this run is HS", and getting it wrong makes the whole usb_start() fail with nothing but the symptom
"the host cannot see the device") — §8.26.

**The probe serial number has to be passed to `west flash` too (§8.22).** `JLinkProbe.connect` refuses to guess,
but `west flash` is a separate process and picks again on its own — and that path is a **write**,
so picking wrong means burning into the other board. `h_flash` appends
`--dev-id` whenever `SESSION.probe_serial` has a value. Measured with two attached and nothing specified, `jl.open()` **hangs for over 120 seconds**
rather than picking the wrong one, and the symptom looks like a very slow build.

**Silence itself carries no information.** Measured, 4–7 empty reads in a row are normal during healthy operation, so `read_log` returning empty
covers all four of "the target is quiet", "the target is halted", "the firmware is not logging" and "the connection is dead" at once. When silence exceeds
`_SILENCE_CHECK_S`, one `read_u32(CPUID)` confirms the link and the result goes into
`silence_diagnosis`. **Do not remove this to save one read** — reporting "there is no error message" and
reporting "I cannot see any message" are two different things, and mixing them leads to exactly opposite conclusions.

### backtrace uses CFI; it does not scan the stack (D8)

`unwind.py` walks the CFI in `.debug_frame`. **Do not change it to scanning the stack for "values that look like return addresses"** —
that produces a syntactically correct, factually invented call chain, which is precisely the opposite of the project-wide principle of reporting evidence rather than asserting.
When it cannot go further it must say where it got stuck (`stopped_reason`), not supply a plausible-looking answer.

**The exception boundary must always be crossed.** When LR is an EXC_RETURN (`0xFFFFFFxx`), the interrupted context is in the hardware-pushed
exception frame (R0 R1 R2 R3 R12 LR PC xPSR; bit 2 selects MSP/PSP, bit 4 says whether there is an FPU
extended frame, xPSR bit 9 is the alignment pad). A fault scene is always this case — without crossing you only see
`z_arm_*_fault`, when what you want is the layer below.

**On MSTKERR, `fault_location` always returns `None`, no matter how far the unwinder got.**
When stacking fails, what is in the frame depends on where the broken SP landed — measured, we have seen garbage addresses
(`0xAAAAAAAA`), a field of zeros, and frames that could not be read at all. The original guard required "an exception frame exists"
to hold, so when the frame could not be read it fell back to `frames[0]`, i.e. `z_arm_bus_fault` —
an address that is always right and always meaningless, and the caller will take it for the scene of the crime.
**When we cannot cross the exception boundary we know less, not more.**
Likewise, the unwind tests must not be tied to one particular ending; they must verify that "no next layer was invented".

**On `MSTKERR` the entire chain is untrustworthy.** Hardware stacking failed at that very moment, so the PC in the frame is garbage.
`h_decode_fault` detects it and makes `fault_location` return `None` with a warning attached. A stack overflow
is always this case — printing it as-is gives a completely wrong call chain.

**Look up CFI and line numbers with `pc - 1`.** A return address points at the instruction after the call, so looking it up directly lands on
the next line or even the next function.

**All three consumers, or none of them (§8.44).** The rule governs the CFI row, `function_at` **and** the line
table — they are one question, "which instruction is this". It was implemented for the CFI row alone for a long
time, and the offline suite stayed green because the fixtures had recorded the wrong answers as expected: measured,
`z_thread_entry`'s frame was reported in `kernel.h` when that function is defined in `thread_entry.c`. The line
number is the mild half. `function_at` is a half-open span, so when the callee never returns (`z_fatal_error`,
`k_panic`) or the call was a tail call, the return address equals the caller's `end` and resolves to **the next
symbol entirely** — a function that is not in the call chain at all.

**And only `via == "cfi"` frames are return addresses.** Frame 0 came straight from the registers, and an
exception frame's stacked PC is the interrupted instruction itself; both are exact, and decrementing them walks
back onto the previous line. `describe(addr, via, lookup)` keeps the two apart deliberately — `pc` is reported
undecremented, because it is the value actually in the register and someone comparing it against a disassembly
has to find it there.

`ElfInfo.function_at` returns a `FuncSpan` rather than a `Symbol`: one address may have several aliases
(Zephyr's exception entry has six, all with `st_size` 0), and the fake `SHN_ABS` symbols have to be excluded
(newlib's `vfscanf` sits at addr 0). Both of those give misleading answers at a fault scene.

`DebugInfo` is cached by `(path, build_id)`, so a changed ELF automatically gets a new one — old DWARF is never used
to interpret new firmware.

### A line number is stated about one particular version of the source (§8.37)

`build_id` guards against an ELF that does not match the firmware on the board; `build` dropping back to stage 1 guards against stale firmware.
**The third one is source newer than the ELF** — a frame's `line` comes from the version at build time, and after the file has been edited
it lands on a completely different line of the current file. The filename is real, the line number is real, the call chain came from
CFI — only the code it points at is wrong. And in this tool's usage scenario, **the one editing the source
is the caller itself**, so it is easier to hit than the other two.

`unwind()` always returns `source_check` (`decode_fault` takes only `frames`, so it has to carry it over
itself). **Before stat-ing, use the host OS's `Path(p).is_absolute()`**, not
`_is_abs`'s string test — on Windows `/zephyr/...` is not an absolute path, so it resolves along the CWD's
drive to a different local checkout and then **succeeds**, returning a `fresh` measured against the wrong thing.

**`read_devicetree` is the second scene of the same crime**: `zephyr.dts` is itself a build
artifact, so if the source files changed without a build the whole tree is stale. The input list must come from
`<build>/zephyr/zephyr.dts.d` (CMake's depfile), which `building.dts_inputs()`
parses. **Do not go back to inferring it from a node's `defined_in`**: that records the file where the node was first declared,
and the most typical overlay of all, `&sci0 { status = "okay"; };`, never appears in it
— which is the sole reason this check exists. When the depfile is unavailable, return `unknown`; do not fall back to
`defined_in`.

Three things not to change: **it is a warning, not a refusal** (mtime produces false positives, and `git checkout`
triggers it without changing content, so the message has to spell out the sources of false positives and must not block the backtrace); **`partial` /
`unknown` must not be folded into `fresh`** (cannot-determine is not the same as no-problem, and an ELF carried over from another machine is exactly
that case); and **`verdict` has to be returned even when everything is fine**, otherwise you cannot tell "checked" from "not checked".

`describe()`'s `file` is only a filename; the full path is in `file_path` — DWARF's
`file_entry.name` is just a filename by design, and the directory has to be looked up via `dir_index`. **The two DWARF versions' bases
are off by one** (≤4 is 1-based, with 0 being comp_dir; 5 is 0-based), and getting it wrong gives you a path that looks
entirely plausible and simply does not contain the file.

### Variable addresses from symtab, types from DWARF (D9)

`dwarftype.py` handles types only; addresses still come from `ElfInfo.symbol()`. This is not laziness: measured,
the DWARF entries for `SystemCoreClock` / `_kernel` have nothing but `DW_AT_declaration`, no
`DW_AT_location` — but a declaration carrying `DW_AT_type` is enough.

**Members of an anonymous union / struct must be flattened into the outer level; they must not use `None` as a key.**
C's semantics put them directly in the outer level (`thread->base.prio`). Wrapping them under `None` has two consequences:
with two anonymous members at the same level the second **silently overwrites** the first; and `None` mixed with `str` in one
dict cannot be sorted, so downstream `Session.record()` raises TypeError while hashing — the caller sees
an "unexpected error", a message pointing in entirely the wrong direction. Measured, `read_var("z_main_thread")`
fell over completely, while `read_var("_kernel")` escaped because its anonymous level happened to have only one key.
Corollary: **a hash function must not assume anything about its input**, so `_canon()` always converts keys to strings first.

**A symbol name is not unique, so `_symbols` must not be keyed by name alone (§8.44).** Measured on one firmware,
ignoring ARM mapping symbols: **39 of 4067 names carry two or more distinct symbols**, every one of them
`STB_LOCAL` — file-scoped statics and per-translation-unit clones. `lock` and `host_present` are three objects
each. Two harms, neither of which raises anything: `write_var("lock")` wrote one of three real objects at a real
address, and — because `_build_func_index` iterated the by-name dict — **the other spans of a cloned function were
missing from the address index**, so an address inside one of them was attributed to the neighbouring function.
Binding settles most of it (a unique `STB_GLOBAL`/`STB_WEAK` is what a reference resolves to, whatever locals
shadow it), so ordinary lookups are unchanged; what is left is genuinely ambiguous to a caller holding only a
name, and `symbol()` **refuses and lists the addresses** — the same rule §8.12 applies to duplicate thread names.
The function index is built from *every* distinct symbol, not from the survivors.

**`_var_symbol()` blocks TLS variables; do not go around it.** `errno` is `STT_TLS` with
`st_value = 0x4` — which is the reset vector in the flash vector table. Measured, `write_var("errno", -5)`
wrote the reset vector to 0 and the board simply would not boot (`PC = 0x0`; it needed a reflash to live again). A TLS symbol's
st_value is an offset within the TLS block, one copy per thread.

**To decide whether two same-named types are the same, compare the resolved descriptions, not the DIE offsets.** Every CU has its own copy
of the type DIE; comparing offsets flags perfectly normal things like `SystemCoreClock` as ambiguous.

**For `char *`, try reading a string before asking `function_at`.** On Cortex-M, string literals live in `.text`,
so the other order reports "points into some function +42", which is more misleading than reporting nothing.

The range check in `_encode_for_write()` is not defensive programming. It used to always do
`int(v).to_bytes(size, signed=False)`: a negative number raised `OverflowError` and became an "unexpected error",
while a wrong value that happened to fit was written silently. Always read back and compare after writing, and on a mismatch say "readback does not match" rather than
reporting success.

## Unfinished work and known inconsistencies

- ~~`_verify_stage()` only implements stage 0 and 3~~ — replaced by the `STAGE_VERIFIERS` registry; stages 0–6 all have verifiers and have passed on real hardware (see PROJECT_PLAN.md §6).

  Three principles to maintain when changing a verifier: **return self-verifying evidence, not a boolean**; **one verifier fails for one reason only**; **refuse rather than guess**.

  But "do not guess" does not mean "cannot verify": a verifier may require **the caller to set the question**, and only execute and compare. `_v_bus` (peripheral must be specified) and `_v_device` (one of `cmd`/`register`/`symbol`/`address` plus `expect`) are both this shape, and failing to specify gives a clear failure explaining what to specify.

  **Stage 8 (application logic) deliberately has no verifier**: it gates nothing (stage 8's `unlocks` is empty), and the only generalizable shape of "the application logic is correct" is "run this command, the output must contain this string" — which is `send_shell` already.

  **Verifiers need offline tests (§8.33).** They were once only exercised in `tests/hw/` — at a cost of
  8 minutes plus a board, and a 30% error rate can still stay out of sight for several rounds in a row. That is why stage 3 lived for a long time with
  the wrong-direction message "the timestamp did not advance → the target may have crashed" (a halt is caught further up,
  so "crashed" was a guess). `tests/offline/test_verifiers.py` verifies this layer with fake
  `h_read_log` / `h_send_shell`.

  **Do not aim a fixed window at an unknown rate.** The log verifier now accumulates timestamps across the whole observation window and checks
  max > min (rather than comparing the first read with the second — when the first is empty that shape does not even hold);
  the shell verifier retries at most 2 times, **and on success the evidence must say which attempt passed**. A retry that reports
  "passed on attempt 2" as "passed on attempt 1" washes the intermittency away.

  **Every step of `climb_to()` in `tests/support.py` must assert.** Throw away `stage_verify`'s
  return value and a failing step lets climb stop silently while still returning a number, so the real failure shows up
  a few lines later wearing a completely unrelated face (measured: "send_shell is not available at stage 3",
  pointing the human at gating).
- ~~`max_breakpoints` hardcoded to 8~~ — now read from `FP_CTRL` / `DWT_CTRL` at `connect` time (Target A measured 6 BP / 4 WP, against the customary 8). **Do not go back to hardcoding or a lookup table**; asking the hardware means no change when the chip changes.
- **The mock accepts any device name. Three parts have actually been brought up: one Cortex-M4 (Target A) and two Cortex-M33 (Target B and Target C, §8.40).** On Target B, stages 0–6 and the fault path were run through completely (§8.36); on Target C, stages 0–6 plus the whole hw suite. Against the M4 the differences measured so far are the breakpoint quota (8 vs 6), CFSR's STKOF, and — on Target C — a higher core clock and a different PORT peripheral base. **Assume the same about a fourth part before it is tried**: being another M33 does not make it the same part, and it took actually plugging one in to discover that the rules table had been written around the first chip. That is also why no part number appears in this repo's prose — a measurement's worth here is "it came from this class of part, and from a *different* part than that other measurement", and a product name invites the reader to treat one chip's number as everyone's default.
- ~~`elf.decode_scalar()` infers the type from the size~~ — superseded by `dwarftype.py` (see above).
  `decode_scalar` remains as the fallback when there is no DWARF, in which case `read_var` returns `type_unavailable`
  and states plainly that "the value is a guess, unsigned by default".

## Explicit non-goals

No physical-layer problems, no automatic patch application (diffs only), no support for motor-control scenarios (a halt leaves PWM stuck at some duty), and no non-RA platforms in the first version. Details in PROJECT_PLAN.md §11.

### A hardware test that needs a symbol must skip, not fail (§8.44)

§8.40 gave the **measured values** this treatment -- `expect()` skips loudly rather than borrowing
another board's number. The tests that depend on an application **symbol** did not have it, so on a
board whose app carries different scaffolding 11 of 87 hardware tests **failed**, and a failure reads
as "the tool is broken" when the fact is "this board's application has no such variable".

Two helpers, and choosing between them is the whole point:

- **`needs_app_symbol(...)`** for a test that is genuinely asking about that symbol (a nested call
  chain to break inside, a `char *` to read a string through, the `crash div0` command). Skips with
  the two separate paths `expect()` keeps -- no board ELF configured, versus this app not having it --
  and says explicitly **not** to point `test.elf` at another board's ELF to make it pass. That works,
  and it is exactly the "passes for the wrong reason" §8.40 exists to stop.
- **`app_ram_symbols(n)`** where the symbol was incidental. The watchpoint quota test does not need
  *those* variables, it needs *some*; it now takes them from the board's own ELF, so coverage survives
  a board change instead of vanishing into a skip. Same rule `devstate_symbol()` already follows.

**A test that names a symbol is asking a real question about it; a test that needs "a variable" is not.
Only the first kind should skip.**
