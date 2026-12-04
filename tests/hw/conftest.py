"""Hardware tests: one connection, shared by the whole session.

Connecting per test would cost 10 seconds × N just to load the SVD. And
server.py's state is global (SESSION / PROBE / ELF) -- there can only ever
be one connection anyway.

The price is that tests share the board's state, so a test that needs a
clean starting point has to `reset_and_climb` itself -- never assume what
the previous test left behind.
"""

import json

import pytest

from support import DEVICE, ELF_PATH, PROBE_SERIAL, SVD_PATH, run


def do_connect() -> dict:
    from zephyr_ra_mcp import server
    args = {"device": DEVICE, "elf_path": str(ELF_PATH)}
    if SVD_PATH.exists():
        args["svd_path"] = str(SVD_PATH)
    if PROBE_SERIAL:
        args["probe_serial"] = int(PROBE_SERIAL)
    return json.loads(run(server.call_tool("connect", args))[0].text)


@pytest.fixture(scope="session", autouse=True)
def hw_connect():
    from zephyr_ra_mcp import server
    if not DEVICE:
        # An unset device is empty string, and `connect(device="")` fails
        # inside the J-Link DLL -- so the whole hw suite would skip with
        # "cannot reach the hardware: <DLL error>", which sends the reader off
        # checking the cable and the probe when the only thing missing is one
        # line of configuration. The paths already skip by naming what is
        # unset; the device has to do the same.
        pytest.skip("no J-Link device name configured; set "
                    "ZEPHYR_RA_TEST_DEVICE, or fill in `test.device` in "
                    "tests/local_config.json (copy local_config.example.json)")
    if not ELF_PATH.exists():
        pytest.skip(f"{ELF_PATH} not found")
    d = do_connect()
    if "error" in d:
        pytest.skip(f"cannot reach the hardware: {d['error']}")
    yield d
    run(server.call_tool("disconnect", {}))


@pytest.fixture
def restores_link():
    """For tests that deliberately break the connection.

    The session has exactly one connection. Break it without restoring it and
    **every test after this one fails, with failure messages that never once
    mention the real cause**. A destructive test has to clean up after itself.
    """
    yield
    from zephyr_ra_mcp import server
    run(server.call_tool("disconnect", {}))
    d = do_connect()
    assert "error" not in d, f"could not restore the connection after the test: {d}"
