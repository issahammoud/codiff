"""codiff map: clustering, call classification, component description, rendering."""

import json
import random
import subprocess
from collections import Counter

import pytest

from codiff.map.builder import build_map, cluster_files, folder_alignment
from codiff.map.calls import classify_call
from codiff.map.cluster import louvain
from codiff.map.render import render_component, render_function, render_overview


def _write(root, files: dict[str, str]):
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return root


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _clique(names, w=1.0):
    g = {n: {} for n in names}
    for a in names:
        for b in names:
            if a != b:
                g[a][b] = w
    return g


# ---------------------------------------------------------------------------
# Louvain
# ---------------------------------------------------------------------------


class TestLouvain:
    def _two_cliques(self):
        g = _clique(["a1", "a2", "a3", "a4"])
        g.update(_clique(["b1", "b2", "b3", "b4"]))
        g["a1"]["b1"] = g["b1"]["a1"] = 0.2
        return g

    def test_separates_two_cliques(self):
        comm = louvain(self._two_cliques())
        assert len({comm[n] for n in ("a1", "a2", "a3", "a4")}) == 1
        assert len({comm[n] for n in ("b1", "b2", "b3", "b4")}) == 1
        assert comm["a1"] != comm["b1"]

    def test_independent_of_insertion_order(self):
        g = self._two_cliques()
        expected = louvain(g)
        for seed in range(5):
            keys = list(g)
            random.Random(seed).shuffle(keys)
            shuffled = {k: dict(sorted(g[k].items(), reverse=seed % 2 == 0)) for k in keys}
            assert louvain(shuffled) == expected

    def test_empty_and_edgeless(self):
        assert louvain({}) == {}
        assert louvain({"x": {}, "y": {}}) == {"x": 0, "y": 1}


class TestClusterFiles:
    def test_small_group_folds_into_strongest_neighbour(self):
        g = _clique(["a/1", "a/2", "a/3", "a/4"])
        g.update(_clique(["b/1", "b/2", "b/3", "b/4"]))
        g["x/lonely"] = {"a/1": 1.0}
        g["a/1"]["x/lonely"] = 1.0
        groups = cluster_files(g)
        owner = next(grp for grp in groups if "x/lonely" in grp)
        assert "a/1" in owner

    def test_unlinked_file_placed_by_folder(self):
        g = _clique(["pkg/a.py", "pkg/b.py", "pkg/c.py"])
        g.update(_clique(["other/a.py", "other/b.py", "other/c.py"]))
        g["pkg/__init__.py"] = {}
        g["elsewhere/script.py"] = {}
        placed: set[str] = set()
        groups = cluster_files(g, placed_by_folder=placed)
        pkg = next(grp for grp in groups if "pkg/a.py" in grp)
        assert "pkg/__init__.py" in pkg
        # elsewhere/ has no owner and the repo root is not one: it stays
        # unplaced rather than being given to an arbitrary component.
        assert placed == {"pkg/__init__.py"}
        assert groups[-1] == ["elsewhere/script.py"]

    def test_folder_placement_needs_same_language(self):
        g = _clique(["web/a.ts", "web/b.ts", "web/c.ts"])
        g.update(_clique(["api/a.py", "api/b.py", "api/c.py"]))
        g["web/tool.py"] = {}
        placed: set[str] = set()
        groups = cluster_files(g, placed_by_folder=placed)
        web = next(grp for grp in groups if "web/a.ts" in grp)
        assert "web/tool.py" not in web
        assert "web/tool.py" not in placed


# ---------------------------------------------------------------------------
# Call classification
# ---------------------------------------------------------------------------


class TestClassifyCall:
    def classify(self, raw, path="a.py", imports=None, names=("helper", "get", "Model")):
        located = {"pkg.util": "pkg/util.py"}
        return classify_call(
            raw,
            path,
            imports or {},
            lambda p: located.get(p.rsplit(".", 1)[0]) or located.get(p),
            {"Model": "pkg/models.py"},
            frozenset(names),
        )

    def test_imported_from_repo_is_internal(self):
        assert self.classify("helper", imports={"helper": "pkg.util.helper"}) == (
            "internal",
            "pkg/util.py",
        )

    def test_imported_from_outside_is_external(self):
        assert self.classify("helper", imports={"helper": "requests.helper"}) == ("external", None)

    def test_name_not_in_repo_is_external(self):
        assert self.classify("os.walk") == ("external", None)
        assert self.classify("rel") == ("external", None)

    def test_builtins_are_external(self):
        assert self.classify("len", names=("len",)) == ("external", None)
        assert self.classify("setTimeout", path="a.ts", names=("setTimeout",)) == (
            "external",
            None,
        )

    def test_builtin_method_on_untyped_receiver_is_external(self):
        assert self.classify("items.get") == ("external", None)

    def test_unambiguous_class_is_internal(self):
        assert self.classify("Model") == ("internal", "pkg/models.py")

    def test_ambiguous_repo_name_is_unknown(self):
        assert self.classify("helper") == ("unknown", None)
        assert self.classify("self.helper") == ("unknown", None)
        assert self.classify("thing.helper") == ("unknown", None)


# ---------------------------------------------------------------------------
# Folder alignment
# ---------------------------------------------------------------------------


class TestFolderAlignment:
    def test_reports_leaf_split_only(self):
        files = [f"src/core/m{i}.py" for i in range(10)] + [f"src/web/v{i}.py" for i in range(10)]
        comp_of = {f: ("C1" if i < 5 else "C2") for i, f in enumerate(files[:10])}
        comp_of.update({f: "C3" for f in files[10:]})
        rows = folder_alignment(files, comp_of)["split_folders"]
        assert [r["dir"] for r in rows] == ["src/core"]  # src splits only because core does
        assert rows[0]["components"] == {"C1": 5, "C2": 5}


# ---------------------------------------------------------------------------
# End to end
# ---------------------------------------------------------------------------


@pytest.fixture
def mapped_repo(tmp_path):
    """Two tightly coupled packages joined by one call, plus an entry point."""
    files = {
        "app/__init__.py": "",
        "app/billing/__init__.py": "",
        "app/billing/invoice.py": (
            "from app.billing.tax import rate\nfrom app.billing.money import Money\n\n"
            "def total(x):\n    return Money(x * rate())\n\n"
            "def render(x):\n    return str(total(x))\n"
        ),
        "app/billing/tax.py": "from app.billing.money import Money\n\ndef rate():\n    return 1.2\n",
        "app/billing/money.py": (
            "class Money:\n    def __init__(self, v):\n        self.v = v\n\n"
            "def fmt(m):\n    return str(m.v)\n"
        ),
        "app/users/__init__.py": "",
        "app/users/model.py": "class User:\n    def __init__(self, n):\n        self.n = n\n",
        "app/users/store.py": (
            "from app.users.model import User\n\ndef load(n):\n    return User(n)\n\n"
            "def save(u):\n    return u\n"
        ),
        "app/users/service.py": (
            "from app.users.store import load, save\nfrom app.billing.invoice import render\n\n"
            "def signup(n):\n    u = load(n)\n    save(u)\n    return render(1)\n"
        ),
        "app/main.py": (
            "from app.users.service import signup\n\n"
            "def main():\n    signup('x')\n\n"
            "if __name__ == '__main__':\n    main()\n"
        ),
        "tests/test_users.py": "from app.users.store import load\n\ndef test_load():\n    load(1)\n",
    }
    root = _write(tmp_path / "repo", files)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "c1")
    return root


class TestBuildMap:
    def test_components_follow_coupling(self, mapped_repo):
        desc, _, components = build_map(str(mapped_repo), max_workers=1)
        comp_of = {f: i for i, fs in enumerate(components) for f in fs}
        billing = {comp_of[f"app/billing/{m}.py"] for m in ("invoice", "tax", "money")}
        users = {comp_of[f"app/users/{m}.py"] for m in ("model", "store")}
        assert len(billing) == 1 and len(users) == 1
        assert billing != users

    def test_tests_excluded_by_default(self, mapped_repo):
        desc, idx, _ = build_map(str(mapped_repo), max_workers=1)
        assert not any(f.startswith("tests/") for f in idx.files)
        desc, idx, _ = build_map(str(mapped_repo), include_tests=True, max_workers=1)
        assert "tests/test_users.py" in idx.files

    def test_interface_and_entry_points(self, mapped_repo):
        desc, idx, components = build_map(str(mapped_repo), max_workers=1)
        billing = next(c for c in desc["components"] if "app/billing/invoice.py" in c["file_list"])
        assert "app.billing.invoice.render" in [i["id"] for i in billing["interface"]]
        all_entries = [e for c in desc["components"] for e in c["entry_points"]]
        main = next(e for e in all_entries if e["id"] == "app.main.main")
        assert "main / script" in main["hints"]
        assert main["reaches"] >= 5

    def test_coverage_counts(self, mapped_repo):
        desc, _, _ = build_map(str(mapped_repo), max_workers=1)
        calls = desc["summary"]["calls"]
        assert calls["unknown"] == 0
        assert calls["coverage"] == 1.0
        assert calls["external"] >= 2  # str(...)

    def test_scope_paths(self, mapped_repo):
        _, idx, _ = build_map(str(mapped_repo), paths=["app/users"], max_workers=1)
        assert all(f.startswith("app/users/") for f in idx.files)

    def test_deterministic_and_json_serialisable(self, mapped_repo):
        a, _, _ = build_map(str(mapped_repo), max_workers=1)
        b, _, _ = build_map(str(mapped_repo), max_workers=2)
        assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)

    def test_at_ref(self, mapped_repo):
        (mapped_repo / "app/extra.py").write_text("def extra():\n    pass\n")
        _, idx, _ = build_map(str(mapped_repo), ref="HEAD", max_workers=1)
        assert "app/extra.py" not in idx.files
        _, idx, _ = build_map(str(mapped_repo), max_workers=1)
        assert "app/extra.py" in idx.files

    def test_guessed_calls_are_not_drawn(self, tmp_path):
        root = _write(
            tmp_path,
            {
                "a.py": "class Theme:\n    def warning(self):\n        return 1\n",
                "b.py": "import logging\nlog = logging.getLogger()\n\ndef go():\n    log.warning('x')\n",
            },
        )
        desc, idx, _ = build_map(str(root), max_workers=1)
        assert not idx.functions["b.go"].callees
        assert idx.functions["b.go"].stats.guessed == 1


class TestRender:
    def test_overview(self, mapped_repo):
        desc, _, _ = build_map(str(mapped_repo), max_workers=1)
        md = render_overview(desc)
        assert md.startswith("# Code map: repo")
        assert "evidence, not ground truth" in md
        assert "```mermaid" in md

    def test_component_and_function(self, mapped_repo):
        desc, idx, _ = build_map(str(mapped_repo), max_workers=1)
        cid = next(c["id"] for c in desc["components"] if "app/billing/tax.py" in c["file_list"])
        md = render_component(desc, idx, cid)
        assert "app/billing/tax.py" in md
        assert "No component" in render_component(desc, idx, "C99")

        md = render_function(desc, idx, "render")
        assert "app.billing.invoice.render" in md
        assert "Known callers (1)" in md and "signup" in md
        assert "No function" in render_function(desc, idx, "nope")


# ---------------------------------------------------------------------------
# Evidence of use
# ---------------------------------------------------------------------------


class TestUseEvidence:
    def test_decorator_registration_is_not_a_call(self, tmp_path):
        root = _write(
            tmp_path,
            {
                "reg.py": "def route(fn):\n    return fn\n",
                "views.py": "from reg import route\n\n@route\ndef home():\n    return 1\n",
            },
        )
        desc, idx, _ = build_map(str(root), max_workers=1)
        assert not idx.functions["reg.route"].callees
        assert not idx.functions["views.home"].callers
        entries = [e for c in desc["components"] for e in c["entry_points"]]
        home = next(e for e in entries if e["id"] == "views.home")
        assert "wrapped by repo decorator route" in home["hints"]
        # The decorator itself is used, not an entry point.
        assert idx.decorator_uses["reg.route"] == 1
        assert "reg.route" not in [e["id"] for e in entries]


# ---------------------------------------------------------------------------
# Indirect use: name references, interfaces, typed attributes, decorators
# ---------------------------------------------------------------------------


def _mapped(tmp_path, files):
    root = _write(tmp_path / "repo", files)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "c1")
    return root


def _entries(desc):
    return {e["id"] for c in desc["components"] for e in c["entry_points"]}


_PORTS = {
    "ports.py": (
        "from typing import Protocol\n\n"
        "class Parser(Protocol):\n"
        "    def parse_doc(self, name: str) -> str: ...\n"
    ),
    "impl.py": (
        "class FastParser:\n    def parse_doc(self, name: str) -> str:\n        return name\n\n"
        "class Unrelated:\n    def parse_doc(self, other: int) -> str:\n        return ''\n"
    ),
    "svc.py": (
        "from ports import Parser\n\n"
        "class Reader:\n"
        "    def __init__(self, parser: 'Parser | None') -> None:\n"
        "        self._parser = parser\n\n"
        "    def read(self, name):\n        return self._parser.parse_doc(name)\n\n"
        "def build(*, reader: Reader):\n"
        "    def handler():\n        return reader.read('x')\n"
        "    return handler\n"
    ),
}


class TestIndirectUse:
    def test_handler_table_reference_is_a_use(self, tmp_path):
        root = _mapped(
            tmp_path,
            {
                "writers/docx_writer.py": "def write_docx(doc):\n    return doc\n",
                "writers/__init__.py": (
                    "from writers.docx_writer import write_docx\n__all__ = ['write_docx']\n"
                ),
                "export.py": (
                    "from writers.docx_writer import write_docx\n\n"
                    "WRITERS = {'docx': write_docx}\n\n"
                    "def export(kind, doc):\n    return WRITERS[kind](doc)\n"
                ),
            },
        )
        desc, idx, _ = build_map(str(root), max_workers=1)
        fid = "writers.docx_writer.write_docx"
        assert idx.name_refs[fid] == (1, 0)  # export.py; not the barrel, not imports
        assert fid not in _entries(desc)

    def test_barrel_mention_alone_is_not_a_use(self, tmp_path):
        root = _mapped(
            tmp_path,
            {
                "pkg/impl.py": "def lonely_helper():\n    return 1\n",
                "pkg/__init__.py": (
                    "from pkg.impl import (\n    lonely_helper,\n)\n__all__ = [\n"
                    "    'lonely_helper',\n]\n"
                ),
            },
        )
        _, idx, _ = build_map(str(root), max_workers=1)
        assert "pkg.impl.lonely_helper" not in idx.name_refs

    def test_typed_attribute_call_and_protocol_implementations(self, tmp_path):
        root = _mapped(tmp_path, _PORTS)
        desc, idx, _ = build_map(str(root), max_workers=1)
        assert "ports.Parser.parse_doc" in idx.functions["svc.Reader.read"].callees
        # Structural match needs the protocol's parameters: Unrelated differs.
        assert idx.implementations["ports.Parser.parse_doc"] == ["impl.FastParser.parse_doc"]
        assert "impl.FastParser.parse_doc" not in _entries(desc)
        text = render_function(desc, idx, "Parser.parse_doc")
        assert "Implemented by" in text and "FastParser.parse_doc" in text

    def test_closure_call_backed_by_enclosing_parameter(self, tmp_path):
        root = _mapped(tmp_path, _PORTS)
        _, idx, _ = build_map(str(root), max_workers=1)
        assert "svc.Reader.read" in idx.functions["svc.build.handler"].callees

    def test_common_one_method_protocol_not_matched_structurally(self, tmp_path):
        root = _mapped(
            tmp_path,
            {
                "ports.py": (
                    "from typing import Protocol\n\nclass Getter(Protocol):\n"
                    "    def get(self, key): ...\n"
                ),
                "a.py": "class Cache:\n    def get(self, key):\n        return key\n",
            },
        )
        _, idx, _ = build_map(str(root), max_workers=1)
        assert "ports.Getter.get" not in idx.implementations

    def test_explicit_subclass_override_is_used(self, tmp_path):
        root = _mapped(
            tmp_path,
            {
                "base.py": "class Extension:\n    def install(self, app):\n        pass\n",
                "ext.py": (
                    "from base import Extension\n\nclass Fancy(Extension):\n"
                    "    def install(self, app):\n        return app\n"
                ),
            },
        )
        desc, idx, _ = build_map(str(root), max_workers=1)
        assert idx.implementations["base.Extension.install"] == ["ext.Fancy.install"]
        assert "ext.Fancy.install" not in _entries(desc)

    def test_function_view_lists_every_call(self, tmp_path):
        root = _mapped(
            tmp_path,
            {
                "lib.py": "def helper():\n    return 1\n",
                "main.py": (
                    "import json\nfrom lib import helper\n\n"
                    "def run(x):\n    helper()\n    helper()\n    json.dumps(x)\n"
                    "    return x.mystery()\n"
                ),
            },
        )
        desc, idx, _ = build_map(str(root), max_workers=1)
        text = render_function(desc, idx, "main.run")
        assert "## Calls in its body (4)" in text
        assert "`helper` (lib.py:1" in text and "×2" in text
        assert "`json.dumps`" in text


class TestHelpers:
    def test_type_name(self):
        from codiff.map.builder import _type_name

        assert _type_name('"Port | None"') == "Port"
        assert _type_name("Optional[Repo]") == "Repo"
        assert _type_name("TaskRunners[R]") == "TaskRunners"
        assert _type_name("null | Store<T>") == "Store"
        assert _type_name("None") is None

    def test_without_imports(self):
        from codiff.map.builder import _without_imports

        src = (
            "from a import (\n    x,\n    y,\n)\nimport b\n__all__ = [\n    'x',\n]\n"
            "import {\n  z,\n} from './z';\nexport { w } from './w';\nTABLE = {'x': x}\n"
        )
        assert _without_imports(src).strip() == "TABLE = {'x': x}"

    def test_layers(self):
        from codiff.map.builder import _layers

        files = [f"f{i}/api/routes.py" for i in range(5)] + ["a/__init__.py", "a/x.py"]
        assert _layers(files) == [{"name": "routes.py", "files": 5}]
        assert _layers(["a/user.service.ts", "b/team.service.ts", "c/x.service.ts"]) == [
            {"name": "*.service.ts", "files": 3}
        ]

    def test_cross_language_cochange_is_weaker(self):
        from codiff.map.builder import CROSS_LANGUAGE_COCHANGE, RepoIndex, file_graph
        from codiff.map.calls import CallStats

        idx = RepoIndex(
            files=["a.py", "b.py", "c.ts"],
            file_lines={},
            file_summaries={},
            functions={},
            fns_by_file={},
            call_w={},
            import_w={},
            cochange={("a.py", "b.py"): 1.0, ("a.py", "c.ts"): 1.0},
            cochange_commits=1,
            exported=set(),
            decorated_by={},
            decorator_uses={},
            dynamic_names=Counter(),
            stats=CallStats(),
            duplicate_ids=0,
        )
        g = file_graph(idx)
        assert g["a.py"]["c.ts"] == pytest.approx(g["a.py"]["b.py"] * CROSS_LANGUAGE_COCHANGE)


class TestCache:
    def test_cache_hit_and_map_id(self, mapped_repo, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        a, _, _ = build_map(str(mapped_repo), max_workers=1, use_cache=True)
        assert list((tmp_path / "cache" / "codiff" / "map").glob("*.pickle"))
        b, _, _ = build_map(str(mapped_repo), max_workers=1, use_cache=True)
        assert a == b and a["summary"]["map_id"]
        (mapped_repo / "app" / "main.py").write_text("def main():\n    return 2\n")
        c, _, _ = build_map(str(mapped_repo), max_workers=1, use_cache=True)
        assert c["summary"]["map_id"] != a["summary"]["map_id"]
        d, _, _ = build_map(str(mapped_repo), paths=["app/users"], max_workers=1, use_cache=True)
        assert d["summary"]["map_id"] != c["summary"]["map_id"]


class TestMixedLanguages:
    def test_blind_spot_note(self, tmp_path):
        root = _mapped(
            tmp_path,
            {
                "api/a.py": "def a():\n    return b()\n\ndef b():\n    return 1\n",
                "web/w.ts": "export function w() { return v(); }\nfunction v() { return 1; }\n",
            },
        )
        desc, _, _ = build_map(str(root), max_workers=1)
        assert "Between languages" in render_overview(desc)


# ---------------------------------------------------------------------------
# Resolution across files and languages
# ---------------------------------------------------------------------------


class TestCrossFileResolution:
    def test_protected_base_method_resolves_through_subclass(self, tmp_path):
        root = _mapped(
            tmp_path,
            {
                "base.py": "class Base:\n    def _hook(self):\n        return 1\n",
                "child.py": (
                    "from base import Base\n\nclass Child(Base):\n"
                    "    def run(self):\n        return self._hook()\n"
                ),
            },
        )
        _, idx, _ = build_map(str(root), max_workers=1)
        assert "child.Child.run" in idx.functions["base.Base._hook"].callers

    def test_no_cross_language_imports(self, tmp_path):
        root = _mapped(
            tmp_path,
            {
                "lib/text.ts": "export function t() { return 1; }\n",
                "lib/text.py": "def t():\n    return 1\n",
                "app.py": "from lib.text import t\n\ndef go():\n    return t()\n",
            },
        )
        _, idx, _ = build_map(str(root), max_workers=1)
        assert all(a.endswith(".py") == b.endswith(".py") for a, b in idx.import_w)
