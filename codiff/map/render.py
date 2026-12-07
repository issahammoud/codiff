"""Render a code map as Markdown: an overview, one component, or one function.

The Markdown is meant both for people (a shareable file) and for agents
(a compact, token-budgeted summary they can drill into). Every claim derived
from the call graph is worded as evidence and carries its coverage.
"""

from __future__ import annotations

from collections import Counter

from codiff.map.builder import RepoIndex, short_name

SHOW_MIN_FILES = 5  # components smaller than this are listed, not detailed
MAX_DIAGRAM_NODES = 18
MAX_DIAGRAM_EDGES = 36

_CAVEAT = (
    "> Built by `codiff map` from static analysis (calls, imports) and git co-change. "
    "It is **evidence, not ground truth**: calls through dynamic dispatch, callbacks or "
    "untyped values may be missing. *No known callers* does not mean unused; check the "
    "code before relying on it."
)


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{round(100 * x)}%"


def _split_dirs(comp: dict, n: int = 3) -> tuple[str, list[str]]:
    """(shared prefix, names) for a component's main folders.

    The prefix is what the listed folders have in common, so a component in
    ``src/pkg/a`` and ``src/pkg/b`` reads ``src/pkg/`` → a, b.
    """
    paths = [d["path"] for d in comp["dirs"][:n]]
    if not paths:
        return comp["common_dir"], []
    split = [p.split("/") for p in paths]
    common: list[str] = []
    for seg in zip(*split):
        if len(set(seg)) != 1:
            break
        common.append(seg[0])
    if len(paths) == 1 or len(common) == min(len(p) for p in split):
        # One folder, or one is the parent of the others: name the deepest.
        prefix = "/".join(split[0][:-1])
        return prefix, [p.split("/")[-1] for p in paths]
    prefix = "/".join(common)
    names = [_trim("/".join(p[len(common) :])) for p in split]
    return prefix, list(dict.fromkeys(names))


_BOILERPLATE = ("src", "lib", "app")


def _trim(name: str) -> str:
    """``slides/src/lib`` → ``slides``: layout folders say nothing about content."""
    parts = name.split("/")
    while len(parts) > 1 and parts[-1] in _BOILERPLATE:
        parts.pop()
    return "/".join(parts)


def _layer(comp: dict) -> str:
    """`` · mostly */routes.py (12)`` when a file name dominates the component."""
    layers = comp.get("layers") or []
    if not layers:
        return ""
    return " · " + ", ".join(f"{x['name']} ×{x['files']}" for x in layers)


def _langs(comp: dict) -> str:
    langs = comp.get("languages") or {}
    if len(langs) < 2:
        return ""
    names = {"py": "Python", "ts": "TS/JS"}
    return " · " + " + ".join(
        f"{names.get(k, k)} {v}" for k, v in sorted(langs.items(), key=lambda x: -x[1])
    )


def _label(comp: dict, n: int = 3) -> str:
    base = ", ".join(_split_dirs(comp, n)[1]) or comp["common_dir"]
    layers = comp.get("layers") or []
    return base + (f" ({layers[0]['name']})" if layers else "")


def _where(comp: dict) -> str:
    prefix, names = _split_dirs(comp)
    label = ", ".join(names)
    where = f"`{prefix}/` → {label}" if prefix else label
    return where + _layer(comp) + _langs(comp)


def _loc(ref: dict) -> str:
    return f"`{ref['name']}` ({ref['file']}:{ref['line']})"


def _deps(rows: list[dict], n: int = 4) -> str:
    if not rows:
        return "—"
    return ", ".join(f"{r['component']} ({r['calls'] + r['imports']})" for r in rows[:n])


def render_overview(desc: dict) -> str:
    s = desc["summary"]
    comps = desc["components"]
    shown = [c for c in comps if c["files"] >= SHOW_MIN_FILES]
    small = [c for c in comps if c["files"] < SHOW_MIN_FILES]
    calls = s["calls"]
    out = [
        f"# Code map: {s['repo']} ({s['ref']})",
        "",
        _CAVEAT,
        "",
        "## Overview",
        "",
        f"- **Scope:** {', '.join(s['scope'])}"
        f" — {s['files']} files, {s['functions']} functions, {s['lines']:,} lines"
        f" ({'tests included' if s['include_tests'] else 'tests excluded'})",
        f"- **Components:** {len(shown)} described below"
        + (f", plus {len(small)} small groups listed at the end" if small else ""),
        f"- **Call coverage:** {_pct(calls['coverage'])} of calls that could target repo code"
        f" were placed ({calls['resolved']} resolved to a function,"
        f" {calls['internal_unmatched']} to a known file; {calls['unknown']} unknown,"
        f" of which {calls['guessed_not_drawn']} were matched on a method name only and"
        " are not drawn;"
        f" {calls['external']} external/builtin ignored)",
        f"- **Co-change:** {s['cochange_commits']} commits used",
    ]
    if s.get("map_id"):
        out.append(
            f"- **Map id:** `{s['map_id']}` (drill-downs with another id were computed on"
            " different code; rebuild this overview)"
        )
    if s.get("placed_by_folder_only"):
        out.append(
            f"- **Placed by folder only:** {s['placed_by_folder_only']} files have no call,"
            " import or co-change link (e.g. empty `__init__.py`); they were put with the"
            " component that owns their folder."
        )
    if s.get("duplicate_function_ids"):
        out.append(
            f"- **Note:** {s['duplicate_function_ids']} functions share an id with another"
            " (overloads, conditional definitions); they are merged."
        )

    out += ["", "## Component map", "", "```mermaid", "graph LR"]
    nodes = shown[:MAX_DIAGRAM_NODES]
    ids = {c["id"] for c in nodes}
    for c in nodes:
        label = _label(c, 2).replace('"', "'")
        out.append(f'  {c["id"]}["{c["id"]} · {label}<br/>{c["files"]} files"]')
    edges = [e for e in desc["edges"] if e["from"] in ids and e["to"] in ids]
    edges.sort(key=lambda e: -(e["calls"] + e["imports"]))
    for e in edges[:MAX_DIAGRAM_EDGES]:
        out.append(f"  {e['from']} -->|{e['calls'] + e['imports']}| {e['to']}")
    out += ["```", ""]
    if len(shown) > len(nodes):
        out.append(f"*Diagram shows the {len(nodes)} largest components.*\n")

    out += [
        "## Components",
        "",
        "| Id | Where | Files | Functions | Cohesion | Coverage | Depends on | Used by |",
        "|---|---|---:|---:|---:|---:|---|---|",
    ]
    for c in shown:
        out.append(
            f"| {c['id']} | {_where(c)} | {c['files']} | {c['functions']} |"
            f" {_pct(c['cohesion'])} | {_pct(c['calls']['coverage'])} |"
            f" {_deps(c['depends_on'])} | {_deps(c['used_by'])} |"
        )
    out += [
        "",
        "*Cohesion: share of a component's coupling that stays inside it. "
        "Dependency numbers: calls + imported names.*",
        "",
    ]
    for c in shown:
        out += _component_section(c, brief=True)

    if desc.get("two_way"):
        out += [
            "## Two-way dependencies",
            "",
            "Pairs of components that use each other (calls + imported names, each way)."
            " Strong pairs in both directions are hard to change or understand separately:",
            "",
        ]
        for r in desc["two_way"][:10]:
            out.append(f"- {r['a']} ⇄ {r['b']}: {r['a_to_b']} → / ← {r['b_to_a']}")
        biggest = max((len(c) for c in desc["cycles"]), default=0)
        if biggest > 2:
            out.append(
                f"\n{biggest} components are linked in one dependency cycle"
                " (each reaches the others, directly or indirectly)."
            )
        out.append("")

    split = desc["alignment"]["split_folders"]
    if split:
        out += [
            "## Where folders and coupling disagree",
            "",
            "Folders whose own files are coupled to different components:",
            "",
        ]
        for r in split:
            parts = ", ".join(f"{k}: {v}" for k, v in r["components"].items())
            out.append(f"- `{r['dir']}/` ({r['files']} files) → {parts}")
        out.append("")

    low = sorted(
        (c for c in shown if c["calls"]["coverage"] is not None),
        key=lambda c: c["calls"]["coverage"],
    )[:5]
    langs = s.get("languages") or {}
    if low or len(langs) > 1:
        out += ["## Blind spots", ""]
    if len(langs) > 1:
        out += [
            "- **Between languages:** the repo mixes "
            + " and ".join(
                f"{'Python' if k == 'py' else 'TypeScript/JavaScript'} ({v} files)"
                for k, v in sorted(langs.items())
            )
            + ". Calls between them (HTTP, RPC, CLI, message queues) are invisible here:"
            " a frontend and its backend look unrelated except through co-change."
            " Trace those links by grepping for routes / endpoints.",
            "",
        ]
    if low:
        out += ["Lowest call coverage (the graph sees least here):", ""]
        for c in low:
            samples = ", ".join(f"`{x}`" for x in c["unknown_call_samples"][:4])
            out.append(
                f"- {c['id']} ({_label(c, 2)}): {_pct(c['calls']['coverage'])}"
                + (f" — e.g. {samples}" if samples else "")
            )
        out.append("")

    if small:
        out += ["## Small groups", ""]
        for c in small:
            out.append(
                f"- {c['id']}: {', '.join(f'`{f}`' for f in c['file_list'][:4])}"
                + (" …" if len(c["file_list"]) > 4 else "")
            )
        out.append("")
    return "\n".join(out)


def _component_section(c: dict, brief: bool) -> list[str]:
    out = [f"### {c['id']} — {_where(c)}", ""]
    out.append(
        f"{c['files']} files, {c['functions']} functions, {c['lines']:,} lines;"
        f" cohesion {_pct(c['cohesion'])}, call coverage {_pct(c['calls']['coverage'])}."
    )
    dirs = ", ".join(f"`{d['path']}` ({d['files']})" for d in c["dirs"])
    out.append(f"- **Folders:** {dirs}")
    if c.get("key_files"):
        n = 4 if brief else len(c["key_files"])
        rows = [
            f"`{k['file']}`" + (f" — {k['summary']}" if k["summary"] else "")
            for k in c["key_files"][:n]
        ]
        out.append("- **Key files:** " + "; ".join(rows))
    if c["subcomponents"]:
        subs = "; ".join(f"{s['id']} {_label(s, 2)} ({s['files']})" for s in c["subcomponents"])
        out.append(f"- **Parts:** {subs}")
    if c["interface"]:
        n = 4 if brief else len(c["interface"])
        items = [
            f"{_loc(i)} ← {i['outside_callers']} from {', '.join(i['from'])}"
            for i in c["interface"][:n]
        ]
        out.append(
            f"- **Used from outside through** ({c['interface_size']} functions): "
            + "; ".join(items)
        )
    if c["hubs"]:
        n = 3 if brief else len(c["hubs"])
        out.append(
            "- **Most called inside:** "
            + "; ".join(f"{_loc(h)} ({h['callers']} callers)" for h in c["hubs"][:n])
        )
    if c["entry_points"]:
        n = 4 if brief else len(c["entry_points"])
        items = []
        for e in c["entry_points"][:n]:
            why = f" [{'; '.join(e['hints'])}]" if e["hints"] else ""
            items.append(f"{_loc(e)} reaches {e['reaches']}{why}")
        out.append("- **Probable entry points** (no known callers): " + "; ".join(items))
    out.append(
        f"- **No known callers:** {c['no_known_callers']} functions"
        " (entry points, dynamic calls, or unused)"
        + (
            f"; {c['used_indirectly']} more have no resolved caller but are referenced by"
            " name, implement a called interface, or are decorators"
            if c.get("used_indirectly")
            else ""
        )
    )
    out.append("")
    return out


def render_component(desc: dict, idx: RepoIndex, cid: str) -> str:
    comps = {c["id"]: c for c in desc["components"]}
    top_id = cid.split(".")[0]
    if top_id not in comps:
        return f"No component {cid}. Components: {', '.join(comps)}"
    c = comps[top_id]
    sub = None
    if cid != top_id:
        sub = next((s for s in c["subcomponents"] if s["id"] == cid), None)
        if sub is None:
            return f"No subcomponent {cid}."
    files = set(sub["file_list"] if sub else c["file_list"])
    comp_of = {f: x["id"] for x in desc["components"] for f in x["file_list"]}

    out = [f"# {cid} — {_where(sub or c)}", "", _CAVEAT, ""]
    if map_id := desc.get("summary", {}).get("map_id"):
        out += [f"Map id `{map_id}` (must match the overview's).", ""]
    if sub:
        out.append(f"Part of {top_id}. {sub['files']} files, {sub['functions']} functions.\n")
    else:
        out += _component_section(c, brief=False)
        out += [
            "**Depends on:** " + _deps(c["depends_on"], 10),
            "",
            "**Used by:** " + _deps(c["used_by"], 10),
            "",
        ]

    # Cross-boundary calls, grouped by the function called.
    incoming: dict[str, Counter] = {}  # inside target -> outside component -> callers
    outgoing: dict[str, Counter] = {}  # outside target -> inside callers' files
    for fid, fn in idx.functions.items():
        inside = fn.file in files
        for callee in fn.callees:
            target_in = idx.functions[callee].file in files
            if inside and not target_in:
                outgoing.setdefault(callee, Counter())[fn.file] += 1
            elif target_in and not inside:
                incoming.setdefault(callee, Counter())[comp_of.get(fn.file) or "?"] += 1

    def target(x: str) -> str:
        f = idx.functions[x]
        return f"`{short_name(x, f)}` ({f.file}:{f.line}, {comp_of.get(f.file)})"

    def ranked(d: dict[str, Counter]) -> list[tuple[str, Counter]]:
        return sorted(d.items(), key=lambda kv: (-sum(kv[1].values()), kv[0]))

    limit = 30
    if incoming:
        out += [
            f"## Called from outside ({len(incoming)} functions)",
            "",
            "Function — known callers, by component:",
            "",
        ]
        for x, by in ranked(incoming)[:limit]:
            out.append(f"- {target(x)} ← " + ", ".join(f"{k} {v}" for k, v in by.most_common()))
        if len(incoming) > limit:
            out.append(f"- … {len(incoming) - limit} more")
        out.append("")
    if outgoing:
        out += [
            f"## Calls out ({len(outgoing)} functions elsewhere)",
            "",
            "Function called — calls from here (main calling file):",
            "",
        ]
        for x, by in ranked(outgoing)[:limit]:
            top_file, _ = by.most_common(1)[0]
            out.append(f"- {target(x)} ← {sum(by.values())} (e.g. `{top_file}`)")
        if len(outgoing) > limit:
            out.append(f"- … {len(outgoing) - limit} more")
        out.append("")

    out += ["## Files", ""]
    groups = (
        c["subcomponents"]
        if (not sub and c["subcomponents"])
        else [{"id": cid, "file_list": sorted(files)}]
    )
    for g in groups:
        if len(groups) > 1:
            out.append(f"**{g['id']}** — {_label(g, 3) if 'dirs' in g else ''}")
        for f in g["file_list"]:
            n = len(idx.fns_by_file.get(f, []))
            out.append(f"- `{f}` ({n} functions)")
        out.append("")
    return "\n".join(out)


def find_functions(idx: RepoIndex, query: str) -> list[str]:
    """Match by exact id, then by id suffix (``Class.method``, ``module.fn``), then by name."""
    if query in idx.functions:
        return [query]
    suffix = [fid for fid in idx.functions if fid.endswith("." + query)]
    if suffix:
        return sorted(suffix)
    return sorted(fid for fid, fn in idx.functions.items() if fn.name == query)


def render_function(desc: dict, idx: RepoIndex, query: str) -> str:
    matches = find_functions(idx, query)
    if not matches:
        return f"No function matching `{query}` in scope."
    if len(matches) > 1:
        lines = [f"`{query}` matches {len(matches)} functions; ask again with one id:", ""]
        lines += [
            f"- `{m}` ({idx.functions[m].file}:{idx.functions[m].line})" for m in matches[:30]
        ]
        return "\n".join(lines)
    fid = matches[0]
    fn = idx.functions[fid]
    comp_of = {f: x["id"] for x in desc["components"] for f in x["file_list"]}
    from codiff.map.builder import entry_hints, indirect_users

    def ref(x: str) -> str:
        f = idx.functions[x]
        return f"`{short_name(x, f)}` ({f.file}:{f.line}, {comp_of.get(f.file)})"

    out = [
        f"# `{short_name(fid, fn)}`",
        "",
        f"- **Id:** `{fid}`",
        f"- **Where:** {fn.file}:{fn.line}-{fn.end_line}, component {comp_of.get(fn.file)}",
    ]
    if fn.decorators:
        out.append(f"- **Decorators:** {', '.join(fn.decorators)}")
    if fn.docstring:
        first = fn.docstring.strip().strip("\"'").strip().split("\n")[0]
        out.append(f"- **Docstring:** {first}")
    if s := desc.get("summary", {}).get("map_id"):
        out.append(f"- **Map id:** `{s}`")
    indirect = indirect_users(fn, idx)
    impls = [i for i in idx.implementations.get(fid, []) if i in idx.functions]

    out += ["", f"## Known callers ({len(fn.callers)})", ""]
    if fn.callers:
        out += [f"- {ref(c)}" for c in sorted(fn.callers)[:60]]
        if len(fn.callers) > 60:
            out.append(f"- … {len(fn.callers) - 60} more")
    else:
        hints = entry_hints(fn, idx)
        out.append(
            "None found."
            + (f" Hints: {'; '.join(hints)}." if hints else "")
            + ("" if indirect else " It may be an entry point, called dynamically, or unused.")
        )
    if indirect:
        out += ["", "**Used without a resolved call:** " + "; ".join(indirect) + "."]
    if impls:
        out += ["", f"**Implemented by** ({len(impls)}; calls here may run any of them):"]
        out += [f"- {ref(i)}" for i in impls[:20]]

    # Every call in the body, by what we know about its target.
    log = fn.call_log
    kinds = Counter(k for k, _, _ in log)
    out += [
        "",
        f"## Calls in its body ({len(log)})",
        "",
        f"{kinds['resolved']} resolved to a function, {kinds['internal']} to a repo file only,"
        f" {kinds['unknown'] + kinds['guessed']} unknown, {kinds['external']} external or builtin.",
        "",
    ]
    resolved = Counter(t for k, t, _ in log if k == "resolved")
    for t, n in sorted(resolved.items()):
        times = f" ×{n}" if n > 1 else ""
        if t in idx.functions:
            out.append(f"- {ref(t)}{times}")
        else:
            out.append(f"- `{t}`{times} (out of scope)")
    internal = Counter((t, f) for k, t, f in log if k == "internal")
    for (t, f), n in sorted(internal.items(), key=lambda x: (x[0][0], x[0][1] or "")):
        out.append(f"- `{t}`{f' ×{n}' if n > 1 else ''} → somewhere in {f} (no function matched)")
    unknown = Counter(t for k, t, _ in log if k == "unknown")
    guessed = Counter(t for k, t, _ in log if k == "guessed")
    if unknown or guessed:
        items = [f"`{t}`" + (f" ×{n}" if n > 1 else "") for t, n in sorted(unknown.items())]
        items += [
            f"`{t}` (guessed from the method name only)" + (f" ×{n}" if n > 1 else "")
            for t, n in sorted(guessed.items())
        ]
        out.append("- **Unknown target:** " + ", ".join(items))
    external = Counter(t for k, t, _ in log if k == "external")
    if external:
        items = [f"`{t}`" + (f" ×{n}" if n > 1 else "") for t, n in sorted(external.items())]
        out.append(
            "- **External / builtin:** " + ", ".join(items[:40]) + (" …" if len(items) > 40 else "")
        )
    if not log:
        out.append("None.")
    return "\n".join(out)
