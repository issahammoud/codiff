"""codiff map --impact and the MCP server."""

import asyncio
import subprocess

import pytest

from codiff.map.builder import build_map
from codiff.map.impact import render_impact, source_files


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _write(root, files):
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)


BASE = {
    "lib/__init__.py": "from lib.core import price\n",
    "lib/core.py": (
        "def price(amount):\n    return amount * 2\n\ndef legacy_rate():\n    return 3\n"
    ),
    "lib/internal.py": "def helper_value():\n    return 1\n",
    "app/shop.py": (
        "from lib import price\nfrom lib.core import legacy_rate\n\n"
        "HANDLERS = {'rate': legacy_rate}\n\n"
        "def checkout(x):\n    return price(x)\n"
    ),
    "tests/test_core.py": "from lib.core import price\n\ndef test_price():\n    assert price(1) == 2\n",
}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    root = tmp_path / "repo"
    _write(root, BASE)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "c1")
    return root


class TestImpact:
    def test_callers_mentions_and_tests(self, repo):
        desc, idx, _ = build_map(str(repo), max_workers=1)
        text = render_impact(
            desc, idx, "lib.core.legacy_rate", 2, str(repo), source_files(str(repo))
        )
        # Not called, but stored in a handler table: found by the name search.
        assert "app/shop.py:4" in text
        text = render_impact(desc, idx, "lib.core.price", 2, str(repo), source_files(str(repo)))
        assert "`checkout`" in text
        assert "`tests/test_core.py`" in text


class TestMcpServer:
    def test_tools_and_instructions(self):
        from codiff.mcp_server import mcp

        names = {t.name for t in asyncio.run(mcp.list_tools())}
        assert names == {
            "codiff_overview",
            "codiff_component",
            "codiff_function",
            "codiff_impact",
        }
        assert "codiff_impact" in (mcp.instructions or "")

    def test_tool_call_and_errors_as_text(self, repo):
        from codiff.mcp_server import mcp

        def call(name, args):
            content = asyncio.run(mcp.call_tool(name, args))
            blocks = content[0] if isinstance(content, tuple) else content
            return blocks[0].text

        assert "# `price`" in call("codiff_function", {"repo_path": str(repo), "name": "price"})
        assert "Impact of changing" in call(
            "codiff_impact", {"repo_path": str(repo), "name": "lib.core.price"}
        )
        err = call("codiff_component", {"repo_path": str(repo / "nope"), "component": "C1"})
        assert err.startswith("codiff error:")
