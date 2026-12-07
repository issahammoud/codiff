"""CLI argument parser for codiff."""

import argparse
import os

DEFAULT_WORKERS: int = max(1, (os.cpu_count() or 2) // 2)

SUPPORTED_AGENTS: list[str] = ["claude", "codex", "gemini", "vibe", "github-actions"]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codiff",
        description="Structural diff of a codebase between two states",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="Verbosity: -v for INFO, -vv for DEBUG",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # index
    index_parser = subparsers.add_parser(
        "index",
        help="Parse a repository and write the call graph to the database",
    )
    index_parser.add_argument(
        "repo_path",
        help="Path to the repository root directory",
    )

    # diff
    diff_parser = subparsers.add_parser(
        "diff",
        help="Show the structural delta between a base commit and the working tree",
    )
    diff_parser.add_argument(
        "--base",
        default="HEAD",
        metavar="GIT_REF",
        help="Base git ref to compare against (default: HEAD)",
    )
    diff_parser.add_argument(
        "--head",
        default=None,
        metavar="GIT_REF",
        help="Head git ref to compare to (default: working tree)",
    )
    diff_parser.add_argument(
        "--include-tests",
        action="store_true",
        default=False,
        help="Include test functions in the diff output (hidden by default)",
    )
    diff_parser.add_argument(
        "--include-deleted",
        action="store_true",
        default=False,
        help="Include deleted functions in the diff output (hidden by default)",
    )
    diff_parser.add_argument(
        "--format",
        choices=["terminal", "mermaid", "json"],
        default="terminal",
        metavar="FORMAT",
        help="Output format: terminal (default), mermaid, or json",
    )
    diff_parser.add_argument(
        "--repo",
        default=".",
        metavar="PATH",
        help="Path to the repository root (default: current directory)",
    )
    diff_parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        metavar="N",
        help=(
            f"Number of parallel workers for parsing and resolution"
            f" (default: {DEFAULT_WORKERS}, half of cpu count)"
        ),
    )
    diff_parser.add_argument(
        "--debug",
        action="store_true",
        default=False,
        help="Show timing breakdown for each processing step (sets log level to DEBUG)",
    )

    # map
    map_parser = subparsers.add_parser(
        "map",
        help="Map the codebase: components, interfaces, dependencies, entry points",
    )
    map_parser.add_argument(
        "--ref",
        default=None,
        metavar="GIT_REF",
        help="Git ref to map (default: working tree)",
    )
    map_parser.add_argument(
        "--path",
        action="append",
        default=None,
        metavar="DIR",
        help="Only map files under DIR (repeatable; default: whole repo)",
    )
    map_parser.add_argument(
        "--component",
        default=None,
        metavar="ID",
        help="Drill into one component or part, e.g. C3 or C3.2",
    )
    map_parser.add_argument(
        "--function",
        default=None,
        metavar="NAME",
        help="Show one function: id, Class.method, or name",
    )
    map_parser.add_argument(
        "--include-tests",
        action="store_true",
        default=False,
        help="Include test files (excluded by default)",
    )
    map_parser.add_argument(
        "--format",
        choices=["markdown", "json"],
        default="markdown",
        metavar="FORMAT",
        help="Output format: markdown (default) or json",
    )
    map_parser.add_argument(
        "--output",
        "-o",
        default=None,
        metavar="FILE",
        help="Write to FILE instead of stdout",
    )
    map_parser.add_argument(
        "--repo",
        default=".",
        metavar="PATH",
        help="Path to the repository root (default: current directory)",
    )
    map_parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        metavar="N",
        help=f"Number of parallel workers (default: {DEFAULT_WORKERS})",
    )
    map_parser.add_argument(
        "--impact",
        metavar="NAME",
        help="What depends on one function: callers (transitively), interface users,"
        " name mentions outside resolved calls, tests that mention it",
    )
    map_parser.add_argument(
        "--depth",
        type=int,
        default=2,
        metavar="N",
        help="With --impact: levels of callers to follow (default: 2)",
    )
    map_parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Recompute the map even if one built from the same code is cached",
    )

    # init
    init_parser = subparsers.add_parser(
        "init",
        help="Configure a coding agent to use codiff in the current project",
    )
    init_parser.add_argument(
        "--agent",
        required=True,
        choices=SUPPORTED_AGENTS,
        metavar="AGENT",
        help=f"Coding agent to configure (supported: {', '.join(SUPPORTED_AGENTS)})",
    )
    init_parser.add_argument(
        "--repo",
        default=".",
        metavar="PATH",
        help="Path to the repository root (default: current directory)",
    )

    return parser
