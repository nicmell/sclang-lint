"""Class library metadata loader.

Loads the JSON produced by `scripts/dump_class_library.scd` and exposes simple
lookups used by the linter rules.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Iterable


@dataclass
class MethodInfo:
    name: str
    arg_names: list[str] = field(default_factory=list)
    arg_defaults: list[str] = field(default_factory=list)
    arg_types: list[str] = field(default_factory=list)
    var_args: bool = False


@dataclass
class ClassInfo:
    name: str
    parent: str | None = None
    inst_vars: list[str] = field(default_factory=list)
    class_vars: list[str] = field(default_factory=list)
    inst_methods: dict[str, MethodInfo] = field(default_factory=dict)
    class_methods: dict[str, MethodInfo] = field(default_factory=dict)


class ClassLibrary:
    def __init__(self) -> None:
        self.classes: dict[str, ClassInfo] = {}
        # union of every method name implemented by some class (instance or class)
        self._all_method_names: set[str] = set()
        # methods that we treat as universal (defined on Object) and therefore
        # available on every receiver
        self._object_method_names: set[str] = set()

    @classmethod
    def load(cls, path: str | None = None) -> "ClassLibrary":
        lib = cls()
        path = path or default_path()
        if not path or not os.path.isfile(path):
            return lib
        try:
            with open(path) as fp:
                data = json.load(fp)
        except (OSError, json.JSONDecodeError):
            return lib
        for c in data.get("classes", []):
            ci = ClassInfo(
                name=c["name"],
                parent=c.get("parent"),
                inst_vars=list(c.get("instVars") or []),
                class_vars=list(c.get("classVars") or []),
            )
            for m in c.get("instMethods") or []:
                mi = MethodInfo(
                    name=m["name"],
                    arg_names=list(m.get("argNames") or []),
                    arg_defaults=list(m.get("argDefaults") or []),
                    arg_types=list(m.get("argTypes") or []),
                    var_args=bool(m.get("varArgs", False)),
                )
                ci.inst_methods[mi.name] = mi
                lib._all_method_names.add(mi.name)
            for m in c.get("classMethods") or []:
                mi = MethodInfo(
                    name=m["name"],
                    arg_names=list(m.get("argNames") or []),
                    arg_defaults=list(m.get("argDefaults") or []),
                    arg_types=list(m.get("argTypes") or []),
                    var_args=bool(m.get("varArgs", False)),
                )
                ci.class_methods[mi.name] = mi
                lib._all_method_names.add(mi.name)
            lib.classes[ci.name] = ci
        obj = lib.classes.get("Object")
        if obj is not None:
            lib._object_method_names = set(obj.inst_methods.keys())
        return lib

    # --- queries --------------------------------------------------------------

    def has_class(self, name: str) -> bool:
        return name in self.classes

    def any_class_implements(self, method: str) -> bool:
        return method in self._all_method_names

    def class_implements_instance(self, class_name: str, method: str) -> bool:
        for cls in self._mro(class_name):
            if method in cls.inst_methods:
                return True
        return False

    def class_implements_class(self, class_name: str, method: str) -> bool:
        # Class methods walk the metaclass chain; in practice the dump captures
        # class methods directly on each class. Walk the MRO and check class
        # methods at every level. Also consult Object's instance methods,
        # because every class is an instance of its metaclass which inherits
        # from Class which inherits from Object.
        for cls in self._mro(class_name):
            if method in cls.class_methods:
                return True
        return method in self._object_method_names

    def is_subclass_of(self, class_name: str, ancestor: str) -> bool:
        """True if `class_name` transitively inherits from `ancestor`."""
        for cls in self._mro(class_name):
            if cls.name == ancestor:
                return True
        return False

    def is_namespace(self, class_name: str) -> bool:
        """True if `class_name` is unknown, or if it and its ancestors below
        Object define no instance methods and no instance variables: a class
        that holds only class methods."""
        for cls in self._mro(class_name):
            if cls.name == "Object":
                break
            if cls.inst_methods or cls.inst_vars:
                return False
        return True

    def class_uses_dnu(self, class_name: str, is_class_side: bool) -> bool:
        """True if `class_name` (or any ancestor *except* Object) overrides
        `doesNotUnderstand`, meaning method calls on it can be dispatched
        dynamically. Object defines the default error-throwing DNU, so we
        skip it — otherwise every class in the language would look 'dynamic'."""
        for cls in self._mro(class_name):
            if cls.name == "Object":
                break
            if is_class_side:
                if "doesNotUnderstand" in cls.class_methods:
                    return True
            else:
                if "doesNotUnderstand" in cls.inst_methods:
                    return True
        return False

    def get_instance_method(self, class_name: str, method: str) -> MethodInfo | None:
        for cls in self._mro(class_name):
            mi = cls.inst_methods.get(method)
            if mi is not None:
                return mi
        return None

    def resolve_instance_method(
        self, class_name: str, method: str
    ) -> tuple[MethodInfo, str] | None:
        """Like `get_instance_method` but also returns the class in the MRO
        where the method was found. Handy for distinguishing a user override
        from Object's default stub."""
        for cls in self._mro(class_name):
            mi = cls.inst_methods.get(method)
            if mi is not None:
                return (mi, cls.name)
        return None

    def get_class_method(self, class_name: str, method: str) -> MethodInfo | None:
        for cls in self._mro(class_name):
            mi = cls.class_methods.get(method)
            if mi is not None:
                return mi
        return None

    def _mro(self, class_name: str) -> Iterable[ClassInfo]:
        seen: set[str] = set()
        cur = self.classes.get(class_name)
        while cur is not None and cur.name not in seen:
            seen.add(cur.name)
            yield cur
            if cur.parent is None:
                break
            cur = self.classes.get(cur.parent)


def default_path() -> str:
    p = os.environ.get("SCLANG_LINT_CLASSLIB")
    if p:
        return p
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    candidates = [
        os.path.join(base, "sclang-lint", "classlib.json"),
        # Where sclang's `Platform.userConfigDir` puts it
        os.path.join(base, "SuperCollider", "sclang-lint", "classlib.json"),
        os.path.expanduser("~/Library/Application Support/SuperCollider/sclang-lint/classlib.json"),
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return candidates[0]
