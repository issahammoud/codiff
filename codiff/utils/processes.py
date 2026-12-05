"""Cross-platform multiprocessing helpers."""

import multiprocessing
import sys
from multiprocessing.context import BaseContext


def mp_context() -> BaseContext:
    """Return the multiprocessing context used for codiff's worker pools.

    Linux uses ``fork``: workers inherit the parent's state copy-on-write, so
    large initializer arguments (resolver indexes, module dicts) are never
    pickled. It is requested explicitly because Python 3.14 changed the Linux
    default to ``forkserver``.

    Every other platform uses ``spawn``. On macOS ``fork`` is unsafe (system
    frameworks are not fork-safe and CPython defaults to ``spawn`` there), and
    Windows has no ``fork`` at all. Under ``spawn`` the initializer arguments
    are pickled once per worker, so all worker state must travel through the
    pool initializer rather than through module globals set in the parent.
    """
    method = "fork" if sys.platform.startswith("linux") else "spawn"
    return multiprocessing.get_context(method)
