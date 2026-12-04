"""LogRing: a non-consuming broadcast log (D7).

The only reason this layer exists is "two consumers do not steal data from each
other", so that is the first thing tested.
"""

from zephyr_ra_mcp.logring import LogRing


def test_two_cursors_do_not_steal_data_from_each_other():
    """The behaviour before this change: whoever read first took it away, the
    other side never saw it, and nothing reported an error."""
    r = LogRing()
    r.mark_fresh()
    r.append(b"a\nb\n")
    a, _ = r.take("watcher")
    b, _ = r.take("ondemand")
    assert a == b == b"a\nb\n"


def test_peek_does_not_advance_the_cursor():
    r = LogRing()
    r.mark_fresh()
    r.append(b"x\n")
    assert r.peek(100) == b"x\n"
    assert r.peek(100) == b"x\n"          # same however many times you look
    assert r.take("c")[0] == b"x\n"       # the cursor is still where it was


def test_only_complete_lines_are_handed_out():
    r = LogRing()
    r.mark_fresh()
    r.append(b"complete\nhalf a line not yet ")
    assert r.take("c")[0] == b"complete\n"
    r.append(b"arrived\n")
    assert r.take("c")[0] == b"half a line not yet arrived\n"


def test_a_long_wait_for_a_newline_still_hands_it_over():
    """When the firmware hangs in the middle of a printk, that half line is
    very often the most important one."""
    from zephyr_ra_mcp.logring import FORCE_PARTIAL_AFTER
    r = LogRing()
    r.mark_fresh()
    r.append(b"Z" * (FORCE_PARTIAL_AFTER + 10))
    data, _ = r.take("c", max_bytes=FORCE_PARTIAL_AFTER + 100)
    assert len(data) > 0
    assert b"\n" not in data


def test_a_cursor_overrun_by_newer_data_must_report_dropped():
    """Silently skipping a stretch of log turns "I saw no error messages" into
    a wrong conclusion."""
    r = LogRing(capacity=32)
    r.mark_fresh()
    r.append(b"A" * 10 + b"\n")
    r.take("slow")                         # put the cursor in place first
    r.append(b"B" * 60 + b"\n")            # a flood rolls right over it
    _, dropped = r.take("slow")
    assert dropped > 0
    assert r.total_dropped > 0


def test_a_brand_new_cursor_is_not_behind():
    """A cursor that never read anything has no "behind" to speak of, and must
    not report dropped."""
    r = LogRing(capacity=32)
    r.mark_fresh()
    r.append(b"A" * 60 + b"\n")            # already overflowed
    _, dropped = r.take("brand_new")
    assert dropped == 0


def test_mark_fresh_shows_new_cursors_only_the_new_data():
    """The RTT ring is not cleared by a reset -- at connect time you very often
    read leftovers from the previous firmware."""
    r = LogRing()
    r.append(b"old firmware\n")
    r.mark_fresh()
    r.append(b"the new one\n")
    assert r.take("c")[0] == b"the new one\n"
    assert "old firmware" in r.peek(1000).decode()   # but it was not thrown away


def test_sync_jumps_to_the_end_and_reports_how_much_it_skipped():
    r = LogRing()
    r.mark_fresh()
    r.append(b"1\n2\n3\n")
    skipped = r.sync("c")
    assert skipped == 6
    assert r.take("c")[0] == b""


def test_stats_cursors_are_how_far_behind_not_where():
    r = LogRing()
    r.mark_fresh()
    r.append(b"abc\n")
    r.take("done")
    r.cursors["behind"] = r.start
    st = r.stats()
    assert st["cursors_behind"]["done"] == 0
    assert st["cursors_behind"]["behind"] == 4
