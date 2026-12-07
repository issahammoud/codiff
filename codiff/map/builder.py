"""Build a code map: components, their interfaces and dependencies, entry points.

Everything here is *evidence*, not ground truth. The call graph misses calls
static analysis cannot follow, so every number that depends on it is reported
together with how much of the code it could actually see (coverage), and
conclusions such as "no callers" are worded as "no known callers".

Pipeline:
  1. parse the tree at a ref (or the working tree) with the normal codiff parser;
  2. build a file-level graph from three independent signals —
       calls    (resolved function calls, plus calls whose target file is known),
       imports  (module-level, robust to unresolved calls),
       co-change (files modified together in git history);
  3. cluster it with deterministic Louvain into components;
  4. describe each component: folders, interface, hubs, probable entry points,
     dependencies, coverage; and where components disagree with folders.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
from collections import Counter, defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from codiff.map.calls import _JS_METHODS, _PY_METHODS, CallStats, classify_call
from codiff.map.cluster import louvain
from codiff.map.cochange import cochange_weights
from codiff.schema import ClassChunk, FunctionChunk
from codiff.utils.files import is_test_file

# Small components are noise at the top level; they are folded into their
# most strongly connected neighbour.
MIN_COMPONENT_FILES = 3
# Components at least this big are split once more into subcomponents.
SUBCLUSTER_MIN_FILES = 40
COCHANGE_WEIGHT = 1.0
COCHANGE_CAP = 1.5
# Files in different languages that change together are usually a frontend and
# its backend: related, but not one component.
CROSS_LANGUAGE_COCHANGE = 0.25

_IDENT = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
# Decorators that change how a function is called, not who calls it.
_WRAPPING_DECORATORS = frozenset(
    """
    staticmethod classmethod property abstractmethod cached_property lru_cache cache
    wraps override overload contextmanager asynccontextmanager setter getter deleter
    dataclass final total_ordering singledispatch singledispatchmethod
    """.split()
)
_INTERFACE_BASES = frozenset({"Protocol", "ABC", "ABCMeta", "Interface"})
_SELF_PARAMS = frozenset({"self", "cls", "this"})


# ---------------------------------------------------------------------------
# Indexed repository
# ---------------------------------------------------------------------------


@dataclass
class _Fn:
    id: str
    name: str
    file: str
    line: int
    end_line: int
    class_name: str | None
    nested: str | None
    decorators: list[str]
    docstring: str | None
    callees: set[str] = field(default_factory=set)
    callers: set[str] = field(default_factory=set)
    stats: CallStats = field(default_factory=CallStats)
    # Every call made by the function, as (kind, target, file): kind is one of
    # resolved / internal / external / unknown / guessed; target is a function
    # id for resolved and guessed calls, the raw call text otherwise.
    call_log: list[tuple[str, str, str | None]] = field(default_factory=list)


@dataclass
class RepoIndex:
    """Parsed repository reduced to what the map needs, restricted to a scope."""

    files: list[str]  # in-scope source files, sorted
    file_lines: dict[str, int]
    file_summaries: dict[str, str]  # first sentence of the file's docstring / header comment
    functions: dict[str, _Fn]  # in-scope functions by id
    fns_by_file: dict[str, list[str]]
    call_w: dict[tuple[str, str], int]  # (src file, dst file) -> calls
    import_w: dict[tuple[str, str], int]  # (src file, dst file) -> imported names
    cochange: dict[tuple[str, str], float]
    cochange_commits: int
    exported: set[str]  # function ids re-exported by a package/barrel
    decorated_by: dict[str, list[str]]  # function id -> repo decorators applied to it
    decorator_uses: dict[str, int]  # decorator function id -> functions it decorates
    dynamic_names: Counter  # last segment of calls we could not place
    stats: CallStats
    duplicate_ids: int
    # Non-call references: where a function's (distinctive) name appears in
    # source outside a call we resolved — a callback, a dict of handlers, a
    # string used to load it. Function id -> (other files, extra uses in own file).
    name_refs: dict[str, tuple[int, int]] = field(default_factory=dict)
    # Interface method -> implementations (explicit subclasses, or classes that
    # structurally match a Protocol / ABC), and the reverse.
    implementations: dict[str, list[str]] = field(default_factory=dict)
    implements: dict[str, list[str]] = field(default_factory=dict)
    languages: dict[str, int] = field(default_factory=dict)  # files per language


_HEADER_SKIP = ("copyright", "license", "eslint", "prettier", "@ts-", "noqa", "type:", "!/")


def file_summary(head: str) -> str | None:
    """First sentence of a file's docstring or leading comment, if any.

    Language-agnostic: a Python module docstring, a ``/** … */`` or ``/* … */``
    block, or leading ``//`` / ``#`` comment lines. Licence banners, shebangs
    and tool pragmas are skipped.
    """
    text = head.lstrip("\ufeff")
    lines = text.split("\n")
    i = 0
    while i < len(lines) and (
        not lines[i].strip() or lines[i].startswith("#!") or "coding" in lines[i][:20]
    ):
        i += 1
    rest = "\n".join(lines[i:]).lstrip()
    body = ""
    for quote in ('"""', "'''"):
        if rest.startswith(quote) or rest[1:].startswith(quote) and rest[0] in "rRuU":
            start = rest.index(quote) + 3
            end = rest.find(quote, start)
            body = rest[start : end if end != -1 else None]
            break
    else:
        if rest.startswith("/*"):
            end = rest.find("*/")
            body = "\n".join(
                ln.strip().lstrip("*").strip()
                for ln in rest[2 : end if end != -1 else None].split("\n")
            )
        elif rest.startswith(("//", "#")):
            collected = []
            for ln in rest.split("\n"):
                ln = ln.strip()
                if not ln.startswith(("//", "#")):
                    break
                collected.append(ln.lstrip("/#").strip())
            body = "\n".join(collected)
    paragraph = body.strip().split("\n\n")[0].replace("\n", " ").strip()
    if not paragraph or any(paragraph.lower().startswith(p) for p in _HEADER_SKIP):
        return None
    sentence = paragraph.split(". ")[0].rstrip(".")
    return sentence[:160] + ("…" if len(sentence) > 160 else "")


def index_repository(
    repo_path: str,
    ref: str | None = None,
    include_tests: bool = False,
    paths: list[str] | None = None,
    max_workers: int = 4,
) -> RepoIndex:
    from codiff.diff.snapshot import tree_at
    from codiff.languages import parse_repository, source_parsers
    from codiff.utils.git import load_gitignore

    with tree_at(repo_path, ref) as root:
        parsed = parse_repository(root, max_workers=max_workers)
        gitignore = load_gitignore(root)
        module_to_file: dict[str, str] = {}
        all_files: list[str] = []
        for parser in source_parsers():
            for rel, _ in parser.iter_source_files(Path(root), gitignore):
                module_to_file[parser.file_to_module_id(rel)] = rel
                all_files.append(rel)
        file_lines = {}
        file_summaries: dict[str, str] = {}
        # Identifiers worth looking up as non-call references: function
        # names. Counted per file, outside tests.
        wanted = {f.name for f in parsed.functions if len(f.name) >= 3}
        tokens: dict[str, Counter] = {}
        for rel in all_files:
            try:
                with open(os.path.join(root, rel), "rb") as fh:
                    data = fh.read()
            except OSError:
                file_lines[rel] = 0
                continue
            file_lines[rel] = data.count(b"\n") + 1
            text = data.decode("utf-8", errors="ignore")
            summary = file_summary(text[:4000])
            if summary:
                file_summaries[rel] = summary
            if not is_test_file(rel):
                tokens[rel] = Counter(
                    t for t in _IDENT.findall(_without_imports(text)) if t in wanted
                )

    def in_scope(rel: str) -> bool:
        if not include_tests and is_test_file(rel):
            return False
        if paths and not any(rel == p or rel.startswith(p.rstrip("/") + "/") for p in paths):
            return False
        return True

    scope = sorted(f for f in set(all_files) if in_scope(f))
    scope_set = set(scope)
    modules_dict = parsed.modules_dict

    locate_cache: dict[str, str | None] = {}

    def locate(path: str) -> str | None:
        """Map a dotted path (module, module.attr, package.name) to a repo file."""
        if path in locate_cache:
            return locate_cache[path]
        parts = path.split(".")
        found = None
        for k in range(len(parts), 0, -1):
            cand = ".".join(parts[:k])
            for key in (cand, cand + ".__init__", cand + ".index"):
                if key in module_to_file:
                    found = module_to_file[key]
                    break
            if found:
                break
            mod = modules_dict.get(cand)
            if mod and mod in module_to_file and k == len(parts):
                found = module_to_file[mod]
                break
        locate_cache[path] = found
        return found

    # Functions (ids can repeat: overloads, conditional definitions).
    fid_file: dict[str, str] = {}
    seen_ids: Counter = Counter()
    for f in parsed.functions:
        seen_ids[f.id] += 1
        fid_file.setdefault(f.id, f.file_path)
    duplicate_ids = sum(n - 1 for n in seen_ids.values() if n > 1)

    # Unambiguous class names per language family, so a TypeScript call to
    # ``Table()`` is never matched to a Python class ``Table``.
    class_names: Counter = Counter((_lang(c.file_path), c.name) for c in parsed.classes)
    class_files: dict[str, dict[str, str]] = defaultdict(dict)
    for c in parsed.classes:
        if class_names[(_lang(c.file_path), c.name)] == 1:
            class_files[_lang(c.file_path)][c.name] = c.file_path

    functions: dict[str, _Fn] = {}
    raw_calls: dict[str, tuple[list[str], list[str], list[str], list[str]]] = {}
    for f in parsed.functions:
        if f.file_path not in scope_set:
            continue
        fn = functions.get(f.id)
        if fn is None:
            fn = functions[f.id] = _Fn(
                id=f.id,
                name=f.name,
                file=f.file_path,
                line=f.start_line,
                end_line=f.end_line,
                class_name=f.class_name,
                nested=f.nested,
                decorators=list(f.decorators or []),
                docstring=f.docstring,
            )
            raw_calls[f.id] = ([], [], [], [])
        raw_calls[f.id][0].extend(f.calls or [])
        raw_calls[f.id][1].extend(f.unresolved_calls or [])
        raw_calls[f.id][2].extend(f.guessed_calls or [])
        raw_calls[f.id][3].extend(f.decorates or [])

    repo_names = frozenset([f.name for f in parsed.functions] + [c.name for c in parsed.classes])
    imports_by_file = parsed.imports_by_file or {}
    call_w: dict[tuple[str, str], int] = defaultdict(int)
    total = CallStats()
    dynamic_names: Counter = Counter()

    decorated_by: dict[str, list[str]] = defaultdict(list)
    decorator_uses: Counter = Counter()
    file_module = {f: m for m, f in module_to_file.items()}
    attr_calls = _AttributeCalls(
        parsed.classes, parsed.functions, imports_by_file, locate, parsed.package_exports
    )
    for fid, (resolved, unresolved, guessed, decorates) in raw_calls.items():
        fn = functions[fid]
        st = fn.stats
        # Decorator registrations are not calls: drop them from the call list
        # and remember them as a hint on the decorated function.
        if decorates:
            skip = Counter(decorates)
            kept = []
            for callee in resolved:
                if skip[callee] > 0:
                    skip[callee] -= 1
                    decorated_by[callee].append(fn.name)
                    decorator_uses[fid] += 1
                else:
                    kept.append(callee)
            resolved = kept
        # A target matched on the method name alone (``logger.info`` → the
        # repo's only ``info`` method) is too often wrong to draw an edge.
        guessed_left = Counter(guessed)
        for callee in resolved:
            if guessed_left[callee] > 0 and not (
                callee in functions and attr_calls.confirms_guess(fn, functions[callee])
            ):
                guessed_left[callee] -= 1
                st.unknown += 1
                st.guessed += 1
                fn.call_log.append(("guessed", callee, fid_file.get(callee)))
                continue
            target_file = fid_file.get(callee)
            if target_file is None:
                # The resolver prefixes calls on local names with the module
                # (``chat.go()`` → ``<module>.chat.go``); try the local name's type.
                prefix = file_module.get(fn.file, "") + "."
                if callee.startswith(prefix) and callee.count(".") - prefix.count(".") == 1:
                    typed = attr_calls.resolve(callee[len(prefix) :], fn)
                    if typed is not None:
                        callee, target_file = typed, fid_file.get(typed)
            if target_file is not None:
                st.resolved += 1
                fn.call_log.append(("resolved", callee, target_file))
                if callee in functions and callee != fid:
                    fn.callees.add(callee)
                    functions[callee].callers.add(fid)
            else:
                target_file = locate(callee)
                if target_file is None:
                    st.external += 1
                    fn.call_log.append(("external", callee, None))
                    continue
                st.internal += 1
                fn.call_log.append(("internal", callee, target_file))
            if target_file != fn.file and target_file in scope_set:
                call_w[(fn.file, target_file)] += 1
        imports = imports_by_file.get(fn.file, {})
        for raw in unresolved:
            via_attr = attr_calls.resolve(raw, fn)
            if via_attr is not None:
                st.resolved += 1
                fn.call_log.append(("resolved", via_attr, fid_file.get(via_attr)))
                if via_attr in functions and via_attr != fid:
                    fn.callees.add(via_attr)
                    functions[via_attr].callers.add(fid)
                target = fid_file.get(via_attr)
                if target and target != fn.file and target in scope_set:
                    call_w[(fn.file, target)] += 1
                continue
            bucket, target_file = classify_call(
                raw, fn.file, imports, locate, class_files[_lang(fn.file)], repo_names
            )
            fn.call_log.append((bucket, raw, target_file))
            if bucket == "internal":
                st.internal += 1
                if target_file and target_file != fn.file and target_file in scope_set:
                    call_w[(fn.file, target_file)] += 1
            elif bucket == "external":
                st.external += 1
            else:
                st.unknown += 1
                if len(st.unknown_samples) < 5:
                    st.unknown_samples.append(raw)
                dynamic_names[raw.rsplit(".", 1)[-1].split("(", 1)[0]] += 1
        total.add(st)

    import_w: dict[tuple[str, str], int] = defaultdict(int)
    for rel in scope:
        for path in (imports_by_file.get(rel) or {}).values():
            target = locate(path)
            # A Python import never loads a TypeScript file (and vice versa),
            # whatever their dotted names say.
            if target and target != rel and target in scope_set and _lang(target) == _lang(rel):
                import_w[(rel, target)] += 1

    # Re-exports (`from .x import y` in __init__.py, `export { y } from './x'`)
    # are references too: the barrel depends on the file it re-exports from.
    for key, target in parsed.package_exports.items():
        src = locate(key.rsplit(".", 1)[0])
        dst = locate(target)
        if src and dst and src != dst and src in scope_set and dst in scope_set:
            if _lang(src) == _lang(dst):
                import_w[(src, dst)] += 1
    for barrel, sources in (parsed.star_exports or {}).items():
        src = locate(barrel)
        for module in sources:
            dst = locate(module)
            if src and dst and src != dst and src in scope_set and dst in scope_set:
                if _lang(src) == _lang(dst):
                    import_w[(src, dst)] += 1

    cochange, commits = cochange_weights(repo_path, ref, scope_set)

    exported = {v for v in parsed.package_exports.values() if v in functions}
    fns_by_file: dict[str, list[str]] = defaultdict(list)
    for fid, fn in functions.items():
        fns_by_file[fn.file].append(fid)

    name_refs = _name_references(parsed.functions, functions, tokens)
    implementations = _implementations(parsed.classes, parsed.functions)
    implements: dict[str, list[str]] = defaultdict(list)
    for iface, impls in implementations.items():
        for impl in impls:
            implements[impl].append(iface)

    return RepoIndex(
        files=scope,
        file_lines={f: file_lines.get(f, 0) for f in scope},
        file_summaries={f: file_summaries[f] for f in scope if f in file_summaries},
        functions=functions,
        fns_by_file=dict(fns_by_file),
        call_w=dict(call_w),
        import_w=dict(import_w),
        cochange=cochange,
        cochange_commits=commits,
        exported=exported,
        decorated_by=dict(decorated_by),
        decorator_uses=dict(decorator_uses),
        dynamic_names=dynamic_names,
        stats=total,
        duplicate_ids=duplicate_ids,
        name_refs=name_refs,
        implementations=implementations,
        implements=dict(implements),
        languages=dict(Counter(_lang(f) for f in scope)),
    )


_IMPORT_START = ("from ", "import ", "export * ", "export {", "export type {", "} from ")


def _without_imports(text: str) -> str:
    """Source minus import / re-export statements and ``__all__`` lists.

    Naming a function there is not using it: a barrel re-exporting
    ``write_docx`` does not call it, a handler table holding it does.
    """
    kept = []
    skipping = None  # closing bracket that ends the statement being skipped
    for ln in text.split("\n"):
        st = ln.strip()
        if skipping:
            if skipping in st:
                skipping = None
            continue
        if st.startswith(_IMPORT_START) or st.startswith("__all__"):
            for open_, close in (("(", ")"), ("[", "]"), ("{", "}")):
                if st.count(open_) > st.count(close):
                    skipping = close
                    break
            continue
        kept.append(ln)
    return "\n".join(kept)


def _name_references(
    parsed_functions: list[FunctionChunk],
    functions: dict[str, _Fn],
    tokens: dict[str, Counter],
) -> dict[str, tuple[int, int]]:
    """Where function names appear outside resolved calls.

    Only *distinctive* names count: defined at most twice in the repo, at least
    four characters, and not a common builtin method name — ``get`` or ``run``
    appear everywhere and prove nothing. Returns ``{function id: (other files
    mentioning the name, extra mentions in its own file)}`` for functions with
    at least one such reference.
    """
    defs: Counter = Counter()
    defs_in_file: Counter = Counter()
    def_files: dict[str, set[str]] = defaultdict(set)
    for f in parsed_functions:
        defs[f.name] += 1
        defs_in_file[(f.file_path, f.name)] += 1
        def_files[f.name].add(f.file_path)
    common = _PY_METHODS | _JS_METHODS
    files_with: dict[str, list[str]] = defaultdict(list)
    for rel, counts in tokens.items():
        for t in counts:
            files_with[t].append(rel)

    name_refs: dict[str, tuple[int, int]] = {}
    for fid, fn in functions.items():
        name = fn.name
        if defs[name] > 2 or len(name) < 4 or name in common or is_dunder(name):
            continue
        others = sum(1 for rel in files_with.get(name, ()) if rel not in def_files[name])
        # Mentions in its own file beyond the definitions and the calls we resolved.
        own_calls = sum(1 for c in fn.callers if functions[c].file == fn.file)
        own = tokens.get(fn.file, Counter())[name] - defs_in_file[(fn.file, name)] - own_calls
        if fn.class_name:
            own = 0  # ``self.name`` uses are calls or attribute reads; too noisy
        if others or own > 0:
            name_refs[fid] = (others, max(own, 0))
    return name_refs


_PY_ATTR_ASSIGN = re.compile(r"^\s*self\.(\w+)\s*(?::\s*([^=]+?))?\s*=\s*([\w.]+)\s*$")
_TS_ATTR_ASSIGN = re.compile(r"\bthis\.(\w+)\s*=\s*([\w.]+)\s*;?")
_TS_PARAM_PROPERTY = re.compile(
    r"\b(?:private|public|protected|readonly)\s+(?:readonly\s+)?(\w+)\??\s*:"
)
_PY_FIELD = re.compile(r"^(\s+)(\w+)\s*:\s*([^=\n]+?)\s*(?:=.*)?$")
_TS_FIELD = re.compile(
    r"^\s*(?:(?:private|public|protected|readonly|declare|static)\s+)*(\w+)[?!]?\s*:\s*([\w.<>\[\]| ]+?)\s*[;=]"
)
_NONE_TYPES = frozenset({"None", "null", "undefined", "Optional", "NoneType"})


def _type_name(annotation: str | None) -> str | None:
    """The class an annotation names: ``"Port | None"`` → ``Port``,
    ``Optional[Repo]`` → ``Repo``, ``TaskRunners[R]`` → ``TaskRunners``."""
    if not annotation:
        return None
    t = annotation.strip().strip("\"'")
    if t.startswith(("Optional[", "typing.Optional[")):
        t = t[t.index("[") + 1 : t.rindex("]")] if "]" in t else t
    for part in t.split("|"):
        part = part.strip().strip("\"'").split("[")[0].split("<")[0].strip()
        if part and part not in _NONE_TYPES and re.fullmatch(r"[\w.]+", part):
            return part
    return None


class _AttributeCalls:
    """Resolve ``self.attr.method()`` / ``this.attr.method()`` through the
    attribute's declared type.

    The type comes from what the code itself says: a constructor parameter's
    annotation assigned to the attribute (``self._port = port`` with
    ``port: Port``), an annotated assignment or class-level field, or a
    TypeScript parameter property (``constructor(private repo: Repo)``). This
    is what dependency injection looks like without a framework, and the call
    graph is blind to it otherwise. When the type is a Protocol / interface,
    the call lands on its method; implementations are linked separately.
    """

    def __init__(
        self,
        classes: list[ClassChunk],
        parsed_functions: list[FunctionChunk],
        imports_by_file: dict[str, dict[str, str]],
        locate: Callable[[str], str | None],
        package_exports: dict[str, str] | None = None,
    ) -> None:
        self.locate = locate
        self.imports_by_file = imports_by_file
        self.package_exports = package_exports or {}
        self.classes_in_file: dict[tuple[str, str], ClassChunk] = {}
        self.classes_by_id = {c.id: c for c in classes}
        by_name: dict[tuple[str, str], list[ClassChunk]] = defaultdict(list)
        for c in classes:
            self.classes_in_file[(c.file_path, c.name)] = c
            by_name[(_lang(c.file_path), c.name)].append(c)
        self.unique = {k: v[0] for k, v in by_name.items() if len(v) == 1}
        self.methods: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
        ctor: dict[tuple[str, str], FunctionChunk] = {}
        self.param_types: dict[str, dict[str, str]] = {}
        for f in parsed_functions:
            typed = {p.name: t for p in f.parameters if (t := _type_name(p.type))}
            if typed:
                self.param_types.setdefault(f.id, typed)
            if f.class_name and not f.nested:
                self.methods[(f.file_path, f.class_name)].setdefault(f.name, f.id)
                if f.name in ("__init__", "constructor"):
                    ctor.setdefault((f.file_path, f.class_name), f)
        self.attrs: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
        for c in classes:
            self._fields(c)
        for key, f in ctor.items():
            self._constructor(key, f)
        self.cache: dict[tuple[str, str, str], str | None] = {}

    def _fields(self, c: ClassChunk) -> None:
        attrs = self.attrs[(c.file_path, c.name)]
        lines = (c.code or "").split("\n")[1:]
        if _lang(c.file_path) == "py":
            body = [ln for ln in lines if ln.strip()]
            indent = len(body[0]) - len(body[0].lstrip()) if body else 0
            for ln in lines:
                m = _PY_FIELD.match(ln)
                if m and len(m.group(1)) == indent and (t := _type_name(m.group(3))):
                    attrs.setdefault(m.group(2), t)
        else:
            depth = 0
            for ln in (c.code or "").split("\n"):
                if depth == 1 and (m := _TS_FIELD.match(ln)) and (t := _type_name(m.group(2))):
                    attrs.setdefault(m.group(1), t)
                depth += ln.count("{") - ln.count("}")

    def _constructor(self, key: tuple[str, str], f: FunctionChunk) -> None:
        attrs = self.attrs[key]
        ptypes = {p.name: p.type for p in f.parameters}
        code = f.code or ""
        if _lang(f.file_path) == "py":
            for ln in code.split("\n"):
                m = _PY_ATTR_ASSIGN.match(ln)
                if not m:
                    continue
                t = _type_name(m.group(2)) or _type_name(ptypes.get(m.group(3)))
                if t:
                    attrs[m.group(1)] = t
        else:
            signature = code.split("{", 1)[0]
            for name in _TS_PARAM_PROPERTY.findall(signature):
                if t := _type_name(ptypes.get(name)):
                    attrs[name] = t
            for attr, src in _TS_ATTR_ASSIGN.findall(code):
                if t := _type_name(ptypes.get(src)):
                    attrs[attr] = t

    def _class(self, type_name: str, file: str) -> ClassChunk | None:
        name = type_name.split(".")[-1]
        if c := self.classes_in_file.get((file, name)):
            return c
        path = (self.imports_by_file.get(file) or {}).get(type_name.split(".")[0])
        if path:
            if "." in type_name:
                path = path + "." + ".".join(type_name.split(".")[1:])
            for _ in range(5):  # follow re-exports (``pkg/__init__.py``, barrels)
                if c := self.classes_by_id.get(path):
                    return c
                target = self.locate(path)
                if target and (c := self.classes_in_file.get((target, name))):
                    return c
                nxt = self.package_exports.get(path)
                if not nxt or nxt == path:
                    break
                path = nxt
        return self.unique.get((_lang(file), name))

    def _method(self, c: ClassChunk, name: str, depth: int = 0) -> str | None:
        found = self.methods.get((c.file_path, c.name), {}).get(name)
        if found or depth > 4:
            return found
        for base in c.superclasses or []:
            parent = self._class(_type_name(base) or "", c.file_path)
            if parent is not None and parent is not c:
                if found := self._method(parent, name, depth + 1):
                    return found
        return None

    def _attr_type(self, c: ClassChunk, attr: str, depth: int = 0) -> str | None:
        t = self.attrs.get((c.file_path, c.name), {}).get(attr)
        if t or depth > 4:
            return t
        for base in c.superclasses or []:
            parent = self._class(_type_name(base) or "", c.file_path)
            if parent is not None and parent is not c:
                if t := self._attr_type(parent, attr, depth + 1):
                    return t
        return None

    def confirms_guess(self, fn: _Fn, target: _Fn) -> bool:
        """Whether a call matched on the method name alone is backed by a type.

        True when the function, or a function enclosing it (a closure such as
        a route handler defined inside ``build_router(chat: ChatService)``),
        has a parameter annotated with the target's class.
        """
        if not target.class_name:
            return False
        fid = fn.id
        for _ in range(4):
            for t in self.param_types.get(fid, {}).values():
                c = self._class(t, fn.file)
                if c is not None and c.name == target.class_name and c.file_path == target.file:
                    return True
            if "." not in fid:
                break
            fid = fid.rsplit(".", 1)[0]
        return False

    def _param_type(self, fn: _Fn, name: str) -> str | None:
        """Annotated type of parameter *name* of *fn* or of a function enclosing it."""
        fid = fn.id
        for _ in range(4):
            if t := self.param_types.get(fid, {}).get(name):
                return t
            if "." not in fid:
                break
            fid = fid.rsplit(".", 1)[0]
        return None

    def resolve(self, raw: str, fn: _Fn) -> str | None:
        """``self.attr.m()`` / ``this.attr.m()`` through the attribute's type,
        or ``param.m()`` through the annotation of a parameter of the function
        or of a function enclosing it (closures such as route handlers)."""
        parts = raw.split(".")
        if len(parts) == 3 and parts[0] in ("self", "this") and fn.class_name:
            key = (fn.file, fn.class_name, raw)
        elif len(parts) == 2 and parts[0] not in ("self", "this", "super"):
            key = (fn.file, fn.id, raw)
        else:
            return None
        if key in self.cache:
            return self.cache[key]
        found = None
        if len(parts) == 3:
            owner = self.classes_in_file.get((fn.file, fn.class_name or ""))
            t = self._attr_type(owner, parts[1]) if owner is not None else None
        else:
            t = self._param_type(fn, parts[0])
        target = self._class(t, fn.file) if t else None
        if target is not None:
            found = self._method(target, parts[-1])
        self.cache[key] = found
        return found


def _implementations(
    classes: list[ClassChunk], parsed_functions: list[FunctionChunk]
) -> dict[str, list[str]]:
    """Interface method id -> ids of the methods that implement it.

    Two kinds of evidence, within one language: a class that names a repo class
    as its base overrides that base's methods; and a class that defines every
    method of a ``Protocol`` / ABC is taken as a structural implementation.
    A call resolved to the interface method may reach any of them at runtime.
    """
    methods: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
    params: dict[str, set[str]] = {}
    defined_in: Counter = Counter()
    for f in parsed_functions:
        if f.class_name and not f.nested:
            if f.name not in methods[(f.file_path, f.class_name)]:
                defined_in[f.name] += 1
            methods[(f.file_path, f.class_name)].setdefault(f.name, f.id)
            params.setdefault(f.id, {p.name for p in f.parameters} - _SELF_PARAMS)
    common = _PY_METHODS | _JS_METHODS
    by_name: dict[tuple[str, str], list[ClassChunk]] = defaultdict(list)
    for c in classes:
        by_name[(_lang(c.file_path), c.name)].append(c)

    def base_names(c: ClassChunk) -> list[str]:
        return [b.split("[")[0].split("(")[0].split(".")[-1].strip() for b in c.superclasses or []]

    out: dict[str, set[str]] = defaultdict(set)
    interfaces = []
    for c in classes:
        mine = methods.get((c.file_path, c.name), {})
        bases = base_names(c)
        if any(b in _INTERFACE_BASES for b in bases):
            own = {n: i for n, i in mine.items() if not is_dunder(n)}
            if own:
                interfaces.append((c, own))
        for b in bases:
            cands = by_name.get((_lang(c.file_path), b), [])
            if len(cands) != 1 or cands[0] is c:
                continue
            parent = methods.get((cands[0].file_path, cands[0].name), {})
            for n, mid in mine.items():
                if n in parent and not is_dunder(n):
                    out[parent[n]].add(mid)
    for iface, own in interfaces:
        # A one-method protocol with a common name (``get``, ``close``) would
        # match half the repository: rely on explicit inheritance for those.
        if len(own) == 1:
            (n,) = own
            if n in common or defined_in[n] > 10:
                continue
        lang = _lang(iface.file_path)
        for c in classes:
            if c is iface or _lang(c.file_path) != lang:
                continue
            mine = methods.get((c.file_path, c.name), {})
            # Same method names, and each takes at least the protocol's parameters.
            if all(
                n in mine and params[iid] <= params.get(mine[n], set()) for n, iid in own.items()
            ):
                for n, iid in own.items():
                    out[iid].add(mine[n])
    return {k: sorted(v) for k, v in sorted(out.items())}


# ---------------------------------------------------------------------------
# Graph + clustering
# ---------------------------------------------------------------------------


def file_graph(idx: RepoIndex, files: list[str] | None = None) -> dict[str, dict[str, float]]:
    """Undirected weighted graph over *files* combining the three signals."""
    nodes = set(files if files is not None else idx.files)
    g: dict[str, dict[str, float]] = {f: {} for f in nodes}
    struct: dict[tuple[str, str], int] = defaultdict(int)
    for (a, b), w in list(idx.call_w.items()) + list(idx.import_w.items()):
        if a in nodes and b in nodes:
            struct[(min(a, b), max(a, b))] += w
    for (a, b), n in struct.items():
        g[a][b] = g[b].get(a, 0.0) + math.log1p(n)
        g[b][a] = g[a][b]
    for (a, b), cc in idx.cochange.items():
        if a in nodes and b in nodes:
            add = COCHANGE_WEIGHT * min(COCHANGE_CAP, cc)
            if _lang(a) != _lang(b):
                add *= CROSS_LANGUAGE_COCHANGE
            g[a][b] = g[a].get(b, 0.0) + add
            g[b][a] = g[a][b]
    return g


def cluster_files(
    g: dict[str, dict[str, float]],
    min_files: int = MIN_COMPONENT_FILES,
    resolution: float = 1.0,
    placed_by_folder: set[str] | None = None,
) -> list[list[str]]:
    """Communities of files, small ones folded into their strongest neighbour.

    Files with no link at all join the component that owns their folder and
    are added to *placed_by_folder*. Returned largest first (ties by first
    file), each sorted; files that could not be placed come last.
    """
    if placed_by_folder is None:
        placed_by_folder = set()
    comm = louvain(g, resolution=resolution)
    groups: dict[int, set[str]] = defaultdict(set)
    for f, c in comm.items():
        groups[c].add(f)

    # Fold small groups, smallest first, into the neighbour they link to most.
    changed = True
    while changed:
        changed = False
        for c in sorted(groups, key=lambda c: (len(groups[c]), min(groups[c]))):
            members = groups[c]
            if len(members) >= min_files:
                continue
            links: dict[int, float] = defaultdict(float)
            for f in members:
                for nb, w in g[f].items():
                    if comm[nb] != c:
                        links[comm[nb]] += w
            if not links:
                continue
            target = max(sorted(links), key=lambda t: links[t])
            for f in members:
                comm[f] = target
            groups[target] |= members
            del groups[c]
            changed = True
            break

    # Files with no coupling at all (empty __init__.py, standalone scripts):
    # no evidence to cluster them, so they join the component holding most of
    # their folder's files in the same language (nearest ancestor that has
    # any, the repository root excluded: it says nothing), and are reported as
    # placed by folder only. The others form one "unlinked" group.
    linked = {c: m for c, m in groups.items() if not all(not g[f] for f in m)}
    lone = sorted(f for c, m in groups.items() if c not in linked for f in m)
    owner_by_dir: dict[tuple[str, str], Counter] = defaultdict(Counter)
    for c, members in linked.items():
        for f in members:
            parts = PurePosixPath(f).parent.parts
            for k in range(1, len(parts) + 1):
                owner_by_dir[("/".join(parts[:k]), _lang(f))][c] += 1
    unplaced: list[str] = []
    for f in lone:
        parts = PurePosixPath(f).parent.parts
        for k in range(len(parts), 0, -1):
            owners = owner_by_dir.get(("/".join(parts[:k]), _lang(f)))
            if owners:
                best = max(sorted(owners), key=lambda c: owners[c])
                linked[best].add(f)
                placed_by_folder.add(f)
                break
        else:
            unplaced.append(f)

    result = [sorted(m) for m in linked.values()]
    result.sort(key=lambda fs: (-len(fs), fs[0]))
    if unplaced:
        result.append(sorted(unplaced))
    return result


# ---------------------------------------------------------------------------
# Description
# ---------------------------------------------------------------------------


def _lang(path: str) -> str:
    return "py" if path.endswith(".py") else "ts"


def is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def short_name(fid: str, fn: _Fn) -> str:
    if fn.class_name:
        return f"{fn.class_name}.{fn.name}"
    return fn.name


def _common_dir(files: list[str]) -> str:
    parts = [PurePosixPath(f).parent.parts for f in files]
    common = os.path.commonprefix(parts) if parts else ()
    return "/".join(common) or "."


def _top_dirs(files: list[str], base: str, limit: int = 5) -> list[dict]:
    """Folders that best describe *files*, with file counts.

    Starts one level below *base* and goes deeper while one folder still holds
    80% or more of the files, so a component living in ``src/pkg/a`` and
    ``src/pkg/b`` is described by those, not by ``src``.
    """
    base_parts = () if base == "." else PurePosixPath(base).parts
    parents = [PurePosixPath(f).parent.parts for f in files]
    max_depth = max((len(p) for p in parents), default=0)
    depth = len(base_parts) + 1
    while True:
        c: Counter = Counter("/".join(p[:depth]) or "." for p in parents)
        top_n = max(c.values()) if c else 0
        if depth >= max_depth or not files or top_n / len(files) < 0.8:
            break
        depth += 1
    rows = sorted(c.items(), key=lambda x: (-x[1], x[0]))[:limit]
    # Make each folder as specific as its files allow: ``src`` holding only
    # ``src/pkg/tools/...`` reads ``src/pkg/tools``.
    out = []
    for d, n in rows:
        while True:
            under = [p for p in parents if "/".join(p[: len(d.split("/"))]) == d]
            depth_d = len(d.split("/"))
            sub: Counter = Counter("/".join(p[: depth_d + 1]) for p in under if len(p) > depth_d)
            if not sub:
                break
            best, k = max(sorted(sub.items()), key=lambda x: x[1])
            if k / len(under) < 0.8:
                break
            d = best
        out.append({"path": d, "files": n})
    return out


def _framework_decorators(fn: _Fn, idx: RepoIndex) -> list[str]:
    """Decorators from outside the repo that do not merely wrap the function.

    ``@router.post(...)``, ``@app.command()``, ``@pytest.fixture``: often a
    framework registering the function, i.e. calling it from outside.
    """
    repo = set(idx.decorated_by.get(fn.id, []))
    out = []
    for d in fn.decorators:
        name = d.lstrip("@").split("(")[0].strip()
        last = name.split(".")[-1]
        if last in repo or last in _WRAPPING_DECORATORS:
            continue
        out.append(name)
    return out


def indirect_users(fn: _Fn, idx: RepoIndex) -> list[str]:
    """Evidence the function is used even though no call to it was resolved."""
    out = []
    via = [i for i in idx.implements.get(fn.id, []) if i in idx.functions]
    called = [i for i in via if idx.functions[i].callers]
    if called:
        names = ", ".join(short_name(i, idx.functions[i]) for i in called[:2])
        n = sum(len(idx.functions[i].callers) for i in called)
        out.append(f"implements {names}, which has {n} known caller(s)")
    elif via:
        names = ", ".join(short_name(i, idx.functions[i]) for i in via[:2])
        out.append(f"overrides or implements {names} (likely called through it)")
    uses = idx.decorator_uses.get(fn.id, 0)
    if uses:
        out.append(f"used as a decorator on {uses} function(s)")
    refs = idx.name_refs.get(fn.id)
    if refs:
        others, own = refs
        where = []
        if others:
            where.append(f"{others} other file(s)")
        if own:
            where.append(f"{own} more place(s) in its own file")
        out.append("name referenced (not as a resolved call) in " + " and ".join(where))
    return out


def entry_hints(fn: _Fn, idx: RepoIndex) -> list[str]:
    hints = []
    framework = _framework_decorators(fn, idx)
    if framework:
        hints.append("decorated by " + ", ".join(framework[:2]) + " (possibly registered)")
    if fn.id in idx.decorated_by:
        hints.append("wrapped by repo decorator " + ", ".join(sorted(set(idx.decorated_by[fn.id]))))
    if fn.id in idx.exported:
        hints.append("re-exported by its package")
    if fn.name == "main" or PurePosixPath(fn.file).name in ("__main__.py", "main.py", "main.ts"):
        hints.append("main / script")
    n = idx.dynamic_names.get(fn.name, 0)
    if n:
        hints.append(f"possibly called dynamically: name in {n} unresolved call(s)")
    return hints


# Hints that make a function with no known caller a likely entry point, even
# when its name is also referenced somewhere (``if __name__ == "__main__":
# main()``, a barrel re-exporting it, a route table).
_STRONG_HINTS = ("decorated by", "re-exported", "main /")
# Of those, the ones that outweigh evidence of indirect use. Re-exporting only
# makes a function public; it says nothing about who calls it.
_ENTRY_HINTS = ("decorated by", "main /")


def _next(fid: str, idx: RepoIndex) -> list[str]:
    """Known callees, plus implementations of interface methods called."""
    fn = idx.functions[fid]
    nxt = set(fn.callees)
    for c in fn.callees:
        nxt.update(i for i in idx.implementations.get(c, ()) if i in idx.functions)
    return sorted(nxt)


def _reach(start: str, idx: RepoIndex, cap: int = 400) -> int:
    seen = {start}
    q = deque([start])
    while q and len(seen) < cap:
        for nxt in _next(q.popleft(), idx):
            if nxt not in seen:
                seen.add(nxt)
                q.append(nxt)
    return len(seen) - 1


def fn_ref(fid: str, idx: RepoIndex, comp_of: dict[str, str] | None = None) -> dict:
    fn = idx.functions[fid]
    d = {"id": fid, "name": short_name(fid, fn), "file": fn.file, "line": fn.line}
    if comp_of is not None:
        d["component"] = comp_of.get(fn.file)
    return d


def describe(idx: RepoIndex, components: list[list[str]], top: int = 8) -> dict:
    comp_ids = [f"C{i + 1}" for i in range(len(components))]
    comp_of = {f: cid for cid, fs in zip(comp_ids, components) for f in fs}

    # Component-level directed dependencies.
    dep_calls: dict[tuple[str, str], int] = defaultdict(int)
    dep_imports: dict[tuple[str, str], int] = defaultdict(int)
    for (a, b), w in idx.call_w.items():
        if comp_of[a] != comp_of[b]:
            dep_calls[(comp_of[a], comp_of[b])] += w
    for (a, b), w in idx.import_w.items():
        if comp_of[a] != comp_of[b]:
            dep_imports[(comp_of[a], comp_of[b])] += w

    g = file_graph(idx)
    out_components = []
    for cid, files in zip(comp_ids, components):
        fset = set(files)
        fids = [fid for f in files for fid in idx.fns_by_file.get(f, [])]
        stats = CallStats()
        for fid in fids:
            stats.add(idx.functions[fid].stats, max_samples=8)

        internal_w = external_w = 0.0
        for f in files:
            for nb, weight in g[f].items():
                if nb in fset:
                    internal_w += weight / 2
                else:
                    external_w += weight
        cohesion = internal_w / (internal_w + external_w) if internal_w + external_w else None

        # Interface: functions called from other components.
        iface = []
        for fid in fids:
            outside = [
                c for c in idx.functions[fid].callers if comp_of[idx.functions[c].file] != cid
            ]
            if outside:
                comps = Counter(comp_of[idx.functions[c].file] for c in outside)
                iface.append((len(outside), fid, comps))
        iface.sort(key=lambda x: (-x[0], x[1]))

        hubs = sorted(
            (fid for fid in fids if len(idx.functions[fid].callers) >= 2),
            key=lambda fid: (-len(idx.functions[fid].callers), fid),
        )

        entries, no_callers, indirect = _entry_points(fids, idx)

        # Key files: most connected inside the component (degree in the file
        # graph restricted to the component), shown with their own summary.
        centrality = {f: sum(w for nb, w in g[f].items() if nb in fset) for f in files}
        key_files = [
            {"file": f, "summary": idx.file_summaries.get(f)}
            for f in sorted(files, key=lambda f: (-centrality[f], f))[:6]
        ]

        base = _common_dir(files)
        subs = []
        if len(files) >= SUBCLUSTER_MIN_FILES:
            for k, sub in enumerate(cluster_files(file_graph(idx, files)), 1):
                if len(sub) == len(files):
                    break  # no meaningful split
                sbase = _common_dir(sub)
                subs.append(
                    {
                        "id": f"{cid}.{k}",
                        "files": len(sub),
                        "functions": sum(len(idx.fns_by_file.get(f, [])) for f in sub),
                        "common_dir": sbase,
                        "dirs": _top_dirs(sub, sbase, limit=4),
                        "layers": _layers(sub),
                        "file_list": sub,
                    }
                )
        out_components.append(
            {
                "id": cid,
                "files": len(files),
                "functions": len(fids),
                "lines": sum(idx.file_lines.get(f, 0) for f in files),
                "common_dir": base,
                "dirs": _top_dirs(files, base),
                "cohesion": round(cohesion, 2) if cohesion is not None else None,
                "calls": stats.to_dict(),
                "unknown_call_samples": stats.unknown_samples,
                "depends_on": _deps(cid, dep_calls, dep_imports, outgoing=True),
                "used_by": _deps(cid, dep_calls, dep_imports, outgoing=False),
                "interface": [
                    {
                        **fn_ref(fid, idx),
                        "outside_callers": n,
                        "from": dict(sorted(comps.items(), key=lambda x: (-x[1], x[0]))),
                    }
                    for n, fid, comps in iface[:top]
                ],
                "interface_size": len(iface),
                "hubs": [
                    {**fn_ref(fid, idx), "callers": len(idx.functions[fid].callers)}
                    for fid in hubs[:5]
                ],
                "key_files": key_files,
                "subcomponents": subs,
                "entry_points": entries[:top],
                "no_known_callers": no_callers,
                "used_indirectly": indirect,
                "languages": dict(Counter(_lang(f) for f in files)),
                "layers": _layers(files),
                "file_list": files,
            }
        )

    cycles = _component_cycles(comp_ids, dep_calls, dep_imports)
    dep_weight = {
        k: dep_calls.get(k, 0) + dep_imports.get(k, 0) for k in set(dep_calls) | set(dep_imports)
    }
    pairs = sorted(
        (min(dep_weight[(a, b)], dep_weight[(b, a)]), a, b)
        for (a, b) in dep_weight
        if (b, a) in dep_weight and int(a[1:]) < int(b[1:])
    )
    pairs.sort(key=lambda p: (-p[0], p[1], p[2]))
    two_way = [
        {"a": a, "b": b, "a_to_b": dep_weight[(a, b)], "b_to_a": dep_weight[(b, a)]}
        for _, a, b in pairs
    ]
    return {
        "components": out_components,
        "edges": [
            {
                "from": a,
                "to": b,
                "calls": dep_calls.get((a, b), 0),
                "imports": dep_imports.get((a, b), 0),
            }
            for a, b in sorted(set(dep_calls) | set(dep_imports))
        ],
        "cycles": cycles,
        "two_way": two_way,
        "alignment": folder_alignment(idx.files, comp_of),
    }


_GENERIC_BASENAMES = frozenset({"__init__.py", "index.ts", "index.tsx", "index.js", "mod.ts"})


def _layers(files: list[str], min_share: float = 0.3) -> list[dict]:
    """File names repeated across many folders (``routes.py``, ``*.service.ts``).

    A component made of ``*/api/routes.py`` from ten features is a layer cut
    across features, which its folders alone would not tell.
    """
    names: Counter = Counter()
    specific = 0
    for f in files:
        base = PurePosixPath(f).name
        if base in _GENERIC_BASENAMES:
            continue
        specific += 1
        parts = base.split(".")
        # ``user.service.ts`` → ``*.service.ts``; ``routes.py`` → ``routes.py``
        names["*." + ".".join(parts[-2:]) if len(parts) > 2 else base] += 1
    return [
        {"name": n, "files": k}
        for n, k in sorted(names.items(), key=lambda x: (-x[1], x[0]))
        if k >= 3 and k / specific >= min_share
    ][:2]


def _deps(cid, dep_calls, dep_imports, outgoing: bool) -> list[dict]:
    pairs = set(dep_calls) | set(dep_imports)
    rows = []
    for a, b in pairs:
        if (a if outgoing else b) != cid:
            continue
        other = b if outgoing else a
        rows.append(
            {
                "component": other,
                "calls": dep_calls.get((a, b), 0),
                "imports": dep_imports.get((a, b), 0),
            }
        )
    rows.sort(key=lambda r: (-(r["calls"] + r["imports"]), r["component"]))
    return rows


def _entry_points(fids: list[str], idx: RepoIndex) -> tuple[list[dict], int, int]:
    """Functions with no known caller, ranked by hints and how much they reach.

    Functions with indirect evidence of use (an implemented interface method
    that is called, use as a decorator, their name referenced elsewhere) are
    not entry points; they are counted apart.
    """
    rows = []
    no_callers = indirect = 0
    for fid in fids:
        fn = idx.functions[fid]
        if fn.callers or fn.nested or is_dunder(fn.name):
            continue
        hints = entry_hints(fn, idx)
        strong_hint = any(h.startswith(_ENTRY_HINTS) for h in hints)
        decisive = idx.decorator_uses.get(fid) or any(
            i in idx.functions and idx.functions[i].callers for i in idx.implements.get(fid, ())
        )
        if decisive or (not strong_hint and indirect_users(fn, idx)):
            indirect += 1
            continue
        no_callers += 1
        reach = _reach(fid, idx)
        if not hints and reach == 0:
            continue
        strong = [h for h in hints if h.startswith(_STRONG_HINTS)]
        weak = len(hints) - len(strong)
        score = 2.0 * bool(strong) + 0.5 * bool(weak) + math.log1p(reach)
        rows.append((score, fid, hints, reach))
    rows.sort(key=lambda r: (-r[0], r[1]))
    return (
        [{**fn_ref(fid, idx), "reaches": reach, "hints": hints} for _, fid, hints, reach in rows],
        no_callers,
        indirect,
    )


def _component_cycles(comp_ids, dep_calls, dep_imports) -> list[list[str]]:
    """Strongly connected groups of components (mutual dependencies), size > 1."""
    adj: dict[str, set[str]] = {c: set() for c in comp_ids}
    for a, b in set(dep_calls) | set(dep_imports):
        adj[a].add(b)
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on: set[str] = set()
    out: list[list[str]] = []
    counter = [0]

    def strong(v: str) -> None:  # iterative Tarjan would be overkill at this size
        index[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on.add(v)
        for w in sorted(adj[v]):
            if w not in index:
                strong(w)
                low[v] = min(low[v], low[w])
            elif w in on:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp = []
            while True:
                w = stack.pop()
                on.discard(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                out.append(sorted(comp, key=lambda c: int(c[1:])))

    for c in comp_ids:
        if c not in index:
            strong(c)
    return sorted(out, key=lambda c: (-len(c), c))


def folder_alignment(files: list[str], comp_of: dict[str, str], min_files: int = 8) -> dict:
    """Folders whose files the coupling graph places in different components.

    Only "leaf" splits are reported: a folder is listed when it is split and
    none of its subfolders is itself split, i.e. the split happens inside this
    folder (its files really belong to different parts), rather than simply
    because it contains several subpackages. That is where the folder layout
    and the actual coupling disagree.
    """
    by_dir: dict[str, Counter] = defaultdict(Counter)
    for f in files:
        parts = PurePosixPath(f).parent.parts
        for k in range(1, len(parts) + 1):
            by_dir["/".join(parts[:k])][comp_of[f]] += 1

    def is_split(c: Counter) -> bool:
        n = sum(c.values())
        if n < min_files:
            return False
        (_, top_n), *rest = c.most_common()
        return top_n / n < 0.6 and bool(rest) and rest[0][1] / n >= 0.2

    split_dirs = {d for d, c in by_dir.items() if is_split(c)}
    leaves = [
        d for d in split_dirs if not any(o != d and o.startswith(d + "/") for o in split_dirs)
    ]
    rows = sorted(((sum(by_dir[d].values()), d) for d in leaves), key=lambda r: (-r[0], r[1]))
    return {
        "split_folders": [
            {"dir": d, "files": n, "components": dict(by_dir[d].most_common(4))}
            for n, d in rows[:12]
        ]
    }


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def build_map(
    repo_path: str,
    ref: str | None = None,
    include_tests: bool = False,
    paths: list[str] | None = None,
    max_workers: int = 4,
    resolution: float = 1.0,
    use_cache: bool = False,
) -> tuple[dict, RepoIndex, list[list[str]]]:
    """Index, cluster and describe a repository.

    With *use_cache*, a map built earlier from the same code and options is
    reused (see :mod:`codiff.map.cache`). Either way the summary carries a
    ``map_id`` that changes when the code or the options do.
    """
    from codiff.map import cache

    if not os.path.isdir(repo_path):
        raise FileNotFoundError(f"not a directory: {repo_path}")
    options = {
        "ref": ref,
        "include_tests": include_tests,
        "paths": tuple(paths or ()),
        "resolution": resolution,
    }
    fp = cache.fingerprint(repo_path, ref)
    if fp and use_cache:
        hit = cache.load(repo_path, options, fp)
        if hit is not None:
            return hit
    result = _build_map(repo_path, ref, include_tests, paths, max_workers, resolution)
    if fp:
        # Code analysed, options, and codiff's own version: any of them can
        # renumber components.
        result[0]["summary"]["map_id"] = hashlib.sha1(
            (fp + repr(sorted(options.items())) + cache.code_version()).encode()
        ).hexdigest()[:10]
        if use_cache:
            cache.store(repo_path, options, fp, result)
    return result


def _build_map(
    repo_path: str,
    ref: str | None,
    include_tests: bool,
    paths: list[str] | None,
    max_workers: int,
    resolution: float,
) -> tuple[dict, RepoIndex, list[list[str]]]:
    idx = index_repository(repo_path, ref, include_tests, paths, max_workers)
    placed: set[str] = set()
    components = cluster_files(file_graph(idx), resolution=resolution, placed_by_folder=placed)
    desc = describe(idx, components)
    fns = len(idx.functions)
    desc["summary"] = {
        "repo": os.path.basename(os.path.abspath(repo_path)),
        "ref": ref or "working tree",
        "scope": paths or ["."],
        "include_tests": include_tests,
        "files": len(idx.files),
        "functions": fns,
        "lines": sum(idx.file_lines.values()),
        "components": len(components),
        "calls": idx.stats.to_dict(),
        "cochange_commits": idx.cochange_commits,
        "duplicate_function_ids": idx.duplicate_ids,
        "placed_by_folder_only": len(placed),
        "languages": idx.languages,
    }
    return desc, idx, components
