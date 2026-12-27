"""Give each benchmark an optimizer that nothing else can touch.

A benchmark assigns a seed to its optimizer before every trial, and a bandit also learns from every trial.
Doing either on an object that another run holds mixes the experiments. So a benchmark never uses the
optimizer it is handed: it has a new one constructed, checks that the new one shares no mutable state,
and refuses to start otherwise. There is no fallback to the shared object.

What the check can see: instance attributes (through containers, objects, closures, bound methods and
partials) and mutable class attributes. It cannot see module globals or state behind a C extension.
"""
from __future__ import annotations

import datetime
import decimal
import enum
import fractions
import functools
import pathlib
import random
import re
import types
import uuid
from collections import deque
from typing import Any, Callable, Dict, List, Optional, Tuple

from forge.contracts.errors import ValidationError
from forge.contracts.protocols import Optimizer

_IMMUTABLE = (type(None), bool, int, float, complex, str, bytes, range, slice, type, type(Ellipsis),
              types.ModuleType, enum.Enum, re.Pattern, pathlib.PurePath, decimal.Decimal, fractions.Fraction,
              datetime.date, datetime.time, datetime.timedelta, datetime.tzinfo, uuid.UUID)
_NOT_STATE = {"cancel"}               # the caller's stop signal: shared on purpose, never affects a candidate
_MISSING = object()


def _name(cls: type) -> str:
    return "%s.%s" % (cls.__module__, cls.__qualname__)


def _attributes(obj: Any) -> List[Tuple[str, Any]]:
    found = dict(getattr(obj, "__dict__", None) or {})
    for cls in type(obj).__mro__:
        slots = cls.__dict__.get("__slots__", ())
        for slot in (slots,) if isinstance(slots, str) else slots:
            if slot in ("__dict__", "__weakref__"):
                continue
            key = "_%s%s" % (cls.__name__.lstrip("_"), slot) \
                if slot.startswith("__") and not slot.endswith("__") else slot
            value = getattr(obj, key, _MISSING)
            if value is not _MISSING:
                found[key] = value
    return sorted(found.items(), key=lambda kv: str(kv[0]))


def _scan(root: Any) -> Tuple[Dict[int, Tuple[Any, str]], Dict[str, str]]:
    """``(mutable objects reachable from root by id, value at every path)``."""
    mutable: Dict[int, Tuple[Any, str]] = {}      # holds the object too, so an id cannot be reused
    values: Dict[str, str] = {}
    seen: Dict[int, str] = {}
    keep: List[Any] = []
    todo: List[Tuple[str, Any]] = [("", root)]
    while todo:
        path, obj = todo.pop()
        if isinstance(obj, _IMMUTABLE) or isinstance(obj, types.BuiltinFunctionType) and \
                isinstance(obj.__self__, (types.ModuleType, type(None))):
            values[path] = repr(obj)
            continue
        if id(obj) in seen:
            values[path] = "same as " + seen[id(obj)]
            continue
        seen[id(obj)] = path
        keep.append(obj)
        values[path] = _name(type(obj))
        parts: List[Tuple[str, Any]] = []
        if isinstance(obj, types.FunctionType):
            values[path] += " %s.%s" % (obj.__module__, obj.__qualname__)
            for i, cell in enumerate(obj.__closure__ or ()):
                try:
                    parts.append(("<closure %s>" % obj.__code__.co_freevars[i], cell.cell_contents))
                except ValueError:            # variable not assigned yet
                    pass
            parts += [("<default %d>" % i, v) for i, v in enumerate(obj.__defaults__ or ())]
            parts += [("<default %s>" % k, v) for k, v in (obj.__kwdefaults__ or {}).items()]
        elif isinstance(obj, (types.MethodType, types.BuiltinFunctionType)):
            values[path] += " " + obj.__name__
            parts = [("<bound object>", obj.__self__)]
            if isinstance(obj, types.MethodType):
                parts.append(("<function>", obj.__func__))
        elif isinstance(obj, functools.partial):
            parts = [("<partial>", (obj.func, obj.args, dict(obj.keywords)))]
        elif isinstance(obj, (tuple, frozenset, types.MappingProxyType)):
            pass                              # cannot change itself; its elements are followed below
        else:
            mutable[id(obj)] = (obj, path)
            if isinstance(obj, random.Random):
                try:
                    values[path] += " " + repr(obj.getstate())
                except NotImplementedError:   # SystemRandom
                    raise ValidationError("the optimizer's %s draws from the operating system's random source, "
                                          "so the benchmark could not be reproduced" % (path or "generator")) from None
            elif isinstance(obj, (bytearray, memoryview)):
                values[path] += " " + repr(bytes(obj))
        if isinstance(obj, (dict, types.MappingProxyType)):
            items = list(obj.items())
            parts += [("[%s]" % (repr(k) if isinstance(k, _IMMUTABLE) else "key %d" % i), v)
                      for i, (k, v) in enumerate(items)]
            parts += [("<key %d>" % i, k) for i, (k, _) in enumerate(items)]
        elif isinstance(obj, (list, tuple, deque)):
            parts += [("[%d]" % i, v) for i, v in enumerate(list(obj))]
        elif isinstance(obj, (set, frozenset)):
            ordered = sorted(obj, key=lambda v: repr(v) if isinstance(v, _IMMUTABLE) else _name(type(v)))
            parts += [("<item %d>" % i, v) for i, v in enumerate(ordered)]
        if not isinstance(obj, types.FunctionType):
            parts += [("." + str(k), v) for k, v in _attributes(obj)
                      if not (obj is root and k in _NOT_STATE)]
        todo.extend((path + key, value) for key, value in parts)
    return mutable, values


def _shared_class_state(cls: type) -> Optional[str]:
    for owner in cls.__mro__:
        for key, value in vars(owner).items():
            if isinstance(value, (list, dict, set, bytearray, deque, random.Random)) \
                    and not key.startswith(("__", "_abc_")):
                return "%s.%s" % (owner.__name__, key)
    return None


def own_optimizer(optimizer: Optional[Optimizer],
                  factory: Optional[Callable[[], Optimizer]]) -> Optional[Optimizer]:
    """A new optimizer for one benchmark, or None if none was asked for.

    Built by ``factory()`` or ``optimizer.fresh()``. Two are built and compared, because one alone cannot
    show that construction is repeatable or that it does not hand out a shared part.
    """
    if optimizer is None and factory is None:
        return None
    if optimizer is not None and factory is not None:
        raise ValidationError("give either optimizer or optimizer_factory, not both")
    label = "optimizer_factory" if optimizer is None else "optimizer %r" % getattr(
        optimizer, "name", type(optimizer).__name__)

    def refuse(why: str, **details: Any) -> ValidationError:
        return ValidationError("%s cannot be isolated for this benchmark: %s" % (label, why), details=details)

    build = factory if optimizer is None else getattr(optimizer, "fresh", None)
    if isinstance(optimizer, type) or not callable(build):
        raise refuse("it has no fresh() method. Add one that returns a newly constructed optimizer with the "
                     "same settings and initial state, or pass optimizer_factory")
    built = [build(), build()]
    for new in built:
        if new is None or isinstance(new, type) or not callable(getattr(new, "optimize", None)):
            raise refuse("construction returned %s, which is not an optimizer" % type(new).__name__)
    if built[0] is built[1] or any(new is optimizer for new in built):
        raise refuse("construction returned an existing optimizer instead of a new one")
    if optimizer is not None and type(built[0]) is not type(optimizer):
        raise refuse("fresh() returned a %s, not a %s" % (type(built[0]).__name__, type(optimizer).__name__))
    where = _shared_class_state(type(built[0]))
    if where:
        raise refuse("%s is a mutable class attribute, shared by every instance. Create it in __init__, or make "
                     "it a tuple, frozenset or MappingProxyType if it is a constant" % where, attribute=where)
    scans = [_scan(obj) for obj in built]
    others = [scans[1][0]] + ([_scan(optimizer)[0]] if optimizer is not None else [])
    for other in others:
        for key, (_, path) in scans[0][0].items():
            if key in other:
                raise refuse("newly built optimizers share the mutable object at %s"
                             % (path.lstrip(".") or "the top level"), attribute=path.lstrip("."))
    first, second = scans[0][1], scans[1][1]
    differs = sorted(p for p in set(first) | set(second) if first.get(p) != second.get(p))
    if differs:
        raise refuse("two constructions in a row differ at %s, so its initial state is not reproducible"
                     % (differs[0].lstrip(".") or "the top level"), attributes=[p.lstrip(".") for p in differs[:10]])
    return built[0]
