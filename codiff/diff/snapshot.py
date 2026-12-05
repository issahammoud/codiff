"""GraphSnapshot: a lightweight, in-memory view of a call graph.

Loaders:
- load_from_db(db_path)                     — reads the indexed base commit from SQLite
- build_from_path(repo_path)                — parses the working tree in memory (no DB writes)
- build_from_ref(repo_path, ref)            — parses a git ref in memory (no DB writes)
- build_snapshot_incremental(...)           — builds a snapshot by re-parsing only changed
                                              files relative to a DB anchor, reusing the DB
                                              snapshot for everything else
- build_snapshot_pair(...)                  — builds matching (base, head) snapshots for a
                                              diff, re-parsing the changed files on both
                                              sides with the same resolution context

All loaders return a GraphSnapshot with the same structure.
"""

import io
import logging
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager

from codiff.languages.repository import ParsedRepository
from codiff.schema.diff import GraphSnapshot, NodeInfo

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Stub types for the incremental resolver index
# ---------------------------------------------------------------------------


class _NodeStub:
    """Duck-typed FunctionChunk built from a NodeInfo, used only as a resolver
    index entry.  calls=[] prevents the resolver from re-resolving base calls."""

    __slots__ = (
        "id",
        "name",
        "file_path",
        "class_name",
        "calls",
        "return_type",
        "var_types",
        "var_sources",
        "decorators",
        "nested",
        "parameters",
    )

    def __init__(self, node: NodeInfo) -> None:
        self.id = node.function_id
        self.name = node.name
        self.file_path = node.file_path
        self.class_name = node.class_name
        self.calls: list = []
        self.return_type = node.return_type
        self.var_types: dict = {}
        self.var_sources: dict = {}
        self.decorators: list = []
        self.nested = None
        self.parameters = node.parameters


class _ClassStub:
    """Duck-typed ClassChunk built from a class_id + superclass list."""

    __slots__ = ("id", "name", "superclasses")

    def __init__(self, class_id: str, superclasses: list[str]) -> None:
        self.id = class_id
        self.name = class_id.split(".")[-1]
        self.superclasses = superclasses


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_edges(snapshot: GraphSnapshot) -> None:
    """Populate snapshot.edges from node call lists (in-place)."""
    all_ids = set(snapshot.nodes)
    for node in snapshot.nodes.values():
        for callee_id in node.calls:
            if callee_id in all_ids:
                snapshot.edges.add((node.function_id, callee_id))


def _git_changed_files(repo_path: str, base_ref: str, head_ref: str | None) -> set[str]:
    """Return relative paths of files changed between base_ref and HEAD (or head_ref)."""
    cmd = ["git", "diff", "--name-only", base_ref]
    if head_ref is not None:
        cmd.append(head_ref)
    result = subprocess.run(cmd, cwd=repo_path, capture_output=True, text=True, check=True)
    raw = result.stdout.strip()
    return set(raw.split("\n")) if raw else set()


def _chunk_to_node_info(chunk) -> NodeInfo:
    return NodeInfo(
        function_id=chunk.id,
        name=chunk.name,
        file_path=chunk.file_path,
        class_name=chunk.class_name,
        parameters=[p.to_dict() for p in chunk.parameters] if chunk.parameters else [],
        return_type=chunk.return_type,
        calls=chunk.calls or [],
        code=chunk.code or "",
    )


@contextmanager
def _tree_at(repo_path: str, ref: str | None) -> Iterator[str]:
    """Yield a directory holding the tree at *ref*; None means the working tree."""
    if ref is None:
        yield repo_path
        return
    t = time.perf_counter()
    proc = subprocess.run(
        ["git", "archive", ref, "--format=tar"],
        cwd=repo_path,
        capture_output=True,
        check=True,
    )
    with tempfile.TemporaryDirectory(prefix="codiff_snap_") as tmpdir:
        with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tf:
            tf.extractall(tmpdir, filter="data")
        logger.debug("[timing] git archive + extract %s: %.2fs", ref, time.perf_counter() - t)
        yield tmpdir


def _parse_files(
    parse_root: str,
    files_to_parse: set[str],
    db_snapshot: GraphSnapshot,
    max_workers: int,
) -> ParsedRepository:
    """Parse *files_to_parse*, resolving calls against the rest of the DB snapshot.

    The resolver index is the fresh parse of *files_to_parse* plus stubs for
    every DB function outside those files. Stubs for the re-parsed files are
    left out: they describe the old version of those files and would otherwise
    shadow the fresh functions (e.g. keep a deleted function resolvable).
    """
    from codiff.languages import parse_repository

    node_stubs = [
        _NodeStub(n) for n in db_snapshot.nodes.values() if n.file_path not in files_to_parse
    ]
    class_stubs = [_ClassStub(cid, supers) for cid, supers in db_snapshot.class_parents.items()]
    return parse_repository(
        parse_root,
        files_to_parse=files_to_parse,
        extra_index_functions=node_stubs,
        extra_index_classes=class_stubs,
        max_workers=max_workers,
    )


def _parse_and_expand_stale(
    parse_root: str,
    files_to_parse: set[str],
    db_snapshot: GraphSnapshot,
    max_workers: int,
) -> tuple[ParsedRepository, set[str]]:
    """Parse files_to_parse; if function IDs were deleted, expand to stale callers and re-parse.

    Returns (fresh_parsed, final_files_to_parse).
    """
    fresh = _parse_files(parse_root, files_to_parse, db_snapshot, max_workers)

    old_ids_in_changed = {
        nid for nid, node in db_snapshot.nodes.items() if node.file_path in files_to_parse
    }
    deleted_ids = old_ids_in_changed - {fn.id for fn in fresh.functions}
    if not deleted_ids:
        return fresh, files_to_parse

    id_to_file = {nid: node.file_path for nid, node in db_snapshot.nodes.items()}
    stale_files = {
        id_to_file[caller_id]
        for caller_id, callee_id in db_snapshot.edges
        if callee_id in deleted_ids
        and caller_id in id_to_file
        and id_to_file[caller_id] not in files_to_parse
    }
    if not stale_files:
        return fresh, files_to_parse

    logger.info(
        "Expanding to %d stale caller file(s) after %d deletion(s)",
        len(stale_files),
        len(deleted_ids),
    )
    expanded = files_to_parse | stale_files
    fresh = _parse_files(parse_root, expanded, db_snapshot, max_workers)
    return fresh, expanded


def _assemble_snapshot(
    db_snapshot: GraphSnapshot,
    files_parsed: set[str],
    fresh_parsed: ParsedRepository,
) -> GraphSnapshot:
    """DB nodes outside *files_parsed*, plus the fresh parse of those files."""
    snapshot = GraphSnapshot()
    snapshot.class_parents = dict(db_snapshot.class_parents)

    for node in db_snapshot.nodes.values():
        if node.file_path not in files_parsed:
            snapshot.nodes[node.function_id] = node

    for chunk in fresh_parsed.functions:
        snapshot.nodes[chunk.id] = _chunk_to_node_info(chunk)

    for cls in fresh_parsed.classes:
        snapshot.class_parents[cls.id] = list(cls.superclasses or [])

    _build_edges(snapshot)
    return snapshot


# ---------------------------------------------------------------------------
# Public loaders
# ---------------------------------------------------------------------------


def load_from_db(db_path: str) -> GraphSnapshot:
    """Load the base snapshot from the indexed SQLite database."""
    from codiff.db.operations import load_snapshot

    return load_snapshot(db_path)


def build_from_ref(repo_path: str, ref: str, max_workers: int = 4) -> GraphSnapshot:
    """Parse a git ref in memory and return a GraphSnapshot (no DB written)."""
    proc = subprocess.run(
        ["git", "archive", ref, "--format=tar"],
        cwd=repo_path,
        capture_output=True,
        check=True,
    )
    with tempfile.TemporaryDirectory(prefix="codiff_base_") as tmpdir:
        with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tf:
            tf.extractall(tmpdir, filter="data")
        return build_from_path(tmpdir, max_workers=max_workers)


def build_from_path(repo_path: str, max_workers: int = 4) -> GraphSnapshot:
    """Parse the working tree at *repo_path* in memory and return a GraphSnapshot."""
    from codiff.languages import parse_repository

    parsed = parse_repository(repo_path, max_workers=max_workers)

    snapshot = GraphSnapshot()
    for cls in parsed.classes:
        snapshot.class_parents[cls.id] = list(cls.superclasses or [])
    for chunk in parsed.functions:
        snapshot.nodes[chunk.id] = _chunk_to_node_info(chunk)

    _build_edges(snapshot)
    return snapshot


def build_snapshot_incremental(
    repo_path: str,
    db_snapshot: GraphSnapshot,
    db_sha: str,
    target_ref: str | None,
    max_workers: int = 4,
) -> GraphSnapshot:
    """Build a snapshot by re-parsing only files changed between db_sha and target_ref.

    Unchanged files are taken from db_snapshot. target_ref=None means the working tree.

    When function IDs disappear in the changed files (rename, deletion), callers of
    those IDs in unchanged files are included in the re-parse set so their call
    references stay correct.

    To diff two states, use build_snapshot_pair instead: comparing this
    snapshot with db_snapshot directly mixes two resolution contexts (see there).
    """
    changed_files = _git_changed_files(repo_path, db_sha, target_ref)
    if not changed_files:
        logger.info(
            "No changed files between %s and %s — snapshot equals DB",
            db_sha[:8],
            target_ref or "working tree",
        )
        return db_snapshot

    with _tree_at(repo_path, target_ref) as root:
        fresh_parsed, files_parsed = _parse_and_expand_stale(
            root, changed_files, db_snapshot, max_workers
        )
    return _assemble_snapshot(db_snapshot, files_parsed, fresh_parsed)


def build_snapshot_pair(
    repo_path: str,
    db_snapshot: GraphSnapshot,
    db_sha: str,
    head_ref: str | None,
    max_workers: int = 4,
) -> tuple[GraphSnapshot, GraphSnapshot]:
    """Build (base, head) snapshots for diffing db_sha against head_ref.

    head_ref=None means the working tree. The files changed between the two
    (plus stale callers of deleted functions) are re-parsed on *both* sides
    with the same resolution context; every other file comes from the DB and
    is identical on both sides.

    Re-parsing the base side, instead of reusing the DB rows for it, is what
    makes the diff deterministic. The DB rows were resolved in a different
    context than an incremental parse — a full parse sees every file's
    imports, an incremental parse only the changed files' — and the DB's own
    context depends on its history (full index vs. incremental updates). Mixing
    the two made unchanged functions show up as "modified" depending on what
    previous runs had left in the DB.
    """
    t = time.perf_counter()
    changed_files = _git_changed_files(repo_path, db_sha, head_ref)
    logger.debug(
        "[timing] git diff --name-only: %.2fs  (%d changed files)",
        time.perf_counter() - t,
        len(changed_files),
    )
    if not changed_files:
        logger.info(
            "No changed files between %s and %s — nothing to diff",
            db_sha[:8],
            head_ref or "working tree",
        )
        return db_snapshot, db_snapshot

    logger.info(
        "Incremental diff: %d changed file(s) out of ~%d base nodes",
        len(changed_files),
        len(db_snapshot.nodes),
    )

    t = time.perf_counter()
    with _tree_at(repo_path, head_ref) as head_root:
        head_parsed, files_parsed = _parse_and_expand_stale(
            head_root, changed_files, db_snapshot, max_workers
        )
    logger.debug(
        "[timing] parse+resolve head: %.2fs  (%d files, %d functions)",
        time.perf_counter() - t,
        len(files_parsed),
        len(head_parsed.functions),
    )

    t = time.perf_counter()
    with _tree_at(repo_path, db_sha) as base_root:
        base_parsed = _parse_files(base_root, files_parsed, db_snapshot, max_workers)
    logger.debug(
        "[timing] parse+resolve base: %.2fs  (%d functions)",
        time.perf_counter() - t,
        len(base_parsed.functions),
    )

    base = _assemble_snapshot(db_snapshot, files_parsed, base_parsed)
    head = _assemble_snapshot(db_snapshot, files_parsed, head_parsed)
    return base, head
