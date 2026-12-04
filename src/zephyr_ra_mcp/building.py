"""Phase F: build / flash / devicetree.

Closes the last leg of "edit the code -> build -> flash -> observe".

This layer has two invariants. Violating either one raises nothing -- it just
silently hands back wrong data:

1. **Once a build succeeds, the firmware on the board is stale.** The ELF
   changed and the flash did not, so from then on every read_var takes a new
   symbol address into the old memory layout. A build must therefore
   invalidate the flash stage (`server.h_build` does that).

2. **west flash needs the probe, and the MCP server is holding it
   exclusively.** While pylink has the J-Link open, west flash cannot get the
   device. So flash has to disconnect first (`server.h_flash` does that) --
   do not count on the J-Link DLL to sort it out on its own.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import sys
from pathlib import Path


class BuildError(Exception):
    """Build-layer error. The message must always carry "what to do next"."""


# Tools the build needs that are not necessarily present in the MCP server's
# environment. When the server is launched by something like Claude Desktop,
# the PATH it inherits is not the user's terminal PATH -- so cmake is
# installed yet cannot be found, and the error message comes from CMake
# itself and is unreadable.
REQUIRED_TOOLS = ("cmake", "ninja", "dtc", "gperf")

# Where winget installs them by default. If PATH does not have them, look in
# these places once more; only if that also fails is it really not installed.
_EXTRA_PATH_GLOBS = (
    r"C:\Program Files\CMake\bin",
    r"%LOCALAPPDATA%\Microsoft\WinGet\Packages\Ninja-build.Ninja_*",
    r"%LOCALAPPDATA%\Microsoft\WinGet\Packages\oss-winget.dtc_*\usr\bin",
    r"%LOCALAPPDATA%\Microsoft\WinGet\Packages\oss-winget.gperf_*",
)


def build_env() -> dict[str, str]:
    """Return the environment with PATH patched up."""
    env = dict(os.environ)
    parts = env.get("PATH", "").split(os.pathsep)
    for pat in _EXTRA_PATH_GLOBS:
        expanded = os.path.expandvars(pat)
        if "*" not in expanded:
            if Path(expanded).is_dir() and expanded not in parts:
                parts.append(expanded)
            continue
        head, _, tail_ = expanded.partition("*")
        base, stem = Path(head).parent, Path(head).name
        if not base.exists():
            continue
        suffix = tail_.split("*")[-1]
        for d in base.glob(f"{stem}*"):
            cand = Path(str(d) + suffix) if suffix else d
            if cand.is_dir() and str(cand) not in parts:
                parts.append(str(cand))
    env["PATH"] = os.pathsep.join(parts)
    return env


def missing_tools(env: dict[str, str]) -> list[str]:
    path = env.get("PATH")
    return [t for t in REQUIRED_TOOLS if shutil.which(t, path=path) is None]


def west_topdir(*starts: Path | str | None) -> Path | None:
    """Find the west workspace (the directory holding .west/), trying several starts in order.

    Searching upward from app_path alone will not do: a freestanding
    application sitting outside the workspace is a perfectly normal layout
    (this project's app is under Documents\\, the workspace is C:\\zephyr),
    and that search is guaranteed to miss. build_dir and ZEPHYR_BASE are the
    reliable clues.
    """
    cands: list[Path] = []
    for s in starts:
        if s:
            cands.append(Path(s).resolve())
    base = os.environ.get("ZEPHYR_BASE")
    if base:
        cands.append(Path(base).resolve())
    cands.append(Path.cwd())

    for start in cands:
        for d in [start, *start.parents]:
            if (d / ".west").is_dir():
                return d
    return None


async def run_west(args: list[str], cwd: Path, timeout: float) -> tuple[int, str]:
    """Run west; return (returncode, the merged output).

    Uses `python -m west` rather than west.exe: west runs on whichever
    interpreter the MCP server runs on, so another west on PATH cannot point
    us at a different workspace.
    """
    env = build_env()
    miss = missing_tools(env)
    if miss:
        raise BuildError(
            f"Missing build tools: {', '.join(miss)}. They are not on the PATH "
            f"the MCP server inherited (when the server is launched by something "
            f"like Claude Desktop, that PATH is often not the terminal's). "
            f"Install them, or add their directories to PATH via the env block "
            f"in the MCP config."
        )
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "west", *args,
        cwd=str(cwd), env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise BuildError(
            f"west {' '.join(args)} did not finish within {timeout:.0f} s and was "
            f"killed. A first build or a pristine build is slow by nature -- raise "
            f"the timeout and try again. If it hangs every time, run the same line "
            f"by hand in a terminal to see which step it stops at."
        )
    return proc.returncode or 0, out.decode("utf-8", errors="replace")


# --- output extraction ----------------------------------------------
#
# Build output easily runs to hundreds of lines; handing the whole thing back
# just burns tokens. What is actually useful is the error lines and the memory
# footprint -- the rest is noise.

_ERR_PARTS = (
    r": (?:fatal )?error:",
    r"^Error:",
    r"CMake Error",
    r"undefined reference",
    r"overflowed by",
    r"overflowed$",
    r"No such file or directory",
    r"error: ld returned",
)
_ERR_RE = re.compile("|".join(_ERR_PARTS), re.M)

_FOOTPRINT_RE = re.compile(
    r"^\s*(\w+):\s+([\d,]+) B\s+([\d,]+ \w+)\s+([\d.]+%)", re.M)


def extract_errors(out: str, limit: int = 25) -> list[str]:
    """Pull out the error lines. gcc's notes trail the error line, so take the next line along as context."""
    lines = out.splitlines()
    hits: list[str] = []
    seen: set[int] = set()
    for i, line in enumerate(lines):
        if not _ERR_RE.search(line):
            continue
        for j in range(i, min(i + 2, len(lines))):
            s = lines[j].strip()
            if s and j not in seen:
                seen.add(j)
                hits.append(s)
        if len(hits) >= limit:
            hits.append(f"... (more follow; the full output is {len(lines)} lines)")
            break
    return hits


def extract_footprint(out: str) -> dict[str, dict[str, str]]:
    """Grab the Memory region table Zephyr prints at the end."""
    return {m.group(1): {"used": f"{m.group(2)} B", "size": m.group(3),
                         "pct": m.group(4)}
            for m in _FOOTPRINT_RE.finditer(out)}


def tail(out: str, n: int = 20) -> list[str]:
    return [ln.strip() for ln in out.splitlines()[-n:] if ln.strip()]


# --- devicetree -----------------------------------------------------
#
# We do not write a full DTS parser of our own. The zephyr.dts the build
# produces is already expanded, and every node is preceded by a
# `/* node '<path>' defined in <file>:<line> */` comment -- reuse that path,
# which skips the part where stitching paths together goes wrong, and hands
# us the origin for free. The origin answers a question people really ask:
# "which overlay set this status, exactly?"

_NODE_RE = re.compile(r"/\*\s*node '([^']+)' defined in (.+?)\s*\*/")
_INLINE_RE = re.compile(r"/\*.*?\*/")
_PROP_RE = re.compile(r"^([\w,.+#?-]+)\s*(?:=\s*(.*?))?\s*;$")


def dts_inputs(build_dir: Path) -> tuple[list[dict], str | None]:
    """Every input file of `zephyr.dts`, read from CMake's depfile.

    Returns `(items, unavailable_reason)`: `items` is the shape
    `source_freshness` accepts; when it cannot be obtained `items` is empty
    and `unavailable_reason` says why.

    **Do not go back to deriving this from each node's `defined_in`.** That
    route has two holes, and both of them make the verdict return an
    overconfident `fresh`:

    1. `defined_in` records the file where the node was **first declared**,
       not the overlay that changed it afterwards. The most typical usage of
       all, `&sci0 { status = "okay"; };`, never shows up in any node's
       `defined_in` -- so "edited the overlay, forgot to build", the single
       reason this check exists, is exactly the case it cannot catch.
    2. Feed it only the nodes that matched and the same `zephyr.dts` gives
       different answers depending on the query (measured: no node_path
       returns `fresh`, querying `cdc_acm_uart0` returns `stale`).

    The depfile is the complete input list the build system recorded itself
    (board dts, every dtsi, dt-bindings headers and overlays), absolute
    paths, with neither hole.
    """
    dep = build_dir / "zephyr" / "zephyr.dts.d"
    if not dep.exists():
        return [], (f"Cannot find {dep} (the devicetree dependency list). It is "
                    "a build artifact, so build successfully once first; without "
                    "it there is no way to tell whether zephyr.dts is older than "
                    "its source files.")
    try:
        text = dep.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return [], f"{dep} cannot be read: {e}"

    # make depfile: `target.o: a b \` plus continuation lines. When cutting off
    # the target, only accept "a colon followed by whitespace" -- going for the
    # first colon cuts at the `C:` drive letter.
    body = text
    for k, ch in enumerate(text):
        if ch == ":" and (k + 1 >= len(text) or text[k + 1] in " \t\r\n"):
            body = text[k + 1:]
            break
    body = body.replace("\\\n", " ").replace("\\\r\n", " ")
    # The depfile escapes spaces in paths with `\ ` (this project's repo is
    # literally called "Zephyr RTOS")
    parts, cur = [], ""
    esc = False
    for ch in body:
        if esc:
            cur += ch
            esc = False
        elif ch == "\\":
            esc = True
        elif ch in " \t\r\n":
            if cur:
                parts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur:
        parts.append(cur)

    items = [{"file": Path(x).name, "file_path": x.replace("\\", "/")}
             for x in parts]
    if not items:
        return [], f"{dep} lists no dependency files at all."
    return items, None


def parse_dts(path: Path) -> dict[str, dict]:
    """Read zephyr.dts into {node_path: {...}}."""
    if not path.exists():
        raise BuildError(
            f"Cannot find {path}. This file is a build artifact, so build "
            f"successfully once first; if the build directory is not in the "
            f"default location, point at it with build_dir on the build tool "
            f"or on connect."
        )
    nodes: dict[str, dict] = {}
    stack: list[str] = []
    pending: tuple[str, str] | None = None
    buf = ""

    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        m = _NODE_RE.search(line)
        if m and not buf:
            pending = (m.group(1), m.group(2))
            continue
        line = _INLINE_RE.sub("", line).strip()
        if not line:
            continue

        if line.endswith("{"):
            head = line[:-1].strip()
            label, _, name = head.rpartition(":")
            label, name = label.strip(), name.strip()
            if pending:
                npath, src = pending
                pending = None
            else:
                parent = stack[-1] if stack else ""
                npath = f"{parent.rstrip('/')}/{name}"
                src = ""
            nodes[npath] = {"path": npath, "label": label or None,
                            "name": name, "defined_in": src,
                            "props": {}, "children": []}
            if stack:
                nodes[stack[-1]]["children"].append(npath)
            stack.append(npath)
            continue

        if line.startswith("}"):
            if stack:
                stack.pop()
            continue

        buf = f"{buf} {line}".strip() if buf else line
        if not buf.endswith(";"):
            continue          # property values like compatible often span lines
        stmt, buf = buf, ""
        pm = _PROP_RE.match(stmt)
        if pm and stack:
            val = (pm.group(2) or "").strip()
            nodes[stack[-1]]["props"][pm.group(1)] = val if val else True

    return nodes


def _summarize(n: dict) -> dict:
    p = n["props"]
    return {
        "path": n["path"],
        "label": n["label"],
        # A node with no status is okay as far as the devicetree spec is
        # concerned. Fill in "okay" rather than leaving it blank -- blank
        # makes the caller read it as "not sure", when it is definitely
        # enabled.
        "status": str(p.get("status", '"okay"')).strip('"'),
        "compatible": str(p.get("compatible", "")).strip(),
        "reg": str(p.get("reg", "")).strip(),
        "defined_in": n["defined_in"],
        "props": p,
    }


def query_dts(nodes: dict[str, dict], target: str | None = None,
              limit: int = 40) -> list[dict]:
    """Look up nodes by path / label / substring, exact first then fuzzy."""
    if not target:
        # With no target, return a top-level overview instead of forcing a
        # thousand nodes down the caller's throat.
        roots = [n for n in nodes.values() if n["path"].count("/") <= 2]
        return [_summarize(n) for n in roots][:limit]

    if target in nodes:
        return [_summarize(nodes[target])]
    by_label = [n for n in nodes.values() if n["label"] == target]
    if by_label:
        return [_summarize(n) for n in by_label]
    t = target.lower()
    fuzzy = [n for n in nodes.values()
             if t in n["path"].lower()
             or (n["label"] and t in n["label"].lower())
             or t in str(n["props"].get("compatible", "")).lower()]
    return [_summarize(n) for n in fuzzy[:limit]]
