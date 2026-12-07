"""MCP server — codiff's code map and impact analysis for coding agents.

Works with any MCP client (Claude Code, Codex, Gemini CLI, Mistral Vibe, …).
Every tool has a CLI twin, for agents without MCP:

    codiff_overview / codiff_component / codiff_function   →  codiff map [...]
    codiff_impact                                          →  codiff map --impact NAME

The structural diagram for pull requests is produced by the GitHub Action
(``codiff init --agent github-actions``), not by the agent.

Run with ``codiff-mcp`` or ``python -m codiff.mcp_server``. ``codiff init
--agent <claude|codex|gemini|vibe>`` registers it.

Tools are async and run the analysis in a worker thread, so a long first
build does not block the server. Maps are cached on disk (see
``codiff.map.cache``), so after the first call each tool answers in well under
a second on unchanged code.
"""

from __future__ import annotations

import functools
import os
from typing import Callable, Optional

import anyio
from mcp.server.fastmcp import FastMCP

from codiff.utils.instructions import load as _load_instructions

_instr = _load_instructions()
mcp = FastMCP("codiff", instructions=_instr["mcp_instructions"])

_WORKERS = max(1, min(4, (os.cpu_count() or 2) - 1))


async def _run(fn: Callable[..., str], *args, **kwargs) -> str:
    """Run blocking analysis off the event loop; return errors as text."""
    try:
        return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))
    except Exception as exc:  # the agent should see what went wrong, not a crash
        return f"codiff error: {type(exc).__name__}: {exc}"


def _map(repo_path: str, paths: Optional[list[str]], ref: Optional[str], include_tests: bool):
    from codiff.map.builder import build_map

    return build_map(
        os.path.abspath(repo_path),
        ref=ref,
        include_tests=include_tests,
        paths=paths or None,
        max_workers=_WORKERS,
        use_cache=True,
    )


# ---------------------------------------------------------------------------
# Understanding
# ---------------------------------------------------------------------------


def _overview(repo_path, paths, ref, include_tests) -> str:
    from codiff.map.render import render_overview

    desc, _, _ = _map(repo_path, paths, ref, include_tests)
    return render_overview(desc)


@mcp.tool(
    description=(
        "Map of a codebase: its components (clustered from calls, imports and git"
        " co-change), how they depend on each other, the functions each is used through,"
        " probable entry points, key files and blind spots. Call first when you need to"
        " understand a repository or a large part of it (`paths` to focus). The map is"
        " evidence, not truth: coverage is reported; verify claims in code."
    )
)
async def codiff_overview(
    repo_path: str = ".",
    paths: Optional[list[str]] = None,
    ref: Optional[str] = None,
    include_tests: bool = False,
) -> str:
    return await _run(_overview, repo_path, paths, ref, include_tests)


def _component(repo_path, component, paths, ref, include_tests) -> str:
    from codiff.map.render import render_component

    desc, idx, _ = _map(repo_path, paths, ref, include_tests)
    return render_component(desc, idx, component)


@mcp.tool(
    description=(
        "Details of one component from codiff_overview (id like C3, or a part like"
        " C3.2): its key files, the functions other components call it through, calls"
        " crossing its boundary grouped by function, and its file list. Use the same"
        " paths/ref/include_tests as the overview so ids match (compare the map id)."
    )
)
async def codiff_component(
    component: str,
    repo_path: str = ".",
    paths: Optional[list[str]] = None,
    ref: Optional[str] = None,
    include_tests: bool = False,
) -> str:
    return await _run(_component, repo_path, component, paths, ref, include_tests)


def _function(repo_path, name, paths, ref, include_tests) -> str:
    from codiff.map.render import render_function

    desc, idx, _ = _map(repo_path, paths, ref, include_tests)
    return render_function(desc, idx, name)


@mcp.tool(
    description=(
        "One function: where it is, its known callers, every call in its body (resolved,"
        " known file only, unknown, external), the interface it implements or the classes"
        " implementing it, and evidence of indirect use. `name` is a full id,"
        " `Class.method`, `module.func` or a bare name (ambiguous names list the"
        " candidates). Use to answer 'what does X do / who uses X' before reading code."
    )
)
async def codiff_function(
    name: str,
    repo_path: str = ".",
    paths: Optional[list[str]] = None,
    ref: Optional[str] = None,
    include_tests: bool = False,
) -> str:
    return await _run(_function, repo_path, name, paths, ref, include_tests)


# ---------------------------------------------------------------------------
# Impact
# ---------------------------------------------------------------------------


def _impact(repo_path, name, depth, paths) -> str:
    from codiff.map.impact import render_impact, source_files
    from codiff.map.render import find_functions

    root = os.path.abspath(repo_path)
    desc, idx, _ = _map(root, paths, None, False)
    matches = find_functions(idx, name)
    if len(matches) != 1:
        from codiff.map.render import render_function

        return render_function(desc, idx, name)  # not found / ambiguous: list candidates
    return render_impact(desc, idx, matches[0], depth, root, source_files(root))


@mcp.tool(
    description=(
        "What depends on a function — call BEFORE changing its signature, behaviour or"
        " removing it. Lists known callers transitively (`depth` levels) with their"
        " components, callers through interfaces it implements, classes implementing it,"
        " every line where its name appears outside resolved calls (callbacks, tables,"
        " dynamic uses), and the tests that mention it (the ones to run)."
    )
)
async def codiff_impact(
    name: str,
    depth: int = 2,
    repo_path: str = ".",
    paths: Optional[list[str]] = None,
) -> str:
    return await _run(_impact, repo_path, name, depth, paths)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
