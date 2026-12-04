"""Session: persistence (D4) and stuck detection (D5).

Both are pure logic and need no board at all, yet went untested for a long
time — and stuck detection once fired a false alarm on every second call of
the same kind, because a handler handed `hypothesis` a default label.
"""

import json

import pytest

from zephyr_ra_mcp.session import (STUCK_HARD_CEILING, STUCK_HISTORY_MAX, STUCK_HYPO_REVISITS,
                                   STUCK_MIN_ATTEMPTS, STUCK_SAME_STATE_N,
                                   Breakpoint, Session)


# ---------- persistence ----------

def test_save_then_load_round_trips(tmp_path):
    s = Session(project_root=tmp_path)
    s.stage = 5
    s.stage_passed = [0, 1, 2, 3, 4]
    s.device = "TEST_DEVICE"
    s.elf_path = "/x/zephyr.elf"
    s.elf_build_id = "abc123"
    s.svd_path = "/x/device.svd"
    s.build_dir = "/x/build"
    s.log_buffer, s.shell_buffer = 0, 1
    s.probe_serial = 123456789
    s.catch_faults = True
    s.save()

    t = Session.load(tmp_path)
    assert t.stage == 5
    assert t.stage_passed == [0, 1, 2, 3, 4]
    assert t.device == "TEST_DEVICE"
    assert t.elf_build_id == "abc123"
    assert t.svd_path == "/x/device.svd", \
        "flash reconnects with the same parameters — this one must not go missing"
    assert t.log_buffer == 0 and t.shell_buffer == 1
    assert t.probe_serial == 123456789


def test_stage_progress_survives_a_process_restart(tmp_path):
    """\"the tools suddenly multiplied\" is usually this json still holding last
    run's progress.
    """
    Session(project_root=tmp_path, stage=6).save()
    assert Session.load(tmp_path).stage == 6
    (tmp_path / ".zephyr-ra-mcp" / "session.json").unlink()
    assert Session.load(tmp_path).stage == 0, "deleting it is the reset"


def test_connected_is_always_False_after_loading(tmp_path):
    """After a process restart the probe is always disconnected — leaving True
    makes every tool believe it is still connected.
    """
    s = Session(project_root=tmp_path)
    s.connected = True
    s.save()
    assert Session.load(tmp_path).connected is False


def test_breakpoints_are_saved_together_with_their_handle(tmp_path):
    """Without the saved handle, the breakpoint on the target cannot really be
    cleared.
    """
    s = Session(project_root=tmp_path)
    s.breakpoints = [Breakpoint(id=1, location="main", addr=0xA6C, handle=7),
                     Breakpoint(id=2, location="x", addr=0xB00, kind="wp",
                                handle=9)]
    s.save()
    t = Session.load(tmp_path)
    assert t.breakpoints[0].handle == 7
    assert t.breakpoints[1].kind == "wp"
    assert t.bp_used("bp") == 1
    assert t.bp_used("wp") == 1


def test_an_unrecognized_field_does_not_break_loading(tmp_path):
    """A json left behind by an older version must not stop the server booting."""
    d = tmp_path / ".zephyr-ra-mcp"
    d.mkdir(parents=True)
    (d / "session.json").write_text(json.dumps({
        "stage": 3, "some_field_from_the_future": 42,
    }), encoding="utf-8")
    s = Session.load(tmp_path)
    assert s.stage == 3


def test_a_missing_state_file_gives_a_clean_session(tmp_path):
    s = Session.load(tmp_path)
    assert s.stage == 0 and s.attempts == [] and s.breakpoints == []


def test_bp_ids_are_never_reused(tmp_path):
    s = Session(project_root=tmp_path)
    ids = [s.alloc_bp_id() for _ in range(5)]
    assert len(set(ids)) == 5


# ---------- stuck detection ----------
#
# The calibration is written up in PROJECT_PLAN §10.2. The point is not the
# threshold numbers, it is *what gets measured*: condition C used to count how
# many attempts were made, so a serious investigation got flagged; condition A
# only looked at identical results in a row, so A/B/A/B — the textbook way of
# going in circles — was missed entirely.


def seq(states=None, hyps=None) -> Session:
    """Feed a run of observations into a Session. Equal states mean the
    observation came out the same.
    """
    n = len(states if states is not None else hyps)
    s = Session()
    for i in range(n):
        s.record((hyps or [None] * n)[i], "read_sfr", "ok",
                 state={"r": (states if states is not None else list(range(n)))[i]})
    return s


def reason(s: Session):
    w = s.stuck_warning()
    return w["reason"] if w else None


def test_no_attempts_means_no_warning():
    assert Session().stuck_warning() is None


# --- A: identical results in a row ---

def test_several_identical_results_in_a_row_must_be_reported():
    assert reason(seq(["A"] * STUCK_SAME_STATE_N)) == "no_state_change"


def test_one_short_of_the_threshold_does_not_count_yet():
    assert reason(seq(["A"] * (STUCK_SAME_STATE_N - 1))) is None


def test_no_warning_when_the_result_changed():
    assert reason(seq(list(range(STUCK_SAME_STATE_N)))) is None


# --- B: hypotheses going back and forth ---

def test_alternating_hypotheses_count_as_going_in_circles():
    """H1/H2 alternating: each hypothesis is revisited only once, yet as a whole
    this is already going round.

    So what counts is the **total** number of revisits, not the count for any
    single hypothesis.
    """
    assert reason(seq(hyps=["H1", "H2", "H1", "H2"])) == "hypothesis_revisited"


def test_looping_back_to_the_first_hypothesis_counts_as_going_in_circles():
    assert reason(seq(hyps=["H1", "H2", "H3", "H1", "H2"])) \
        == "hypothesis_revisited"


def test_checking_several_places_under_one_hypothesis_is_not_going_in_circles():
    """One hypothesis takes several places to check — H1 H1 H1 is a normal
    investigation.

    It used to count *occurrences* with a threshold of 2, so reading the second
    register under one hypothesis already raised a false alarm.
    """
    assert reason(seq(hyps=["I2C module is not powered"] * 5)) is None


def test_advancing_through_hypotheses_in_order_is_not_going_in_circles():
    assert reason(seq(hyps=["H1", "H2", "H3"])) is None


def test_going_back_once_counts_as_a_normal_correction():
    assert reason(seq(hyps=["H1", "H2", "H1"])) is None


def test_attempts_without_a_hypothesis_are_not_counted_at_all():
    """A false alarm that really happened: handlers handed out default labels
    (observe / query), so condition B read it as "the same hypothesis again" —
    two different commands in a row were enough to fire it.
    """
    s = seq(list(range(STUCK_MIN_ATTEMPTS)))
    assert reason(s) != "hypothesis_revisited"


def test_an_empty_string_hypothesis_is_not_counted_either():
    assert reason(seq(hyps=["", "", "", ""])) != "hypothesis_revisited"


def test_surrounding_whitespace_in_a_hypothesis_is_normalized():
    """Differing whitespace must not count as two different hypotheses — that
    would defeat the alternation check.
    """
    s = seq(hyps=["  H1  ", "H2", "H1", " H2 "])
    assert reason(s) == "hypothesis_revisited"


# --- C: no new information ---

def test_many_attempts_that_only_repeat_must_be_reported():
    """A/B/A/B/A/B/A/B — condition A misses it (never in a row), but this is
    plainly going in circles.
    """
    s = seq(["A" if i % 2 else "B" for i in range(STUCK_MIN_ATTEMPTS)])
    assert reason(s) == "no_new_information"


def test_a_new_observation_every_time_must_not_be_punished():
    """The worst false alarm of the original design: 9 observations, every one
    of them different, judged as stuck — and that is exactly what a serious
    investigation of one stage looks like (measured: I2C bring-up passes 10
    without breaking a sweat).
    """
    assert reason(seq(list(range(STUCK_MIN_ATTEMPTS + 4)))) is None


def test_the_new_information_ratio_is_ignored_until_enough_attempts_pile_up():
    """Looking too early means nothing — the first few may well repeat."""
    s = seq(["A", "A", "B", "A"])          # 4 attempts, only 2 distinct
    assert reason(s) != "no_new_information"


# --- D: a plain hard ceiling ---

def test_even_all_new_observations_hit_a_hard_ceiling():
    s = seq(list(range(STUCK_HARD_CEILING + 2)))
    assert reason(s) == "too_many_attempts"


def test_the_ceiling_must_sit_far_above_a_normal_investigation():
    """With a low threshold, a serious investigation gets taken for flailing."""
    assert STUCK_HARD_CEILING >= 20


# --- warning content ---

def test_the_warning_must_say_what_was_tried_and_what_to_do_next():
    """\"time to move to the physical layer\" has to be said out loud — that is
    the whole point of D5.
    """
    s = seq(["A"] * STUCK_SAME_STATE_N,
            hyps=["the clock is not enabled"] * STUCK_SAME_STATE_N)
    w = s.stuck_warning()
    assert w["tried"], "it must list what was tried"
    assert "physical-layer" in w["suggestion"]


def test_every_reason_carries_an_actionable_explanation():
    cases = [
        seq(["A"] * STUCK_SAME_STATE_N),
        seq(hyps=["H1", "H2", "H1", "H2"]),
        seq(["A" if i % 2 else "B" for i in range(STUCK_MIN_ATTEMPTS)]),
        seq(list(range(STUCK_HARD_CEILING + 2))),
    ]
    seen = set()
    for s in cases:
        w = s.stuck_warning()
        assert w, "every one of these situations must trigger"
        assert len(w["detail"]) > 15, f"explanation too short: {w['detail']}"
        seen.add(w["reason"])
    assert len(seen) == 4, f"the four reasons must stay distinguishable, got: {seen}"


@pytest.mark.parametrize("n", [STUCK_SAME_STATE_N, STUCK_HYPO_REVISITS,
                               STUCK_MIN_ATTEMPTS, STUCK_HARD_CEILING])
def test_every_threshold_is_a_positive_number(n):
    assert n > 0


# ---------------------------------------------------------------
# Cost and encoding of saving
#
# save() runs on every ok(), so its cost is multiplied by *every single action
# the AI takes*. Since it became an always-open handle, each of the things
# below breaks silently.
# ---------------------------------------------------------------

def test_repeated_saves_still_leave_correct_content(tmp_path):
    """Always-open handle + truncate: when the content gets shorter, no tail of
    the previous version may survive.
    """
    s = Session(project_root=tmp_path)
    s.stage = 6
    for i in range(5):
        s.record(hypothesis=None, action="read_sfr", result=f"obs {i}")
        s.save()
    long_len = s.state_path.stat().st_size

    s2 = Session(project_root=tmp_path)      # brand new, far shorter content
    s2.save()
    assert s2.state_path.stat().st_size < long_len
    # no leftovers → still valid JSON, and stage is back to 0
    assert Session.load(tmp_path).stage == 0


def test_saving_uses_utf8_regardless_of_the_system_encoding(tmp_path):
    """Observation text is not ASCII — quoted log lines, tick marks, full-width
    punctuation. Landing as cp950, another machine cannot read it back.
    """
    s = Session(project_root=tmp_path)
    s.record(hypothesis="wrong clock setting？", action="read_sfr",
             result="WDT.WDTSR = 0x3FFF ✓ 「all ones」")
    s.save()
    raw = s.state_path.read_bytes()
    assert "wrong clock setting？".encode("utf-8") in raw
    assert (Session.load(tmp_path).attempts[-1].hypothesis
            == "wrong clock setting？")


def test_an_old_cp950_state_file_can_still_be_read_back(tmp_path):
    """The old version passed no encoding, so on a Chinese Windows it landed as
    cp950.

    Reading that straight as UTF-8 raises UnicodeDecodeError — and that looks
    like the stage progress vanished outright, not like an encoding problem.
    """
    d = tmp_path / ".zephyr-ra-mcp"
    d.mkdir(parents=True)
    body = json.dumps({"project_root": str(tmp_path), "stage": 4,
                       "attempts": [], "breakpoints": []},
                      indent=2, ensure_ascii=False)
    (d / "session.json").write_bytes(body.encode("cp950"))
    assert Session.load(tmp_path).stage == 4


def test_unchanged_content_is_not_rewritten(tmp_path):
    s = Session(project_root=tmp_path)
    s.save()
    m1 = s.state_path.stat().st_mtime_ns
    for _ in range(3):
        s.save()
    assert s.state_path.stat().st_mtime_ns == m1


def test_the_state_hash_in_record_is_not_picky_about_its_input(tmp_path):
    """The hash only has to be stable; it must assume nothing about key types.

    It used to use `json.dumps(sort_keys=True)`, which throws TypeError on a
    dict holding both None and str as keys — and what the caller sees is
    "unexpected error". Measured: the structure `read_var("z_main_thread")`
    resolves to is exactly this shape.
    """
    s = Session(project_root=tmp_path)
    weird_state = {None: {"prio": 0}, "pended_on": None, 3: "integer key",
                   "nested": [{None: 1}, {"a": 2}]}
    s.record(hypothesis=None, action="read_var(z_main_thread)",
             result="ok", state=weird_state)
    assert len(s.attempts) == 1
    assert s.attempts[0].state_hash

    # the same content must give the same hash (a different order included)
    s2 = Session(project_root=tmp_path)
    s2.record(hypothesis=None, action="x", result="ok",
              state={"nested": [{None: 1}, {"a": 2}], 3: "integer key",
                     "pended_on": None, None: {"prio": 0}})
    assert s2.attempts[0].state_hash == s.attempts[0].state_hash


def test_different_states_must_get_different_hashes(tmp_path):
    s = Session(project_root=tmp_path)
    s.record(hypothesis=None, action="a", result="r", state={None: 1})
    s.record(hypothesis=None, action="a", result="r", state={None: 2})
    assert s.attempts[0].state_hash != s.attempts[1].state_hash


# ---------------------------------------------------------------
# The window cap on attempts
#
# `ok()` saves every time, and saving serializes the whole of `attempts`.
# Without a cap the cost grows linearly with the number of calls — measured at
# 50,000 entries: 0.7 s per tool call and a 9.6 MB session.json, with **no
# error message at all, only "it keeps getting slower"**.
# ---------------------------------------------------------------

def test_attempts_do_not_grow_without_bound(tmp_path):
    s = Session(project_root=tmp_path)
    for i in range(STUCK_HISTORY_MAX * 5):
        s.record(hypothesis=None, action="read_sfr", result=f"x{i}",
                 state={"v": i})
    assert len(s.attempts) == STUCK_HISTORY_MAX
    assert s.attempts_total == STUCK_HISTORY_MAX * 5


def test_the_state_file_does_not_grow_with_the_number_of_calls(tmp_path):
    s = Session(project_root=tmp_path)
    for i in range(STUCK_HISTORY_MAX * 2):
        s.record(hypothesis=None, action="a", result=f"x{i}", state={"v": i})
    s.save()
    small = s.state_path.stat().st_size
    for i in range(STUCK_HISTORY_MAX * 20):
        s.record(hypothesis=None, action="a", result=f"y{i}", state={"v": i})
    s.save()
    big = s.state_path.stat().st_size
    assert big < small * 1.5, f"{small} → {big}, the state file is still growing"


def test_the_window_leaves_enough_headroom_for_stuck_detection():
    """If the window is smaller than the threshold, condition D can never hold."""
    assert STUCK_HISTORY_MAX > STUCK_HARD_CEILING
    assert STUCK_HISTORY_MAX >= STUCK_MIN_ATTEMPTS
    assert STUCK_HISTORY_MAX >= STUCK_SAME_STATE_N


def test_condition_D_stays_honest_about_the_count_past_the_window(tmp_path):
    """len(attempts) stops at the window cap — the message must not pass that off
    as "how many attempts were made".
    """
    s = Session(project_root=tmp_path)
    for i in range(STUCK_HISTORY_MAX * 10):
        s.record(hypothesis=None, action="a", result=f"x{i}", state={"v": i})
    w = s.stuck_warning()
    assert w and w["reason"] == "too_many_attempts"
    assert str(STUCK_HISTORY_MAX * 10) in w["detail"],         f"the message must state the real total, got: {w['detail']}"


def test_clear_attempts_also_clears_the_running_total(tmp_path):
    s = Session(project_root=tmp_path)
    for i in range(50):
        s.record(hypothesis=None, action="a", result=f"x{i}", state={"v": i})
    s.clear_attempts()
    assert s.attempts == [] and s.attempts_total == 0
    assert s.stuck_warning() is None


def test_the_window_does_not_change_the_original_stuck_detection(tmp_path):
    """Condition A only looks at the last 3 attempts — adding the window must not
    change that.
    """
    s = Session(project_root=tmp_path)
    for i in range(STUCK_HISTORY_MAX * 3):
        s.record(hypothesis=None, action="a", result="x", state={"v": 1})
    w = s.stuck_warning()
    assert w and w["reason"] in ("no_state_change", "no_new_information",
                                 "too_many_attempts")


# ---------- a damaged state file must not kill the server (§8.44) ----------

def test_a_corrupt_state_file_starts_fresh_and_says_so(tmp_path):
    """Session.load runs at import time in server.py.

    An exception here kills the process before stdio_server ever starts, so
    the client sees a server that is simply dead with no message. And it is
    reachable: save() writes seek/write/truncate through an always-open
    handle on every ok(), so a kill mid-save leaves trailing garbage or a
    half file.
    """
    s = Session(project_root=tmp_path)
    s.stage = 5
    s.save()
    s.close()
    p = s.state_path
    p.write_text(p.read_text(encoding="utf-8") + "trailing garbage",
                 encoding="utf-8")

    loaded = Session.load(tmp_path)

    assert loaded.stage == 0, "an unreadable file cannot be trusted for stage"
    assert loaded.load_error, "starting over silently looks like lost progress"
    assert "stage_verify" in loaded.load_error, "the caller needs a next step"
    loaded.close()


def test_the_unreadable_file_is_kept_not_overwritten(tmp_path):
    """It is the only copy of whatever stage progress it held, and
    "the file is gone" and "the file was unreadable" are different facts."""
    s = Session(project_root=tmp_path)
    s.stage = 4
    s.save()
    s.close()
    p = s.state_path
    original = p.read_text(encoding="utf-8")
    p.write_text("{not json at all", encoding="utf-8")

    loaded = Session.load(tmp_path)
    loaded.close()

    kept = list(p.parent.glob(f"{p.name}.corrupt-*"))
    assert kept, f"the bad file was discarded: {sorted(q.name for q in p.parent.iterdir())}"
    assert kept[0].name in loaded.load_error, "the message has to name where it went"
    assert original not in kept[0].read_text(encoding="utf-8")  # it kept the *bad* one


def test_a_second_bad_start_does_not_overwrite_the_first_quarantine(tmp_path):
    for _ in range(2):
        s = Session(project_root=tmp_path)
        s.save()
        s.close()
        s.state_path.write_text("{broken", encoding="utf-8")
        Session.load(tmp_path).close()

    kept = sorted(q.name for q in s.state_path.parent.glob(f"{s.state_path.name}.corrupt-*"))
    assert len(kept) == 2, f"the second bad start clobbered the first: {kept}"


def test_a_healthy_state_file_still_loads_with_no_error(tmp_path):
    """The guard must not swallow a perfectly good load."""
    s = Session(project_root=tmp_path)
    s.stage = 3
    s.save()
    s.close()

    loaded = Session.load(tmp_path)
    assert loaded.stage == 3
    assert loaded.load_error is None
    loaded.close()
