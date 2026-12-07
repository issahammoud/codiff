"""What depends on a function: the evidence to look at before changing it.

Static callers alone undercount, so the impact view combines every kind of
evidence codiff has, each labelled for what it is:

- known callers, transitively, with their components;
- callers of the interface / base-class methods the function implements
  (they may run it at runtime);
- places where its name appears outside a resolved call (callbacks, handler
  tables, strings), found by scanning the source;
- tests that mention it — the ones to run after the change.
"""

from __future__ import annotations

import os
import re
from collections import deque

from codiff.map.builder import RepoIndex, indirect_users, short_name
from codiff.utils.files import is_test_file

MAX_MENTIONS = 25


def transitive_callers(idx: RepoIndex, fid: str, depth: int) -> list[tuple[int, str]]:
    """(distance, caller id) up to *depth* levels, nearest first, deterministic.

    Callers of interface methods the function implements count as distance 1:
    a call to ``Port.go`` may run ``Impl.go``.
    """
    seen = {fid}
    out: list[tuple[int, str]] = []
    start = [fid] + [i for i in idx.implements.get(fid, []) if i in idx.functions]
    seen.update(start)
    q = deque((x, 0) for x in start)
    while q:
        cur, d = q.popleft()
        if d >= depth:
            continue
        for caller in sorted(idx.functions[cur].callers):
            if caller not in seen:
                seen.add(caller)
                out.append((d + 1, caller))
                q.append((caller, d + 1))
    return out


_CODE_EXTS = (".py", ".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs")


def source_files(repo_root: str) -> list[str]:
    """Tracked and untracked, non-ignored source files (tests included)."""
    from codiff.map.cache import git

    listing = git(repo_root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if listing is None:
        return []
    return sorted(
        f
        for f in set(listing.split("\0"))
        if f.endswith(_CODE_EXTS) and os.path.isfile(os.path.join(repo_root, f))
    )


def _is_common(name: str, idx: RepoIndex) -> bool:
    """Defined many times, or a builtin method name: its mentions prove nothing."""
    from codiff.map.calls import _JS_METHODS, _PY_METHODS

    defs = sum(1 for f in idx.functions.values() if f.name == name)
    return defs > 3 or name in _PY_METHODS or name in _JS_METHODS or len(name) < 4


def _files_mentioning(repo_root: str, files: list[str], word: str) -> list[tuple[str, int, str]]:
    """One (file, line, text) per file of *files* that mentions *word*."""
    seen: dict[str, tuple[str, int, str]] = {}
    for hit in name_mentions(repo_root, files, word):
        seen.setdefault(hit[0], hit)
    return list(seen.values())


def name_mentions(
    repo_root: str, files: list[str], name: str, exclude: tuple[str, int] | None = None
) -> list[tuple[str, int, str]]:
    """(file, line, text) of every line of *files* naming *name* as a word."""
    pattern = re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")
    out = []
    for rel in files:
        try:
            with open(os.path.join(repo_root, rel), encoding="utf-8", errors="ignore") as fh:
                for n, line in enumerate(fh, 1):
                    if pattern.search(line) and (rel, n) != exclude:
                        out.append((rel, n, line.strip()[:120]))
        except OSError:
            continue
    return out


def render_impact(
    desc: dict,
    idx: RepoIndex,
    fid: str,
    depth: int = 2,
    repo_root: str | None = None,
    all_files: list[str] | None = None,
) -> str:
    """Markdown impact report for one function (see the module docstring)."""
    fn = idx.functions[fid]
    comp_of = {f: c["id"] for c in desc["components"] for f in c["file_list"]}

    def ref(x: str) -> str:
        f = idx.functions[x]
        return f"`{short_name(x, f)}` ({f.file}:{f.line}, {comp_of.get(f.file)})"

    out = [f"# Impact of changing `{short_name(fid, fn)}`", ""]
    out.append(f"- **Id:** `{fid}` — {fn.file}:{fn.line}-{fn.end_line}, {comp_of.get(fn.file)}")
    if s := desc.get("summary", {}).get("map_id"):
        out.append(f"- **Map id:** `{s}`")
    chain = transitive_callers(idx, fid, depth)
    comps = sorted({comp_of.get(idx.functions[c].file) or "?" for _, c in chain})
    files = sorted({idx.functions[c].file for _, c in chain})
    out.append(
        f"- **Known callers within {depth} levels:** {len(chain)} functions in"
        f" {len(files)} files, components {', '.join(comps) or '—'}"
    )
    ifaces = [i for i in idx.implements.get(fid, []) if i in idx.functions]
    if ifaces:
        out.append(
            "- **Implements:** "
            + ", ".join(ref(i) for i in ifaces)
            + " — callers of these may run this function"
        )
    impls = [i for i in idx.implementations.get(fid, []) if i in idx.functions]
    if impls:
        out.append(
            f"- **Implemented by {len(impls)}:** changing this signature means changing them:"
            + "".join(f"\n  - {ref(i)}" for i in impls[:20])
        )
    for note in indirect_users(fn, idx):
        out.append(f"- **Also:** {note}")

    out += ["", "## Known callers", ""]
    if chain:
        for d, c in chain[:80]:
            out.append(f"- {'  ' * (d - 1)}{ref(c)}" + ("" if d == 1 else f" (level {d})"))
        if len(chain) > 80:
            out.append(f"- … {len(chain) - 80} more")
    else:
        out.append("None resolved. Rely on the name search below.")

    if repo_root is not None:
        scan = all_files if all_files is not None else idx.files
        common = _is_common(fn.name, idx)
        if common and fn.class_name:
            # ``get`` is everywhere; only files that also name the class can
            # plausibly use this one.
            scan = [m[0] for m in _files_mentioning(repo_root, scan, fn.class_name)]
        mentions = name_mentions(repo_root, scan, fn.name, exclude=(fn.file, fn.line))
        caller_files = {idx.functions[c].file for d, c in chain if d == 1}
        tests = [m for m in mentions if is_test_file(m[0])]
        other = [m for m in mentions if not is_test_file(m[0])]
        scope_note = (
            f" (a common name: only files that also mention `{fn.class_name}`)"
            if common and fn.class_name
            else ""
        )
        out += [
            "",
            f"## Where the name `{fn.name}` appears{scope_note} ({len(other)} lines outside tests)",
            "",
            "Includes calls already listed, unrelated uses of the same name, and uses"
            " static analysis cannot see (callbacks, tables, strings, dynamic calls)."
            " Lines in files with no known caller are the ones to check.",
            "",
        ]
        if common and not fn.class_name:
            out.append(
                f"`{fn.name}` is too common a name for its mentions to mean much;"
                " rely on the callers above and on the tests."
            )
        for rel, n, text in other[:MAX_MENTIONS]:
            flag = "" if rel in caller_files or rel == fn.file else " ← no known caller here"
            out.append(f"- {rel}:{n}: `{text}`{flag}")
        if len(other) > MAX_MENTIONS:
            out.append(f"- … {len(other) - MAX_MENTIONS} more")
        out += ["", f"## Tests mentioning it ({len({t[0] for t in tests})} files)", ""]
        for rel in sorted({t[0] for t in tests})[:20]:
            out.append(f"- `{rel}`")
        if not tests:
            out.append("None found by name. Consider adding one before changing it.")
    return "\n".join(out)
