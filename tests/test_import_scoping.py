"""Imports are scoped to the file they appear in, and re-exports are followed.

Before, every file's imports were merged into one dict per language, so a
name imported in one file could change (or rescue) how a call resolved in
another, and the result depended on which files were parsed together.
"""

import pickle

from codiff.diff.snapshot import _parse_files, build_from_path
from codiff.languages import parse_repository
from codiff.languages.python.parser import PythonParser
from codiff.languages.python.resolver import PythonCallResolver
from codiff.languages.typescript.parser import TypeScriptParser
from codiff.schema.parsing import FunctionChunk


def _write(root, files: dict[str, str]):
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return root


def _calls(root) -> dict[str, list[str]]:
    parsed = parse_repository(str(root), max_workers=1)
    return {f.id: f.calls or [] for f in parsed.functions}


def _resolved(root, rel: str, fid: str) -> list[str]:
    """Calls of *fid*, checked to be the same in a full parse and when *rel* is
    re-parsed alone against the rest of the repo (as incremental runs do).

    The isolated parse sees no other file's imports, so a result can't come
    from one file's import leaking into another.
    """
    full = _calls(root)[fid]
    partial = _parse_files(str(root), {rel}, build_from_path(str(root), max_workers=1), 1)
    isolated = {f.id: f.calls or [] for f in partial.functions}[fid]
    assert isolated == full, f"full parse {full} != isolated parse {isolated}"
    return full


# ---------------------------------------------------------------------------
# Python: per-file scoping
# ---------------------------------------------------------------------------


class TestPythonPerFileImports:
    def test_same_alias_in_two_files_resolves_per_file(self, tmp_path):
        _write(
            tmp_path,
            {
                "pkg/__init__.py": "",
                "pkg/x.py": "def run():\n    pass\n",
                "pkg/y.py": "def run():\n    pass\n",
                "pkg/a.py": "from pkg.x import run\n\ndef use_a():\n    run()\n",
                "pkg/b.py": "from pkg.y import run\n\ndef use_b():\n    run()\n",
            },
        )
        calls = _calls(tmp_path)
        assert calls["pkg.a.use_a"] == ["pkg.x.run"]
        assert calls["pkg.b.use_b"] == ["pkg.y.run"]

    def test_import_in_one_file_does_not_leak_into_another(self, tmp_path):
        _write(
            tmp_path,
            {
                "pkg/__init__.py": "",
                "pkg/util.py": "def helper():\n    pass\n",
                "pkg/a.py": "from pkg.util import helper\n\ndef use_a():\n    helper()\n",
                # b.py never imports helper and defines its own
                "pkg/b.py": "def helper():\n    pass\n\ndef use_b():\n    helper()\n",
            },
        )
        calls = _calls(tmp_path)
        assert calls["pkg.a.use_a"] == ["pkg.util.helper"]
        assert calls["pkg.b.use_b"] == ["pkg.b.helper"]

    def test_unrelated_import_elsewhere_does_not_shadow_correct_import(self, tmp_path):
        """The codiff case: db/operations.py imports make_engine directly, setup.py
        imports it through the package; setup.py must not overwrite operations.py."""
        _write(
            tmp_path,
            {
                "app/__init__.py": "",
                "app/db/__init__.py": "",  # no re-export: the package path is wrong
                "app/db/engine.py": "def make_engine():\n    pass\n",
                "app/db/ops.py": (
                    "from app.db.engine import make_engine\n\ndef session():\n    make_engine()\n"
                ),
                # Walked after app/db/, so a merged import dict would let it win.
                "app/web/setup.py": (
                    "from app.db import make_engine\n\ndef boot():\n    make_engine()\n"
                ),
            },
        )
        assert _calls(tmp_path)["app.db.ops.session"] == ["app.db.engine.make_engine"]

    def test_function_local_import(self, tmp_path):
        _write(
            tmp_path,
            {
                "pkg/__init__.py": "",
                "pkg/util.py": "def helper():\n    pass\n",
                "pkg/a.py": "def use():\n    from pkg.util import helper\n    helper()\n",
            },
        )
        assert _calls(tmp_path)["pkg.a.use"] == ["pkg.util.helper"]

    def test_module_imports(self, tmp_path):
        _write(
            tmp_path,
            {
                "pkg/__init__.py": "",
                "pkg/util.py": "def helper():\n    pass\n",
                "pkg/a.py": "from pkg import util\n\ndef use():\n    util.helper()\n",
                "pkg/b.py": "import pkg.util as u\n\ndef use():\n    u.helper()\n",
            },
        )
        calls = _calls(tmp_path)
        assert calls["pkg.a.use"] == ["pkg.util.helper"]
        assert calls["pkg.b.use"] == ["pkg.util.helper"]


# ---------------------------------------------------------------------------
# Python: re-exports through __init__.py
# ---------------------------------------------------------------------------


class TestPythonReexports:
    def _repo(self, tmp_path, init: str, extra: dict[str, str] | None = None):
        files = {
            "pkg/__init__.py": init,
            "pkg/util.py": "def helper():\n    pass\n\nclass Model:\n    def save(self):\n        pass\n",
            "app.py": "from pkg import helper\n\ndef use():\n    helper()\n",
        }
        files.update(extra or {})
        return _write(tmp_path, files)

    def test_relative_reexport(self, tmp_path):
        self._repo(tmp_path, "from .util import helper\n")
        assert _resolved(tmp_path, "app.py", "app.use") == ["pkg.util.helper"]

    def test_absolute_reexport(self, tmp_path):
        self._repo(tmp_path, "from pkg.util import helper\n")
        assert _resolved(tmp_path, "app.py", "app.use") == ["pkg.util.helper"]

    def test_aliased_reexport(self, tmp_path):
        self._repo(
            tmp_path,
            "from .util import helper as assist\n",
            {"app.py": "from pkg import assist\n\ndef use():\n    assist()\n"},
        )
        assert _resolved(tmp_path, "app.py", "app.use") == ["pkg.util.helper"]

    def test_star_reexport(self, tmp_path):
        self._repo(tmp_path, "from .util import *\n")
        assert _resolved(tmp_path, "app.py", "app.use") == ["pkg.util.helper"]

    def test_star_reexport_does_not_invent_names(self, tmp_path):
        self._repo(
            tmp_path,
            "from .util import *\n",
            {"app.py": "from pkg import missing\n\ndef use():\n    missing()\n"},
        )
        assert _resolved(tmp_path, "app.py", "app.use") == ["pkg.__init__.missing"]

    def test_reexported_class_method(self, tmp_path):
        self._repo(
            tmp_path,
            "from .util import Model\n",
            {"app.py": "from pkg import Model\n\ndef use():\n    Model.save()\n"},
        )
        assert _resolved(tmp_path, "app.py", "app.use") == ["pkg.util.Model.save"]

    def test_chain_of_reexports(self, tmp_path):
        _write(
            tmp_path,
            {
                "pkg/__init__.py": "from .sub import helper\n",
                "pkg/sub/__init__.py": "from .impl import helper\n",
                "pkg/sub/impl.py": "def helper():\n    pass\n",
                "app.py": "from pkg import helper\n\ndef use():\n    helper()\n",
            },
        )
        assert _resolved(tmp_path, "app.py", "app.use") == ["pkg.sub.impl.helper"]

    def test_star_through_package_that_imports_its_submodule(self, tmp_path):
        """`from . import impl` maps pkg.sub.impl to itself; that must not stop
        the lookup before the star re-export is considered."""
        _write(
            tmp_path,
            {
                "pkg/__init__.py": "",
                "pkg/sub/__init__.py": "from . import impl\nfrom .impl import *\n",
                "pkg/sub/impl.py": "def helper():\n    pass\n",
                "app.py": "from pkg.sub import helper\n\ndef use():\n    helper()\n",
            },
        )
        assert _resolved(tmp_path, "app.py", "app.use") == ["pkg.sub.impl.helper"]

    def test_function_defined_in_init_is_not_redirected(self, tmp_path):
        _write(
            tmp_path,
            {
                "pkg/__init__.py": "from .util import *\n\ndef helper():\n    pass\n",
                "pkg/util.py": "def helper():\n    pass\n",
                "app.py": "from pkg import helper\n\ndef use():\n    helper()\n",
            },
        )
        assert _resolved(tmp_path, "app.py", "app.use") == ["pkg.__init__.helper"]

    def test_reexport_cycles_terminate(self, tmp_path):
        _write(
            tmp_path,
            {
                "pkg/__init__.py": "",
                "pkg/a/__init__.py": "from pkg.b import thing\nfrom pkg.b import *\n",
                "pkg/b/__init__.py": "from pkg.a import thing\nfrom pkg.a import *\n",
                "app.py": "from pkg.a import thing, other\n\ndef use():\n    thing()\n    other()\n",
            },
        )
        calls = _resolved(tmp_path, "app.py", "app.use")  # must return, not loop
        assert len(calls) == 2

    def test_build_reexports_output(self, tmp_path):
        _write(
            tmp_path,
            {
                "pkg/__init__.py": (
                    "from .util import helper\n"
                    "from pkg.util import Model as M\n"
                    "from . import util\n"
                    "from .more import *\n"
                    "import os\n"
                ),
                "pkg/util.py": "def helper():\n    pass\n\nclass Model:\n    pass\n",
                "pkg/more.py": "def extra():\n    pass\n",
            },
        )
        exports, stars = PythonParser().build_reexports(tmp_path)
        assert exports == {
            "pkg.helper": "pkg.util.helper",
            "pkg.M": "pkg.util.Model",
            "pkg.util": "pkg.util",
        }
        assert stars == {"pkg": ["pkg.more"]}


# ---------------------------------------------------------------------------
# TypeScript barrels
# ---------------------------------------------------------------------------


class TestTypeScriptBarrels:
    BARREL = (
        "export { Button } from './Button';\n"
        "export { Button as Btn } from './Button';\n"
        "export { default as Card } from './Card';\n"
        "export * from './format';\n"
        "export * as U from './format';\n"
        "import { load } from './data';\n"
        "export { load };\n"
    )

    def _repo(self, tmp_path, app: str):
        return _write(
            tmp_path,
            {
                "src/ui/index.ts": self.BARREL,
                "src/ui/Button.ts": "export function Button() { return 1; }\n",
                "src/ui/Card.ts": "export default function Card() { return 2; }\n",
                "src/ui/format.ts": "export function fmt() { return 3; }\n",
                "src/ui/data.ts": "export function load() { return 4; }\n",
                "src/App.ts": app,
            },
        )

    def _app_calls(self, tmp_path, imports: str, body: str) -> list[str]:
        self._repo(tmp_path, f"{imports}\nexport function main() {{ {body} }}\n")
        return _resolved(tmp_path, "src/App.ts", "src.App.main")

    def test_named_reexport(self, tmp_path):
        calls = self._app_calls(tmp_path, "import { Button } from './ui';", "Button();")
        assert calls == ["src.ui.Button.Button"]

    def test_aliased_reexport(self, tmp_path):
        calls = self._app_calls(tmp_path, "import { Btn } from './ui';", "Btn();")
        assert calls == ["src.ui.Button.Button"]

    def test_default_reexport(self, tmp_path):
        calls = self._app_calls(tmp_path, "import { Card } from './ui';", "Card();")
        assert calls == ["src.ui.Card.Card"]

    def test_star_reexport(self, tmp_path):
        calls = self._app_calls(tmp_path, "import { fmt } from './ui';", "fmt();")
        assert calls == ["src.ui.format.fmt"]

    def test_namespace_reexport(self, tmp_path):
        calls = self._app_calls(tmp_path, "import { U } from './ui';", "U.fmt();")
        assert calls == ["src.ui.format.fmt"]

    def test_import_then_export(self, tmp_path):
        calls = self._app_calls(tmp_path, "import { load } from './ui';", "load();")
        assert calls == ["src.ui.data.load"]

    def test_namespace_import_of_barrel(self, tmp_path):
        calls = self._app_calls(tmp_path, "import * as ui from './ui';", "ui.Button();")
        assert calls == ["src.ui.Button.Button"]

    def test_tsx_consumer_of_ts_barrel(self, tmp_path):
        self._repo(tmp_path, "export function unused() { return 0; }\n")
        _write(
            tmp_path,
            {
                "src/Page.tsx": (
                    "import { Button } from './ui';\n"
                    "export function Page() { Button(); return null; }\n"
                )
            },
        )
        assert _resolved(tmp_path, "src/Page.tsx", "src.Page.Page") == ["src.ui.Button.Button"]

    def test_same_alias_in_two_files_resolves_per_file(self, tmp_path):
        _write(
            tmp_path,
            {
                "src/x.ts": "export function run() { return 1; }\n",
                "src/y.ts": "export function run() { return 2; }\n",
                "src/a.ts": "import { run } from './x';\nexport function useA() { run(); }\n",
                "src/b.ts": "import { run } from './y';\nexport function useB() { run(); }\n",
            },
        )
        calls = _calls(tmp_path)
        assert calls["src.a.useA"] == ["src.x.run"]
        assert calls["src.b.useB"] == ["src.y.run"]

    def test_external_reexports_are_ignored(self, tmp_path):
        _write(
            tmp_path,
            {"src/index.ts": "export { useState } from 'react';\nexport * from 'lodash';\n"},
        )
        assert TypeScriptParser().build_reexports(tmp_path) == ({}, {})


# ---------------------------------------------------------------------------
# Resolver API and incremental parity
# ---------------------------------------------------------------------------


def _fn(fid: str, file_path: str, calls: list[str]) -> FunctionChunk:
    return FunctionChunk(
        id=fid,
        name=fid.split(".")[-1],
        code="",
        docstring=None,
        start_line=1,
        end_line=1,
        parameters=[],
        decorators=[],
        file_path=file_path,
        calls=calls,
    )


class TestResolverImportScopes:
    MODULES = {"a": "a", "b": "b", "lib": "lib"}

    def test_imports_by_file_scopes_lookup(self):
        functions = [
            _fn("lib.helper", "lib.py", []),
            _fn("a.f", "a.py", ["helper"]),
            _fn("b.g", "b.py", ["helper"]),
        ]
        resolver = PythonCallResolver(
            functions,
            [],
            {},
            self.MODULES,
            imports_by_file={"a.py": {"helper": "lib.helper"}},
        )
        resolved = {f.id: f.calls for f in resolver.resolve_all_calls(max_workers=1)}
        assert resolved["a.f"] == ["lib.helper"]
        assert resolved["b.g"] == ["b.helper"]  # b.py never imported it

    def test_legacy_flat_imports_apply_to_every_file(self):
        functions = [_fn("lib.helper", "lib.py", []), _fn("b.g", "b.py", ["helper"])]
        resolver = PythonCallResolver(functions, [], {"helper": "lib.helper"}, self.MODULES)
        resolved = {f.id: f.calls for f in resolver.resolve_all_calls(max_workers=1)}
        assert resolved["b.g"] == ["lib.helper"]

    def test_resolver_with_scoped_imports_pickles(self):
        resolver = PythonCallResolver(
            [_fn("a.f", "a.py", [])],
            [],
            {},
            self.MODULES,
            imports_by_file={"a.py": {"x": "lib.x"}},
            star_exports={"pkg": ["pkg.util"]},
        )
        clone = pickle.loads(pickle.dumps(resolver))
        assert clone.imports_by_file == resolver.imports_by_file
        assert clone.star_exports == resolver.star_exports


class TestIncrementalParity:
    def test_incremental_parse_matches_full_parse(self, tmp_path):
        """Re-parsing one file against the rest of the snapshot must resolve its
        calls exactly as a full parse does: no other file's imports involved."""
        _write(
            tmp_path,
            {
                "pkg/__init__.py": "from pkg.util import helper\nfrom .models import *\n",
                "pkg/util.py": "def helper():\n    pass\n",
                "pkg/models.py": "class Model:\n    def save(self):\n        pass\n",
                "pkg/a.py": (
                    "from pkg import helper, Model\n\ndef use():\n    helper()\n    Model.save()\n"
                ),
                # Another file importing the same names differently.
                "pkg/b.py": "from pkg.util import helper as Model\n\ndef other():\n    Model()\n",
            },
        )
        full = {f.id: f.calls for f in parse_repository(str(tmp_path), max_workers=1).functions}
        snapshot = build_from_path(str(tmp_path), max_workers=1)
        partial = _parse_files(str(tmp_path), {"pkg/a.py"}, snapshot, max_workers=1)
        incremental = {f.id: f.calls for f in partial.functions}

        assert full["pkg.a.use"] == ["pkg.util.helper", "pkg.models.Model.save"]
        assert incremental["pkg.a.use"] == full["pkg.a.use"]
