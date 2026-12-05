"""Regression tests: results must not depend on platform, worker count or run history.

Covers:
- worker pools under every available start method (macOS/Windows use spawn,
  Linux uses fork), including the resolver pool that used to rely on fork;
- build_modules_dict independent of filesystem walk order;
- incremental DB updates landing on the requested ref, not on HEAD;
- compute_diff giving the same answer whatever state previous runs left the DB in.
"""

import multiprocessing
import os
import random
import subprocess

import pytest

from codiff.db import get_db_path
from codiff.db.operations import load_snapshot
from codiff.diff.engine import compute_diff
from codiff.diff.indexer import ensure_indexed
from codiff.languages import parse_repository
from codiff.languages.python.parser import PythonParser
from codiff.utils import processes

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo, files: dict[str, str], msg: str) -> str:
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _summary(result) -> dict[str, list[str]]:
    return {
        "added": sorted(f.function_id for f in result.added),
        "modified": sorted(f.function_id for f in result.modified),
        "removed": sorted(f.function_id for f in result.removed),
    }


def _diff(repo, base, head, workers=1):
    return _summary(
        compute_diff(
            str(repo),
            base_ref=base,
            head_ref=head,
            include_tests=True,
            include_deleted=True,
            max_workers=workers,
        )
    )


def _reset_db(repo):
    db = get_db_path(str(repo))
    if os.path.exists(db):
        os.remove(db)


@pytest.fixture
def pkg_repo(tmp_path):
    """A small package with history exercising the known resolution asymmetries.

    c1 → c2 changes only ``pkg.a.other``. ``pkg.a.make`` constructs a class
    without superclasses or __init__, and ``pkg.a.use`` calls a name re-exported
    through an absolute import in pkg/__init__.py that another file imports
    directly. Neither ``make`` nor ``use`` changes.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@test.com")
    _git(repo, "config", "user.name", "Test")
    a_v1 = (
        "from pkg import helper\n"
        "from pkg.models import Model\n\n"
        "def make():\n    return Model()\n\n"
        "def use():\n    return helper()\n\n"
        "def other():\n    return 1\n"
    )
    files = {
        "pkg/__init__.py": "from pkg.util import helper\n",
        "pkg/models.py": "class Model:\n    pass\n",
        "pkg/util.py": "def helper():\n    return 0\n",
        "pkg/b.py": "from pkg.util import helper\n\ndef b_use():\n    return helper()\n",
        "pkg/sub/__init__.py": "",
        "pkg/sub/mod.py": "def sub_fn():\n    return 2\n",
        # Sibling packages: both claim the sub-path "pkg", and os.walk may
        # list them in either order.
        "pkg/zsub/__init__.py": "",
        "pkg/zsub/mod.py": "def zsub_fn():\n    return 3\n",
        "pkg/a.py": a_v1,
    }
    c1 = _commit(repo, files, "c1")
    c2 = _commit(repo, {"pkg/a.py": a_v1.replace("return 1", "return 42")}, "c2")
    c3 = _commit(repo, {"pkg/c.py": "def c_fn():\n    return 3\n"}, "c3")
    return repo, c1, c2, c3


def _available_methods():
    return [m for m in ("fork", "spawn") if m in multiprocessing.get_all_start_methods()]


# ---------------------------------------------------------------------------
# Multiprocessing
# ---------------------------------------------------------------------------


class TestMpContext:
    def test_linux_uses_fork(self, monkeypatch):
        monkeypatch.setattr(processes.sys, "platform", "linux")
        assert processes.mp_context().get_start_method() == "fork"

    @pytest.mark.parametrize("platform", ["darwin", "win32"])
    def test_other_platforms_use_spawn(self, monkeypatch, platform):
        monkeypatch.setattr(processes.sys, "platform", platform)
        assert processes.mp_context().get_start_method() == "spawn"


class TestParallelParsing:
    @pytest.mark.parametrize("method", _available_methods())
    def test_parallel_matches_sequential(self, pkg_repo, monkeypatch, method):
        """Both worker pools (parse + resolve) must work under every start method."""
        repo, *_ = pkg_repo

        def snapshot(workers):
            parsed = parse_repository(str(repo), max_workers=workers)
            return sorted((f.id, tuple(f.calls or [])) for f in parsed.functions)

        expected = snapshot(1)

        ctx = multiprocessing.get_context(method)
        monkeypatch.setattr("codiff.languages.repository.mp_context", lambda: ctx)
        monkeypatch.setattr("codiff.languages.resolver.mp_context", lambda: ctx)
        assert snapshot(2) == expected

    def test_resolver_survives_pickling(self, pkg_repo):
        """spawn workers receive the resolver pickled; it must round-trip."""
        import pickle

        from codiff.languages.python.resolver import PythonCallResolver

        repo, *_ = pkg_repo
        parsed = parse_repository(str(repo), max_workers=1)
        resolver = PythonCallResolver(
            parsed.functions, parsed.classes, {}, parsed.modules_dict, parsed.package_exports
        )
        clone = pickle.loads(pickle.dumps(resolver))
        assert clone.all_function_ids == resolver.all_function_ids
        assert clone._compute_mro("Model") == resolver._compute_mro("Model")


# ---------------------------------------------------------------------------
# Walk-order independence
# ---------------------------------------------------------------------------


class TestModulesDictOrder:
    def _with_shuffled_walk(self, monkeypatch, seed):
        real_walk = os.walk

        def walk(top, *args, **kwargs):
            rng = random.Random(f"{seed}:{top}")
            for root, dirs, files in real_walk(top, *args, **kwargs):
                rng.shuffle(dirs)
                rng.shuffle(files)
                yield root, dirs, files

        monkeypatch.setattr(os, "walk", walk)

    def test_independent_of_walk_order(self, pkg_repo, monkeypatch):
        repo, *_ = pkg_repo
        parser = PythonParser()
        results = []
        for seed in range(8):
            self._with_shuffled_walk(monkeypatch, seed)
            results.append(parser.build_modules_dict(repo))
            monkeypatch.undo()
        assert all(r == results[0] for r in results)

    def test_package_prefix_maps_to_its_own_init(self, pkg_repo):
        """'pkg' must not be claimed by a deeper package's __init__ (pkg.sub)."""
        repo, *_ = pkg_repo
        modules = PythonParser().build_modules_dict(repo)
        assert modules["pkg"] == "pkg.__init__"
        assert modules["pkg.sub"] == "pkg.sub.__init__"
        assert modules["pkg.zsub"] == "pkg.zsub.__init__"


# ---------------------------------------------------------------------------
# Incremental DB update target
# ---------------------------------------------------------------------------


class TestIncrementalIndexTarget:
    def test_incremental_update_indexes_requested_ref_not_head(self, pkg_repo):
        repo, c1, _, c3 = pkg_repo
        db = get_db_path(str(repo))

        ensure_indexed(str(repo), c1, max_workers=1)
        fresh = {nid: n.code for nid, n in load_snapshot(db).nodes.items()}

        _reset_db(repo)
        ensure_indexed(str(repo), c3, max_workers=1)  # DB starts at HEAD...
        ensure_indexed(str(repo), c1, max_workers=1)  # ...then moves back to c1
        moved = {nid: n.code for nid, n in load_snapshot(db).nodes.items()}

        assert "pkg.c.c_fn" not in moved  # only exists at c3 (HEAD)
        assert moved == fresh


# ---------------------------------------------------------------------------
# End-to-end determinism
# ---------------------------------------------------------------------------


class TestDiffDeterminism:
    EXPECTED = {"added": [], "modified": ["pkg.a.other"], "removed": []}

    def test_only_really_changed_function_is_modified(self, pkg_repo):
        repo, c1, c2, _ = pkg_repo
        assert _diff(repo, c1, c2) == self.EXPECTED

    def test_repeated_runs_agree(self, pkg_repo):
        repo, c1, c2, _ = pkg_repo
        assert _diff(repo, c1, c2) == _diff(repo, c1, c2) == self.EXPECTED

    @pytest.mark.parametrize("previous", ["c2", "c3"])
    def test_independent_of_previous_db_state(self, pkg_repo, previous):
        repo, c1, c2, c3 = pkg_repo
        prev = {"c2": c2, "c3": c3}[previous]
        _diff(repo, prev, c3)  # leave the DB anchored somewhere else
        assert _diff(repo, c1, c2) == self.EXPECTED

    def test_working_tree_diff_independent_of_previous_db_state(self, pkg_repo):
        repo, c1, *_ = pkg_repo
        (repo / "pkg/util.py").write_text("def helper():\n    return 7\n")
        expected = {"added": [], "modified": ["pkg.util.helper"], "removed": []}

        assert _diff(repo, "HEAD", None) == expected
        _reset_db(repo)
        _diff(repo, c1, "HEAD")  # leave the DB anchored at c1
        assert _diff(repo, "HEAD", None) == expected
