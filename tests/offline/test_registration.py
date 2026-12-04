"""Tool registration and gating (D3).

CLAUDE.md records that "adding a tool means editing three places, and missing
any one of them leaves the tool either permanently invisible or blowing up".
A rule kept in a human head gets missed sooner or later -- here it becomes a
test that fails instead.
"""

import json

import pytest

from support import run
from zephyr_ra_mcp import server, stages


ALL = server.ALL_TOOLS


def _text(res):
    return json.loads(res[0].text)


# ---------- the three places must agree ----------

@pytest.mark.parametrize("name", sorted(ALL))
def test_every_tool_has_a_handler(name):
    assert name in server.HANDLERS


@pytest.mark.parametrize("name", sorted(ALL))
def test_every_tool_is_attached_to_some_stage(name):
    """Unattached, gating filters it out forever -- the tool may as well not exist."""
    assert (name in stages.ALWAYS_AVAILABLE
            or any(name in s.unlocks for s in stages.STAGES))


def test_there_are_no_leftover_handlers():
    assert set(server.HANDLERS) - set(ALL) == set()


def test_stage_unlock_lists_name_no_nonexistent_tool():
    declared = {t for s in stages.STAGES for t in s.unlocks}
    declared |= set(stages.ALWAYS_AVAILABLE)
    assert declared - set(ALL) == set()


@pytest.mark.parametrize("name", sorted(ALL))
def test_every_tool_has_a_description_and_a_valid_schema(name):
    """No length rule on descriptions -- `step: single-step.` ought to be short.

    What actually breaks things is a required field missing from properties:
    the client generates its call from the schema, so without the definition
    it cannot send the right argument -- and the error then surfaces inside the
    handler looking like some other problem.
    """
    t = ALL[name]
    assert t.description
    assert t.inputSchema["type"] == "object"
    for req in t.inputSchema.get("required", []):
        assert req in t.inputSchema["properties"], \
            f"required field of {name} is not defined"


# ---------- gating ----------

def test_stage_0_sees_only_the_most_basic_tools():
    tools = stages.available_tools(0)
    assert tools == set(stages.ALWAYS_AVAILABLE) | set(stages.STAGES[0].unlocks)
    assert "read_var" not in tools
    assert "bp_set" not in tools


def test_tool_count_increases_monotonically_with_stage():
    counts = [len(stages.available_tools(i)) for i in range(len(stages.STAGES))]
    assert counts == sorted(counts)
    assert counts[0] < counts[-1]


def test_the_flow_layer_is_present_at_every_stage():
    for i in range(len(stages.STAGES)):
        assert set(stages.ALWAYS_AVAILABLE) <= stages.available_tools(i)


def test_a_gated_tool_must_say_what_to_do_about_it(monkeypatch):
    monkeypatch.setattr(server.SESSION, "stage", 0)
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})
    d = _text(run(server.call_tool("read_var", {"symbol": "x"})))
    assert "error" in d
    assert "read_var" in d["error"]
    assert d["hint"]                      # there must always be a next step
    assert d["current_stage"]["next"]     # and it must name the next stage


def test_override_can_let_a_tool_through_manually(monkeypatch):
    monkeypatch.setattr(server.SESSION, "stage", 0)
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})
    assert "bp_set" not in stages.available_tools(0, {})
    assert "bp_set" in stages.available_tools(0, {"device": "let through manually"})


def test_list_tools_agrees_with_gating(monkeypatch):
    for stage in range(len(stages.STAGES)):
        monkeypatch.setattr(server.SESSION, "stage", stage)
        monkeypatch.setattr(server.SESSION, "stage_overrides", {})
        listed = {t.name for t in run(server.list_tools())}
        assert listed == stages.available_tools(stage, {})


# ---------- error-handling conventions ----------

def test_err_always_carries_a_next_step():
    d = _text(server.err("it broke", hint="try this"))
    assert d["error"] == "it broke"
    assert d["hint"]


def test_every_probe_needing_tool_gives_guidance_when_not_connected(monkeypatch):
    monkeypatch.setattr(server, "PROBE", None)
    monkeypatch.setattr(server.SESSION, "stage", 8)
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})
    # Give every tool its own valid arguments. Feeding the union of all
    # arguments -- as this once did -- now trips the argument check first, so
    # what gets tested is a bad-argument error, not the "not connected" guidance.
    needs_probe = {
        "read_log": {},
        "read_var": {"symbol": "x"},
        "read_mem": {"addr": 0, "length": 4},
        "halt": {},
        "resume": {},
        "step": {},
        "read_core_regs": {},
        "decode_fault": {},
        "backtrace": {},
    }
    for name, args in needs_probe.items():
        d = _text(run(server.call_tool(name, args)))
        assert "error" in d, f"{name} somehow succeeded while not connected"
        assert "connect" in d["error"], \
            f"{name} did not tell the caller to connect first"


def test_a_misspelled_argument_name_is_said_outright(monkeypatch):
    """`read_sfr(register=...)` really happened: it came back as
    "Unexpected error: KeyError: 'name'", pointing the caller at whether the SVD
    has that register (it does) -- while the real problem is that the argument
    is called name.
    """
    monkeypatch.setattr(server.SESSION, "stage", 8)
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})
    d = _text(run(server.call_tool("read_sfr", {"register": "WDT.WDTSR"})))
    assert "error" in d
    assert "KeyError" not in d["error"], "turned back into an unexpected error"
    assert "register" in d["error"], \
        "did not say which argument is unrecognized"
    assert "name" in d["error"], "did not say which required argument is missing"
    assert "name" in d["accepts"]


def test_a_missing_required_argument_does_not_become_an_unexpected_error(monkeypatch):
    monkeypatch.setattr(server.SESSION, "stage", 8)
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})
    d = _text(run(server.call_tool("read_var", {})))
    assert "error" in d
    assert "KeyError" not in d["error"]
    assert "symbol" in d["error"]


def test_an_underscore_prefixed_internal_argument_is_not_treated_as_unknown(monkeypatch):
    """`_hypothesis` is an internal name kept for compatibility, deliberately
    absent from the schema."""
    monkeypatch.setattr(server, "PROBE", None)
    monkeypatch.setattr(server.SESSION, "stage", 8)
    monkeypatch.setattr(server.SESSION, "stage_overrides", {})
    d = _text(run(server.call_tool("read_var",
                                   {"symbol": "x", "_hypothesis": "h"})))
    assert "unrecognized argument" not in d.get("error", "")


def test_every_tools_required_arguments_are_in_properties():
    """A name listed in required but absent from properties makes a tool that
    can never be called successfully."""
    for name, tool in server.ALL_TOOLS.items():
        props = set((tool.inputSchema or {}).get("properties") or {})
        req = set((tool.inputSchema or {}).get("required") or [])
        assert req <= props, \
            f"required {req - props} of {name} is not in properties"


def test_an_unexpected_exception_is_wrapped_into_a_clean_error(monkeypatch):
    def boom(a):
        raise RuntimeError("internal explosion")
    monkeypatch.setitem(server.HANDLERS, "status", boom)
    monkeypatch.setattr(server.SESSION, "stage", 0)
    d = _text(run(server.call_tool("status", {})))
    assert "Unexpected error" in d["error"]
    assert "RuntimeError" in d["error"]


# ---------- behaviour annotations ----------
#
# `destructiveHint` and `openWorldHint` both default to **true** in the spec, so
# before these existed a client that reads annotations had to treat `status` and
# `read_log` as destructive, and had nothing marking `flash` or `write_var` as
# the ones worth a confirmation. §8.22 measured that picking the wrong probe
# writes the other board, and §8.44's `errno` case wrote the reset vector to 0.

def test_every_tool_declares_annotations():
    for name, tool in server.ALL_TOOLS.items():
        assert tool.annotations is not None, f"{name} has no annotations"
        assert tool.annotations.readOnlyHint is not None, name
        assert tool.annotations.destructiveHint is not None, name


def test_every_tool_is_classified_exactly_once():
    """A new tool must not inherit a default nobody chose.

    The point of the table is that the partition is auditable in one place;
    that only holds if adding a tool without classifying it fails here rather
    than silently landing in "mutating, reversible".
    """
    names = set(server.ALL_TOOLS)
    unknown_ro = server.READ_ONLY_TOOLS - names
    unknown_de = server.DESTRUCTIVE_TOOLS - names
    assert not unknown_ro, f"READ_ONLY_TOOLS names tools that do not exist: {unknown_ro}"
    assert not unknown_de, f"DESTRUCTIVE_TOOLS names tools that do not exist: {unknown_de}"
    both = server.READ_ONLY_TOOLS & server.DESTRUCTIVE_TOOLS
    assert not both, f"a tool cannot be both read-only and destructive: {both}"

    unclassified = names - server.READ_ONLY_TOOLS - server.DESTRUCTIVE_TOOLS
    # The remainder is the deliberate third bucket: changes something, but the
    # change is undone by another tool in this set. Keep it listed so that
    # adding a tool has to be a decision.
    assert unclassified == {
        "bp_set", "bp_clear", "wp_set",      # cleared by bp_clear
        "resume", "step",                    # execution state; halt is the pair
        "stage_verify", "stage_override",    # session bookkeeping, not the board
    }, (f"unclassified tools changed: {sorted(unclassified)}. Add the new tool to "
        "READ_ONLY_TOOLS or DESTRUCTIVE_TOOLS, or to this list if it really is "
        "mutating-but-reversible.")


def test_a_tool_that_writes_the_target_is_never_marked_read_only():
    """The failure that matters: a host skipping confirmation on a write.

    Checked against the handler source rather than the table, so the two have
    to agree -- the table saying `write_sfr` is read-only would otherwise be a
    self-consistent lie.
    """
    import inspect
    for name in server.READ_ONLY_TOOLS:
        src = inspect.getsource(server.HANDLERS[name])
        for writer in ("p.write_mem(", "PROBE.write_mem(", "SVD.write(",
                       ".write_u32(", "write_var("):
            assert writer not in src, \
                f"{name} is marked readOnlyHint but its handler calls {writer}"
