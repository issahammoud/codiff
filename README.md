# codiff

[![PyPI](https://img.shields.io/pypi/v/codiff)](https://pypi.org/project/codiff/)
[![GitHub Marketplace](https://img.shields.io/badge/GitHub%20Marketplace-codiff%20action-blue?logo=github)](https://github.com/marketplace/actions/codiff-action)

A structural call-graph diff tool for multi-language codebases, built to work with coding agents.

Instead of a line diff, codiff shows what changed **at the function level**: which functions were added and where they hook into existing code, which were modified, which were removed — with call relationships mapped across files.

No LLM, no embeddings, fully offline.

## Supported languages

| Language | Extensions |
|---|---|
| Python | `.py` |
| TypeScript | `.ts`, `.tsx` |

## Installation

```bash
pip install codiff
```

## Quickstart

```bash
# Run from inside any git repository
codiff diff
```

This compares your working tree against `HEAD`. If everything is already committed, use `--base` and `--head` to compare two refs explicitly:

```bash
# Diff between two branches
codiff diff --base main --head my-feature

# Diff introduced by the last commit only
codiff diff --base HEAD~1 --head HEAD

# Diff between two arbitrary commits
codiff diff --base a1b2c3d --head e4f5g6h
```

To get a Mermaid diagram (useful for PR descriptions):

```bash
codiff diff --base main --format mermaid
```

To save the diagram to a file and preview it:

```bash
codiff diff --base main --format mermaid > mermaid.md
```

Open `mermaid.md` in any Markdown previewer (VS Code, GitHub, etc.) to visualise the diagram.

## Understand a codebase: `codiff map`

`codiff map` builds a map of a whole codebase for onboarding and code
understanding: the components the code actually falls into, how they depend on
each other, the functions each one is used through, probable entry points, and
where the folder layout disagrees with the coupling. It is meant for code too
large to read — including projects generated quickly with coding agents.

```bash
codiff map -o map.md                      # overview of the whole repo (tests excluded)
codiff map --component C3                 # drill into one component (or a part: C3.2)
codiff map --function get_session         # one function: where, callers, calls
codiff map --path src --ref v1.2          # one folder, at a given commit
codiff map --format json                  # everything, machine-readable
```

Components come from three framework-agnostic signals combined — resolved
calls, imports, and files changed together in git history — clustered
deterministically (the same code always gives the same map).

The map is **evidence, not ground truth**: static analysis misses dynamic
calls, callbacks and framework wiring. Every component reports its call
coverage, "no known callers" is never presented as "unused", and calls matched
on a method name alone are counted but not drawn. Functions with indirect
evidence of use — their name referenced outside a call, an interface method
they implement being called, use as a decorator — are not listed as entry
points or dead code. Calls through a typed attribute (`self._repo.find()` with
`repo: Repo` in the constructor) are followed, and calls on an interface lead
to its implementations.

The map is cached per repository (in `~/.cache/codiff/map`), so drill-downs on
unchanged code are instant and keep the same component ids. Every output
carries a *map id*; a different id means the code changed in between.
`--no-cache` forces a rebuild.

### Skill for coding agents

The **codiff-understand** skill turns the map into an explanation: it names the
components, traces the main flows, and writes a shareable `CODEBASE_GUIDE.md`
with a reading path; then answers questions by drilling into the map and the
code.

`codiff init --agent <claude|codex|gemini|vibe>` installs it where each agent
looks for skills (see below). It lives in [`codiff/skills/`](codiff/skills/)
and follows the common `SKILL.md` format, so any agent that reads skill files
can use it.

## GitHub Action

codiff is available as a GitHub Action that posts a structural diff comment on every pull request — no AI coding agent required. The comment is created when the PR opens and updated on every subsequent push.

Run once in your repository to set it up:

```bash
codiff init --agent github-actions
```

This creates `.github/workflows/codiff.yml`:

```yaml
name: codiff

on:
  pull_request:
    types: [opened, synchronize, reopened]

jobs:
  codiff:
    runs-on: ubuntu-latest
    permissions:
      pull-requests: write
    steps:
      - uses: issahammoud/codiff-action@v1
```

Commit and push the file to activate the action.

> **Note:** The GitHub Action is the way to get the structural diagram on pull requests. The agent integration below is complementary: it helps the agent understand the code and see what a change affects before making it, and does not post diagrams.

## Agent integration (MCP)

Run once per project to wire codiff into your coding agent:

```bash
codiff init --agent claude      # Claude Code
codiff init --agent codex       # OpenAI Codex CLI
codiff init --agent gemini      # Gemini CLI
codiff init --agent vibe        # Mistral Vibe
```

This registers the codiff MCP server, adds a short instructions block to the
agent's project file, and installs the skill. Re-running it updates the
instructions and any skill you have not edited; your edits are kept.

| Agent | MCP config | Instructions file | Skills |
|---|---|---|---|
| `claude` | `.mcp.json` | `CLAUDE.md` | `.claude/skills/` |
| `codex` | `.codex/config.toml` | `AGENTS.md` | `.agents/skills/` |
| `gemini` | `~/.gemini/settings.json` | `GEMINI.md` | `.agents/skills/` |
| `vibe` | `~/.vibe/config.toml` | — (sent by the MCP server) | `~/.vibe/skills/` |

The MCP server gives the agent codiff while it works with you, not only at
the end:

| Tool | When the agent uses it | CLI twin |
|---|---|---|
| `codiff_overview`, `codiff_component`, `codiff_function` | understanding code: components, interfaces, callers, calls | `codiff map` |
| `codiff_impact` | before changing or removing a function: callers (transitively), interface users, name mentions outside resolved calls, tests to run | `codiff map --impact NAME` |

Every tool has a CLI twin, so agents without MCP (or people) get the same
output. Maps are cached per repository, so after the first call each tool
answers in well under a second on unchanged code.


Here's the output of `codiff diff --base b8dde67 --head d25c385 --format mermaid` run on codiff's own codebase:

```mermaid
%%{init: {'layout': 'elk', 'elk': {'direction': 'RIGHT'}, 'maxTextSize': 999999, 'theme': 'base', 'themeVariables': {'background': '#ffffff', 'clusterBkg': '#f8fafc', 'clusterBorder': '#94a3b8', 'primaryColor': '#f8fafc', 'primaryBorderColor': '#94a3b8', 'primaryTextColor': '#1e293b', 'lineColor': '#64748b', 'fontSize': '13px', 'fontFamily': 'ui-monospace, SFMono-Regular, Menlo, monospace'}}}%%
classDiagram
    direction LR

    class n5["codiff/cli.py"] {
        ~ _run_diff()  sig
        ~ main()
    }

    class n7["codiff/diff/indexer.py"] {
        + _incremental_update_db()
        ~ _full_index()  sig
        ~ ensure_indexed()  sig
    }

    class n3["PythonParser"] {
        <<codiff/languages/python/parser.py>>
        ~ build_package_exports()  calls +1−1
    }

    class n8["codiff/diff/snapshot.py"] {
        + _chunk_to_node_info()
        + _git_changed_files()
        + _parse_and_expand_stale()
        + build_snapshot_incremental()
        ~ build_from_path()  sig
        ~ build_from_ref()  sig
        ~ load_from_db()  calls +1−1
    }
    class n0["_ClassStub"] {
        <<codiff/diff/snapshot.py>>
        + __init__()
    }
    class n1["_NodeStub"] {
        <<codiff/diff/snapshot.py>>
        + __init__()
    }

    class n2["LanguageParser"] {
        <<codiff/languages/parser.py>>
        ~ build_modules_dict()  calls +1−1
    }

    class n6["codiff/db/operations.py"] {
        + _insert_call_edges()
        + _insert_classes()
        + _insert_functions()
        + _session()
        + get_indexed_sha()
        + load_snapshot()
        + update_sha()
        + write_full_snapshot()
        + write_incremental()
    }

    style n5 fill:#fefce8,color:#854d0e,stroke:#f59e0b,stroke-width:3px
    style n7 fill:#fefce8,color:#854d0e,stroke:#f59e0b,stroke-width:3px
    style n3 fill:#fefce8,color:#854d0e,stroke:#f59e0b,stroke-width:3px
    style n8 fill:#fefce8,color:#854d0e,stroke:#f59e0b,stroke-width:3px
    style n0 fill:#f0fdf4,color:#166534,stroke:#22c55e,stroke-width:3px
    style n1 fill:#f0fdf4,color:#166534,stroke:#22c55e,stroke-width:3px
    style n2 fill:#fefce8,color:#854d0e,stroke:#f59e0b,stroke-width:3px
    style n6 fill:#f0fdf4,color:#166534,stroke:#22c55e,stroke-width:3px

    %% Relationships
    n3 --|> n2
    n5 --> n8 : calls
    n7 --> n0 : calls
    n7 --> n1 : calls
    n7 --> n6 : calls
    n7 --> n8 : calls
    n8 --> n0 : calls
    n8 --> n1 : calls
    n8 --> n6 : calls
```

Each box is a file or class. **Green** = only additions, **yellow** = at least one modification. Inside each box: `+` added function, `~` modified. Annotations: `sig` = signature changed, `calls +N−N` = now calls N more / N fewer functions. Arrows show which files call into which.

## How it works

codiff maintains a SQLite call-graph index (`.codiff.db`) at the repo root. On first run it does a full parse; on subsequent runs it re-parses only the files changed since the last indexed commit, then detects stale callers (functions whose callees were renamed or deleted) and re-parses those too. Both the base and head snapshots are built incrementally from this index, so diffs stay fast even on large codebases.

The graph delta — added, modified, removed functions — is computed deterministically from the resolved call graph.

## Requirements

- Python 3.11+
- Git

## CLI reference

```bash
# Index a repository (writes .codiff.db — runs automatically on first diff)
codiff index <path>

# Diff
codiff diff                          # diff HEAD vs working tree (terminal output)
codiff diff --format mermaid         # output a Mermaid class diagram
codiff diff --format json            # output structured JSON (for editor integrations)
codiff diff --base main              # diff a specific base ref
codiff diff --head <ref>             # diff two git refs directly
codiff diff --repo /path/to/repo     # diff a different repo
codiff diff --include-tests          # include test functions (hidden by default)
codiff diff --include-deleted        # include deleted functions (hidden by default)
codiff diff --workers 8              # set parallel worker count (default: cpu_count // 2)
codiff diff --debug                  # print timing breakdown for each processing step

# Map
codiff map                           # overview of the repo (markdown on stdout)
codiff map -o map.md                 # write to a file
codiff map --component C3            # one component (or part, e.g. C3.2)
codiff map --function NAME           # one function: id, Class.method or name
codiff map --path DIR --ref REF      # restrict to a folder / map a commit
codiff map --include-tests           # include test files (excluded by default)
codiff map --format json             # machine-readable
codiff map --impact NAME             # what depends on a function (before changing it)
codiff map --no-cache                # rebuild even if a cached map matches the code

# Configure a coding agent
codiff init --agent <agent>
```

### Output formats

| Format | Description |
|---|---|
| `terminal` | Colored terminal output with UML-style boxes (default) |
| `mermaid` | Two Mermaid `classDiagram` blocks — paste into any Markdown file or PR description |
| `json` | Structured JSON — consumed by editor integrations (e.g. the VS Code extension) |

## Reading the terminal output

The output shows one box per changed file. Boxes are laid out side by side when they fit the terminal width, with labeled arrows between adjacent connected boxes.

### Inside each file box

Methods belonging to the same class are grouped into a **dashed sub-box** (╭╌╌╌ `ClassName` ╌╌╌╮). Standalone functions appear directly in the file box. Deleted functions (only shown with `--include-deleted`) are collected into a red **╭╌╌╌ deleted ╌╌╌╮** sub-box.

Functions are listed with an indicator and an annotation:

| Indicator | Meaning |
|---|---|
| `+` green | Function was added |
| `~` yellow | Function was modified |
| `-` red | Function was removed |

| Annotation | Meaning |
|---|---|
| `entry point` | Nothing calls this new function — new public surface |
| `sig changed` | Parameters or return type changed |
| `calls changed` | The function now calls different things |
| `body changed` | Pure implementation change |

For added functions, `→` arrows show intra-file call relationships — a function indented under another calls it.

### Intra-file class relationships

When two changed classes in the same file are related, each class box shows a dim annotation before its methods:

```
╭╌╌╌ PageAwarePreChunker ╌╌╌╮
│ calls  PageAwareBuilder   │
│ ──────────────            │
│ + __init__                │
╰╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╯
```

Relationship types: `calls` (method calls to another class) and `inherits` (superclass relationship detected from class definitions).

### Colors

Functions that form a connected call chain share a color across the entire output — across boxes, across files. All magenta names belong to one chain, all cyan to another.

- **Chain color** on the function name — part of a call chain
- **White** on the function name — added/modified but not connected to any chain
- **`~` yellow** — always marks a modified function regardless of chain membership

### Arrows between file boxes

Labeled arrows appear between adjacent file boxes when there is a cross-file relationship:

| Label | Meaning |
|---|---|
| `calls ────▶` | A function in the left file calls a function in the right file |
| `inherits ────▶` | A class in the left file inherits from a class in the right file |

## Reading the Mermaid output

The Mermaid format produces **two diagrams**:

1. **Connected modules** — files that have call or inheritance relationships with other changed files. Rendered with ELK layout left-to-right, with `calls` and `inherits` arrows between class boxes.

2. **Isolated modules** — files with no cross-file relationships (e.g. migration files, config). Grouped by their top two folder levels into namespace clusters, rendered with Dagre left-to-right.

Both diagrams use color-coded class boxes:
- **Green** — only additions in this file/class
- **Yellow** — at least one modification
- **Red** — only deletions (requires `--include-deleted`)

Inside each box, functions are listed with a prefix and optional annotation:

| Prefix | Meaning |
|---|---|
| `+` | Function was added |
| `~` | Function was modified |
| `-` | Function was removed |

| Annotation | Meaning |
|---|---|
| `sig` | Parameters or return type changed |
| `calls +N−N` | Call list changed — N new callees, N dropped |

When a class appears inside a file box, its file path is shown as a `«stereotype»` subtitle below the class name.
