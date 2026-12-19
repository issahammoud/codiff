"""Language-agnostic base class for call resolvers.

Concrete subclasses supply:
  - instance_keyword   ('self' for Python, 'this' for TypeScript)
  - constructor_method_name ('__init__' for Python, 'constructor' for TypeScript)
  - _compute_mro()     (C3 for Python, linear for TypeScript)
  - _resolve_super_call()  (language-specific super() handling)

All resolution strategies that don't depend on language-specific semantics
live here: import resolution, internal resolution, variable method calls,
return-type-based resolution, and the method-name fallback.
"""

import math
import os
import threading
from abc import ABC, abstractmethod
from concurrent.futures import ProcessPoolExecutor
from typing import Dict, List

from codiff.schema.parsing import AttributeReference
from codiff.utils.processes import mp_context

# The resolver instance used by _resolve_batch_mp. In worker processes it is
# set once per process by _init_resolver_worker (the pool initializer); in the
# sequential path it is set directly by resolve_all_calls.
_mp_resolver_instance: "BaseCallResolver | None" = None

# Upper bound on re-export hops followed for one call (A re-exports from B,
# which re-exports from C, ...). Cycles are detected separately; this only
# bounds pathological chains.
_MAX_REEXPORT_HOPS = 16


def _init_resolver_worker(resolver: "BaseCallResolver") -> None:
    """Pool initializer: stash the resolver in the worker's module global.

    Under ``fork`` the argument is inherited copy-on-write (no pickling);
    under ``spawn`` (macOS, Windows) it is pickled once per worker process.
    """
    global _mp_resolver_instance
    _mp_resolver_instance = resolver


def _resolve_batch_mp(func_indices: list) -> list:
    """Resolve a batch of functions by index, in a worker or inline.

    Returns [(index, resolved, unresolved, guessed)] — only ints and
    strings, cheap to pickle back. Workers receive indices into
    resolver.functions rather than FunctionChunk objects, so each task payload
    stays small, and results are matched back by index (function ids are not
    unique: overloads, conditional definitions).

    unresolved keeps the raw text of every call no strategy resolved, so
    callers can tell "no call" from "a call we could not follow"; guessed
    lists the resolved targets that came from the method-name fallback.
    """
    assert _mp_resolver_instance is not None
    resolver: "BaseCallResolver" = _mp_resolver_instance
    results: list[tuple[int, list[str], list[str], list[str]]] = []
    for i in func_indices:
        func = resolver.functions[i]
        resolved_calls: list[str] = []
        unresolved_calls: list[str] = []
        guessed_calls: list[str] = []
        for call in func.calls or []:
            resolver._guessed = False
            r = resolver._resolve_single_call(call, func)
            if r:
                resolved_calls.extend(r)
                if resolver._guessed:
                    guessed_calls.extend(r)
            else:
                unresolved_calls.append(call)
        results.append((i, resolved_calls, unresolved_calls, guessed_calls))
    return results


class BaseCallResolver(ABC):
    """Resolves raw call strings to fully-qualified function_id strings."""

    def __init__(
        self,
        functions: List,
        classes: List,
        imports: Dict[str, str],
        modules_dict: Dict[str, str],
        package_exports: Dict[str, str] | None = None,
        *,
        imports_by_file: Dict[str, Dict[str, str]] | None = None,
        star_exports: Dict[str, List[str]] | None = None,
    ):
        """
        *imports_by_file* maps each file to its own imports ({alias: target});
        a call is resolved with the imports of the file it appears in, so one
        file's ``from x import name`` never affects another file. *imports*
        is the legacy form: one dict applied to every file, used only when
        *imports_by_file* is None (single-file callers and tests).

        *package_exports* and *star_exports* describe re-exports, as built by
        LanguageParser.build_reexports.
        """
        self.functions = functions
        self.classes = classes
        self.imports = imports
        self.imports_by_file = imports_by_file
        self.modules_dict = modules_dict
        self.package_exports = package_exports or {}
        self.star_exports = star_exports or {}

        self.all_function_names = {func.name for func in functions}
        self.all_class_names = {cls.name for cls in classes}
        self.all_internals = self.all_function_names.union(self.all_class_names)

        self.class_id_map = {cls.name: cls.id for cls in classes}
        self.all_function_ids = {func.id for func in functions}
        self.all_class_ids = {cls.id for cls in classes}

        self.method_name_to_ids: Dict[str, List[str]] = {}
        for func in functions:
            if func.name not in self.method_name_to_ids:
                self.method_name_to_ids[func.name] = []
            self.method_name_to_ids[func.name].append(func.id)

        self.self_calls_by_func_id: Dict[str, List[str]] = {}
        instance_kw = self.instance_keyword
        for func in functions:
            if func.calls:
                instance_methods = []
                for call in func.calls:
                    parts = call.split(".")
                    if parts[0] == instance_kw and len(parts) == 2:
                        instance_methods.append(parts[1])
                if instance_methods:
                    self.self_calls_by_func_id[func.id] = instance_methods

        self.return_type_map = {func.id: func.return_type for func in functions if func.return_type}

        self._mro_cache: Dict[str, List[str]] = {}
        self._mro_tls = threading.local()
        self._guessed = False

        self.subclass_map: Dict[str, set] = {cls.name: set() for cls in classes}
        for cls in classes:
            for superclass_raw in cls.superclasses or []:
                parent = self._clean_superclass_name(superclass_raw)
                if parent in self.subclass_map:
                    self.subclass_map[parent].add(cls.name)

    # ------------------------------------------------------------------
    # Pickling (needed to ship the resolver to ``spawn`` worker processes)
    # ------------------------------------------------------------------

    def __getstate__(self):
        state = self.__dict__.copy()
        # threading.local cannot be pickled; it only holds per-call recursion
        # guards, so each process simply starts with a fresh one.
        state.pop("_mro_tls", None)
        return state

    def __setstate__(self, state):
        self.__dict__.update(state)
        self._mro_tls = threading.local()

    # ------------------------------------------------------------------
    # Abstract interface
    # ------------------------------------------------------------------

    @property
    @abstractmethod
    def instance_keyword(self) -> str:
        """Keyword used to refer to the current instance ('self' or 'this')."""

    @property
    @abstractmethod
    def constructor_method_name(self) -> str:
        """Name of the constructor method ('__init__' or 'constructor')."""

    @abstractmethod
    def _compute_mro(self, class_name: str) -> List[str]:
        """Return the MRO list for *class_name* (most-derived first)."""

    @abstractmethod
    def _resolve_super_call(self, parts: List[str], function) -> List[str]:
        """Resolve a super()/super.xxx() call to fully-qualified IDs."""

    # ------------------------------------------------------------------
    # Language-agnostic hooks with sensible defaults
    # ------------------------------------------------------------------

    def _resolve_cls_call(self, parts: List[str], function) -> str | None:
        """Resolve cls.xxx() calls. Default: no-op (Python-specific behaviour)."""
        return None

    # Subclasses may override this set with language-specific decorator names
    BUILTIN_DECORATORS: set[str] = {
        "staticmethod",
        "classmethod",
        "property",
        "abstractmethod",
        "dataclass",
        "contextmanager",
        "lru_cache",
        "cached_property",
    }

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def resolve_all_calls(self, max_workers: int = 10, resolve_subset: List | None = None) -> List:
        to_resolve = resolve_subset if resolve_subset is not None else self.functions
        if not to_resolve:
            return []

        # Map each function object to its position in self.functions.
        # Workers receive indices (ints) rather than FunctionChunk objects; the
        # resolver itself reaches each worker once, via the pool initializer.
        func_index_map = {id(f): i for i, f in enumerate(self.functions)}
        indices = [func_index_map[id(f)] for f in to_resolve]

        n_batches = max(1, max_workers * 4)
        batch_size = math.ceil(len(indices) / n_batches)
        batches = [indices[i : i + batch_size] for i in range(0, len(indices), batch_size)]

        def store(batch_result):
            for i, resolved_calls, unresolved_calls, guessed_calls in batch_result:
                self.functions[i].calls = resolved_calls
                self.functions[i].unresolved_calls = unresolved_calls
                self.functions[i].guessed_calls = guessed_calls

        global _mp_resolver_instance
        _mp_resolver_instance = self
        try:
            if max_workers <= 1:
                for batch in batches:
                    store(_resolve_batch_mp(batch))
            else:
                with ProcessPoolExecutor(
                    max_workers=max_workers,
                    mp_context=mp_context(),
                    initializer=_init_resolver_worker,
                    initargs=(self,),
                ) as pool:
                    for batch_result in pool.map(_resolve_batch_mp, batches, chunksize=1):
                        store(batch_result)
        finally:
            _mp_resolver_instance = None

        resolved = list(to_resolve)
        self._resolve_decorator_calls(resolved)
        return resolved

    # ------------------------------------------------------------------
    # Decorator resolution
    # ------------------------------------------------------------------

    def _resolve_decorator_calls(self, resolved_functions: List) -> None:
        """Add decorated-function call edges to their decorator functions."""
        func_by_id = {f.id: f for f in resolved_functions}
        for func in resolved_functions:
            if not func.decorators:
                continue
            resolved_dec_ids = []
            for dec_text in func.decorators:
                dec_name = dec_text.split("(")[0].strip() if "(" in dec_text else dec_text.strip()
                if dec_name.split(".")[-1] in self.BUILTIN_DECORATORS:
                    continue
                dec_ids = self._resolve_single_call(dec_name, func)
                if dec_ids:
                    resolved_dec_ids.append(dec_ids[0])
            if not resolved_dec_ids:
                continue
            chain = resolved_dec_ids + [func.id]
            for i in range(len(chain) - 1):
                caller_id, callee_id = chain[i], chain[i + 1]
                if caller_id in func_by_id:
                    caller_func = func_by_id[caller_id]
                    if caller_func.calls is None:
                        caller_func.calls = []
                    if callee_id not in caller_func.calls:
                        caller_func.calls.append(callee_id)
                    # Also kept apart: a decorator "calling" what it decorates
                    # is registration, not a call made by the decorator's body.
                    if caller_func.decorates is None:
                        caller_func.decorates = []
                    if callee_id not in caller_func.decorates:
                        caller_func.decorates.append(callee_id)

    # ------------------------------------------------------------------
    # Per-function resolution
    # ------------------------------------------------------------------

    def _resolve_function_calls(self, function):
        if not function.calls:
            function.calls = []
            return function
        resolved_calls = []
        for call in function.calls:
            resolved_call_list = self._resolve_single_call(call, function)
            if resolved_call_list:
                resolved_calls.extend(resolved_call_list)
        function.calls = resolved_calls
        return function

    # ------------------------------------------------------------------
    # Return-type helpers (used by var_sources resolution)
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_class_from_generic_type(type_str: str):
        primitives = {"int", "str", "float", "bool", "bytes", "None", "Any", "object"}
        type_str = type_str.strip()
        if type_str in primitives:
            return None
        if "[" not in type_str:
            if type_str and type_str[0].isupper() and type_str not in primitives:
                return type_str
            return None
        bracket_pos = type_str.index("[")
        wrapper = type_str[:bracket_pos].strip()
        inner = type_str[bracket_pos + 1 : -1].strip() if type_str.endswith("]") else None
        if inner is None:
            return None
        skip_wrappers = {
            "Dict",
            "Mapping",
            "MutableMapping",
            "DefaultDict",
            "OrderedDict",
            "Tuple",
            "Set",
            "FrozenSet",
        }
        if wrapper in skip_wrappers:
            return None
        if wrapper == "Generator":
            parts = BaseCallResolver._split_generic_params(inner)
            return BaseCallResolver._extract_class_from_generic_type(parts[0]) if parts else None
        params = BaseCallResolver._split_generic_params(inner)
        if len(params) == 1:
            return BaseCallResolver._extract_class_from_generic_type(params[0])
        if wrapper in ("Union", "Optional") and len(params) == 2:
            if params[1].strip() == "None":
                return BaseCallResolver._extract_class_from_generic_type(params[0])
            if params[0].strip() == "None":
                return BaseCallResolver._extract_class_from_generic_type(params[1])
        return None

    @staticmethod
    def _split_generic_params(inner: str) -> list:
        parts, depth, current = [], 0, []
        for ch in inner:
            if ch == "[":
                depth += 1
                current.append(ch)
            elif ch == "]":
                depth -= 1
                current.append(ch)
            elif ch == "," and depth == 0:
                parts.append("".join(current).strip())
                current = []
            else:
                current.append(ch)
        if current:
            parts.append("".join(current).strip())
        return parts

    def _get_return_type_of_source(self, raw_call: str, function):
        resolved_list = self._resolve_single_call(raw_call, function, _resolving_source=True)
        if not resolved_list:
            return None
        for resolved_id in resolved_list:
            if resolved_id in self.return_type_map:
                return self.return_type_map[resolved_id]
        return None

    def _resolve_var_source_type(self, source_expr: str, function):
        if source_expr.startswith("@iter:"):
            iter_var = source_expr[6:]
            if function.var_sources and iter_var in function.var_sources:
                inner_source = function.var_sources[iter_var]
                return_type = self._resolve_source_to_return_type(inner_source, function)
            else:
                return None
            if not return_type:
                return None
            return self._extract_class_from_generic_type(return_type)
        elif source_expr.startswith("@iter_call:"):
            raw_call = source_expr[11:]
            return_type = self._get_return_type_of_source(raw_call, function)
            if not return_type:
                return None
            return self._extract_class_from_generic_type(return_type)
        else:
            return_type = self._get_return_type_of_source(source_expr, function)
            if not return_type:
                return None
            return self._extract_class_from_generic_type(return_type)

    def _resolve_source_to_return_type(self, source_expr: str, function):
        if source_expr.startswith("@iter_call:"):
            return self._get_return_type_of_source(source_expr[11:], function)
        elif source_expr.startswith("@iter:"):
            return None
        else:
            return self._get_return_type_of_source(source_expr, function)

    # ------------------------------------------------------------------
    # Core resolution dispatcher
    # ------------------------------------------------------------------

    def _resolve_single_call(self, call: str, function, _resolving_source=False) -> List[str]:
        parts = call.split(".")
        first_part = parts[0]

        if first_part.startswith("super"):
            return self._resolve_super_call(parts, function)

        if first_part == self.instance_keyword:
            return self._resolve_self_call(parts, function)

        if (first_part == "cls" or first_part.startswith("cls(")) and function.class_name:
            resolved = self._resolve_cls_call(parts, function)
            if resolved:
                return [resolved]

        if function.var_types and first_part in function.var_types:
            resolved_calls = self._resolve_variable_method_call(parts, function)
            if resolved_calls:
                return resolved_calls

        if not _resolving_source and function.var_sources and first_part in function.var_sources:
            class_name = self._resolve_var_source_type(function.var_sources[first_part], function)
            if class_name and class_name in self.all_class_names:
                resolved = self._resolve_method_for_class(class_name, parts)
                if resolved:
                    return [resolved]

        imports = self._imports_for(function.file_path)
        if first_part in imports:
            resolved = self._resolve_imported_call(parts, imports[first_part])
            if resolved:
                return self._expand_class_hierarchy(resolved)
            return []

        if first_part in self.all_internals:
            resolved = self._resolve_internal_call(parts, function)
            if resolved:
                return self._expand_class_hierarchy(resolved)
            return []

        # A bare attribute argument may just be data (e.g. Path.name).
        # Follow known receivers above, but never guess by name alone.
        if len(parts) >= 2 and not isinstance(call, AttributeReference):
            fallback = self._resolve_by_method_name_fallback(parts)
            if fallback:
                # Matched on the method name alone (receiver type unknown):
                # a guess, flagged so consumers can weigh it differently.
                self._guessed = True
                return fallback

        return []

    # ------------------------------------------------------------------
    # Class hierarchy helpers
    # ------------------------------------------------------------------

    def _expand_class_hierarchy(self, resolved_call: str) -> List[str]:
        last_part = resolved_call.split(".")[-1]
        if last_part not in self.all_class_names:
            return [resolved_call]
        init_call = self._find_init_for_class(last_part)
        return [init_call] if init_call else []

    def _find_init_for_class(self, class_name: str) -> str | None:
        return self._find_method_in_mro(class_name, self.constructor_method_name)

    def _class_has_method(self, class_name: str, method_name: str) -> bool:
        class_full_id = self.class_id_map.get(class_name)
        if not class_full_id:
            return False
        return f"{class_full_id}.{method_name}" in self.all_function_ids

    def _find_method_in_mro(self, class_name: str, method_name: str) -> str | None:
        for mro_class in self._compute_mro(class_name):
            if mro_class not in self.class_id_map:
                continue
            if self._class_has_method(mro_class, method_name):
                return f"{self.class_id_map[mro_class]}.{method_name}"
        return None

    def _resolve_method_for_class(self, class_name: str, parts: list):
        if class_name not in self.class_id_map:
            return None
        class_full_id = self.class_id_map[class_name]
        if len(parts) == 1:
            resolved = self._find_method_in_mro(class_name, "__call__")
            return resolved if resolved else f"{class_full_id}.__call__"
        method_name = parts[1]
        resolved = self._find_method_in_mro(class_name, method_name)
        return resolved if resolved else f"{class_full_id}.{method_name}"

    def _clean_superclass_name(self, superclass: str) -> str | None:
        if "[" in superclass:
            superclass = superclass.split("[")[0]
        return superclass.strip()

    def _resolve_superclass(self, superclass_name: str, child_class) -> str | None:
        if superclass_name in self.class_id_map:
            return self.class_id_map[superclass_name]
        imports = self._imports_for(getattr(child_class, "file_path", None))
        if superclass_name in imports:
            return imports[superclass_name]
        child_module = ".".join(child_class.id.split(".")[:-1])
        potential_path = f"{child_module}.{superclass_name}"
        if potential_path in self.class_id_map.values():
            return potential_path
        return None

    # ------------------------------------------------------------------
    # Specific resolution strategies
    # ------------------------------------------------------------------

    def _file_path_to_module_key(self, file_path: str) -> str:
        """Convert a file path to its module lookup key (strips extension, uses dots)."""
        base, _ = os.path.splitext(file_path)
        return base.replace("/", ".")

    def _resolve_self_call(self, parts: List[str], function) -> List[str]:
        if not function.class_name:
            return []
        file_path_key = self._file_path_to_module_key(function.file_path)
        if file_path_key not in self.modules_dict:
            return []
        module_path = self.modules_dict[file_path_key]
        if len(parts) == 1:
            return [f"{module_path}.{function.class_name}"]
        method_name = parts[1]
        # The caller's own class first: classes are indexed by name, and two
        # classes sharing a name in different files must not swap methods.
        own = f"{module_path}.{function.class_name}.{method_name}"
        if own in self.all_function_ids:
            return [own]
        resolved = self._find_method_in_mro(function.class_name, method_name)
        if not resolved:
            # ``self.name()`` may be an inherited method we cannot see; but in
            # ``self._port.go()`` the attribute is not what is called.
            if len(parts) == 2 and method_name in self.all_internals:
                return [f"{module_path}.{function.class_name}.{method_name}"]
            return []
        return [resolved]

    def _imports_for(self, file_path: str | None) -> Dict[str, str]:
        """Imports visible in *file_path* (see __init__ for the legacy form)."""
        if self.imports_by_file is None:
            return self.imports
        if file_path is None:
            return {}
        return self.imports_by_file.get(file_path) or {}

    def _resolve_imported_call(self, parts: List[str], full_import_path: str) -> str | None:
        if len(parts) == 1:
            resolved = full_import_path
        else:
            resolved = f"{full_import_path}.{'.'.join(parts[1:])}"
        return self._resolve_through_package_exports(resolved)

    @staticmethod
    def _strip_package_init(path: str) -> str:
        """'pkg.__init__.f' → 'pkg.f': how a Python package's names are addressed."""
        path = path.replace(".__init__.", ".")
        return path[: -len(".__init__")] if path.endswith(".__init__") else path

    def _resolve_through_package_exports(self, path: str) -> str | None:
        """Follow re-exports from *path* to where the name is really defined.

        Each hop rewrites the longest re-exported prefix of the path; chains
        (A re-exports from B, which re-exports from C) are followed until
        nothing applies, a cycle appears, or _MAX_REEXPORT_HOPS is reached.
        A path that is not re-exported is returned unchanged.
        """
        seen = {path}
        for _ in range(_MAX_REEXPORT_HOPS):
            nxt = self._follow_reexport(path)
            if nxt is None or nxt in seen:
                break
            seen.add(nxt)
            path = nxt
        return path

    def _follow_reexport(self, path: str) -> str | None:
        """One re-export hop for *path*, or None if nothing applies."""
        if path in self.all_function_ids:
            return None  # already a real definition (e.g. a function in __init__.py)
        parts = self._strip_package_init(path).split(".")
        for i in range(len(parts), 0, -1):
            head, rest = ".".join(parts[:i]), parts[i:]
            target = self.package_exports.get(head)
            # A package importing its own submodule (`from . import util`)
            # maps pkg.util to itself; that is no hop, keep looking.
            if target is not None and self._strip_package_init(target) != head:
                return ".".join([target, *rest])
            if rest and head in self.star_exports:
                for source in self.star_exports[head]:
                    if self._module_defines(source, rest[0]):
                        return ".".join([source, *rest])
        return None

    def _module_defines(self, module: str, name: str, _seen: set | None = None) -> bool:
        """True if *name* is defined in, or re-exported by, *module*."""
        candidate = f"{module}.{name}"
        if candidate in self.all_function_ids or candidate in self.all_class_ids:
            return True
        package = self._strip_package_init(module)
        if f"{package}.{name}" in self.package_exports:
            return True
        seen = _seen if _seen is not None else set()
        if package in seen:
            return False  # star-export cycle
        seen.add(package)
        return any(
            self._module_defines(source, name, seen)
            for source in self.star_exports.get(package, [])
        )

    def _resolve_internal_call(self, parts: List[str], function) -> str | None:
        file_path_key = self._file_path_to_module_key(function.file_path)
        if file_path_key not in self.modules_dict:
            return None
        module_path = self.modules_dict[file_path_key]
        if len(parts) == 1:
            call_name = parts[0]
            nested_path = f"{module_path}.{function.name}.{call_name}"
            if nested_path in self.all_function_ids:
                return nested_path
            if function.nested:
                sibling_path = f"{module_path}.{function.nested}.{call_name}"
                if sibling_path in self.all_function_ids:
                    return sibling_path
        return f"{module_path}.{'.'.join(parts)}"

    def _resolve_variable_method_call(self, parts: List[str], function) -> List[str]:
        var_name = parts[0]
        class_refs = function.var_types.get(var_name)
        if not class_refs:
            return []
        resolved = []
        for class_ref in class_refs:
            is_class_ref = class_ref.startswith("@ref:")
            if is_class_ref:
                class_ref = class_ref[5:]
            class_name = class_ref.split(".")[-1]
            if class_name not in self.all_class_names or class_name not in self.class_id_map:
                continue
            class_full_id = self.class_id_map[class_name]
            if len(parts) == 1:
                if is_class_ref:
                    r = self._find_method_in_mro(class_name, self.constructor_method_name)
                    resolved.append(r or f"{class_full_id}.{self.constructor_method_name}")
                else:
                    r = self._find_method_in_mro(class_name, "__call__")
                    resolved.append(r or f"{class_full_id}.__call__")
            else:
                method_name = parts[1]
                r = self._find_method_in_mro(class_name, method_name)
                resolved.append(r or f"{class_full_id}.{method_name}")
        return resolved

    def _resolve_by_method_name_fallback(self, parts: List[str]) -> List[str]:
        method_name = parts[-1]
        builtin_methods = {
            "append",
            "extend",
            "insert",
            "remove",
            "pop",
            "clear",
            "index",
            "count",
            "sort",
            "reverse",
            "copy",
            "get",
            "set",
            "keys",
            "values",
            "items",
            "update",
            "format",
            "split",
            "join",
            "strip",
            "replace",
            "find",
            "startswith",
            "endswith",
            "lower",
            "upper",
            "encode",
            "decode",
            "read",
            "write",
            "close",
            "open",
            "flush",
            "seek",
            "tell",
            "__init__",
            "__call__",
            "__str__",
            "__repr__",
            "__len__",
            "__iter__",
            "__next__",
            "__getitem__",
            "__setitem__",
            "__delitem__",
            "__contains__",
        }
        if method_name in builtin_methods:
            return []
        if method_name not in self.method_name_to_ids:
            return []
        matching_ids = self.method_name_to_ids[method_name]
        return matching_ids if len(matching_ids) == 1 else []
