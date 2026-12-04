"""Session state.

MCP calls are stateless, so everything that has to survive between calls is
collected here and persisted to <project>/.zephyr-ra-mcp/session.json --
a dropped connection can be picked up again.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


STATE_DIR = ".zephyr-ra-mcp"
STATE_FILE = "session.json"

# --- Stuck-detection thresholds ---
#
# The calibration is written up in PROJECT_PLAN §10.2. The numbers are not the
# point -- **what gets measured** is: condition C used to count "how many tries",
# which flagged 9 all-different observations as stuck (that is a serious
# investigation); condition B used to count "how often one hypothesis appears",
# and reading several registers under one hypothesis is perfectly normal.
# Both now measure "is there any progress".

STUCK_SAME_STATE_N = 3     # N observations in a row are identical -> tight loop

# The same hypothesis is "left and returned to" N times -> going in circles.
# Not a count of appearances: H1 H1 H1 is a normal investigation (one hypothesis
# takes several places to check); H1 H2 H1 H2 is going in circles.
STUCK_HYPO_REVISITS = 2

# Only start looking at the "new information" ratio after N observations have
# accumulated. Looking earlier says nothing.
STUCK_MIN_ATTEMPTS = 8
# Fraction of distinct observations below this -> most attempts brought nothing new.
STUCK_NOVELTY_RATIO = 0.5
# A pure count ceiling. Even all-new observations should not go on forever, but
# the threshold must sit far above the normal volume of "seriously investigating
# one stage" (an I2C bring-up easily passes 10, measured).
STUCK_HARD_CEILING = 30

# How much history to keep. Far above every threshold above (the largest is
# HARD_CEILING=30), so the decisions are completely unchanged -- this exists
# purely to stop a long run from dragging memory and save cost down with it.
# `ok()` saves every time, and saving serializes the whole of `attempts`:
# measured at 50,000 entries it was 0.7 s per call and a 9.6 MB session.json,
# with no error message whatsoever.
STUCK_HISTORY_MAX = 64      # Largest threshold is HARD_CEILING=30 -- 2x headroom.
                            # Measured save(): window 64 -> 445 us / 12.8 KB,
                            # window 200 -> 1.2 ms / 39 KB, unbounded -> linear blowup.

# Old names, kept for existing callers
STUCK_SAME_HYPO_N = STUCK_HYPO_REVISITS
STUCK_STAGE_ATTEMPTS = STUCK_MIN_ATTEMPTS


@dataclass
class Attempt:
    ts: str
    # None = the caller offered no hypothesis (a plain observation). Condition B
    # only looks at real hypotheses; otherwise a handler's default label
    # ("observe" / "query") makes every second call of the same kind a false
    # stuck report -- measured: two different send_shell commands in a row fired it.
    hypothesis: str | None
    action: str
    result: str
    state_hash: str


@dataclass
class Breakpoint:
    id: int
    location: str
    addr: int
    kind: str = "bp"  # "bp" | "wp"
    # The handle the probe returned. Without it there is no way to actually clear
    # the breakpoint on the target -- only to drop the record from the list, so
    # the quota looks freed while the CPU still stops right there.
    handle: int = 0


def _canon(obj: Any) -> str:
    """Flatten any structure into a stable string, for the "did the state change" hash.

    `json.dumps(sort_keys=True)` will not do: it requires the keys within one dict
    to be comparable with each other. Decoded C structures have carried both
    `None` and `str` as keys in the same dict (an anonymous union), and sorting
    then throws TypeError -- what the caller sees is an "unexpected error", a
    message pointing in completely the wrong direction (measured with
    read_var("z_main_thread")).

    A hash only has to be stable, not pretty, so every key is stringified before
    sorting.
    """
    if isinstance(obj, dict):
        items = sorted((str(k), _canon(v)) for k, v in obj.items())
        return "{" + ",".join(f"{k}:{v}" for k, v in items) + "}"
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(_canon(x) for x in obj) + "]"
    return json.dumps(obj, ensure_ascii=False, default=str)


def _quarantine(p: Path) -> Path:
    """Move an unreadable state file aside instead of overwriting it.

    Overwriting would destroy the only copy of whatever stage progress it
    held, and "the file is gone" and "the file was unreadable" are different
    facts the user needs kept apart. Numbered so repeated bad starts do not
    overwrite each other.
    """
    n = 1
    while True:
        dest = p.with_name(f"{p.name}.corrupt-{n}")
        if not dest.exists():
            break
        n += 1
    try:
        p.replace(dest)
    except OSError:
        return p          # could not move it; the message still names it
    return dest


def _read_state_text(p: Path) -> str:
    """Always read session.json as UTF-8; fall back to the system default only if that fails.

    Saving is fixed at UTF-8. The fallback is for old files -- early versions used
    `write_text()` with no encoding, which lands as cp950 on a Chinese Windows,
    and reading that as UTF-8 raises UnicodeDecodeError, which makes the whole
    stage progress look like it vanished.
    """
    try:
        return p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return p.read_text()


@dataclass
class Session:
    project_root: Path = field(default_factory=Path.cwd)

    # Connection
    connected: bool = False
    device: str | None = None
    interface: str = "SWD"
    probe_serial: int | None = None

    # Build artifacts
    elf_path: str | None = None
    elf_build_id: str | None = None   # detects ELF vs on-board firmware mismatch
    build_dir: str | None = None
    # After a flash we reconnect with the same parameters; if svd_path is not
    # stored the SVD is silently left unloaded, and every later read_sfr fails.
    svd_path: str | None = None
    rtt_addr: int | None = None

    # RTT buffer layout. The defaults are the dual-buffer setup from
    # PROJECT_PLAN.md §2.2; connect auto-detects from the .config next to the ELF
    # and overwrites them.
    log_buffer: int = 0
    shell_buffer: int = 1

    # The intended state of vector catch. A reset clears DEMCR's VC bits, so we
    # remember it and re-arm after every reset -- otherwise the next time the
    # problem reproduces the CPU will not stop, the firmware clears CFSR again,
    # and the reproduction was wasted.
    catch_faults: bool = True

    # Flow
    stage: int = 0
    stage_passed: list[int] = field(default_factory=list)
    stage_overrides: dict[str, str] = field(default_factory=dict)

    # History
    attempts: list[Attempt] = field(default_factory=list)
    # The real running total. `attempts` only keeps the last STUCK_HISTORY_MAX
    # entries, so "how many tries in this stage" can no longer be len(attempts)
    # -- that would stop at the cap on a long run and make condition D's message lie.
    attempts_total: int = 0
    breakpoints: list[Breakpoint] = field(default_factory=list)

    _next_bp_id: int = 1

    # ---------- Persistence ----------

    @property
    def state_path(self) -> Path:
        return self.project_root / STATE_DIR / STATE_FILE

    def save(self) -> None:
        """Called on every ok(), so this cost multiplies by *every action the AI takes*.

        This used to be `write_text()`, measured at 10 ms on Windows -- and the
        cost is not the write, it is `close()`: the antivirus on-access scan
        hangs off closing the file, one scan per close. Overwriting in place
        through a permanently open handle (seek/truncate) takes 45 us, 218x
        faster. That took `read_sfr` from 41 ms per call down to 1.6 ms, where
        96% of the time had been going into saving rather than reading hardware.

        The persistence semantics are unchanged: the whole file is still written
        out and flushed to the OS every time, it is just not reopened. Identical
        content skips the write entirely (consecutive reads with no stage change
        are very common).
        """
        blob = self._serialize()
        if blob == self._saved_blob:
            return
        fh = self._open_state()
        fh.seek(0)
        fh.write(blob)
        fh.truncate()
        fh.flush()
        self._saved_blob = blob

    def _serialize(self) -> str:
        data = asdict(self)
        data["project_root"] = str(self.project_root)
        return json.dumps(data, indent=2, ensure_ascii=False)

    def _open_state(self):
        """The permanently open state handle.

        Deliberately a plain attribute rather than a dataclass field --
        `asdict()` walks every declared field, so as a field it would make
        saving try to serialize a file object and blow up.
        """
        fh = self.__dict__.get("_state_fh")
        if fh is not None and not fh.closed:
            return fh
        p = self.state_path
        p.parent.mkdir(parents=True, exist_ok=True)
        fh = open(p, "r+", encoding="utf-8") if p.exists() else             open(p, "w+", encoding="utf-8")
        self.__dict__["_state_fh"] = fh
        return fh

    def close(self) -> None:
        """Release the state handle. Tests build many Sessions; unreleased ones pile up."""
        fh = self.__dict__.pop("_state_fh", None)
        if fh is not None and not fh.closed:
            fh.close()

    @property
    def load_error(self) -> str | None:
        """Why the previous state file could not be read, if it could not.

        A plain attribute rather than a dataclass field, for the same reason
        as `_state_fh`: `asdict()` walks declared fields, and this one
        describes *this* start-up, not state worth writing back out.
        """
        return self.__dict__.get("_load_error")

    @load_error.setter
    def load_error(self, v: str | None) -> None:
        self.__dict__["_load_error"] = v

    @property
    def _saved_blob(self) -> str | None:
        return self.__dict__.get("_saved_blob_v")

    @_saved_blob.setter
    def _saved_blob(self, v: str) -> None:
        self.__dict__["_saved_blob_v"] = v

    @classmethod
    def load(cls, project_root: Path | str = ".") -> "Session":
        root = Path(project_root).resolve()
        p = root / STATE_DIR / STATE_FILE
        if not p.exists():
            return cls(project_root=root)
        # **A damaged state file must not kill the server (§8.44).** This runs
        # at import time in server.py, so an exception here means the process
        # dies before stdio_server ever starts and the client sees a server
        # that is simply dead -- no message, nothing to act on. And it is
        # reachable: save() writes through an always-open handle with
        # seek/write/truncate on every ok(), so being killed between a shorter
        # write and the truncate leaves trailing garbage, and being killed
        # mid-flush of a multi-KB blob leaves a half file.
        #
        # Starting fresh silently would be its own trap -- that looks exactly
        # like lost stage progress. So the broken file is kept, moved aside,
        # and the reason is carried on the session for `status` to report.
        try:
            raw = json.loads(_read_state_text(p))
            raw["project_root"] = root
            raw["attempts"] = [Attempt(**a) for a in raw.get("attempts", [])]
            raw["breakpoints"] = [Breakpoint(**b)
                                  for b in raw.get("breakpoints", [])]
            # On reload the connection is always down
            raw["connected"] = False
            known = {f for f in cls.__dataclass_fields__}
            return cls(**{k: v for k, v in raw.items() if k in known})
        except Exception as e:                                  # noqa: BLE001
            kept = _quarantine(p)
            s = cls(project_root=root)
            s.load_error = (
                f"{p} could not be read ({type(e).__name__}: {e}), so this "
                f"session started from scratch at stage 0. The unreadable file "
                f"was kept as {kept.name} rather than overwritten. This is "
                "normally a process killed mid-save; if the stage progress in "
                "it mattered, the file is still there to look at. Otherwise "
                "just re-establish the stages with stage_verify.")
            return s

    # ---------- Breakpoint quota ----------

    def alloc_bp_id(self) -> int:
        i = self._next_bp_id
        self._next_bp_id += 1
        return i

    def bp_used(self, kind: str = "bp") -> int:
        return sum(1 for b in self.breakpoints if b.kind == kind)

    # ---------- Attempt history and stuck detection ----------

    def record(self, hypothesis: str | None, action: str, result: str,
               state: dict[str, Any] | None = None) -> None:
        h = hashlib.sha256(_canon(state or {}).encode()).hexdigest()[:16]
        self.attempts_total += 1
        self.attempts.append(Attempt(
            ts=datetime.now(timezone.utc).isoformat(),
            hypothesis=hypothesis.strip() if hypothesis else None,
            action=action,
            result=result,
            state_hash=h,
        ))
        if len(self.attempts) > STUCK_HISTORY_MAX:
            del self.attempts[:-STUCK_HISTORY_MAX]

    def stuck_warning(self) -> dict[str, Any] | None:
        """Return a stuck warning, or None.

        The conditions are written up in ARCHITECTURE.md §7. Nothing is forced
        to stop -- this only makes "time to change direction" explicit.
        """
        n = len(self.attempts)
        if not n:
            return None

        # A. Several observations in a row are identical -- a tight loop, the
        #    clearest signal there is.
        recent = self.attempts[-STUCK_SAME_STATE_N:]
        if (len(recent) == STUCK_SAME_STATE_N
                and len({a.state_hash for a in recent}) == 1):
            return self._warn(
                "no_state_change",
                f"{STUCK_SAME_STATE_N} observations in a row returned exactly "
                "the same result -- the target state is not changing.")

        # B. The same hypothesis is left and returned to -- going in circles.
        #
        # Deliberately not a count of appearances: one hypothesis takes several
        # places to check, so H1 H1 H1 is a normal investigation. The real signal
        # is "moved to another hypothesis, then came back to this one".
        # What counts is the **total number of returns**, not each hypothesis on
        # its own. In an H1->H2->H1->H2 alternation each hypothesis is returned
        # to only once, yet the whole thing is already going in circles.
        revisits = self._hypothesis_revisits()
        total = sum(revisits.values())
        if total >= STUCK_HYPO_REVISITS:
            worst = max(revisits, key=revisits.get)
            return self._warn(
                "hypothesis_revisited",
                f"Hypotheses have been gone back and forth {total} times (most "
                f"returned to: \"{worst}\"). Moving to another direction and then "
                "circling back usually means the software-level evidence cannot "
                "tell these hypotheses apart -- reading further will not produce "
                "new information.")

        # C. Many attempts, no new information.
        #
        # This used to count "how many tries" -- measured, 9 all-different
        # observations got flagged as stuck, and that was a serious
        # investigation. It now looks at "how many of the results are distinct":
        # all-new observations should not be punished, getting the same thing
        # over and over should.
        distinct = len({a.state_hash for a in self.attempts})
        if n >= STUCK_MIN_ATTEMPTS and distinct <= n * STUCK_NOVELTY_RATIO:
            return self._warn(
                "no_new_information",
                f"{n} observations in this stage produced only {distinct} "
                "distinct results. Most attempts brought no new information.")

        # D. A pure count ceiling. Even all-new observations should not go on
        #    forever, but the threshold sits far above normal investigation volume.
        #
        # Uses `attempts_total`, not len(attempts): the latter is windowed and
        # stops at STUCK_HISTORY_MAX on a long run, which makes the message lie
        # ("200 observations so far" when the real figure is tens of thousands).
        if self.attempts_total > STUCK_HARD_CEILING:
            return self._warn(
                "too_many_attempts",
                f"{self.attempts_total} observations so far in this stage "
                f"({distinct} distinct results among the last {n}). "
                "Even if every one of them showed something new, this stage has "
                "taken long enough.")

        return None

    def _hypothesis_revisits(self) -> dict[str, int]:
        """How many times each hypothesis was dropped and then picked up again.

        Only real hypotheses count. Pass None when none was offered -- handing
        out a default label ("observe" and the like) drains this count of all
        meaning (it has produced false reports, measured).
        """
        seq = [a.hypothesis for a in self.attempts if a.hypothesis]
        # Collapse consecutive repeats, keeping only the sequence of switches
        runs: list[str] = []
        for h in seq:
            if not runs or runs[-1] != h:
                runs.append(h)
        out: dict[str, int] = {}
        for i, h in enumerate(runs):
            if h in runs[:i]:
                out[h] = out.get(h, 0) + 1
        return out

    def _warn(self, reason: str, detail: str) -> dict[str, Any]:
        return {
            "reason": reason,
            "detail": detail,
            "tried": [a.hypothesis or a.action for a in self.attempts[-6:]],
            "suggestion": (
                "The observable signals at the software level may be exhausted. "
                "Consider moving to physical-layer measurement (oscilloscope / "
                "logic analyzer), or ask a human to check the wiring and power."
            ),
        }

    def clear_attempts(self) -> None:
        """Called on entering a new stage, so detection never straddles two stages."""
        self.attempts.clear()
        self.attempts_total = 0
