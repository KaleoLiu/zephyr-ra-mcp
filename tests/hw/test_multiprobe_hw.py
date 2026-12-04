"""With several probes attached, `connect` must refuse rather than pick one.

The wrong one connects just as well and reads CPUID just as well -- and from
then on every value read comes from another board, with no symptom whatsoever
(PROJECT_PLAN, "no serial given is a dice roll").

**This group needs two or more J-Links attached at the same time**; with only
one it skips and says why. Verified with two on-board debuggers
attached at once, each reporting a different product string.
"""

import pytest

from support import DEVICE, PROBE_SERIAL, run


def _emulators():
    pylink = pytest.importorskip("pylink")
    try:
        return pylink.JLink().connected_emulators()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"enumerating J-Links failed: {e}")


@pytest.fixture(scope="module")
def two_or_more_probes():
    found = _emulators()
    if len(found) < 2:
        pytest.skip(
            f"only {len(found)} J-Link detected. This group needs two or more "
            "attached at the same time (any model, including a board's "
            "on-board J-Link).")
    return found


def test_no_serial_given_is_refused_and_every_probe_is_listed(two_or_more_probes):
    from zephyr_ra_mcp.probe import JLinkProbe, ProbeError

    # deliberately not going through the hw_connect fixture: the path under
    # test is exactly the one with no serial.
    with pytest.raises(ProbeError) as ei:
        JLinkProbe().connect(DEVICE)

    msg = str(ei.value)
    assert str(len(two_or_more_probes)) in msg, msg
    for e in two_or_more_probes:
        # the serials have to be listed, or the caller does not know what to
        # put in probe_serial
        assert str(e.SerialNumber) in msg, msg
    assert "probe_serial" in msg, msg


def test_a_given_serial_connects_to_the_right_probe(two_or_more_probes, restores_link):
    from zephyr_ra_mcp import server
    from zephyr_ra_mcp.probe import JLinkProbe

    if not PROBE_SERIAL:
        pytest.skip("with several attached, say which one via ZEPHYR_RA_TEST_PROBE")

    # A J-Link is exclusive, and the session's connection is holding the same
    # one. Let it go first; restores_link puts it back afterwards.
    run(server.call_tool("disconnect", {}))

    p = JLinkProbe()
    try:
        r = p.connect(DEVICE, serial=int(PROBE_SERIAL))
        # the reported serial must be the one we asked for -- the only reason
        # this field exists is to make "the probe changed and nobody noticed"
        # visible, and reporting the wrong one switches that off.
        assert str(r["probe_serial"]) == str(PROBE_SERIAL), r
        assert r["cpuid"].startswith("0x"), r
    finally:
        p.disconnect()
