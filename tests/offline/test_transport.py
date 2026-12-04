"""The MCP transport layer -- the path a real client actually takes.

**This file exists because of a bug (2026-08-27).** `@app.call_tool()` was once
attached to `_check_args` instead of `call_tool`; the consequence was that
`tools/list` worked perfectly while every single `tools/call` returned
`object NoneType can't be used in 'await' expression` (mcp awaiting the `None`
returned by a synchronous function) -- gating and `HANDLERS` were never reached
even once.

And all 434 tests were green at the time -- because every one of them called
`server.call_tool()` directly, **verifying the layer beneath the transport**.
So this file deliberately takes the long way round: through the handler that is
really registered in `app.request_handlers`, and finally through a real process
speaking JSON-RPC once.
"""

import json
import os
import pathlib
import shutil
import importlib.metadata
import subprocess
import threading
import sys

import mcp.types as types
import pytest

# The **specimen**, not the board under test: tests/offline must not need a
# board configured (§8.40). Importing ELF_PATH made the §8.28 end-to-end
# JSON-RPC test skip on any machine that has only a specimen -- which is
# the one test that proves a client can drive this server at all.
from support import SPECIMEN_ELF as ELF_PATH, run
from zephyr_ra_mcp import server


def _via_transport(name: str, args: dict):
    """Go through the CallToolRequest handler mcp really registered, not
    through server.call_tool()."""
    handler = server.app.request_handlers.get(types.CallToolRequest)
    assert handler is not None, "no handler registered for CallToolRequest"
    req = types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name=name, arguments=args))
    return run(handler(req)).root


@pytest.fixture
def at_stage0(monkeypatch):
    monkeypatch.setattr(server.SESSION, "stage", 0)
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})


# ---------- registration ----------

def test_both_request_handlers_are_registered():
    for req in (types.ListToolsRequest, types.CallToolRequest):
        assert req in server.app.request_handlers, req.__name__


def test_tools_call_really_reaches_HANDLERS(at_stage0):
    """With the decorator on the wrong function this comes back isError=True
    plus a TypeError about awaiting."""
    res = _via_transport("stage_status", {})
    assert res.isError is False, res.content[0].text
    d = json.loads(res.content[0].text)
    assert d["stage"] == 0
    assert "stage_status" in d["available_tools"]


# ---------- gating must hold over the transport too ----------

def test_gating_applies_over_the_transport(at_stage0):
    res = _via_transport("read_var", {"symbol": "SystemCoreClock"})
    d = json.loads(res.content[0].text)
    assert "is not available" in d["error"]
    assert d["hint"]


def test_list_tools_grows_as_stages_advance(monkeypatch):
    """Where D3 is actually implemented. mcp keeps a tool cache, and if
    list_tools is asked only once the client sees that first list forever --
    gating then effectively does not exist."""
    handler = server.app.request_handlers[types.ListToolsRequest]
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})
    monkeypatch.setattr(server.SESSION, "stage", 0)
    few = {t.name for t in run(handler(None)).root.tools}
    monkeypatch.setattr(server.SESSION, "stage", 6)
    many = {t.name for t in run(handler(None)).root.tools}
    assert few < many, "tools/list must really grow once the stage advances"
    assert "read_var" in many and "read_var" not in few


# ---------- argument checking must use our own messages ----------

def test_a_missing_required_argument_gets_our_message_not_jsonschemas(at_stage0):
    """By default mcp validates with jsonschema first, and its message reads
    `Input validation error: ...` -- no "what you can do next". So it is
    deliberately turned off (`validate_input=False`) and `_check_args` is the
    single gate."""
    res = _via_transport("connect", {"device": "TEST_DEVICE"})
    txt = res.content[0].text
    assert "Input validation error" not in txt
    d = json.loads(txt)
    assert "missing required argument" in d["error"] and "elf_path" in d["error"]
    assert "elf_path" in d["accepts"]


def test_extra_arguments_must_be_blocked_too(at_stage0):
    """jsonschema does not block extra arguments by default (no
    additionalProperties:false), and an extra argument is **silently dropped**
    -- measured, `read_sfr(register=...)` was exactly that."""
    res = _via_transport("stage_status", {"stage": 3})
    d = json.loads(res.content[0].text)
    assert "unrecognized argument" in d["error"]


# ---------- really open a process and speak to it once ----------

# A server that starts and then goes quiet is not hypothetical -- it is what a
# half-broken entry point looks like. `p.stdout.readline()` returns "" only
# when the child has **died**, so without a deadline that case hangs the whole
# suite instead of failing it. On CI a hang reads as "slow", not as "broken",
# which is the shape this project keeps getting caught by.
def _kill_after(proc, seconds: float):
    """Kill `proc` after `seconds`, so a blocked readline ends as a failure."""
    t = threading.Timer(seconds, proc.kill)
    t.daemon = True
    t.start()
    return t


@pytest.mark.slow
def test_stdio_end_to_end_handshake(tmp_path):
    """Nothing else touches the `main()` / `stdio_server()` layer."""
    if not ELF_PATH.exists():
        pytest.skip(f"{ELF_PATH} not found")

    env = dict(os.environ)
    env.update(ZEPHYR_RA_MOCK="1", ZEPHYR_RA_PROJECT=str(tmp_path),
               PYTHONIOENCODING="utf-8",
               # the src/ layer -- server.py lives under src/zephyr_ra_mcp/
               PYTHONPATH=str(pathlib.Path(server.__file__).parents[1]))
    p = subprocess.Popen(
        [sys.executable, "-u", "-m", "zephyr_ra_mcp.server"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, env=env, text=True, encoding="utf-8")
    watchdog = _kill_after(p, 30)

    def send(o):
        p.stdin.write(json.dumps(o) + "\n")
        p.stdin.flush()

    notes = []

    def recv(want):
        while True:
            line = p.stdout.readline()
            if not line:
                raise AssertionError(
                    ("the server started but never answered (killed after "
                     "30 s):\n" if not watchdog.is_alive() else
                     "the server exited without answering:\n")
                    + (p.stderr.read() or "")[-1500:])
            try:
                m = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "id" not in m:
                notes.append(m.get("method"))
                continue
            if m.get("id") == want:
                return m

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                         "clientInfo": {"name": "pytest", "version": "0"}}})
        r1 = recv(1)["result"]
        info = r1["serverInfo"]
        # Declaring listChanged=false gives the client every reason never to
        # ask tools/list a second time -- however correctly gating is computed,
        # the result never reaches it.
        assert r1["capabilities"]["tools"]["listChanged"] is True
        assert info["name"] == "zephyr-ra-mcp"
        # Without passing version to Server() this is the mcp SDK's own version
        # -- the client shows "zephyr-ra-mcp 1.29.0", which looks plausible and
        # is wrong.
        from zephyr_ra_mcp import __version__
        assert info["version"] == __version__
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        listed = {t["name"] for t in recv(2)["result"]["tools"]}
        assert "connect" in listed
        assert "read_var" not in listed, "read_var must not be visible at stage 0"

        send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
              "params": {"name": "connect",
                         "arguments": {"device": "TEST_DEVICE",
                                       "elf_path": str(ELF_PATH)}}})
        r3 = recv(3)["result"]
        assert r3.get("isError") is not True, r3
        assert "error" not in json.loads(r3["content"][0]["text"]), r3

        send({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
              "params": {"name": "stage_verify", "arguments": {"stage_id": 0}}})
        assert json.loads(recv(4)["result"]["content"][0]["text"])["passed"]

        # after stage 0 passes, asking again must really show more tools
        send({"jsonrpc": "2.0", "id": 5, "method": "tools/list", "params": {}})
        after = {t["name"] for t in recv(5)["result"]["tools"]}
        assert after > listed, f"{sorted(listed)} → {sorted(after)}"
        assert "build" in after
        # And something must tell the client to ask again -- the line above
        # only proves "asking again yields more"; without this one a real
        # client never asks again (measured: it does not).
        assert "notifications/tools/list_changed" in notes, notes
    finally:
        p.stdin.close()
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()


# ---------- a changed list must be announced (the step where D3 actually
# reaches the client) ----------

class _FakeSession:
    def __init__(self):
        self.sent = 0

    async def send_tool_list_changed(self):
        self.sent += 1


class _FakeCtx:
    def __init__(self, session):
        self.session = session


def test_no_notification_when_the_list_did_not_change(monkeypatch):
    """Notifying on every tool call would force the client to re-ask
    `tools/list` dozens of times -- the most expensive response in the whole
    project (25 schemas)."""
    sess = _FakeSession()
    monkeypatch.setattr(type(server.app), "request_context",
                        property(lambda self: _FakeCtx(sess)))
    monkeypatch.setattr(server.SESSION, "stage", 3)
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})
    before = server.stages.available_tools(3, {})
    run(server._announce_if_tools_changed(before))
    assert sess.sent == 0


def test_a_changed_list_is_announced(monkeypatch):
    sess = _FakeSession()
    monkeypatch.setattr(type(server.app), "request_context",
                        property(lambda self: _FakeCtx(sess)))
    before = server.stages.available_tools(0, {})
    monkeypatch.setattr(server.SESSION, "stage", 3)
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})
    run(server._announce_if_tools_changed(before))
    assert sess.sent == 1


def test_having_no_client_is_not_an_error(at_stage0):
    """A test calling call_tool() directly has no request context -- that is
    not an error, just nobody to notify. A LookupError escaping here would
    break every single tool call."""
    res = _via_transport("stage_status", {})
    assert res.isError is False, res.content[0].text


# ---------- the entry point the user actually launches ----------

def _console_script() -> pathlib.Path | None:
    """The `zephyr-ra-mcp` executable, if this interpreter has one installed."""
    scripts = pathlib.Path(sys.executable).parent
    for name in ("zephyr-ra-mcp.exe", "zephyr-ra-mcp"):
        p = scripts / name
        if p.exists():
            return p
        p = scripts / "Scripts" / name
        if p.exists():
            return p
    found = shutil.which("zephyr-ra-mcp")
    return pathlib.Path(found) if found else None


@pytest.mark.slow
def test_the_installed_console_script_starts(tmp_path):
    """§8.31's own lesson, still unguarded until now.

    `[project.scripts]` declares `zephyr-ra-mcp`, and that is what every MCP
    client puts in `command` -- `.mcp.json` in this repo included. But every
    test goes in through `sys.path` or `-m zephyr_ra_mcp.server`, including
    `test_stdio_end_to_end_handshake` above, which exists precisely because
    "the path the docs describe has never been walked" (§8.28). §8.31 records
    the same thing happening to the console script: `pip install -e .` had
    never been run, the entry point had never once existed, and the suite was
    green throughout because `tests/conftest.py` pushes `src/` onto the path
    itself.

    Recreate the venv and forget `pip install -e .` and it recurs, with the
    documented symptom being that the server simply does not appear in the
    client's list -- no error message, nothing pointing at the cause.

    **Skips when the package is not installed at all** -- working from a source
    tree is legitimate -- but **fails when it is installed and the script is
    missing or will not start**, which is the broken state and is otherwise
    invisible.
    """
    try:
        importlib.metadata.distribution("zephyr-ra-mcp")
    except importlib.metadata.PackageNotFoundError:
        pytest.skip("zephyr-ra-mcp is not installed in this interpreter; run "
                    "`pip install -e .` to exercise the entry point a client "
                    "actually launches")

    exe = _console_script()
    assert exe is not None, (
        "the distribution is installed but its console script is missing. "
        "This is what a client's `command` points at -- and a missing one "
        "shows up only as the server never appearing in the list. "
        f"Looked next to {sys.executable}.")

    env = dict(os.environ)
    env.update(ZEPHYR_RA_MOCK="1", ZEPHYR_RA_PROJECT=str(tmp_path),
               PYTHONIOENCODING="utf-8")
    env.pop("PYTHONPATH", None)      # the point is that it must work without it

    try:
        p = subprocess.Popen([str(exe)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=env, text=True, encoding="utf-8")
    except OSError as e:
        # A script that is present but not runnable (a truncated or wrong-arch
        # executable, a shim left behind by a half-finished install). Letting
        # the OSError through would report the errno and not the consequence,
        # and the consequence is the whole point: this is what the client
        # launches, and all it will show is the server missing from its list.
        raise AssertionError(
            f"{exe} exists but cannot be launched ({e}). A client's `command` "
            f"points here; when it fails this way the only symptom is the "
            f"server never appearing in the list.") from e
    watchdog = _kill_after(p, 30)
    try:
        p.stdin.write(json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                        "clientInfo": {"name": "pytest", "version": "0"}}}) + "\n")
        p.stdin.flush()
        while True:
            line = p.stdout.readline()
            if not line:
                hung = not watchdog.is_alive()
                raise AssertionError(
                    f"{exe.name} "
                    + ("started but never answered initialize (killed after "
                       "30 s)" if hung else
                       "exited without answering initialize")
                    + ":\n" + (p.stderr.read() or "")[-1500:])
            try:
                m = json.loads(line)
            except json.JSONDecodeError:
                continue
            if m.get("id") == 1:
                break
        info = m["result"]["serverInfo"]
        assert info["name"] == "zephyr-ra-mcp"
        from zephyr_ra_mcp import __version__
        assert info["version"] == __version__, (
            f"the installed script reports {info['version']} but the source "
            f"tree is {__version__} -- an editable install has come adrift")
    finally:
        watchdog.cancel()
        p.kill()
        p.wait(timeout=10)


def test_the_client_config_in_this_repo_parses_and_points_somewhere_real():
    r""" `.mcp.json` is tracked, is what a client reads, and nothing checked it.

    §8.31 records the failure mode: Windows paths in `.mcp.json` must use
    forward slashes, because backslash is an escape character in JSON. One
    `"C:\zephyr"` and the whole file fails to parse -- **and the symptom is
    only that the server never appears in the client's list**, with nothing
    pointing at the config.

    Two of the three checks here hold on any machine: it must parse, and no
    path may contain a backslash. The third -- that `command` exists on disk --
    is machine-specific, so it is only asserted when the file looks like it was
    written for this machine, and skipped rather than failed otherwise. A
    config committed from another host is a normal thing to find in a repo.
    """
    cfg = pathlib.Path(__file__).parents[2] / ".mcp.json"
    if not cfg.exists():
        pytest.skip(f"{cfg} not present")

    raw = cfg.read_text(encoding="utf-8")
    try:
        d = json.loads(raw)
    except json.JSONDecodeError as e:
        raise AssertionError(
            f"{cfg.name} is not valid JSON ({e}). A client reports this only "
            f"by not listing the server at all -- the usual cause is a Windows "
            f"path written with backslashes.") from e

    servers = d.get("mcpServers")
    assert servers, f"{cfg.name} declares no mcpServers"

    for name, spec in servers.items():
        cmd = spec.get("command")
        assert cmd, f"server {name!r} has no command; a client cannot launch it"
        paths = [cmd] + [v for v in (spec.get("env") or {}).values()
                         if isinstance(v, str) and (":" in v or "/" in v)]
        for p in paths:
            assert "\\" not in p, (
                f"server {name!r} has a backslash in {p!r}. It survives here "
                f"because JSON accepted the escape, but it is the documented "
                f"way to make this file unparseable (§8.31) -- use forward "
                f"slashes.")

        exe = pathlib.Path(cmd)
        if not exe.parent.exists():
            pytest.skip(f"{cfg.name} was written for another machine "
                        f"({exe.parent} does not exist here)")
        assert exe.exists(), (
            f"server {name!r} points at {exe}, which is not there. This is "
            f"exactly what a client would try to launch, and its only symptom "
            f"is the server missing from the list.")
