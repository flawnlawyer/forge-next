"""Configuration loading, validation and serialisation (schema: ``forge.contracts.config``).

Precedence (lowest → highest): defaults < TOML file < environment < explicit overrides.

Environment variables: ``FORGE_<SECTION>_<KEY>`` (e.g. ``FORGE_RUNTIME_WORKERS=4``), nested
``FORGE_RESOURCES_BUDGET_MAX_CONCURRENCY=3``, top-level ``FORGE_LOG_LEVEL``. ``FORGE_HOME``
sets the data directory; ``FORGE_CONFIG`` names the config file. Unrelated ``FORGE_*``
variables are ignored.
"""
from __future__ import annotations

import dataclasses
import ipaddress
import json
import logging
import os
import re
import sys
import typing
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .contracts.config import ForgeConfig
from .contracts.errors import ConfigError

__all__ = ["load_config", "validate_config", "explicit_keys", "explicit_budget_keys", "default_home", "resolve_home", "default_config_path",
           "dump_toml", "redact", "apply_overrides", "ForgeConfig"]

log = logging.getLogger("forge.config")

_NON_CONFIG_ENV = {"HOME", "CONFIG", "LIVE_OLLAMA"}
_SECRET_KEY = re.compile(r"(token|secret|password|passwd|api_?key|credential|auth)", re.I)
# whole-segment match, used for NON-string values so e.g. ``max_tokens = 1024`` stays visible (E5)
_SECRET_SEGMENT = re.compile(r"(?:^|[_\-.])(token|secret|password|passwd|api_?key|apikey|credentials?|auth|"
                             r"pat|cookie|private_?key)(?:$|[_\-.])", re.I)
_SECRET_WORD = re.compile(r"(?:^|[_\-.])(bearer|passphrase)(?:$|[_\-.])", re.I)
_URL_USERINFO = re.compile(r"(?P<scheme>[a-z][a-z0-9+.-]*://)(?P<info>[^/@\s]+)@", re.I)


# ===================================================================== paths
def default_home(env: Optional[Mapping[str, str]] = None) -> Path:
    """Data directory: ``FORGE_HOME`` if set, else %LOCALAPPDATA%\\forge (Windows) or
    $XDG_DATA_HOME/forge, else ~/.local/share/forge."""
    env = os.environ if env is None else env
    if env.get("FORGE_HOME"):
        return Path(env["FORGE_HOME"]).expanduser()
    if sys.platform == "win32":
        base = env.get("LOCALAPPDATA")
        if base:
            return Path(base) / "forge"
        return Path.home() / "AppData" / "Local" / "forge"
    xdg = env.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg) / "forge"
    return Path.home() / ".local" / "share" / "forge"


def resolve_home(config: ForgeConfig, env: Optional[Mapping[str, str]] = None) -> Path:
    return Path(config.storage.home).expanduser() if config.storage.home else default_home(env)


def default_config_path(env: Optional[Mapping[str, str]] = None) -> Path:
    env = os.environ if env is None else env
    if env.get("FORGE_CONFIG"):
        return Path(env["FORGE_CONFIG"]).expanduser()
    return default_home(env) / "forge.toml"


# ================================================================ coercion
def _is_dc(tp: Any) -> bool:
    return isinstance(tp, type) and dataclasses.is_dataclass(tp)


def _coerce(tp: Any, value: Any, where: str) -> Any:
    """Coerce ``value`` (from TOML, env string or kwargs) to the annotated type ``tp``."""
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if origin is typing.Union:
        non_none = [a for a in args if a is not type(None)]
        if value is None or (isinstance(value, str) and value.strip().lower() in ("", "none", "null")):
            return None
        return _coerce(non_none[0], value, where)
    if tp is Any or tp is object:
        return value
    if value is None:
        raise ConfigError("%s: value must not be empty" % where)
    try:
        if tp is bool:
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                v = value.strip().lower()
                if v in ("1", "true", "yes", "on"):
                    return True
                if v in ("0", "false", "no", "off"):
                    return False
            if isinstance(value, int) and value in (0, 1):
                return bool(value)
            raise ValueError("not a boolean: %r" % (value,))
        if tp is int:
            if isinstance(value, bool):
                raise ValueError("boolean given for integer")
            if isinstance(value, float):
                if not value.is_integer():
                    raise ValueError("not an integer: %r" % value)
                return int(value)
            return int(str(value).strip().replace("_", ""), 0) if isinstance(value, str) else int(value)
        if tp is float:
            if isinstance(value, bool):
                raise ValueError("boolean given for number")
            return float(value)
        if tp is str:
            if not isinstance(value, (str, int, float)) or isinstance(value, bool):
                raise ValueError("not a string: %r" % (value,))
            return str(value)
        if origin in (list, List):
            if isinstance(value, str):
                s = value.strip()
                value = json.loads(s) if s.startswith("[") else [x.strip() for x in s.split(",") if x.strip()]
            if not isinstance(value, (list, tuple)):
                raise ValueError("not a list")
            inner = args[0] if args else Any
            return [_coerce(inner, x, where) for x in value]
        if origin in (dict, Dict):
            if isinstance(value, str):
                value = json.loads(value)
            if not isinstance(value, Mapping):
                raise ValueError("not a table/object")
            vt = args[1] if len(args) == 2 else Any
            return {str(k): _coerce(vt, v, where) for k, v in value.items()}
    except (TypeError, ValueError) as exc:
        raise ConfigError("%s: invalid value %r (%s)" % (where, value, exc),
                          details={"key": where}) from None
    return value


def _apply(obj: Any, data: Mapping[str, Any], source: str, prefix: str = "",
           seen: Optional[set] = None) -> None:
    """Recursively set fields of dataclass ``obj`` from mapping ``data`` with type coercion."""
    hints = typing.get_type_hints(type(obj))
    fields = {f.name for f in dataclasses.fields(obj)}
    for key, value in data.items():
        where = "%s%s" % (prefix, key)
        if key not in fields:
            raise ConfigError("%s: unknown configuration key %r" % (source, where),
                              details={"key": where, "allowed": sorted(fields)})
        tp = hints[key]
        sub = _strip_optional(tp)
        if _is_dc(sub):
            if value is None:
                raise ConfigError("%s: %s must be a table" % (source, where))
            if isinstance(value, Mapping):
                cur = getattr(obj, key)
                if cur is None:
                    cur = sub()
                    setattr(obj, key, cur)
                _apply(cur, value, source, where + ".", seen)
                continue
            if dataclasses.is_dataclass(value):
                setattr(obj, key, value)
                if seen is not None:
                    seen.update("%s.%s" % (where, f.name) for f in dataclasses.fields(value))
                continue
            raise ConfigError("%s: %s must be a table" % (source, where))
        setattr(obj, key, _coerce(tp, value, "%s: %s" % (source, where)))
        if seen is not None:
            seen.add(where)


def _strip_optional(tp: Any) -> Any:
    if typing.get_origin(tp) is typing.Union:
        non_none = [a for a in typing.get_args(tp) if a is not type(None)]
        if len(non_none) == 1:
            return non_none[0]
    return tp


def _nest(flat: Mapping[str, Any]) -> Dict[str, Any]:
    """{"runtime.workers": 2, "models": {...}} → nested dict. ``__`` is accepted as separator."""
    out: Dict[str, Any] = {}
    for key, value in flat.items():
        parts = key.replace("__", ".").split(".")
        cur = out
        for p in parts[:-1]:
            nxt = cur.setdefault(p, {})
            if not isinstance(nxt, dict):
                raise ConfigError("override %r conflicts with a scalar value" % key)
            cur = nxt
        leaf = parts[-1]
        if isinstance(value, Mapping) and isinstance(cur.get(leaf), dict):
            cur[leaf].update(_nest(value))
        else:
            cur[leaf] = dict(_nest(value)) if isinstance(value, Mapping) else value
    return out


def apply_overrides(config: ForgeConfig, overrides: Mapping[str, Any], source: str = "overrides",
                    seen: Optional[set] = None) -> ForgeConfig:
    """Apply dotted/nested overrides in place (``home`` is shorthand for ``storage.home``)."""
    ov = dict(overrides)
    if "home" in ov:
        ov["storage.home"] = str(ov.pop("home"))
    _apply(config, _nest(ov), source, seen=seen)
    return config


_EXPLICIT_ATTR = "_forge_explicit_keys"


def explicit_keys(config: ForgeConfig) -> Optional[List[str]]:
    """Dotted keys the user set in file/env/overrides (``None`` if the config was not built
    by ``load_config``). Stored as a non-field attribute: not compared, not serialised."""
    keys = getattr(config, _EXPLICIT_ATTR, None)
    return sorted(keys) if keys is not None else None


def explicit_budget_keys(config: ForgeConfig) -> Optional[List[str]]:
    """``ResourceBudget`` field names set explicitly (for ``derive_budget(..., explicit=)``)."""
    keys = explicit_keys(config)
    if keys is None:
        return None
    pre = "resources.budget."
    return sorted({k[len(pre):] for k in keys if k.startswith(pre) and "." not in k[len(pre):]})


# ==================================================================== env
def _env_paths(cls: type, prefix: Tuple[str, ...] = ()) -> List[Tuple[str, Tuple[str, ...]]]:
    """All leaf paths of the config tree as (ENV_SUFFIX, path)."""
    out = []
    hints = typing.get_type_hints(cls)
    for f in dataclasses.fields(cls):
        tp = _strip_optional(hints[f.name])
        path = prefix + (f.name,)
        if _is_dc(tp):
            out.extend(_env_paths(tp, path))
        else:
            out.append(("_".join(path).upper(), path))
    return out


_ENV_TABLE = None


def env_overrides(env: Mapping[str, str]) -> Dict[str, str]:
    """Extract ``{"section.key": raw string}`` from ``FORGE_*`` environment variables."""
    global _ENV_TABLE
    if _ENV_TABLE is None:
        _ENV_TABLE = {suffix: ".".join(path) for suffix, path in _env_paths(ForgeConfig)}
    out: Dict[str, str] = {}
    for name, value in env.items():
        if not name.upper().startswith("FORGE_"):
            continue
        suffix = name[6:].upper()
        if suffix in _NON_CONFIG_ENV:
            continue
        dotted = _ENV_TABLE.get(suffix)
        if dotted is not None:
            out[dotted] = value
    return out


# ================================================================ loading
def _read_toml(path: Path) -> Dict[str, Any]:
    import tomllib
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except FileNotFoundError:
        raise ConfigError("config file not found: %s" % path, details={"path": str(path)}) from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError("invalid TOML in %s: %s" % (path, exc), details={"path": str(path)}) from None
    except OSError as exc:
        raise ConfigError("cannot read config %s: %s" % (path, exc), details={"path": str(path)}) from None


def load_config(path: Optional[str] = None, *, env: Optional[Mapping[str, str]] = None,
                overrides: Optional[Mapping[str, Any]] = None) -> ForgeConfig:
    """Build a validated ``ForgeConfig``.

    ``path``: explicit TOML file (must exist). If None, ``FORGE_CONFIG`` or ``<home>/forge.toml``
    is used when it exists. ``env`` defaults to ``os.environ``.
    """
    env = dict(os.environ) if env is None else dict(env)
    cfg = ForgeConfig()
    seen: set = set()
    file_path: Optional[Path] = None
    if path:
        file_path = Path(path).expanduser()
        _apply(cfg, _read_toml(file_path), str(file_path), seen=seen)
    else:
        candidate = default_config_path(env)
        if candidate.is_file():
            file_path = candidate
            _apply(cfg, _read_toml(candidate), str(candidate), seen=seen)
    ev = env_overrides(env)
    if ev:
        _apply(cfg, _nest(ev), "environment", seen=seen)
    if overrides:
        apply_overrides(cfg, overrides, seen=seen)
    object.__setattr__(cfg, _EXPLICIT_ATTR, frozenset(seen))
    if not cfg.storage.home and env.get("FORGE_HOME"):
        cfg.storage.home = str(Path(env["FORGE_HOME"]).expanduser())
    for w in validate_config(cfg):
        log.warning("config: %s", w)
    return cfg


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def validate_config(cfg: ForgeConfig) -> List[str]:
    """Raise ``ConfigError`` listing every invalid value; return non-fatal warnings."""
    errors: List[str] = []
    warnings: List[str] = []

    def need(cond: bool, msg: str) -> None:
        if not cond:
            errors.append(msg)

    rt, md, sb, rs, pl, st, db = (cfg.runtime, cfg.models, cfg.sandbox, cfg.resources, cfg.pipeline,
                                  cfg.storage, cfg.dashboard)
    need(rt.workers >= 1, "runtime.workers must be >= 1 (got %r)" % rt.workers)
    need(rt.workers <= 256, "runtime.workers must be <= 256 (got %r)" % rt.workers)
    need(rt.poll_interval_s > 0, "runtime.poll_interval_s must be > 0")
    need(1 <= db.port <= 65535, "dashboard.port must be in 1..65535 (got %r)" % db.port)
    need(bool(db.host), "dashboard.host must not be empty")
    need(md.request_timeout_s > 0, "models.request_timeout_s must be > 0")
    need(md.keep_alive_s >= 0, "models.keep_alive_s must be >= 0")
    need(0.0 <= md.temperature <= 2.0, "models.temperature must be in 0..2")
    need(md.max_tokens >= 1, "models.max_tokens must be >= 1")
    need(md.num_threads is None or md.num_threads >= 1, "models.num_threads must be >= 1 or unset")
    need(bool(md.provider), "models.provider must not be empty")
    need(isinstance(sb.timeout_s, (int, float)) and not isinstance(sb.timeout_s, bool) and 0 < sb.timeout_s <= 600,
         "sandbox.timeout_s must be a number in (0, 600] (got %r)" % (sb.timeout_s,))
    need(sb.max_code_bytes > 0, "sandbox.max_code_bytes must be > 0")
    need(bool(sb.backend), "sandbox.backend must not be empty")
    wl = sb.worker_limits
    need(0 < wl.wall_timeout_s < float("inf"), "sandbox.worker_limits.wall_timeout_s must be > 0 and finite")
    need(wl.memory_bytes is None or wl.memory_bytes > 0, "sandbox.worker_limits.memory_bytes must be > 0")
    need(wl.cpu_time_s is None or wl.cpu_time_s > 0, "sandbox.worker_limits.cpu_time_s must be > 0")
    need(rs.sample_interval_s > 0, "resources.sample_interval_s must be > 0")
    need(rs.history_retention_s > 0, "resources.history_retention_s must be > 0")
    b = rs.budget
    need(b.max_concurrency >= 1, "resources.budget.max_concurrency must be >= 1")
    need(b.max_browser_instances >= 0, "resources.budget.max_browser_instances must be >= 0")
    need(b.max_loaded_models >= 0, "resources.budget.max_loaded_models must be >= 0")
    need(b.min_free_memory_bytes >= 0, "resources.budget.min_free_memory_bytes must be >= 0")
    need(b.max_memory_bytes is None or b.max_memory_bytes > 0, "resources.budget.max_memory_bytes must be > 0")
    need(b.max_cpu_cores is None or b.max_cpu_cores > 0, "resources.budget.max_cpu_cores must be > 0")
    need(pl.budget >= 1, "pipeline.budget must be >= 1")
    need(bool(pl.strategy), "pipeline.strategy must not be empty")
    need(st.max_artifact_bytes > 0, "storage.max_artifact_bytes must be > 0")
    need(bool(st.db_name) and "/" not in st.db_name and "\\" not in st.db_name,
         "storage.db_name must be a plain file name")
    need(bool(st.artifacts_dir), "storage.artifacts_dir must not be empty")
    need(cfg.log_level.upper() in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
         "log_level must be DEBUG/INFO/WARNING/ERROR/CRITICAL")
    if errors:
        raise ConfigError("invalid configuration: " + "; ".join(errors), details={"errors": errors})
    if not _is_loopback(db.host):
        warnings.append("dashboard.host=%r is not a loopback address; the dashboard will be reachable "
                        "from the network" % db.host)
    if not _is_loopback(_host_of(md.ollama_url)):
        warnings.append("models.ollama_url points to a non-local host")
    return warnings


def _host_of(url: str) -> str:
    from urllib.parse import urlsplit
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


# ================================================================ output
def _strip_home(text: str) -> str:
    """Replace the user's home directory with ``~`` so usernames never reach shared output."""
    home = os.path.expanduser("~")
    if not home or home == "~" or len(home) < 4:
        return text
    for variant in {home, home.replace("\\", "/"), home.replace("/", "\\")}:
        if variant and variant.lower() in text.lower():
            i = text.lower().index(variant.lower())
            text = text[:i] + "~" + text[i + len(variant):]
    return text


def redact(config: Any) -> Any:
    """Copy of a config (dataclass or dict) safe to display: secret-looking keys masked,
    credentials stripped from URLs, internal ``_`` keys in ``extra`` dropped."""
    data = config.to_dict() if hasattr(config, "to_dict") else config

    def walk(v: Any, key: str = "") -> Any:
        secret = bool(_SECRET_SEGMENT.search(key) or _SECRET_WORD.search(key))
        if key and v not in (None, "", [], {}) and not isinstance(v, (str, bool)) and secret:
            return "***"    # E5: numbers, lists and nested objects under a secret key are masked whole
        if isinstance(v, Mapping):
            return {k: walk(x, str(k)) for k, x in v.items() if not str(k).startswith("_")}
        if isinstance(v, list):
            return [walk(x, key) for x in v]
        if isinstance(v, str):
            if key and v and (secret or _SECRET_KEY.search(key)):
                return "***"
            return _strip_home(_URL_USERINFO.sub(r"\g<scheme>***@", v))
        return v

    return walk(data)


def _toml_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml_value(x) for x in v if x is not None) + "]"
    if isinstance(v, Mapping):
        return "{ " + ", ".join("%s = %s" % (_toml_key(k), _toml_value(x))
                                for k, x in v.items() if x is not None) + " }"
    raise ConfigError("cannot serialise %r to TOML" % (v,))


def _toml_key(k: str) -> str:
    return k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else json.dumps(k)


def dump_toml(config: ForgeConfig, *, comment_default_budget: bool = False) -> str:
    """Serialise a config to TOML that ``load_config`` reads back to an equal config.

    ``None`` values have no TOML form; they are written as comments (unset = default None).
    With ``comment_default_budget`` (used by ``forge config init``), ``[resources.budget]`` values
    equal to the defaults are written as comments so ``auto_budget`` can still derive them.
    """
    from .contracts.types import ResourceBudget
    budget_defaults = ResourceBudget().to_dict()
    data = config.to_dict()
    lines: List[str] = ["# FORGE configuration (generated)"]
    top = {k: v for k, v in data.items() if not isinstance(v, dict)}
    for k, v in top.items():
        lines.append("%s = %s" % (_toml_key(k), _toml_value(v)))

    def table(name: str, d: Mapping[str, Any], cls: Any) -> None:
        lines.append("")
        lines.append("[%s]" % name)
        hints = typing.get_type_hints(cls) if cls is not None else {}
        subs = []
        for k, v in d.items():
            sub_cls = _strip_optional(hints.get(k)) if hints else None
            if isinstance(v, dict) and sub_cls is not None and _is_dc(sub_cls):
                subs.append((k, v, sub_cls))
            elif v is None:
                lines.append("# %s = (unset)" % _toml_key(k))
            elif comment_default_budget and name == "resources.budget" and budget_defaults.get(k) == v:
                lines.append("# %s = %s   (default; derived from hardware when auto_budget = true)"
                             % (_toml_key(k), _toml_value(v)))
            else:
                lines.append("%s = %s" % (_toml_key(k), _toml_value(v)))
        for k, v, sub_cls in subs:
            table("%s.%s" % (name, k), v, sub_cls)

    hints = typing.get_type_hints(ForgeConfig)
    for k, v in data.items():
        if isinstance(v, dict):
            cls = _strip_optional(hints[k])
            if k == "extra":
                v = {x: y for x, y in v.items() if not str(x).startswith("_")}
                if not v:
                    continue
            table(k, v, cls if _is_dc(cls) else None)
    return "\n".join(lines) + "\n"
