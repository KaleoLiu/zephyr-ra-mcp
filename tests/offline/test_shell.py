"""send_shell's chunked writes.

The RTT down-buffer is tiny -- Zephyr defaults to
`CONFIG_SEGGER_RTT_BUFFER_SIZE_DOWN=16`. The original code called `rtt_write`
once and threw the return value away (that value is exactly "how many bytes
actually went in"), so `kernel thread list` (18 characters) got cut down to
`kernel thread l`: the target answered with an error nobody could parse, and
the caller assumed the command was misspelled. Measured, not hypothetical.

This drives `_send_shell` directly, skipping gating -- what is under test here
is the write logic itself.
"""

import json
import time

import pytest

from support import run
from zephyr_ra_mcp import server
from zephyr_ra_mcp.probe import MockProbe


class SmallBufferProbe(MockProbe):
    """Simulates a 16-byte down-buffer: that is the most it takes at once."""

    def __init__(self, limit=16, accept=True):
        super().__init__()
        self.limit = limit
        self.accept = accept
        self.writes = []

    def rtt_write(self, buffer_index, data):
        if not self.accept:
            return 0
        n = min(self.limit, len(data))
        self.writes.append(bytes(data[:n]))
        if n == len(data):
            cmd = b"".join(self.writes).decode(errors="replace").strip()
            self._rtt_queue.append(
                f"{cmd}\nmock shell response\nuart:~$ ".encode())
        return n


def _send(p, cmd):
    return json.loads(run(server._send_shell(p, 1, {"cmd": cmd}))[0].text)


def test_a_long_command_is_written_in_chunks_and_never_truncated():
    p = SmallBufferProbe(limit=16)
    cmd = "kernel thread list"              # 18 characters, bigger than the buffer
    r = _send(p, cmd)

    assert "error" not in r, r
    whole = b"".join(p.writes).decode()
    assert whole == cmd + "\n", f"what went out was {whole!r}, it should be the whole command"
    assert len(p.writes) > 1, "no chunking happened -- this test measured nothing"


def test_a_command_that_just_fits_is_unaffected():
    p = SmallBufferProbe(limit=16)
    r = _send(p, "kernel version")          # 14 + newline = 15, goes out in one write
    assert "error" not in r, r
    assert len(p.writes) == 1
    assert b"".join(p.writes) == b"kernel version\n"


def test_a_stalled_write_errors_instead_of_silently_truncating(monkeypatch):
    monkeypatch.setattr(server, "_SHELL_WRITE_STALLS", 3)
    p = SmallBufferProbe(accept=False)

    r = _send(p, "kernel thread list")
    assert "error" in r, "nothing went in yet it reported success -- exactly the original bug"
    assert r["sent"] == 0
    assert r["total"] == 19
    # The error message has to point at something doable, not just say it failed
    assert "SIZE_DOWN" in r["hint"]


# ---------------------------------------------------------------
# The leftover prompt
#
# The read loop used to stop the moment it saw a `$`. There is a lag between
# the drain phase and the target, so the first thing read can be a prompt left
# over from the previous round -- the loop stops right there, buf holds nothing
# but the prompt, stripping echo and prompt leaves 0 lines, and the error
# message says "check CONFIG_SHELL_BACKEND_RTT", pointing at a configuration
# problem. On hardware it is intermittent, so it gets pinned down here
# deterministically.
# ---------------------------------------------------------------

class LeftoverPromptProbe(MockProbe):
    """The first read hands back a leftover prompt; the real output arrives
    several reads later."""

    def __init__(self, delay_reads=3):
        super().__init__()
        self.delay_reads = delay_reads
        self.written = False
        self.read_count = 0

    def rtt_write(self, buffer_index, data):
        self.written = True
        self.read_count = 0
        return len(data)

    def rtt_read(self, buffer_index, num_bytes):
        if not self.written:
            return b""                      # drain phase: silent
        self.read_count += 1
        if self.read_count == 1:
            return b"uart:~$ "              # the stale leftover prompt
        if self.read_count <= self.delay_reads:
            return b""                      # the real output has not arrived yet
        if self.read_count == self.delay_reads + 1:
            return b"kernel threads\nkernel - Kernel commands\nSubcommands:\n"
        return b"uart:~$ "                  # this one really is the end


def test_a_leftover_prompt_must_not_count_as_the_end_of_output():
    p = LeftoverPromptProbe()
    r = _send(p, "kernel threads")
    assert "error" not in r, r
    assert r["count"] > 0, "fooled by the leftover prompt, reported as 0 lines"
    assert any("Kernel commands" in ln for ln in r["lines"]), r["lines"]


def test_a_shell_that_does_not_echo_still_finishes():
    """Some shells do not echo the command -- that must not turn into waiting
    out the whole timeout."""

    class NoEcho(MockProbe):
        def __init__(self):
            super().__init__()
            self.written = False

        def rtt_write(self, buffer_index, data):
            self.written = True
            return len(data)

        def rtt_read(self, buffer_index, num_bytes):
            if not self.written:
                return b""
            self.written = False
            return b"some output\nuart:~$ "

    import time as _t
    t0 = _t.perf_counter()
    r = _send(NoEcho(), "whatever")
    dt = _t.perf_counter() - t0
    assert "error" not in r
    assert any("some output" in ln for ln in r["lines"]), r["lines"]
    assert dt < 2.5, f"no echo, so it waited out the whole timeout ({dt:.1f}s)"


# ---------- The two meanings of reading nothing (§8.35) ----------

class ReceivedButUndeliverableProbe(MockProbe):
    """The target did write its answer into the up-buffer, and the RTT session
    on the host side will not hand it over.

    The measured shape (§8.35): after a `reset`, J-Link's RTT session
    occasionally loses sync with the control block -- `rtt_read` returns empty
    for seconds on end while 78 bytes sit in the up-buffer.
    """

    def __init__(self, pending=78):
        super().__init__()
        self._pending = pending
        self._rtt_cb = 0x1FFE0410

    def rtt_write(self, buffer_index, data):
        return len(data)          # the command goes out fine

    def rtt_read(self, buffer_index, num_bytes):
        return b""                # but nothing at all comes back

    def rtt_pending(self, buffer_index, direction="up"):
        return self._pending if direction == "up" else 0


def test_target_answered_but_host_did_not_receive_it_says_which_side():
    """This used to return 0 lines, and the verifier then said "check
    CONFIG_SHELL_BACKEND_RTT=y, check the shell buffer index" -- pointing at
    a place where nothing was wrong. The firmware is right, and the evidence
    is sitting in the control block."""
    r = _send(ReceivedButUndeliverableProbe(78), "kernel version")
    assert "error" in r
    assert r["pending_bytes"] == 78
    assert "host side" in r["error"]
    assert "CONFIG_SHELL_BACKEND_RTT" in r["hint"], "it has to say outright not to go change that"
    assert "Do not" in r["hint"]


def test_when_there_really_is_no_answer_do_not_drag_in_the_host_side():
    """An empty up-buffer means there really was no answer. Saying "the host
    did not receive it" here points the wrong way too -- just in the opposite
    direction."""
    r = _send(ReceivedButUndeliverableProbe(0), "kernel version")
    assert "error" not in r
    assert r["lines"] == []


def test_do_not_conclude_anything_when_we_do_not_know_whether_data_is_there():
    """`rtt_pending` returning None means "do not know". Treating it as 0 falls
    back to the old story that points at CONFIG -- and we have no evidence for
    that."""
    class DoesNotKnow(ReceivedButUndeliverableProbe):
        def rtt_pending(self, buffer_index, direction="up"):
            return None

    r = _send(DoesNotKnow(), "kernel version")
    assert "error" not in r
    assert r["lines"] == []


# ---------- Echo and prompt glued together (on the memory fallback path) ----------

class AllAtOnceProbe(MockProbe):
    """The whole block arrives in one go -- that is exactly the shape of the
    §8.35 fallback, where the prompt and the echo end up on the same line."""

    def rtt_write(self, buffer_index, data):
        self._rtt_queue.append(
            b"\x1b[m\r\n\x1b[1;32mrtt:~$ \x1b[mkernel version\r\n"
            b"Zephyr version 4.4.99\r\n\x1b[1;32mrtt:~$ \x1b[m")
        return len(data)


def test_a_prompt_glued_to_the_echo_is_stripped_too():
    r = _send(AllAtOnceProbe(), "kernel version")
    assert r["lines"] == ["Zephyr version 4.4.99"], r["lines"]


def test_a_dollar_sign_in_the_output_itself_is_not_taken_for_an_echo():
    class WithDollarSigns(MockProbe):
        def rtt_write(self, buffer_index, data):
            self._rtt_queue.append(
                b"echo $PATH\r\nvalue is $HOME/bin\r\nrtt:~$ ")
            return len(data)

    r = _send(WithDollarSigns(), "echo $PATH")
    assert r["lines"] == ["value is $HOME/bin"], r["lines"]


def test_the_pre_send_drain_cannot_hang_forever(monkeypatch):
    """§8.44: every non-empty read resets `quiet`, so a channel that keeps
    talking never reaches the exit condition.

    `timeout_ms` bounds only the response read further down, and nothing above
    `_send_shell` applies a timeout, so a firmware logging continuously onto
    the shell buffer made send_shell hang for good. Both neighbouring loops
    are bounded; this one was not.
    """
    monkeypatch.setattr(server, "_SHELL_DRAIN_MAX_S", 0.2)

    class NeverQuiet(MockProbe):
        def rtt_read(self, ch, n=1024):
            return b"chatter\n"          # never empty: `quiet` never advances

    p = NeverQuiet()
    p.connect("TEST")
    monkeypatch.setattr(server, "PROBE", p)
    monkeypatch.setattr(server.SESSION, "connected", True)
    monkeypatch.setattr(server.SESSION, "stage", 8)

    started = time.time()
    d = json.loads(run(server._send_shell(
        p, 1, {"cmd": "kernel version", "timeout_ms": 300}))[0].text)
    elapsed = time.time() - started

    assert elapsed < 5, f"the drain did not give up: {elapsed:.1f} s"
    assert d.get("warning") and "would not go quiet" in d["warning"], \
        "an incomplete drain must be said, or the leading lines look trustworthy"
