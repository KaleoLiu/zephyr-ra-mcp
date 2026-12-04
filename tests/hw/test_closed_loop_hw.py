"""On-hardware acceptance of the closed-loop demo: three consecutive rounds of
build -> flash -> observe -> modify.

All the logic lives in `tests/demo_closed_loop.py`; this file only runs it and
asserts -- the same code can also be run on its own to produce a readable
round-by-round record (see the top of that file).

**Off by default; needs `ZEPHYR_RA_DEMO=1`.** Not because it is slow: it
rewrites the app's source and flashes four times, and once build_id moves the
unwind fixtures in `tests/fixtures/` that are bound to build_id go stale --
and the symptom of stale is that the offline tests **skip silently**, not
fail. Re-run `tests/record_fixtures.py` afterwards as needed (the demo
reminds you itself).
"""

import os

import pytest

pytestmark = [pytest.mark.hw, pytest.mark.slow]

DEMO_ENABLED = os.environ.get("ZEPHYR_RA_DEMO") == "1"
ROUNDS = int(os.environ.get("ZEPHYR_RA_DEMO_ROUNDS", "3"))


@pytest.mark.skipif(
    not DEMO_ENABLED,
    reason="rewrites the app source and flashes four times; once build_id moves, "
           "tests/fixtures/ goes stale (the symptom is offline tests skipping "
           "silently). To run it, set ZEPHYR_RA_DEMO=1.")
def test_three_consecutive_rounds_with_no_manual_steps(capsys):
    import demo_closed_loop as demo

    # the round-by-round record has to be visible -- that is the point of the demo
    with capsys.disabled():
        out = demo.run_rounds(ROUNDS)

    assert len(out["rounds"]) == ROUNDS
    seeds = [r["seed"] for r in out["rounds"]]
    assert len(set(seeds)) == ROUNDS, \
        f"every round's seed should differ, or some rounds did not really " \
        f"rebuild: {seeds}"
    for r in out["rounds"]:
        assert r["checksum"] == demo.checksum(r["seed"])
        assert f"seed={r['seed']}" in r["log_line"]
