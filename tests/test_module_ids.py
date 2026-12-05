"""Python module ids strip only the trailing ``.py``.

They used to be built with ``replace(".py", "")``, which also removed ``.py``
from the middle of a path or name: ``languages/python/x.py`` became
``languagesthon.x``, and a method ``pytest_hook`` lost its ``.py`` too. Ids
then did not match the module map, so calls inside such files never resolved.
"""

import pytest

from codiff.export.terminal import _display_name
from codiff.languages import parse_repository
from codiff.languages.python.parser import PythonParser
from codiff.schema.diff import NodeInfo


def _write(root, files: dict[str, str]):
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return root


def _parse(root):
    parsed = parse_repository(str(root), max_workers=1)
    return {f.id: f for f in parsed.functions}, {c.id for c in parsed.classes}


class TestFileToModuleId:
    @pytest.mark.parametrize(
        ("rel", "expected"),
        [
            ("pkg/mod.py", "pkg.mod"),
            ("pkg/__init__.py", "pkg.__init__"),
            ("languages/python/resolver.py", "languages.python.resolver"),
            ("pydantic_app/pyutils.py", "pydantic_app.pyutils"),
            ("pkg/copy.pyx.py", "pkg.copy.pyx"),
            ("top.py", "top"),
        ],
    )
    def test_only_trailing_extension_is_stripped(self, rel, expected):
        assert PythonParser().file_to_module_id(rel) == expected


class TestIdsInPyFolders:
    FILES = {
        "app/__init__.py": "",
        "app/python/__init__.py": "",
        "app/python/core.py": (
            "from .helpers import fmt\n\n"
            "class Pyramid:\n"
            "    def pytest_hook(self):\n"
            "        return self.python_name()\n\n"
            "    def python_name(self):\n"
            "        return fmt()\n\n"
            "def run():\n"
            "    return local()\n\n"
            "def local():\n"
            "    return Pyramid()\n"
        ),
        "app/python/helpers.py": "def fmt():\n    return ''\n",
        "app/main.py": "from app.python.core import run\n\ndef main():\n    run()\n",
    }

    def test_function_and_class_ids(self, tmp_path):
        functions, classes = _parse(_write(tmp_path, self.FILES))
        assert {
            "app.python.core.Pyramid.pytest_hook",
            "app.python.core.Pyramid.python_name",
            "app.python.core.run",
            "app.python.core.local",
            "app.python.helpers.fmt",
        } <= set(functions)
        assert "app.python.core.Pyramid" in classes

    def test_same_file_call_resolves(self, tmp_path):
        functions, _ = _parse(_write(tmp_path, self.FILES))
        assert functions["app.python.core.run"].calls == ["app.python.core.local"]

    def test_self_method_call_resolves(self, tmp_path):
        functions, _ = _parse(_write(tmp_path, self.FILES))
        hook = functions["app.python.core.Pyramid.pytest_hook"]
        assert hook.calls == ["app.python.core.Pyramid.python_name"]

    def test_relative_import_resolves(self, tmp_path):
        functions, _ = _parse(_write(tmp_path, self.FILES))
        assert functions["app.python.core.Pyramid.python_name"].calls == ["app.python.helpers.fmt"]

    def test_absolute_import_into_py_folder_resolves(self, tmp_path):
        functions, _ = _parse(_write(tmp_path, self.FILES))
        assert functions["app.main.main"].calls == ["app.python.core.run"]


class TestTerminalDisplayName:
    def test_nested_function_in_py_folder(self, tmp_path):
        files = {
            "app/python/core.py": "def outer():\n    def inner():\n        pass\n    inner()\n",
        }
        functions, _ = _parse(_write(tmp_path, files))
        chunk = functions["app.python.core.outer.inner"]
        node = NodeInfo(
            function_id=chunk.id,
            name=chunk.name,
            file_path=chunk.file_path,
            class_name=None,
            parameters=[],
            return_type=None,
            calls=[],
            code="",
        )
        assert _display_name(node) == "outer.inner"
