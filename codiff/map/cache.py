"""Cache a computed map, keyed by a fingerprint of the code it was built from.

Drill-downs (``--component``, ``--function``) run in separate processes after
the overview; recomputing the map each time is slow on big repositories and,
if the code changed in between, would renumber components under the reader.
The cache makes drill-downs instant and the fingerprint (shown as the *map
id*) makes any mismatch visible.
"""

from __future__ import annotations

import hashlib
import os
import pickle
import subprocess
from pathlib import Path

CACHE_FORMAT = 1
_SOURCE_EXTS = (".py", ".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs", ".json")


def git(repo: str, *args: str) -> str | None:
    try:
        out = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    return out.stdout


def code_version() -> str:
    """Changes when codiff itself changes (release or local edit)."""
    pkg = Path(__file__).resolve().parent.parent
    h = hashlib.sha1(str(CACHE_FORMAT).encode())
    for p in sorted(pkg.rglob("*.py")):
        st = p.stat()
        h.update(f"{p.relative_to(pkg)}:{st.st_size}:{st.st_mtime_ns}".encode())
    return h.hexdigest()


def fingerprint(repo: str, ref: str | None) -> str | None:
    """Hash of the code a map would be built from, or None outside git.

    For a ref: its commit. For the working tree: HEAD (history feeds
    co-change) plus path, size and modification time of every tracked or
    untracked, non-ignored source file.
    """
    if ref:
        sha = git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
        return sha.strip() if sha else None
    head = git(repo, "rev-parse", "HEAD") or ""
    listing = git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if listing is None:
        return None
    h = hashlib.sha1(head.encode())
    for rel in sorted(set(listing.split("\0"))):
        if not rel.endswith(_SOURCE_EXTS):
            continue
        try:
            st = os.stat(os.path.join(repo, rel))
        except OSError:
            continue  # deleted but still in the index
        h.update(f"{rel}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
    return h.hexdigest()


def _path(repo: str, options: dict) -> Path:
    key = hashlib.sha1(repr((os.path.abspath(repo), sorted(options.items()))).encode()).hexdigest()[
        :20
    ]
    # Per-user cache dir: never a shared temp dir, since pickles are loaded.
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(Path.home(), ".cache")
    return Path(base) / "codiff" / "map" / f"{key}.pickle"


def load(repo: str, options: dict, fp: str):
    path = _path(repo, options)
    try:
        with open(path, "rb") as fh:
            stored_fp, version, value = pickle.load(fh)
    except (OSError, pickle.PickleError, EOFError, ValueError, AttributeError, ImportError):
        return None
    if stored_fp != fp or version != code_version():
        return None
    return value


def store(repo: str, options: dict, fp: str, value) -> None:
    path = _path(repo, options)
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        with open(tmp, "wb") as fh:
            pickle.dump((fp, code_version(), value), fh, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, path)
    except OSError:
        pass  # a cache that cannot be written is only slower
