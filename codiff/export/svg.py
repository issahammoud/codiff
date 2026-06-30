"""Convert an AnalysisResult to SVG using beautiful-mermaid (npm package).

https://github.com/lukilabs/beautiful-mermaid

On first use, installs beautiful-mermaid to ~/.codiff/beautiful-mermaid/ via npm
and writes a small runner script there.  Subsequent calls reuse the installation.

Requires Node.js and npm to be available on PATH.
"""

import json
import re
import subprocess
from pathlib import Path

from codiff.export.mermaid import render_mermaid
from codiff.schema.diff import AnalysisResult

_CACHE_DIR = Path.home() / ".codiff" / "beautiful-mermaid"

# Mirror the palette defined in mermaid.py (_THEME / _S) as beautiful-mermaid options.
_CODIFF_THEME = {
    "bg": "#ffffff",  # background
    "fg": "#1e293b",  # primaryTextColor
    "line": "#64748b",  # lineColor
    "border": "#94a3b8",  # primaryBorderColor
    "surface": "#f8fafc",  # primaryColor / clusterBkg
    "font": "ui-monospace, SFMono-Regular, Menlo, monospace",
}

# ES-module runner: reads {code, theme} JSON from stdin, writes SVG to stdout.
# The content hash is checked on every startup — changing _RUNNER auto-updates
# the file in ~/.codiff/beautiful-mermaid/render.mjs.
_RUNNER = """\
import { renderMermaidSVG } from 'beautiful-mermaid';
const chunks = [];
process.stdin.on('data', c => chunks.push(c));
process.stdin.on('end', () => {
  const { code, theme } = JSON.parse(Buffer.concat(chunks).toString('utf-8'));
  try {
    process.stdout.write(renderMermaidSVG(code, theme));
  } catch (e) {
    process.stderr.write(String(e) + '\\n');
    process.exit(1);
  }
});
"""


def _ensure_installed() -> Path:
    """Install beautiful-mermaid to ~/.codiff/beautiful-mermaid/ if needed.

    Also (re)writes render.mjs whenever _RUNNER changes, so updates to the
    runner script in this file are picked up automatically.
    """
    runner = _CACHE_DIR / "render.mjs"
    npm_marker = _CACHE_DIR / "node_modules" / "beautiful-mermaid" / "package.json"

    if not npm_marker.exists():
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        (_CACHE_DIR / "package.json").write_text('{"type":"module","private":true}')
        try:
            subprocess.run(
                ["npm", "install", "--silent", "beautiful-mermaid"],
                cwd=_CACHE_DIR,
                check=True,
                capture_output=True,
            )
        except FileNotFoundError:
            raise RuntimeError(
                "npm not found — install Node.js to use SVG export.\n  https://nodejs.org"
            )
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"Failed to install beautiful-mermaid:\n{exc.stderr.decode()}")

    if not runner.exists() or runner.read_text() != _RUNNER:
        runner.write_text(_RUNNER)

    return runner


def _extract_mermaid_blocks(mermaid_md: str) -> list[str]:
    """Strip ```mermaid fences and return each block's raw diagram text."""
    return re.findall(r"```mermaid\n(.*?)```", mermaid_md, re.DOTALL)


def _strip_directives(block: str) -> str:
    """Remove %%{...}%% init lines.

    beautiful-mermaid doesn't use them, and their presence on the first line
    confuses diagram-type detection (it falls through to the flowchart parser
    which rejects 'classDiagram' as an invalid header).
    """
    lines = [ln for ln in block.splitlines() if not ln.strip().startswith("%%")]
    return "\n".join(lines)


def _expand_labels(block: str) -> str:
    """Replace short IDs (n0, n1, …) with their display names throughout a block.

    beautiful-mermaid's class parser uses (\\S+?) to capture node IDs, so it
    reads `class n5["PostgresSaver"] {` and takes the entire string
    `n5["PostgresSaver"]` as both the node ID and display label.  Replacing
    short IDs with their sanitised display names before rendering gives each
    node its intended human-readable label and keeps relationship arrows correct.
    """
    id_to_label: dict[str, str] = {}
    for m in re.finditer(r'class\s+(n\d+)\["([^"]+)"\]', block):
        short_id, raw_label = m.group(1), m.group(2)
        safe = re.sub(r"[^a-zA-Z0-9]", "_", raw_label).strip("_") or short_id
        id_to_label[short_id] = safe

    if not id_to_label:
        return block

    result = block
    # Longest IDs first so n10 is not partially matched by the n1 pattern.
    for sid, label in sorted(id_to_label.items(), key=lambda x: -len(x[0])):
        result = re.sub(
            r"\bclass\s+" + re.escape(sid) + r'\["[^"]*"\]',
            "class " + label,
            result,
        )
        result = re.sub(r"\b" + re.escape(sid) + r"_d\b", label + "_d", result)
        result = re.sub(r"\b" + re.escape(sid) + r"\b", label, result)

    return result


def _extract_style_map(block: str) -> dict[str, dict[str, str]]:
    """Parse `style NodeID fill:…,color:…,stroke:…` directives into a dict.

    codiff's mermaid renderer emits one `style` line per node to encode
    added/modified/removed colours.  We reuse those colours when generating SVG.
    """
    style_map: dict[str, dict[str, str]] = {}
    for m in re.finditer(r"^\s*style\s+(\S+)\s+(.+)$", block, re.MULTILINE):
        node_id = m.group(1)
        props: dict[str, str] = {}
        for pair in m.group(2).split(","):
            if ":" in pair:
                k, v = pair.split(":", 1)
                k, v = k.strip(), v.strip().rstrip(";")
                if k in ("fill", "stroke", "color"):
                    props[k] = v
        if props:
            style_map[node_id] = props
    return style_map


def _inject_node_styles(svg: str, style_map: dict[str, dict[str, str]]) -> str:
    """Inject per-node CSS variable overrides into the SVG's <style> block.

    beautiful-mermaid builds its colours entirely from CSS custom properties
    (--_node-fill, --_node-stroke, --_text, etc.) that are set on the root <svg>
    and inherited by all descendants.  Overriding them on individual
    `.class-node[data-id="…"]` groups via a higher-specificity rule lets us
    restore codiff's green / yellow / red colour coding without touching the SVG
    element tree.
    """
    if not style_map:
        return svg

    rules: list[str] = []
    for node_id, props in style_map.items():
        fill = props.get("fill", "")
        stroke = props.get("stroke", "")
        color = props.get("color", "")

        vars_: list[str] = []
        if fill:
            vars_.append(f"--_node-fill: {fill};")
            # Make the header the same colour as the body so the whole box is tinted,
            # matching the original mermaid style where fill covers the full node.
            vars_.append(f"--_group-hdr: {fill};")
        if stroke:
            vars_.append(f"--_node-stroke: {stroke};")
            vars_.append(f"--_inner-stroke: {stroke};")
        if color:
            vars_.append(f"--_text: {color};")
            vars_.append(f"--_text-sec: {color};")
            vars_.append(f"--_text-muted: {color};")

        if vars_:
            rules.append(
                f'  .class-node[data-id="{node_id}"] {{\n'
                + "\n".join(f"    {v}" for v in vars_)
                + "\n  }"
            )

    if not rules:
        return svg

    return svg.replace("</style>", "\n".join(rules) + "\n</style>", 1)


def _svg_dimensions(svg: str) -> tuple[float, float]:
    """Extract (width, height) from an SVG root element's attributes."""
    m = re.search(r'<svg[^>]*\swidth="([0-9.]+)"[^>]*\sheight="([0-9.]+)"', svg)
    if not m:
        m = re.search(r'<svg[^>]*\sheight="([0-9.]+)"[^>]*\swidth="([0-9.]+)"', svg)
        if m:
            return float(m.group(2)), float(m.group(1))
    if m:
        return float(m.group(1)), float(m.group(2))
    m = re.search(r'viewBox="[0-9.]+ [0-9.]+ ([0-9.]+) ([0-9.]+)"', svg)
    return (float(m.group(1)), float(m.group(2))) if m else (800.0, 600.0)


def _combine_svgs(svgs: list[str]) -> str:
    """Merge multiple SVG documents into one by stacking them vertically.

    SVG supports nested <svg> elements with x/y positioning, producing a single
    valid XML document.  The style attribute (which carries --bg/--fg variable
    definitions) is preserved on each nested <svg> so that color-mix() and all
    other var(--…) expressions resolve correctly.
    """
    if len(svgs) == 1:
        return svgs[0]

    _GAP = 32.0
    dims = [_svg_dimensions(s) for s in svgs]
    total_w = max(w for w, _ in dims)
    total_h = sum(h for _, h in dims) + _GAP * (len(svgs) - 1)

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg"'
        f' width="{total_w}" height="{total_h}"'
        f' viewBox="0 0 {total_w} {total_h}">'
    ]
    y = 0.0
    for svg, (w, h) in zip(svgs, dims):
        style_m = re.search(r'<svg[^>]+\bstyle="([^"]*)"', svg)
        style_attr = f' style="{style_m.group(1)}"' if style_m else ""
        inner = re.sub(r"^<svg[^>]*>", "", svg.strip(), count=1)
        inner = re.sub(r"</svg>\s*$", "", inner)
        parts.append(f'<svg x="0" y="{y}" width="{w}" height="{h}"{style_attr}>{inner}</svg>')
        y += h + _GAP
    parts.append("</svg>")
    return "\n".join(parts)


_DIAGRAM_HEADER = re.compile(r"^\s*(classDiagram|direction\s+\w+)\s*$", re.IGNORECASE)


def _merge_blocks(blocks: list[str]) -> str:
    """Merge multiple classDiagram blocks into a single one.

    render_mermaid emits two blocks — connected nodes (with relationship arrows)
    and isolated nodes (wrapped in namespace groups).  Both use the same short-ID
    namespace so merging is safe.  We keep the header from the first block and
    strip the 'classDiagram' / 'direction' lines from every subsequent block
    before appending its body.
    """
    if len(blocks) == 1:
        return blocks[0]

    merged: list[str] = []
    for i, block in enumerate(blocks):
        cleaned = _strip_directives(block)
        for line in cleaned.splitlines():
            if i > 0 and _DIAGRAM_HEADER.match(line):
                continue
            merged.append(line)

    return "\n".join(merged)


def _render_block(block: str, runner: Path) -> str:
    """Prepare *block* and render it to SVG via beautiful-mermaid."""
    expanded = _expand_labels(block)
    style_map = _extract_style_map(expanded)

    payload = json.dumps({"code": expanded.strip(), "theme": _CODIFF_THEME})
    result = subprocess.run(
        ["node", str(runner)],
        input=payload,
        cwd=_CACHE_DIR,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"beautiful-mermaid render failed:\n{result.stderr}")

    return _inject_node_styles(result.stdout, style_map)


def render_svg(result: AnalysisResult) -> str:
    """Render *result* as a single SVG via beautiful-mermaid.

    Steps:
      1. Generate the Mermaid markdown via render_mermaid().
      2. Extract all ```mermaid … ``` blocks (connected + isolated diagrams).
      3. Merge them into one classDiagram block so ELK lays everything out together.
      4. Expand short IDs, strip %%{init} directives, pass to beautiful-mermaid.
      5. Inject per-node CSS overrides for added/modified/removed colour coding.

    Installs beautiful-mermaid to ~/.codiff/beautiful-mermaid/ on first call.
    """
    runner = _ensure_installed()
    mermaid_md = render_mermaid(result)
    blocks = _extract_mermaid_blocks(mermaid_md)

    if not blocks:
        return '<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"></svg>'

    merged = _merge_blocks(blocks)
    return _render_block(merged, runner)
