"""Bring-up stage machine.

Design decision D3: the stage order is enforced by *tool availability*, not by
wording in a prompt. An AI cannot skip a tool it cannot see.

Each stage should have as close to a single failure cause as possible -- that
is what lets the debug loop converge.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Stage:
    id: int
    key: str
    title: str
    verify: str          # what to do to verify this stage (shown to the AI)
    pass_condition: str  # what counts as passing
    unlocks: list[str] = field(default_factory=list)


STAGES: list[Stage] = [
    Stage(0, "probe", "probe connection",
          "Connect to the J-Link and read CPUID",
          "CPUID matches the expected core",
          ["connect", "disconnect", "status", "read_core_regs", "reset"]),

    Stage(1, "flash", "build and flash",
          "build and flash blinky",
          "flash succeeded and PC after halt lands in a sane range",
          ["build", "flash", "read_devicetree", "read_kconfig"]),

    Stage(2, "clock", "clocks",
          "Read the SystemCoreClock variable",
          "the value matches what devicetree configures",
          ["read_var", "read_mem", "list_threads"]),

    Stage(3, "log", "log channel",
          "Start RTT and read the boot banner",
          "'*** Booting Zephyr' seen",
          ["read_log"]),

    Stage(4, "shell", "interactive shell",
          "Send `kernel version` through the RTT down buffer",
          "a non-empty response comes back",
          ["send_shell"]),

    Stage(5, "gpio", "GPIO",
          "Confirm blinky really moves the port register",
          "consecutive samples show a toggle",
          ["read_sfr", "write_sfr", "list_sfr"]),

    Stage(6, "bus", "buses",
          "Scan I2C / SPI",
          "at least one device answers",
          ["halt", "resume", "step", "decode_fault", "backtrace"]),

    Stage(7, "device", "external device",
          "Read an identity register (WHO_AM_I and friends)",
          "the value matches the datasheet",
          ["bp_set", "bp_clear", "bp_list", "wp_set", "write_var", "write_mem"]),

    Stage(8, "app", "application logic",
          "user-defined",
          "user-defined",
          []),
]

BY_ID = {s.id: s for s in STAGES}
BY_KEY = {s.key: s for s in STAGES}

# Tools available at every stage
ALWAYS_AVAILABLE = [
    "stage_status", "stage_verify", "stage_override", "status",
]


def available_tools(stage: int, overrides: dict[str, str] | None = None) -> set[str]:
    """Return the set of tool names visible at the current stage.

    Everything unlocked by stages <= stage, plus whatever a manual override
    has unlocked.
    """
    tools = set(ALWAYS_AVAILABLE)
    for s in STAGES:
        if s.id <= stage:
            tools.update(s.unlocks)
    for key in (overrides or {}):
        s = BY_KEY.get(key)
        if s:
            tools.update(s.unlocks)
    return tools


def next_stage(stage: int) -> Stage | None:
    return BY_ID.get(stage + 1)


def describe(stage: int) -> dict:
    cur = BY_ID.get(stage)
    nxt = next_stage(stage)
    return {
        "current": {"id": cur.id, "key": cur.key, "title": cur.title} if cur else None,
        "next": ({"id": nxt.id, "key": nxt.key, "title": nxt.title,
                  "verify": nxt.verify, "pass_condition": nxt.pass_condition}
                 if nxt else None),
    }
