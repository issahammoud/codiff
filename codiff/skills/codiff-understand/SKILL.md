---
name: codiff-understand
description: Explain a large codebase — its components, how they depend on each other, its main flows and where to start reading — using codiff's code map, and write a shareable guide. Use when someone wants to understand, onboard onto, or get an overview / architecture / mental model of a repository or a big part of it, including code generated quickly by coding agents.
---

# Understand a codebase with codiff

You help a developer build a correct mental model of a codebase too large to
read. `codiff map` gives you the structure — components, their interfaces and
dependencies, entry points — computed from calls, imports and git co-change.
You turn that into names, explanations and a reading path, checking the code
wherever a claim matters.

## Ground rules

- **The map is evidence, not truth.** Static analysis misses dynamic calls,
  callbacks, framework wiring and untyped receivers. Each component shows its
  call coverage; trust low-coverage parts less.
- **Never state as fact what you only inferred from the map.** "No known
  callers" is not "unused"; a missing edge is not proof of independence. Before
  writing such a claim, check it (grep for the name, read the call site) or
  label it as inferred.
- **Read little, read well.** Never read a whole component. Use key-file
  summaries, interfaces and entry points to choose the few places worth opening,
  and open them with line ranges.
- **Component ids (C1, C2.3) are not stable** across code changes. In anything
  you write for people, use the names you give components. Every output shows
  a *map id*; if a drill-down's id differs from the overview's, the code
  changed in between — rebuild the overview before trusting the ids.

## Tools

If the codiff MCP tools are available, use them; otherwise run the CLI twin.
They return the same Markdown.

| MCP tool | CLI |
|---|---|
| `codiff_overview` | `codiff map` |
| `codiff_component` | `codiff map --component C3` |
| `codiff_function` | `codiff map --function NAME` |
| `codiff_impact` | `codiff map --impact NAME` |

If neither works, install codiff: `pip install codiff` (or `uvx codiff …`).
Maps are cached: repeated calls on unchanged code are instant.

## Step 0 — Read what the authors wrote

Before the map, skim the existing documentation: the README, `docs/` (and any
architecture / design / ADR files), `CLAUDE.md`, `AGENTS.md`, `CONTRIBUTING.md`,
and READMEs inside the main packages. Note the names the authors use for the
parts, the layering rules they state, and how the system is run. Reuse their
vocabulary; where the map disagrees with the docs, that is worth reporting.
Do not spend more than a few minutes here on a large repo.

## Step 1 — Build the map

`codiff_overview` (CLI: `codiff map -o /tmp/codiff-map.md`) — whole repo,
tests excluded. Useful options: `--path DIR` (repeatable) to focus on part of a repo,
`--include-tests`, `--ref REF` to map a commit instead of the working tree,
`--format json` for everything in machine-readable form.

Read the overview file. Note the size, the call coverage, the components, the
two-way dependencies, the folders that disagree with coupling, and the blind
spots. The map is cached: drill-downs on unchanged code return instantly with
the same ids (`--no-cache` forces a rebuild).

If the repository mixes languages (the blind spots say so), calls between them
— a frontend calling the backend over HTTP — are not in the map. Find those
links yourself: grep the backend for route declarations and the frontend for
the matching paths, and describe that seam explicitly in the guide.

## Step 2 — Name every component

Name **every** component in the table from the overview alone; drill in
(`--component`) only for the **3–5** that are most central (most used by
others) or most confusing (mixed folders, low cohesion, a name you cannot
find). Reading every component's details on a large repo costs a lot and adds
little. For each component, largest first, decide:

- a **name** (2–5 words, what it *is*, e.g. "Agent runtime", "Slides editor");
- its **role** in one sentence (what it is responsible for, who uses it).

Use, in order, until you are confident:

1. its folders, key-file summaries, parts and repeated file names (e.g.
   `routes.py ×12`: a layer cut across features rather than a feature) —
   already in the overview;
2. the functions other components call it through ("Used from outside
   through") and its probable entry points;
3. `codiff map --component C<n>` for the boundary calls and the full file list;
4. the header and a few top functions of its 1–2 most central key files.

If two components look like one thing, or one looks like two things, say so —
that is a finding, not a mistake to hide.

## Step 3 — Trace the main flows

Pick the 2–4 entry points that matter most (high "reaches", strong hints such
as decorators, `main`, re-exported by a package). For each:

```bash
codiff map --function <id or Class.method or name>
```

The function view lists every call in the body — resolved ones with their
file and component, then those whose target is only known by file, unknown,
or external — and, for an interface method, the classes implementing it.
Follow the most important calls 2–3 levels down, reading only the relevant
bodies. Describe the flow as a short numbered path through components, with
`file:line` for each step. Where the trail goes cold (an unknown call, a
dispatch through a registry or an interface with several implementations),
say so and grep for the likely target.

## Step 4 — Write the guide

Unless the user asks for another place or format, write `CODEBASE_GUIDE.md` at
the repository root (ask before overwriting an existing file). Keep it under
~300 lines. Structure:

1. **What this is** — 3–5 sentences: purpose, main parts, tech, size.
2. **Map** — the Mermaid diagram from the overview, with components relabelled
   by their names (keep only edges that help; drop tiny components).
3. **Components** — one short section each: name, role, where it lives
   (folders), how others use it (interface), key files to open first, notable
   facts. Mark claims you verified in code with ✓ and claims from the map only
   with *(inferred)*.
4. **Main flows** — the paths from Step 3.
5. **Where to start reading** — an ordered list of 8–15 files or functions,
   from entry points to core to leaves, each with one line on why.
6. **Things to know** — two-way dependencies, folders split across
   components, surprises, and the blind spots (low coverage areas) where the
   reader should not trust the map.
7. A footer: generated with `codiff map` on <commit/date>, coverage X%.

Do not paste the raw map into the guide; it is the source, not the result.

## Step 5 — Answer follow-up questions

Answer from the graph first, then confirm in code:

| Question | Start with |
|---|---|
| "What does X do / who uses X?" | `codiff map --function X` |
| "What is this part for?" | `codiff map --component C<n>` |
| "Where is Y handled?" | grep for the vocabulary, then `--function` on hits |
| "What breaks if I change X?" | `codiff_impact` / `codiff map --impact X` (callers 2 levels up, interface users, name mentions, tests) |
| "How did this part come to be?" | `git log --stat -- <folders>` and `codiff diff --base <old> --head <new>` |

Always cite `file:line`, and say when an answer rests on the map alone.

Before changing a function during the conversation, call `codiff_impact`
(`codiff map --impact NAME`) and update or check every caller and use it lists.
