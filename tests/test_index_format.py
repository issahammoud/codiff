"""A .codiff.db written with another index format is rebuilt, not updated.

Changing how ids or calls are computed makes rows from an older codiff wrong.
Updating such a database incrementally would mix old and new ids and report
false additions and removals, so ensure_indexed discards it first.
"""

import sqlite3
import subprocess

import pytest

from codiff.db import get_db_path
from codiff.db.operations import (
    INDEX_FORMAT_VERSION,
    discard_if_outdated,
    get_index_format,
    load_snapshot,
)
from codiff.diff.engine import compute_diff
from codiff.diff.indexer import ensure_indexed

STALE_ID = "app.languagesthon.core.run"  # an id an older codiff would have written


def _git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@test.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "app/python").mkdir(parents=True)
    (repo / "app/__init__.py").write_text("")
    (repo / "app/python/__init__.py").write_text("")
    (repo / "app/python/core.py").write_text(
        "def run():\n    return local()\n\ndef local():\n    return 1\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "c1")
    return repo


def _plant_stale_row(db_path):
    """Add a function row the current indexer would never write."""
    with sqlite3.connect(db_path) as conn:
        repo_id = conn.execute("SELECT id FROM repositories").fetchone()[0]
        conn.execute(
            "INSERT INTO functions (id, repository_id, function_id, name, file_path, code,"
            " start_line, end_line, created_at)"
            " VALUES ('stale', ?, ?, 'run', 'app/python/core.py', '', 1, 2, CURRENT_TIMESTAMP)",
            (repo_id, STALE_ID),
        )


def _set_format(db_path, value):
    with sqlite3.connect(db_path) as conn:
        if value is None:
            conn.execute("DROP TABLE index_meta")  # as written before versioning
        else:
            conn.execute("UPDATE index_meta SET value = ?", (value,))


def _ids(db_path):
    return set(load_snapshot(db_path).nodes)


class TestIndexFormat:
    def test_full_index_records_current_format(self, repo):
        ensure_indexed(str(repo), "HEAD", max_workers=1)
        assert get_index_format(get_db_path(str(repo))) == INDEX_FORMAT_VERSION

    def test_missing_db_has_no_format(self, tmp_path):
        assert get_index_format(str(tmp_path / ".codiff.db")) is None

    def test_current_db_is_reused(self, repo):
        db = get_db_path(str(repo))
        ensure_indexed(str(repo), "HEAD", max_workers=1)
        _plant_stale_row(db)

        ensure_indexed(str(repo), "HEAD", max_workers=1)  # same SHA, same format: no-op
        assert STALE_ID in _ids(db)

    @pytest.mark.parametrize(
        "stored",
        [None, "1", str(INDEX_FORMAT_VERSION - 1), str(INDEX_FORMAT_VERSION + 1), "garbage"],
    )
    def test_other_format_is_rebuilt(self, repo, stored):
        db = get_db_path(str(repo))
        ensure_indexed(str(repo), "HEAD", max_workers=1)
        _plant_stale_row(db)
        _set_format(db, stored)

        ensure_indexed(str(repo), "HEAD", max_workers=1)  # same SHA, yet rebuilt
        ids = _ids(db)
        assert STALE_ID not in ids
        assert "app.python.core.run" in ids
        assert get_index_format(db) == INDEX_FORMAT_VERSION

    def test_unreadable_file_is_rebuilt(self, repo):
        db = get_db_path(str(repo))
        with open(db, "wb") as fh:
            fh.write(b"not a sqlite database")

        ensure_indexed(str(repo), "HEAD", max_workers=1)
        assert get_index_format(db) == INDEX_FORMAT_VERSION
        assert "app.python.core.run" in _ids(db)

    def test_discard_reports_what_it_did(self, repo):
        db = get_db_path(str(repo))
        assert discard_if_outdated(db) is False  # nothing there
        ensure_indexed(str(repo), "HEAD", max_workers=1)
        assert discard_if_outdated(db) is False  # current
        _set_format(db, None)
        assert discard_if_outdated(db) is True
        assert not (repo / ".codiff.db").exists()

    def test_diff_against_stale_db_reports_no_phantom_changes(self, repo):
        """An old DB at the same base must not leak its ids into the diff."""
        db = get_db_path(str(repo))
        ensure_indexed(str(repo), "HEAD", max_workers=1)
        _plant_stale_row(db)
        _set_format(db, None)

        result = compute_diff(
            str(repo), base_ref="HEAD", head_ref=None, include_deleted=True, max_workers=1
        )
        assert not result.added and not result.modified and not result.removed
