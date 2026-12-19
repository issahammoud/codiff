"""Resolution fixes found while mapping a large TypeScript + Python monorepo."""

import json

import pytest

from codiff.languages import parse_repository
from codiff.utils.files import is_test_file


def _write(root, files: dict[str, str]):
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return root


def _fns(root, workers=1):
    return {f.id: f for f in parse_repository(str(root), max_workers=workers).functions}


TSCONFIG = {
    "compilerOptions": {
        "paths": {
            "@acme/core": ["./libs/core/public-api.ts"],
            "@acme/core/sdk": ["./libs/core/sdk/public-api.ts"],
            "@app/*": ["./apps/main/*"],
        }
    }
}


@pytest.fixture
def ts_monorepo(tmp_path):
    return _write(
        tmp_path,
        {
            "tsconfig.base.json": json.dumps(TSCONFIG),
            "libs/core/public-api.ts": "export { slugify } from './src/text';\n",
            "libs/core/src/text.ts": "export function slugify(s: string) { return s; }\n",
            "libs/core/sdk/public-api.ts": "export { connect } from './client';\n",
            "libs/core/sdk/client.ts": "export function connect() { return 1; }\n",
            "apps/main/util.ts": "export function helper() { return 2; }\n",
            "apps/main/page.ts": (
                "import { slugify } from '@acme/core';\n"
                "import { connect } from '@acme/core/sdk';\n"
                "import { helper } from '@app/util';\n"
                "export function page() { slugify('x'); connect(); helper(); }\n"
            ),
        },
    )


class TestTsconfigAliases:
    @pytest.mark.parametrize("workers", [1, 2])
    def test_aliases_used_when_parsing_files(self, ts_monorepo, workers):
        calls = _fns(ts_monorepo, workers)["apps.main.page.page"].calls
        assert "apps.main.util.helper" in calls

    def test_exact_alias_followed_through_public_api_barrel(self, ts_monorepo):
        calls = _fns(ts_monorepo)["apps.main.page.page"].calls
        assert "libs.core.src.text.slugify" in calls

    def test_longer_exact_alias_not_captured_by_shorter(self, ts_monorepo):
        calls = _fns(ts_monorepo)["apps.main.page.page"].calls
        assert "libs.core.sdk.client.connect" in calls


class TestDotFolders:
    def test_external_import_does_not_resolve_into_dot_folder(self, tmp_path):
        root = _write(
            tmp_path,
            {
                "ui/.storybook/docs.ts": "export function docs() { return 1; }\n",
                "app/db.py": "import sqlalchemy as sa\n\ndef make():\n    return sa.Column()\n",
            },
        )
        fn = _fns(root)["app.db.make"]
        assert not any("storybook" in c for c in fn.calls)


class TestResolverBookkeeping:
    def test_duplicate_ids_are_all_resolved(self, tmp_path):
        root = _write(
            tmp_path,
            {
                "m.py": (
                    "def helper():\n    return 1\n\n"
                    "if True:\n    def run():\n        return helper()\nelse:\n"
                    "    def run():\n        return helper()\n"
                )
            },
        )
        runs = [f for f in parse_repository(str(root), max_workers=1).functions if f.id == "m.run"]
        assert len(runs) == 2
        # Both definitions survive (one used to be replaced by the other) ...
        assert len({f.start_line for f in runs}) == 2
        # ... and both are resolved.
        assert all(f.calls == ["m.helper"] for f in runs)

    def test_unresolved_and_guessed_calls_are_recorded(self, tmp_path):
        root = _write(
            tmp_path,
            {
                "a.py": "class Theme:\n    def warning(self):\n        return 1\n",
                "b.py": "def go(log):\n    log.warning('x')\n    mystery()\n",
            },
        )
        go = _fns(root)["b.go"]
        assert go.unresolved_calls == ["mystery"]
        assert go.guessed_calls == ["a.Theme.warning"]
        assert "a.Theme.warning" in go.calls  # diff behaviour unchanged


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/app/button.spec.ts", True),
        ("src/app/button.test.tsx", True),
        ("src/app/button.ts", False),
        ("src/app/specs.ts", False),
    ],
)
def test_js_test_file_conventions(path, expected):
    assert is_test_file(path) is expected


class TestDottedFileNames:
    """Angular-style names: the dot in ``x.facade.ts`` is not an extension."""

    def test_import_from_dotted_file(self, tmp_path):
        root = _write(
            tmp_path,
            {
                "lib/config/config.facade.ts": "export function load() { return 1; }\n",
                "lib/config/config.actions.ts": "export function load() { return 2; }\n",
                "lib/page.ts": (
                    "import { load } from './config/config.facade';\n"
                    "export function page() { load(); }\n"
                ),
            },
        )
        assert _fns(root)["lib.page.page"].calls == ["lib.config.config.facade.load"]

    def test_reexport_from_dotted_file(self, tmp_path):
        root = _write(
            tmp_path,
            {
                "lib/config/config.facade.ts": "export function load() { return 1; }\n",
                "lib/config/config.actions.ts": "export function load() { return 2; }\n",
                "lib/public-api.ts": "export { load } from './config/config.facade';\n",
                "app/page.ts": (
                    "import { load } from '../lib/public-api';\n"
                    "export function page() { load(); }\n"
                ),
            },
        )
        assert _fns(root)["app.page.page"].calls == ["lib.config.config.facade.load"]

    def test_unknown_relative_import_is_not_guessed(self, tmp_path):
        root = _write(
            tmp_path,
            {
                "lib/util.ts": "export function load() { return 1; }\n",
                "app/page.ts": (
                    "import { load } from './missing/util';\nexport function page() { load(); }\n"
                ),
            },
        )
        # No module is guessed from the last path segment ("util").
        assert "lib.util.load" not in _fns(root)["app.page.page"].calls


class TestAttributeArguments:
    @pytest.mark.parametrize("workers", [1, 2])
    def test_external_property_does_not_match_by_name(self, tmp_path, workers):
        root = _write(
            tmp_path,
            {
                "lock.py": "class Lock:\n    @property\n    def name(self): return 'lock'\n",
                "app.py": (
                    "from pathlib import Path\n"
                    "def run(entry):\n"
                    "    relative = Path(entry)\n"
                    "    inspect(relative.name)\n"
                    "    digest(entry, relative.name)\n"
                ),
            },
        )
        run = _fns(root, workers)["app.run"]
        assert "lock.Lock.name" not in run.calls
        assert run.unresolved_calls.count("relative.name") == 2

    def test_known_references_and_actual_calls_still_resolve(self, tmp_path):
        root = _write(
            tmp_path,
            {
                "app.py": (
                    "class Handler:\n"
                    "    @property\n    def name(self): return 'handler'\n"
                    "    def handle(self): pass\n"
                    "def run(other):\n"
                    "    handler = Handler()\n"
                    "    register(handler.name, handler.handle)\n"
                    "    register(callback=other.handle)\n"
                    "    other.handle()\n"
                )
            },
        )
        run = _fns(root)["app.run"]
        assert "app.Handler.name" in run.calls
        assert run.calls.count("app.Handler.handle") == 2
        assert run.guessed_calls == ["app.Handler.handle"]
        assert "other.handle" in run.unresolved_calls


class TestSelfAttributeCalls:
    def test_attribute_is_not_the_callee(self, tmp_path):
        """``self._port.go()`` calls ``go`` on the attribute, not ``_port``."""
        root = _write(
            tmp_path,
            {
                # A function elsewhere happens to share the attribute's name.
                "b.py": "def _port():\n    return 1\n",
                "a.py": (
                    "class Svc:\n"
                    "    def __init__(self, port):\n        self._port = port\n\n"
                    "    def run(self):\n        return self._port.go(1)\n"
                ),
            },
        )
        run = _fns(root)["a.Svc.run"]
        assert "a.Svc._port" not in (run.calls or [])
        assert "self._port.go" in (run.unresolved_calls or [])

    def test_inherited_unknown_self_method_still_resolved(self, tmp_path):
        root = _write(
            tmp_path,
            {
                "a.py": (
                    "def helper():\n    return 1\n\n"
                    "class Svc(Base):\n    def run(self):\n        return self.helper()\n"
                ),
            },
        )
        assert "a.Svc.helper" in (_fns(root)["a.Svc.run"].calls or [])


class TestSameNamedClasses:
    def test_self_call_stays_in_own_class(self, tmp_path):
        body = (
            "export class Tip {\n  cancel() { return 1; }\n  hide() { return this.cancel(); }\n}\n"
        )
        root = _write(tmp_path, {"a/tip.ts": body, "b/tip.ts": body})
        fns = _fns(root)
        assert fns["a.tip.Tip.hide"].calls == ["a.tip.Tip.cancel"]
        assert fns["b.tip.Tip.hide"].calls == ["b.tip.Tip.cancel"]
