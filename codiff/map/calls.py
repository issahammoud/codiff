"""Classify the calls the resolver could not follow.

The call graph is evidence, not truth: a call missing from it may be a call to
a library, a method on a builtin type, or a real internal call made through
something static analysis cannot see (dynamic dispatch, callbacks, untyped
receivers). Each raw call is put in one bucket so coverage can be reported
honestly instead of silently treating "unresolved" as "absent".

Buckets:
  internal  — the target lives in the repo (we know its file), even though
              no function was matched (e.g. a dataclass constructor)
  external  — cannot be repo code: imported from outside the repo, a builtin
              name, a method of a builtin type on an untyped receiver, or a
              name no function or class in the repo has
  unknown   — the name exists in the repo but we cannot tell which definition
              (or whether it is one at all); the real blind spot
"""

import builtins
from dataclasses import dataclass, field

# Builtin names called bare (``len(x)``, ``setTimeout(f)``).
_PY_BUILTINS = frozenset(dir(builtins))
_JS_GLOBALS = frozenset(
    """
    Array ArrayBuffer Boolean BigInt DataView Date Error EvalError Function Infinity
    Intl JSON Map Math NaN Number Object Promise Proxy RangeError ReferenceError
    Reflect RegExp Set String Symbol SyntaxError TypeError URIError URL
    URLSearchParams WeakMap WeakSet AbortController Blob FormData Headers Request
    Response TextDecoder TextEncoder WebSocket Worker alert atob btoa
    cancelAnimationFrame clearInterval clearTimeout console crypto decodeURI
    decodeURIComponent document encodeURI encodeURIComponent fetch globalThis
    isFinite isNaN localStorage location navigator parseFloat parseInt process
    queueMicrotask require requestAnimationFrame sessionStorage setInterval
    setTimeout structuredClone window describe it test expect beforeEach afterEach
    beforeAll afterAll jest vi
    """.split()
)

# Methods of builtin types, called on a receiver whose type is unknown
# (``items.append(x)``, ``list.map(f)``). Very likely not repo code.
_PY_METHODS = frozenset(
    m
    for t in (str, bytes, list, dict, set, frozenset, tuple, int, float)
    for m in dir(t)
    if not m.startswith("__")
)
_JS_METHODS = frozenset(
    """
    map filter reduce reduceRight forEach find findIndex findLast some every includes
    indexOf lastIndexOf push pop shift unshift slice splice concat join sort reverse
    keys values entries has get set delete add clear then catch finally trim trimStart
    trimEnd split replace replaceAll toLowerCase toUpperCase startsWith endsWith
    padStart padEnd toString toFixed toISOString match matchAll test exec charAt
    charCodeAt substring substr flat flatMap fill at assign freeze stringify parse log
    error warn info debug now floor ceil round max min abs random from of isArray
    resolve reject all allSettled race bind call apply getTime getDate
    addEventListener removeEventListener preventDefault stopPropagation
    querySelector querySelectorAll getElementById appendChild removeChild
    setAttribute getAttribute focus blur click
    """.split()
)

_SELF_WORDS = frozenset({"self", "this", "cls", "super"})


@dataclass
class CallStats:
    resolved: int = 0
    internal: int = 0
    external: int = 0
    unknown: int = 0
    guessed: int = 0  # part of unknown: matched on method name only, not drawn
    unknown_samples: list[str] = field(default_factory=list)

    def add(self, other: "CallStats", max_samples: int = 0) -> None:
        self.resolved += other.resolved
        self.internal += other.internal
        self.external += other.external
        self.unknown += other.unknown
        self.guessed += other.guessed
        room = max_samples - len(self.unknown_samples)
        if room > 0:
            self.unknown_samples.extend(other.unknown_samples[:room])

    @property
    def coverage(self) -> float | None:
        """Share of repo-relevant calls we can place: (resolved + internal) / (… + unknown)."""
        known = self.resolved + self.internal
        total = known + self.unknown
        return round(known / total, 3) if total else None

    def to_dict(self) -> dict:
        return {
            "resolved": self.resolved,
            "internal_unmatched": self.internal,
            "external": self.external,
            "unknown": self.unknown,
            "guessed_not_drawn": self.guessed,
            "coverage": self.coverage,
        }


def classify_call(
    raw: str,
    file_path: str,
    file_imports: dict[str, str],
    locate,
    class_files: dict[str, str],
    repo_names: "frozenset[str] | set[str]",
) -> tuple[str, str | None]:
    """Return (bucket, target_file) for one unresolved raw call.

    *locate(path)* maps a dotted import path to a repo file, or None.
    *class_files* maps unambiguous class names to their file.
    *repo_names* holds every function and class name defined in the repo: a
    call whose name is not among them cannot reach repo code.
    """
    is_ts = not file_path.endswith(".py")
    raw = raw.strip()
    head = raw.split(".", 1)[0].split("(", 1)[0]
    last = raw.rsplit(".", 1)[-1].split("(", 1)[0]

    if head in file_imports:
        target = locate(file_imports[head])
        return ("internal", target) if target else ("external", None)

    if last not in repo_names:
        return "external", None

    if head in _SELF_WORDS:
        return "unknown", None

    if "." not in raw:
        if raw in (_JS_GLOBALS if is_ts else _PY_BUILTINS):
            return "external", None
        if raw in class_files:
            return "internal", class_files[raw]
        return "unknown", None

    if head in (_JS_GLOBALS if is_ts else _PY_BUILTINS):
        return "external", None
    if last in (_JS_METHODS if is_ts else _PY_METHODS):
        return "external", None
    return "unknown", None
