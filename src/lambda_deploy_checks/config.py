"""Configuration loading.

Lookup order, first hit wins:

1. the file given with ``--config`` (TOML, or JSON if it ends in ``.json``)
2. ``lambda-deploy-checks.toml`` in the current directory
3. the ``[tool.lambda-deploy-checks]`` table of ``pyproject.toml`` in the
   current directory

No file at all is fine: every command can be driven by flags alone.

Unknown keys and wrong types are errors. A misspelled ``ignore`` or
``config-allowed-functions`` that is silently dropped would change what a
check proves without anyone noticing.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised only on Python 3.10
    import tomli as tomllib

TOOL_NAME = "lambda-deploy-checks"
DEFAULT_CONFIG_FILE = "lambda-deploy-checks.toml"

# Maps a Terraform ``handler = "pkg.module.function"`` string to the module to
# start the import walk from: everything before the last dot.
DEFAULT_HANDLER_PATTERN = r"^(?P<module>.+)\.[^.]+$"

# aws_lambda_function attributes that change when only the code changes
# (lambda:UpdateFunctionCode, plus tagging). Any other changed attribute is a
# configuration update (lambda:UpdateFunctionConfiguration).
DEFAULT_CODE_ONLY_ATTRIBUTES = (
    "source_code_hash",
    "code_sha256",
    "source_code_size",
    "last_modified",
    "version",
    "qualified_arn",
    "qualified_invoke_arn",
    "filename",
    "s3_bucket",
    "s3_key",
    "s3_object_version",
    "image_uri",
    "tags",
    "tags_all",
)


class ConfigError(Exception):
    """The configuration (file or flags) is unusable."""


@dataclass
class VerifyCodeConfig:
    zip: Path | None = None
    functions: list[str] = field(default_factory=list)
    prefix: str | None = None
    qualifier: str | None = None
    region: str | None = None
    profile: str | None = None


@dataclass
class EnvCoverageConfig:
    source_root: Path | None = None
    terraform_dir: Path | None = None
    settings_names: list[str] = field(default_factory=lambda: ["settings"])
    settings_factories: list[str] = field(default_factory=list)
    attribute_pattern: str = ""
    handler_pattern: str = DEFAULT_HANDLER_PATTERN
    ignore: list[str] = field(default_factory=list)
    skip_functions: list[str] = field(default_factory=list)
    env_prefix: str = ""
    env_map: dict[str, str] = field(default_factory=dict)
    min_functions: int = 1


@dataclass
class PlanGuardConfig:
    allowed_resource_types: list[str] = field(default_factory=list)
    config_allowed_functions: list[str] = field(default_factory=list)
    extra_code_only_attributes: list[str] = field(default_factory=list)
    apply_command: str = "terraform apply"


@dataclass
class Config:
    source: Path | None = None
    verify_code: VerifyCodeConfig = field(default_factory=VerifyCodeConfig)
    env_coverage: EnvCoverageConfig = field(default_factory=EnvCoverageConfig)
    plan_guard: PlanGuardConfig = field(default_factory=PlanGuardConfig)


# section -> (dataclass, {key: kind})
_SCHEMA: dict[str, tuple[type, dict[str, str]]] = {
    "verify_code": (
        VerifyCodeConfig,
        {
            "zip": "path",
            "functions": "strlist",
            "prefix": "str",
            "qualifier": "str",
            "region": "str",
            "profile": "str",
        },
    ),
    "env_coverage": (
        EnvCoverageConfig,
        {
            "source_root": "path",
            "terraform_dir": "path",
            "settings_names": "strlist",
            "settings_factories": "strlist",
            "attribute_pattern": "str",
            "handler_pattern": "str",
            "ignore": "strlist",
            "skip_functions": "strlist",
            "env_prefix": "str",
            "env_map": "strmap",
            "min_functions": "int",
        },
    ),
    "plan_guard": (
        PlanGuardConfig,
        {
            "allowed_resource_types": "strlist",
            "config_allowed_functions": "strlist",
            "extra_code_only_attributes": "strlist",
            "apply_command": "str",
        },
    ),
}


def _norm(key: str) -> str:
    return key.replace("-", "_")


def _convert(value: Any, kind: str, where: str, base_dir: Path) -> Any:
    if kind == "str":
        if not isinstance(value, str):
            raise ConfigError(f"{where} must be a string")
        return value
    if kind == "path":
        if not isinstance(value, str):
            raise ConfigError(f"{where} must be a path string")
        path = Path(value).expanduser()
        return path if path.is_absolute() else base_dir / path
    if kind == "int":
        if not isinstance(value, int) or isinstance(value, bool):
            raise ConfigError(f"{where} must be an integer")
        return value
    if kind == "strlist":
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ConfigError(f"{where} must be a list of strings")
        return list(value)
    if kind == "strmap":
        if not isinstance(value, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in value.items()
        ):
            raise ConfigError(f"{where} must be a table of string to string")
        return dict(value)
    raise AssertionError(kind)  # pragma: no cover


def parse_config(data: dict[str, Any], base_dir: Path, source: Path | None = None) -> Config:
    """Validate a parsed config table. Relative paths resolve against ``base_dir``."""
    if not isinstance(data, dict):
        raise ConfigError("config must be a table")
    config = Config(source=source)
    for raw_section, table in data.items():
        section = _norm(raw_section)
        if section not in _SCHEMA:
            known = ", ".join(sorted(s.replace("_", "-") for s in _SCHEMA))
            raise ConfigError(f"unknown section [{raw_section}] (known: {known})")
        if not isinstance(table, dict):
            raise ConfigError(f"[{raw_section}] must be a table")
        cls, kinds = _SCHEMA[section]
        values = {}
        for raw_key, value in table.items():
            key = _norm(raw_key)
            if key not in kinds:
                known = ", ".join(sorted(k.replace("_", "-") for k in kinds))
                raise ConfigError(f"unknown key {raw_key!r} in [{raw_section}] (known: {known})")
            values[key] = _convert(value, kinds[key], f"[{raw_section}] {raw_key}", base_dir)
        setattr(config, section, cls(**values))
    return config


def _read(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc}") from exc
    try:
        if path.suffix == ".json":
            return json.loads(raw)
        return tomllib.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot parse config file {path}: {exc}") from exc


def load_config(path: Path | None, cwd: Path) -> Config:
    if path is not None:
        data = _read(path)
        if path.name == "pyproject.toml":
            data = data.get("tool", {}).get(TOOL_NAME, {})
        return parse_config(data, path.resolve().parent, path)

    default = cwd / DEFAULT_CONFIG_FILE
    if default.is_file():
        return parse_config(_read(default), cwd, default)

    pyproject = cwd / "pyproject.toml"
    if pyproject.is_file():
        table = _read(pyproject).get("tool", {}).get(TOOL_NAME)
        if table is not None:
            return parse_config(table, cwd, pyproject)

    return Config()
