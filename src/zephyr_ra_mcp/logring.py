"""Ring buffer and cursors for the RTT log.

Why this layer exists: **an RTT up-buffer is gone once it is read.** `read_log`
used to read straight from the hardware, so whenever two consumers existed at
once (say, one tailing continuously and one querying on demand), whichever read
first took that stretch away and the other never saw it -- with no error at all,
the data was simply missing. Same class of problem as "byte access reads back
swapped values": silently handing out an incomplete truth.

The fix: exactly one pump reads the hardware and feeds this ring; every consumer
holds its own cursor and they do not disturb each other. Looking at history
without advancing a cursor becomes possible as a side effect.

Three deliberate design choices:

**Overflow must always be reported.** When a cursor falls so far behind that its
data has been overwritten, report the dropped bytes. Silently skipping a stretch
of log turns "I saw no error message" into a wrong conclusion.

**Only whole lines are handed out.** A trailing half-line waits for the next
read. A line cut in half makes the AI match against a mutilated string, and it
looks like the firmware output is somehow malformed.

**The pump only advances while the host's event loop is alive.** A standard
stdio MCP server is one process with one loop that lives from start to finish,
so it drains continuously. If the host opens a fresh loop per call (`asyncio.run`
in the tests, for example), the pump is only alive for the duration of a call,
and between two calls the target-side up-buffer (1024 bytes, measured) can still
be overwritten. `server._pump_start()` re-checks on every call that it is bound
to the current loop, but it cannot run when there is no loop.

**A new cursor starts at the fresh mark, not at the beginning.** The RTT ring's
contents are not cleared by a reset, so what you read at connect time is often
leftovers from the previous firmware (observed: a timestamp jumping back from
01:12:58 to 00:00:25). `mark_fresh()` makes the first read after connecting see
only new material; the old material is still reachable via `peek()`.
"""

from __future__ import annotations

DEFAULT_CAPACITY = 256 * 1024

# When the tail keeps waiting for a newline that never comes, hand it over
# anyway past this much. Stops a firmware's last line without a '\n' (it died
# mid-printk, say) from being unreadable forever -- and that stretch is usually
# the single most important one.
FORCE_PARTIAL_AFTER = 8192


class LogRing:
    def __init__(self, capacity: int = DEFAULT_CAPACITY) -> None:
        self.capacity = capacity
        self._buf = bytearray()
        self._base = 0                    # absolute offset of _buf[0]
        self._fresh = 0                   # starting point for new cursors
        self.cursors: dict[str, int] = {}
        self.total_dropped = 0            # total dropped for lack of capacity

    # --- Write side (only the pump calls these) ---

    def append(self, data: bytes) -> None:
        if not data:
            return
        self._buf += data
        overflow = len(self._buf) - self.capacity
        if overflow > 0:
            del self._buf[:overflow]
            self._base += overflow
            self.total_dropped += overflow

    def mark_fresh(self) -> None:
        """Put the "new" dividing line at the current end and drag existing
        cursors up to it."""
        self._fresh = self.end
        for k in self.cursors:
            self.cursors[k] = self._fresh

    # --- Positions ---

    @property
    def end(self) -> int:
        return self._base + len(self._buf)

    @property
    def start(self) -> int:
        return self._base

    def pending(self, cursor: str) -> int:
        """Bytes this cursor has not read yet."""
        return max(0, self.end - self._pos(cursor))

    def _pos(self, cursor: str) -> int:
        return self.cursors.get(cursor, max(self._base, self._fresh))

    def _slice(self, start: int, stop: int) -> bytes:
        lo = max(0, start - self._base)
        hi = max(0, stop - self._base)
        return bytes(self._buf[lo:hi])

    # --- Read side ---

    def take(self, cursor: str = "default",
             max_bytes: int = 65536) -> tuple[bytes, int]:
        """Take everything after this cursor and advance it.

        Returns (data, dropped). dropped > 0 means this cursor fell too far
        behind and a stretch in the middle was already overwritten by newer
        data -- the caller must say so out loud.
        """
        pos = self._pos(cursor)
        dropped = 0
        if pos < self._base:
            dropped = self._base - pos
            pos = self._base

        data = self._slice(pos, min(self.end, pos + max_bytes))
        if data:
            nl = data.rfind(b"\n")
            if nl >= 0:
                data = data[:nl + 1]
            elif len(data) < FORCE_PARTIAL_AFTER:
                data = b""              # half a line, wait for the rest
        self.cursors[cursor] = pos + len(data)
        return data, dropped

    def peek(self, max_bytes: int = 65536) -> bytes:
        """Look at the most recent data without touching any cursor."""
        return self._slice(max(self._base, self.end - max_bytes), self.end)

    def sync(self, cursor: str = "default") -> int:
        """Jump the cursor straight to the end; returns how much was skipped."""
        skipped = self.pending(cursor)
        self.cursors[cursor] = self.end
        return skipped

    def stats(self) -> dict:
        return {
            "buffered_bytes": len(self._buf),
            "capacity": self.capacity,
            "total_dropped": self.total_dropped,
            # How far behind each cursor is, not its absolute position -- the
            # absolute position means nothing to the caller; the lag does.
            "cursors_behind": {k: self.end - v for k, v in self.cursors.items()},
        }
