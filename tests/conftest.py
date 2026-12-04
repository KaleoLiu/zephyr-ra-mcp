"""Shared test configuration.

Two layers:

- `tests/offline/` needs no board, only a build product (ELF / build directory).
  Nearly all of the `logring` / `unwind` / `building` / `decode_fault` logic is
  covered at this layer.
- `tests/hw/` needs a board attached; skipped by default, runs only with
  `ZEPHYR_RA_HW=1`.

Paths are always overridable by environment variable, never hardcoded into the
tests -- this repo may run on a different machine later. When something is
missing, skip and say why; don't let it look like a failure.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from support import (HW_ENABLED, SPECIMEN_BUILD_DIR,  # noqa: E402
                     SPECIMEN_ELF, _because, needs_default_specimen)


def pytest_configure(config):
    config.addinivalue_line("markers", "hw: needs a board attached to run")
    config.addinivalue_line("markers", "slow: builds or flashes -- tens of seconds at minimum")


def pytest_collection_modifyitems(config, items):
    if HW_ENABLED:
        return
    skip = pytest.mark.skip(reason="needs hardware; set ZEPHYR_RA_HW=1 to run")
    for item in items:
        if "hw" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def elf():
    """The DWARF specimen -- deliberately not the board under test."""
    from zephyr_ra_mcp.elf import ElfInfo
    if not SPECIMEN_ELF.exists():
        pytest.skip(f"{SPECIMEN_ELF} not found; point ZEPHYR_RA_SPECIMEN_ELF "
                    f"at a zephyr.elf built with debug info, or fill in "
                    f"specimen.elf in tests/local_config.json." + _because())
    return ElfInfo(SPECIMEN_ELF)


@pytest.fixture
def elf_file():
    """The specimen ELF as a path, for tests that hand it to a handler.

    Separate from the `elf` fixture because these do not want it parsed --
    they want the path a real `connect` call would be given. **Not found means
    skip**, the same rule as everywhere else here: a missing specimen is a
    fact about this machine, and letting it fail would make an unconfigured
    checkout look like a broken one.
    """
    if not SPECIMEN_ELF.exists():
        pytest.skip(f"{SPECIMEN_ELF} not found; point ZEPHYR_RA_SPECIMEN_ELF "
                    f"at a zephyr.elf, or fill in specimen.elf in "
                    f"tests/local_config.json." + _because())
    return SPECIMEN_ELF


@pytest.fixture(scope="session")
def dts_nodes():
    from zephyr_ra_mcp import building
    needs_default_specimen("these devicetree expectations")
    p = SPECIMEN_BUILD_DIR / "zephyr" / "zephyr.dts"
    if not p.exists():
        pytest.skip(f"{p} not found; set ZEPHYR_RA_SPECIMEN_BUILD_DIR, or "
                    f"fill in specimen.build_dir in "
                    f"tests/local_config.json." + _because())
    return building.parse_dts(p)
