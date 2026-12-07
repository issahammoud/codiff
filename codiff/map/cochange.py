"""Co-change: files that are modified in the same commits.

Framework-agnostic and blind to how code is wired, so it sees coupling that
static analysis misses (dynamic dispatch, config + handler, front + back end
of one feature). Each commit touching n in-scope files adds 1/(n-1) to every
pair it touches, so bulk commits (formatting, renames, the initial import)
weigh little; commits touching more than *max_files* are skipped outright.
"""

import subprocess
from collections import defaultdict
from itertools import combinations


def cochange_weights(
    repo_path: str,
    ref: str | None,
    scope: set[str],
    max_files: int = 200,
    max_commits: int = 2000,
) -> tuple[dict[tuple[str, str], float], int]:
    """Return ({(a, b): weight} with a < b, commits used)."""
    cmd = [
        "git",
        "log",
        "--no-merges",
        "--no-renames",
        f"--max-count={max_commits}",
        "--name-only",
        "--format=format:@@commit",
        ref or "HEAD",
    ]
    try:
        out = subprocess.run(cmd, cwd=repo_path, capture_output=True, text=True, check=True).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        return {}, 0

    weights: dict[tuple[str, str], float] = defaultdict(float)
    used = 0
    for block in out.split("@@commit")[1:]:
        files = sorted({f for f in block.split("\n") if f in scope})
        n = len(files)
        if n < 2 or n > max_files:
            continue
        used += 1
        w = 1.0 / (n - 1)
        for a, b in combinations(files, 2):
            weights[(a, b)] += w
    return dict(weights), used
