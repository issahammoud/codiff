# Changelog

## [0.2.0] - 2026-12-07

### Added

- `codiff map` maps a whole codebase for onboarding and code understanding:
  - its components, clustered deterministically from resolved calls, imports and git co-change;
  - how the components depend on each other, the functions each is used through, probable entry points, layers and blind spots;
  - `--component C3` and `--function NAME` drill in; `--path` and `--ref` restrict the map to folders or a commit; `--format json` gives machine-readable output.

  The map is presented as evidence, not ground truth: call coverage is reported, and "no known callers" is never presented as "unused".
- `codiff map --impact NAME` lists what depends on a function before it changes: transitive callers, callers through interfaces it implements, name mentions outside resolved calls, and the tests that mention it.
- Evidence of indirect use, so callbacks and framework wiring are not reported as entry points or dead code:
  - names referenced outside a call;
  - decorators in use;
  - interface and protocol implementations;
  - calls through typed attributes and parameters.
- Maps are cached per user in `~/.cache/codiff/map` (`$XDG_CACHE_HOME`), so drill-downs on unchanged code are instant. Every output carries a map id; `--no-cache` forces a rebuild.
- The `codiff-understand` skill writes a shareable `CODEBASE_GUIDE.md` (components, main flows, reading path) and answers follow-up questions from the map and the code. `codiff init` installs it where each agent looks for skills:
  - `.claude/skills/` for Claude;
  - `.agents/skills/` for Codex and Gemini;
  - `~/.vibe/skills/` for Vibe.

  Re-running `codiff init` updates unedited copies and keeps local edits.

### Changed

- The MCP server now provides `codiff_overview`, `codiff_component`, `codiff_function` and `codiff_impact`, and sends instructions to the agent. The tools are async and run in a worker thread; errors come back as text.
- `codiff_diff` is no longer an MCP tool. Structural diagrams for pull requests come from the GitHub Action (`codiff init --agent github-actions`); `codiff diff` is unchanged.
- `codiff init` replaces the codiff instructions block in `CLAUDE.md` / `AGENTS.md` / `GEMINI.md` when its end marker is present, instead of leaving an old block in place.
- `.codiff.db` index format 3, rebuilt automatically on first run.

### Fixed

- `self.attr.method()` resolved to the attribute instead of the method.
- `self.m()` could resolve to a same-named class in another file; the caller's own class is now checked first.
- Imports were linked across languages (a Python file "importing" a TypeScript file of the same name).

## [0.1.4] - 2026-12-05

### Fixed

- Worker pools crashed on macOS (and Windows), where processes start with `spawn` instead of `fork`. Workers now receive their state through a pool initializer, and the start method is chosen explicitly per platform.
- Running the same diff twice could give different added/modified/removed results, depending on what earlier runs left in `.codiff.db`:
  - incremental DB updates indexed `HEAD` instead of the requested ref;
  - colliding package paths were resolved in filesystem walk order;
  - classes without superclasses were dropped, so constructor calls resolved differently in full and incremental parses;
  - base and head snapshots were built with different resolution contexts.
- Imports are resolved per file. Before, all files' imports were merged, so a name imported in one file could change how a call resolved in another.
- Python `__init__.py` re-exports (absolute, relative, aliased, submodules, `import *`) and TypeScript barrels (`index.ts`/`index.tsx`: named, aliased, default, `export *`, `export * as NS`) are now followed to the real definition, including chains of re-exports.
- Module ids now strip only the trailing `.py`. Paths such as `languages/python/x.py` became `languagesthon.x`, and methods named `py…` were cut short, so calls inside those files never resolved.
- Dependencies are capped below releases that break codiff: `mcp<2`, `tree-sitter<0.26`.

### Changed

- `.codiff.db` records an index format version. A database written by an older codiff is rebuilt from scratch on the first run, instead of mixing old and new function ids.

## [0.1.3] - 2026-07-04

### Fixed

- `compute_diff` indexed the DB at `HEAD` instead of `base_ref`. In the GitHub Action, where the PR head is checked out, this inverted `calls +/-` annotations and swapped added/removed relations.

## [0.1.2] - 2026-07-03

### Added

- GitHub Actions integration: `codiff init --agent github-actions` scaffolds `.github/workflows/codiff.yml`, which posts the structural diff as a PR comment.
- Mermaid output carries a `<!-- codiff-mermaid -->` marker, so the Action skips PRs whose description already embeds a diagram.

## [0.1.1] - 2026-06-30

### Fixed

- MCP tool (`codiff_diff`) blocked indefinitely when called from Claude Code or any other stdio-based MCP host. `ProcessPoolExecutor` worker processes inherited the server's stdin/stdout file descriptors (the JSON-RPC channel), corrupting the protocol. The MCP path now runs parsing and call resolution sequentially in-process (`max_workers=1`) — no subprocesses, no inherited file descriptors.
- `codiff init --agent` now pre-builds the call-graph index with full parallelism after writing the agent config files, so the first MCP diff call hits the fast incremental path instead of paying the full-index cost.

## [0.1.0] - 2026-06-30

First public release.

### Core

- Structural call-graph diff: computes added, modified, and removed functions between any two git refs by diffing resolved call graphs, not line diffs
- SQLite-backed index (`.codiff.db`) for fast incremental re-parsing — only changed files are re-parsed on subsequent runs; stale callers (functions whose callees were renamed or deleted) are detected and re-parsed automatically
- Multiprocessing parser and resolver for large codebases

### Language support

- Python — functions, methods, nested functions, class hierarchies
- TypeScript / TSX — functions, arrow functions, class methods, JSX calls, Zustand store methods

### Output formats

- **Terminal** — UML-style file boxes with chain-consistent colors, intra-file call depth, cross-file arrows, class relationship annotations
- **Mermaid** — two `classDiagram` blocks (connected modules with ELK layout + isolated modules grouped by directory); renders natively in GitHub PR descriptions
- **JSON** — structured output for editor integrations

### Agent integration

- MCP server (`codiff-mcp`) exposing a single `codiff_diff` tool
- `codiff init --agent <agent>` writes MCP config and project instructions for Claude Code, OpenAI Codex CLI, Gemini CLI, and Mistral Vibe
