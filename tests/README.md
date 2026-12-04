# Tests

```bash
pip install -e ".[test]"

pytest                      # offline only (a bit over 1 second)
ZEPHYR_RA_HW=1 pytest       # plus the ones that need a board
ZEPHYR_RA_HW=1 pytest -m "hw and not slow"   # skip the ones that build / flash

ZEPHYR_RA_HW=1 ZEPHYR_RA_DEMO=1 pytest tests/hw/test_closed_loop_hw.py -q
python tests/demo_closed_loop.py            # same code, prints a per-round log
```

With no board attached the hardware tests **skip and say why** -- they do not turn red.

## Two layers

| Location | Needs | Contents |
|---|---|---|
| `tests/offline/` | one set of build artifacts (ELF / build directory); the SVD tests also need `svd/*.svd` | `LogRing` semantics, `decode_fault` rules, DTS parsing, build-output extraction, `function_at`, DWARF unwind replay and type decoding, tool registration and gating, **probe access-width dispatch**, **Session persistence and stuck detection**, **SVD access by name**, **MCP transport (including really starting a process and speaking JSON-RPC)** |
| `tests/hw/` | an RA board + J-Link | stage verifiers (failure paths included), backtrace at a real fault site, log broadcast and silence diagnosis, build -> flash -> re-verify, **the three-round closed-loop demo** |

The offline layer covers most of the logic, because unwind runs on **recorded real fault sites** (see below).

## Every path can be overridden

Hard-code them into the tests and everything goes red on another machine. Not found means skip.

| Variable | Selects |
|---|---|
| `ZEPHYR_RA_TEST_ELF` | the `zephyr.elf` built for the board under test |
| `ZEPHYR_RA_TEST_BUILD_DIR` | that firmware's build directory |
| `ZEPHYR_RA_TEST_APP` | the application source directory |
| `ZEPHYR_RA_TEST_SVD` | `svd/<part>.svd` |
| `ZEPHYR_RA_TEST_DEVICE` / `_BOARD` | the J-Link device name / the Zephyr board name |
| `ZEPHYR_RA_TEST_PROBE` | unset = the DLL picks (only safe with a single probe attached). **Must be set whenever two or more are attached**, otherwise `connect` refuses by design and the whole hardware suite skips right at the session fixture |
| `ZEPHYR_RA_DEMO` | unset = the closed-loop demo does not run. Set `1` to run it -- it rewrites the app source and flashes four times |
| `ZEPHYR_RA_DEMO_ROUNDS` | `3` |

The last three are read straight from the environment and have no `local_config.json` key: a
probe serial and a "run the demo" switch are decisions about *this run*, not facts about the
machine.

**No path, part number or board name is checked in.** `tests/support.py` resolves the first six
of these through `_cfg()` / `_path()`: the environment variable first, then `tests/local_config.json`
(gitignored -- copy `tests/local_config.example.json` and edit it), then nothing. There is no
built-in default on purpose: a value describing somebody else's desk would be picked up silently
on yours, and a plausible number from the wrong chip passes for the wrong reason. Nothing is a
fine answer too -- an unset path becomes `<unset:ZEPHYR_RA_TEST_ELF>`, which cannot exist, so the
test skips naming the variable instead of running against whatever is in the cwd.

That file also carries `profiles`, one block per Zephyr board name, holding what was actually
**measured on that board** -- core, breakpoint quota, SystemCoreClock, LED pin, plus the neutral
`label` its fixtures are filed under. `expect(key)` reads it and **skips loudly** in each of the
three cases -- no board configured at all (the one a fresh checkout lands in, where the lever is
`test.board`), no profile for the board you attached, and a profile with that key not filled in
-- rather than borrowing another part's number. Add the value under `profiles.<board>` once you have
read it off that board yourself.

The offline tests take their specimens from the same file's `specimen` section
(`ZEPHYR_RA_SPECIMEN_*`), which deliberately does not follow the board under test -- see the
comment in `tests/support.py` for why the two were split.

`ZEPHYR_RA_PROJECT` is pointed at a temp directory automatically -- otherwise one test run would overwrite the user's project
`session.json` and wash away the real bring-up progress.

## fixtures: recording the site

`tests/fixtures/unwind_*.json` are recordings of **real fault sites**: the core registers, plus
every single memory address the unwinder actually read at the time.

They are produced by wrapping `unwind()` in a recording `read_u32`, so a fixture is guaranteed to be sufficient and minimal --
no guessing how big a stack window to capture. When the offline tests replay one, reading an address the fixture does not have
is a failure, and that in itself is the signal that "unwind behaviour changed".

| fixture | What it covers |
|---|---|
| `unwind_idle` | a pure CFI chain (3 frames) |
| `unwind_null_deref` | crossing the exception boundary, seeing `cmd_crash_null @ main.c:27` (7 frames) |
| `unwind_stack_overflow` | `MSTKERR`: the exception frame is broken, stop and say it cannot be trusted |

Fixtures are bound to `elf_build_id`. **Rebuild and you must re-record**, otherwise the addresses no longer line up and the tests
skip instead of failing -- which is silently losing coverage. To re-record (board required):

```bash
python tests/record_fixtures.py
pytest tests/offline/test_unwind.py -q     # confirm the replay passes
```

It takes the same settings as the hardware tests -- `ZEPHYR_RA_TEST_ELF` / `_SVD` /
`_DEVICE` / `_BOARD` / `_PROBE`, or the `test` section of `tests/local_config.json`.

## The closed-loop demo

`tests/demo_closed_loop.py` is the thing this project claims, itself: three consecutive rounds of
build -> flash -> observe -> modify, zero manual steps (180 seconds measured). It is both a script
and a test -- `tests/hw/test_closed_loop_hw.py` just runs it and asserts.

**It does not run by default.** Not because it is slow, but because it rewrites the app source and flashes four times, and once
`build_id` changes the fixtures above are stale -- the symptom being that the offline tests **silently skip**.
(Measured: after restoring, `build_id` is byte-for-byte identical to the starting point, so a normal finish does not cause this;
only a failure part-way through does.)

It leans on two things inside the app: `src/demo_knob.h` (a single line, `#define DEMO_SEED`)
and `demo_compute()` in main.c. The pure-function part lives in `tests/offline/test_demo_loop.py`,
no board needed.

## Do not pin down names the build generates

Names like `__devstate_dts_ord_11` come from the devicetree device ordinal. Measured:
one more node in the firmware (a `ramdisk0` was added) shifted the whole numbering, that symbol vanished outright,
and the test died on `'NoneType' object is not subscriptable` -- a message that says nothing at all about
the devicetree having changed. Use `support.devstate_symbol(elf)` to find one that exists at run time.

The fixtures from the section above are the same kind of thing: bound to `elf_build_id`, so after a rebuild run
`python tests/record_fixtures.py`, otherwise the tests **skip instead of failing**.

## Which layer is being tested

`tests/offline/test_transport.py` was forced into existence by a bug: `@app.call_tool()`
was once attached to `_check_args`, so `tools/list` was perfectly fine and **every single `tools/call`
was broken** -- while all 434 tests were green, because every one of them called
`server.call_tool()` directly, i.e. **testing the layer underneath the transport** (§8.28).

So: a new piece of verification does not count if it only calls `server.call_tool()`. To verify "what happens to a client",
go through `app.request_handlers`, or just start a process and speak JSON-RPC --
the latter needs no board under `ZEPHYR_RA_MOCK=1` and takes a bit over a second.

The other side of the same problem is §8.29: the offline tests all use `MockProbe()` directly, never going through `connect`,
so the fact that mock mode died right at `connect` had no test that would go red either.

One layer above that is §8.34. Counting which tests touched each of the 31 tools, seven only appeared in
`tests/hw/` -- and **the modules underneath them are covered very well** (`svd.py` 20 tests,
`threads.py` 13, the dts parser 9). What was untested was the handler layer itself:
how the arguments arrive, what comes back when nothing is found, whether the write was confirmed. Filling that in shook out four bugs.

So "this feature has tests" is true, and that sentence does not cover "what happens when this tool
is called". **Count coverage by layers, not by features.**

## A few invariants deliberately pinned down by tests

These are all mistakes that have been hit for real and that **give no symptom**, so they are written as failing tests rather than as comments:

| Test | What it pins down |
|---|---|
| `test_probe.py::test_the_width_argument_may_not_be_ignored` | `read_mem` took a `width` and then always did `memory_read8` -- RA peripherals silently hand back byte-swapped data |
| `test_probe.py::test_reading_core_regs_without_halting_must_raise` | the old version swallowed the exception and `.get('PC', 0)` returned `0x00000000`, a value that looks plausible and does not exist |
| `test_probe.py::test_refuse_instead_of_guessing_when_several_probes_are_attached` | the wrong probe connects just as well and reads CPUID just as well |
| `test_session.py::test_attempts_without_a_hypothesis_are_not_counted_at_all` | a default label from the handler made every second call of the same kind a false stuck report |
| `test_session.py::test_connected_is_always_False_after_loading` | after a process restart the probe is disconnected |
| `test_svd.py::test_PODR_bit_3_does_not_get_read_as_bit_11` | that byte-swap bug |
| `test_svd.py::test_all_ones_must_warn_not_to_trust_the_fields` | module stop reads as "every flag set at once" |
| `test_elf.py::test_the_st_value_of_a_tls_symbol_is_not_an_address` | the "address" of `errno` is the flash reset vector; write to it and the board will not boot |
| `test_unwind.py::test_MSTKERR_does_not_invent_a_call_chain` | when stacking failed the whole call chain is fabricated |
| `test_logpump.py::test_pump_alive_never_lies` | the task is bound to the loop; with the loop gone `done()` is still False |
| `test_transport.py::test_tools_call_really_reaches_HANDLERS` | with `@app.call_tool()` on the wrong function, `tools/list` is fine and every `tools/call` returns a TypeError from the await -- 434 tests all green (§8.28) |
| `test_probe.py::test_both_probes_must_expose_the_same_public_api` | a method added only to `JLinkProbe` kills `ZEPHYR_RA_MOCK=1` at connect, and the ABC does not catch it (§8.29) |
| `test_demo_loop.py::test_the_seed_is_never_the_same_as_the_current_value` | an unchanged seed means no relink, so that round's build -> flash -> observe all runs and verifies nothing |
| `test_breakpoints.py::test_bp_clear_really_calls_the_probe_instead_of_only_deleting_the_record` | deleting only from `SESSION.breakpoints` makes the quota look freed while the CPU still stops in the same place |
| `test_breakpoints.py::test_setting_a_watchpoint_while_running_must_be_refused` | J-Link programs the DWT at the moment of `go`, so setting one while running yields a handle while `DWT_FUNCTION` stays 0 (§8.13) |
| `test_verifiers.py::test_do_not_say_the_target_hung_when_timestamps_do_not_advance` | halt is caught further up, so "hung" is a guess (§8.33) |
| `test_verifiers.py::test_say_so_when_a_retry_was_needed` | "passed on the 2nd try" and "passed on the 1st try" are different facts; blurring them washes out the intermittency |
| `test_handlers.py::test_a_write_that_did_not_land_is_said_outright_not_reported_as_the_written_value` | without a read-back `write_sfr`'s `new` is the value it meant to write -- module stop and PRCR swallow writes silently (§8.34) |
| `test_handlers.py::test_an_explicitly_disabled_option_is_visible` | missing `# CONFIG_X is not set` (878 lines of it, measured) makes "explicitly off" and "no such option" return the same empty result |
| `test_handlers.py::test_an_unrecognized_stage_key_is_rejected` | `available_tools()` quietly skips keys it does not recognize, so the override reports success having unlocked nothing |
| `test_handlers.py::test_state_is_cleaned_even_when_the_probe_refuses_to_release` | let the exception escape and the pump is stopped while `connected` is still True, and every later disconnect throws the same exception |
| `test_probe.py::test_move_it_out_of_memory_when_the_DLL_will_not_hand_it_over` | J-Link's RTT session stops delivering entirely after a reset while the data is still sitting in target RAM (§8.35) |
| `test_fault.py::test_STKOF_is_a_stack_overflow_not_an_unknown_bit` | CFSR bit 20 on Armv8-M; on the M4 it always reads 0, so it can never be reproduced there (§8.36) |
| `test_verifiers.py::test_giving_no_way_to_read_must_spell_out_which_ones_exist` | if the verifier picks a register for the caller, "got a value" gets taken for "the device responded" |
| `test_verifiers.py::test_three_kinds_of_reading_get_three_different_next_steps` | all-ones / all-zeros / wrong value have completely different next steps; when you can tell them apart, do not list possibilities |
| `test_verifiers.py::test_overridden_stages_must_not_be_folded_into_the_verified_ones` | folding them into one number turns "I confirmed it" and "I assumed it" into the same thing |
| `test_fault.py::test_a_nonzero_CFSR_must_not_be_called_all_zeros` | "unrecognized" and "no fault" have exactly opposite next steps |
| `test_fault.py::test_the_M33_stack_overflow_must_not_report_a_location_either` | write the guard against bit names and changing chips makes it report an address computed from a broken exception frame |
| `test_probe.py::test_not_knowing_the_control_block_address_means_saying_so` | have `rtt_pending` return 0 and "no data" and "don't know" become the same thing |
| `test_shell.py::test_target_answered_but_host_did_not_receive_it_says_which_side` | it used to tell people to go change `CONFIG_SHELL_BACKEND_RTT`, while the firmware was right |

## No pytest-asyncio needed

`run()` in `tests/support.py` is just `asyncio.run()`. To verify properties like "the background pump keeps draining
between calls", use `acall()` and write the whole scenario as one coroutine -- because the pump is a task bound to the
event loop, and with a fresh loop per call it does not survive past the call, which is not what the real
server does (one loop per process).
