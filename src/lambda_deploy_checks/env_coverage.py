"""env-coverage: every Lambda must be given the settings its code can reach.

A settings class with defaults means a handler that reads a variable Terraform
never set still deploys and still starts. It is then wrong on the one code
path that uses the default, and nothing reports it.

For each ``aws_lambda_function`` block this module:

1. maps ``handler = "..."`` to a Python module,
2. walks the import graph from that module (AST based, relative imports
   resolved),
3. collects every ``settings.<attr>`` read in the reachable modules,
4. fails if the matching environment variable is not a key of that function's
   ``environment { variables = { ... } }`` block.

No AWS calls, no Terraform binary, no importing of the project's code.

HOW TERRAFORM IS PARSED, HONESTLY
---------------------------------
This is not an HCL parser. It is a character scanner that tracks comments,
quoted strings (including ``${...}`` interpolation), heredocs and bracket
depth, plus a few regexes anchored to that depth. It supports exactly this
shape:

    resource "aws_lambda_function" "name" {
      handler = "pkg.module.function"        # a literal string, no ${}
      environment {
        variables = {                         # a literal map
          KEY   = <any expression>
          "KEY" = <any expression>
        }
      }
    }

Only the keys are read; values can be any expression. It does NOT understand:

- ``variables = merge(...)``, ``variables = local.x`` or any non-literal map
- ``dynamic "environment"`` blocks
- map keys that are computed: ``(var.name) = ...`` or ``"${var.p}_KEY" = ...``
- functions created by a module call or by ``for_each`` over a generic
  resource whose handler is a variable
- ``.tf.json`` files, or ``.tf`` files in subdirectories

A function in one of the first two shapes is reported as UNCHECKED and fails
the run until it is listed in ``skip-functions``. The check never guesses and
never passes a function it could not read.
"""

from __future__ import annotations

import ast
import fnmatch
import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import ConfigError, EnvCoverageConfig
from .table import format_table

OK = "ok"
MISSING = "MISSING"
SKIPPED = "skipped"
UNCHECKED = "UNCHECKED"

_SKIP_DIR_NAMES = {"__pycache__", "node_modules", "site-packages", "venv"}


# --------------------------------------------------------------------------
# Python side: module index, import graph, settings reads
# --------------------------------------------------------------------------


@dataclass
class ModuleInfo:
    name: str
    path: Path
    reads: dict[str, int] = field(default_factory=dict)  # attribute -> first line
    imports: set[str] = field(default_factory=set)
    parse_error: str | None = None


def _module_name(rel: Path) -> tuple[str, bool]:
    parts = list(rel.with_suffix("").parts)
    if parts[-1] == "__init__":
        return ".".join(parts[:-1]), True
    return ".".join(parts), False


def _with_parents(dotted: str) -> list[str]:
    parts = dotted.split(".")
    return [".".join(parts[: i + 1]) for i in range(len(parts))]


def _imports(tree: ast.AST, name: str, is_package: bool) -> set[str]:
    """Dotted names this module may import, as absolute names.

    ``from a import b`` yields both ``a`` and ``a.b`` because ``b`` may be a
    submodule. Names that are not modules under the source root are dropped
    later when the graph is walked. Imports inside functions count: a lazy
    import still runs in the deployed function.
    """
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                out.update(_with_parents(alias.name))
        elif isinstance(node, ast.ImportFrom):
            package: list[str] = []
            if node.level:
                package = name.split(".") if is_package else name.split(".")[:-1]
                up = node.level - 1
                if up > len(package):
                    continue  # relative import escapes the source root
                package = package[: len(package) - up]
            base_parts = package + (node.module.split(".") if node.module else [])
            base = ".".join(p for p in base_parts if p)
            if base:
                out.update(_with_parents(base))
            for alias in node.names:
                if alias.name != "*":
                    out.add(f"{base}.{alias.name}" if base else alias.name)
    return out


def _settings_reads(tree: ast.AST, names: set[str], factories: set[str]) -> dict[str, int]:
    """Attributes read off the settings object, with the first line of each.

    Recognised:
      settings.attr                 a bare name from settings-names
      something.settings.attr       any attribute chain ending in that name
      get_settings().attr           a call to a name from settings-factories
      getattr(settings, "attr")     with a literal attribute name
      from x import settings as s   then s.attr

    Not recognised: other aliases (``cfg = settings``), settings passed as a
    function argument under a different name, ``getattr`` with a computed name.
    Method calls (``settings.model_dump()``) and assignments are not reads.
    """
    local_names = set(names)
    for node in ast.walk(tree):
        if isinstance(node, (ast.ImportFrom, ast.Import)):
            for alias in node.names:
                if alias.asname and alias.name.split(".")[-1] in names:
                    local_names.add(alias.asname)

    def is_settings(value: ast.AST) -> bool:
        if isinstance(value, ast.Name):
            return value.id in local_names
        if isinstance(value, ast.Attribute):
            return value.attr in names
        if isinstance(value, ast.Call):
            func = value.func
            if isinstance(func, ast.Name):
                return func.id in factories
            if isinstance(func, ast.Attribute):
                return func.attr in factories
        return False

    called = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    reads: dict[str, int] = {}

    def record(attr: str, line: int) -> None:
        if not attr.startswith("_") and (attr not in reads or line < reads[attr]):
            reads[attr] = line

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if (
                isinstance(node.ctx, ast.Load)
                and id(node) not in called
                and is_settings(node.value)
            ):
                record(node.attr, node.lineno)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and is_settings(node.args[0])
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
        ):
            record(node.args[1].value, node.lineno)
    return reads


def build_index(
    source_root: Path, settings_names: list[str], settings_factories: list[str]
) -> dict[str, ModuleInfo]:
    """Module name (relative to ``source_root``) -> what it reads and imports."""
    names, factories = set(settings_names), set(settings_factories)
    index: dict[str, ModuleInfo] = {}
    for path in sorted(source_root.rglob("*.py")):
        rel = path.relative_to(source_root)
        if any(p in _SKIP_DIR_NAMES or p.startswith(".") for p in rel.parts[:-1]):
            continue
        name, is_package = _module_name(rel)
        if not name:
            continue  # an __init__.py directly in the source root
        info = ModuleInfo(name=name, path=path)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError) as exc:
            info.parse_error = str(exc)
        else:
            info.imports = _imports(tree, name, is_package)
            info.reads = _settings_reads(tree, names, factories)
        index[name] = info
    return index


@dataclass
class Read:
    attribute: str
    module: str
    path: Path
    line: int


def reachable_reads(
    module: str, index: dict[str, ModuleInfo]
) -> tuple[dict[str, Read], list[ModuleInfo]]:
    """Settings reads in every module importable from ``module``.

    Returns (attribute -> first read found, reachable modules that failed to
    parse). Reachability is by import, not by call graph: if the handler
    imports a module, every settings read in that module counts, whether or
    not this handler ever calls the function that makes it.
    """
    reads: dict[str, Read] = {}
    unparsed: list[ModuleInfo] = []
    seen: set[str] = set()
    # Importing a.b.c also runs a/__init__.py and a/b/__init__.py.
    queue = _with_parents(module)
    while queue:
        current = queue.pop(0)
        if current in seen or current not in index:
            continue
        seen.add(current)
        info = index[current]
        if info.parse_error:
            unparsed.append(info)
            continue
        for attr, line in sorted(info.reads.items()):
            reads.setdefault(attr, Read(attr, current, info.path, line))
        queue.extend(sorted(info.imports))
    return reads, unparsed


# --------------------------------------------------------------------------
# Terraform side: a depth-aware scanner, not an HCL parser (see module doc)
# --------------------------------------------------------------------------

_HEREDOC = re.compile(r"<<-?([A-Za-z_][A-Za-z0-9_]*)[ \t]*\r?\n")
_RESOURCE = re.compile(r'\bresource\s+"aws_lambda_function"\s+"([^"]+)"\s*\{')
_HANDLER = re.compile(r"\bhandler\s*=\s*")
_ENV_BLOCK = re.compile(r"\benvironment\s*\{")
_DYNAMIC_ENV = re.compile(r'\bdynamic\s+"environment"')
_VARIABLES = re.compile(r"\bvariables\s*=\s*")
_MAP_KEY = re.compile(r'\s*(?:"([^"$%\\]+)"|([A-Za-z_][A-Za-z0-9_-]*))\s*=(?![=>])')
_COMPUTED_KEY = re.compile(r'\s*(?:\(|"[^"\n]*[$%]\{)')


def _skip_string(text: str, i: int) -> int:
    """``i`` is at an opening quote. Returns the index just past the closing one."""
    n = len(text)
    i += 1
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
        elif c == '"':
            return i + 1
        elif c in "$%" and text.startswith("{", i + 1) and text[i - 1] != c:
            i = _skip_interpolation(text, i + 2)
        elif c == "\n":
            return i  # unterminated: HCL quoted strings are single-line
        else:
            i += 1
    return n


def _skip_interpolation(text: str, i: int) -> int:
    """``i`` is just past ``${``. Returns the index just past the matching ``}``."""
    n = len(text)
    depth = 1
    while i < n:
        c = text[i]
        if c == '"':
            i = _skip_string(text, i)
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


class _Scan:
    """Per-character view of a .tf file.

    ``code[i]`` is False inside comments, strings and heredocs. ``depth[i]`` is
    the bracket nesting ({, [, ( all count) of character ``i``; an opening or
    closing bracket carries the depth of the block it belongs to, so a block's
    ``{`` and its ``}`` have the same depth. ``text`` has comments blanked out.
    """

    def __init__(self, raw: str) -> None:
        n = len(raw)
        chars = list(raw)
        self.code = [True] * n
        self.depth = [0] * n
        depth = 0
        i = 0

        def mark(start: int, end: int, blank: bool) -> None:
            for k in range(start, end):
                self.code[k] = False
                self.depth[k] = depth
                if blank and chars[k] != "\n":
                    chars[k] = " "

        while i < n:
            c = raw[i]
            if c == "#" or raw.startswith("//", i):
                end = raw.find("\n", i)
                end = n if end == -1 else end
                mark(i, end, True)
                i = end
            elif raw.startswith("/*", i):
                end = raw.find("*/", i + 2)
                end = n if end == -1 else end + 2
                mark(i, end, True)
                i = end
            elif c == '"':
                end = _skip_string(raw, i)
                mark(i, end, False)
                i = end
            elif c == "<" and (m := _HEREDOC.match(raw, i)):
                closer = re.compile(rf"^[ \t]*{re.escape(m.group(1))}[ \t]*\r?$", re.M)
                found = closer.search(raw, m.end())
                end = n if found is None else found.end()
                mark(i, end, False)
                i = end
            else:
                if c in "{[(":
                    self.depth[i] = depth
                    depth += 1
                elif c in "}])":
                    depth = max(depth - 1, 0)
                    self.depth[i] = depth
                else:
                    self.depth[i] = depth
                i += 1
        self.text = "".join(chars)

    def close_of(self, open_index: int) -> int:
        """Index of the bracket that closes the one at ``open_index``."""
        want = self.depth[open_index]
        for j in range(open_index + 1, len(self.text)):
            if self.code[j] and self.depth[j] == want and self.text[j] in "}])":
                return j
        return len(self.text)

    def find(self, pattern: re.Pattern[str], start: int, end: int, depth: int):
        """Matches of ``pattern`` in [start, end) that begin in code at ``depth``."""
        for m in pattern.finditer(self.text, start, end):
            if self.code[m.start()] and self.depth[m.start()] == depth:
                yield m

    def line_of(self, index: int) -> int:
        return self.text.count("\n", 0, index) + 1


@dataclass
class LambdaBlock:
    name: str
    file: Path
    line: int
    handler: str | None = None
    env_keys: set[str] = field(default_factory=set)
    problem: str | None = None  # why this block cannot be checked

    @property
    def address(self) -> str:
        return f"aws_lambda_function.{self.name}"


def _map_keys(scan: _Scan, open_index: int, close_index: int) -> tuple[set[str], str | None]:
    """Keys of the literal map whose braces are at open_index / close_index."""
    inner = scan.depth[open_index] + 1
    keys: set[str] = set()
    problem = None
    starts = [open_index + 1]
    for j in range(open_index + 1, close_index):
        if scan.code[j] and scan.depth[j] == inner and scan.text[j] in "\n,":
            starts.append(j + 1)
    for start in starts:
        if m := _MAP_KEY.match(scan.text, start, close_index):
            keys.add(m.group(1) or m.group(2))
        elif _COMPUTED_KEY.match(scan.text, start, close_index):
            problem = (
                f"variables map has a computed key near line {scan.line_of(start)}; "
                "its name cannot be known statically"
            )
    return keys, problem


def parse_terraform(text: str, file: Path) -> list[LambdaBlock]:
    scan = _Scan(text)
    blocks = []
    for m in scan.find(_RESOURCE, 0, len(scan.text), 0):
        open_index = m.end() - 1
        close_index = scan.close_of(open_index)
        body = scan.depth[open_index] + 1
        block = LambdaBlock(name=m.group(1), file=file, line=scan.line_of(m.start()))
        blocks.append(block)

        handler = next(scan.find(_HANDLER, open_index, close_index, body), None)
        if handler is not None:
            if scan.text.startswith('"', handler.end()):
                value = scan.text[handler.end() + 1 : _skip_string(scan.text, handler.end()) - 1]
                if "${" in value or "%{" in value:
                    block.problem = f'handler "{value}" is interpolated, not a literal string'
                else:
                    block.handler = value
            else:
                block.problem = "handler is an expression, not a literal string"

        if next(scan.find(_DYNAMIC_ENV, open_index, close_index, body), None) is not None:
            block.problem = 'uses a dynamic "environment" block, which this parser cannot read'
            continue

        for env in scan.find(_ENV_BLOCK, open_index, close_index, body):
            env_open = env.end() - 1
            env_close = scan.close_of(env_open)
            for var in scan.find(_VARIABLES, env_open, env_close, body + 1):
                if not scan.text.startswith("{", var.end()):
                    rest = scan.text[var.end() : var.end() + 30].split("\n")[0].strip()
                    block.problem = (
                        f"environment variables is not a literal map (found `{rest}`), "
                        "which this parser cannot read"
                    )
                    continue
                keys, problem = _map_keys(scan, var.end(), scan.close_of(var.end()))
                block.env_keys |= keys
                block.problem = block.problem or problem
    return blocks


def discover_lambdas(terraform_dir: Path) -> list[LambdaBlock]:
    """Every aws_lambda_function block in the ``*.tf`` files of one directory."""
    blocks: list[LambdaBlock] = []
    for tf in sorted(terraform_dir.glob("*.tf")):
        blocks.extend(parse_terraform(tf.read_text(encoding="utf-8"), tf))
    return blocks


# --------------------------------------------------------------------------
# The check
# --------------------------------------------------------------------------


@dataclass
class MissingVar:
    env_var: str
    read: Read


@dataclass
class FunctionResult:
    block: LambdaBlock
    status: str
    module: str = ""
    checked: int = 0  # settings attributes checked after filter and ignore
    missing: list[MissingVar] = field(default_factory=list)
    detail: str = ""


@dataclass
class Report:
    results: list[FunctionResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)  # the check itself could not run properly
    modules: int = 0

    @property
    def exit_code(self) -> int:
        if self.errors or any(r.status == UNCHECKED for r in self.results):
            return 2
        if any(r.status == MISSING for r in self.results):
            return 1
        return 0


def env_var_name(attribute: str, config: EnvCoverageConfig) -> str:
    return config.env_map.get(attribute) or f"{config.env_prefix}{attribute.upper()}"


def run(config: EnvCoverageConfig) -> Report:
    if config.source_root is None or config.terraform_dir is None:
        raise ConfigError("env-coverage needs both source-root and terraform-dir")
    try:
        attr_filter = re.compile(config.attribute_pattern)
        handler_re = re.compile(config.handler_pattern)
    except re.error as exc:
        raise ConfigError(f"invalid regex: {exc}") from exc
    if "module" not in handler_re.groupindex:
        raise ConfigError("handler-pattern must define a named group (?P<module>...)")

    report = Report()
    for label, path in (
        ("source-root", config.source_root),
        ("terraform-dir", config.terraform_dir),
    ):
        if not path.is_dir():
            report.errors.append(f"{label} {path} is not a directory")
    if report.errors:
        return report

    index = build_index(config.source_root, config.settings_names, config.settings_factories)
    blocks = discover_lambdas(config.terraform_dir)
    report.modules = len(index)

    # Guard the guard: a pattern that matches nothing proves nothing.
    if not index:
        report.errors.append(f"no Python modules found under {config.source_root}")
    if not blocks:
        report.errors.append(
            f"no aws_lambda_function blocks found in the .tf files of {config.terraform_dir}"
        )
    known = {b.name for b in blocks}
    for name in config.skip_functions:
        if name not in known:
            report.errors.append(
                f"skip-functions lists {name!r} but no aws_lambda_function has that name"
            )

    for block in blocks:
        if block.name in config.skip_functions:
            report.results.append(FunctionResult(block, SKIPPED, detail="listed in skip-functions"))
            continue
        if block.problem:
            report.results.append(FunctionResult(block, UNCHECKED, detail=block.problem))
            continue
        if block.handler is None:
            report.results.append(
                FunctionResult(
                    block, UNCHECKED, detail="no handler attribute (container image function?)"
                )
            )
            continue
        match = handler_re.search(block.handler)
        if not match or not match.group("module"):
            report.results.append(
                FunctionResult(
                    block,
                    UNCHECKED,
                    detail=f'handler "{block.handler}" does not match handler-pattern',
                )
            )
            continue
        module = match.group("module").replace("/", ".")
        if module not in index:
            report.results.append(
                FunctionResult(
                    block,
                    UNCHECKED,
                    module,
                    detail=f"handler module {module} not found under {config.source_root}",
                )
            )
            continue

        reads, unparsed = reachable_reads(module, index)
        if unparsed:
            names = ", ".join(str(u.path) for u in unparsed)
            report.results.append(
                FunctionResult(
                    block, UNCHECKED, module, detail=f"reachable module failed to parse: {names}"
                )
            )
            continue

        result = FunctionResult(block, OK, module)
        for attr, read in sorted(reads.items()):
            if not attr_filter.search(attr):
                continue
            if any(fnmatch.fnmatchcase(attr, pattern) for pattern in config.ignore):
                continue
            result.checked += 1
            env_var = env_var_name(attr, config)
            if env_var not in block.env_keys:
                result.missing.append(MissingVar(env_var, read))
        if result.missing:
            result.status = MISSING
        report.results.append(result)

    checked = sum(1 for r in report.results if r.status in (OK, MISSING))
    if blocks and checked < config.min_functions:
        report.errors.append(
            f"only {checked} function(s) could be checked, min-functions is {config.min_functions}"
        )
    return report


def _display(path: Path, base: Path) -> str:
    try:
        return str(path.resolve().relative_to(base.resolve()))
    except ValueError:
        return str(path)


def render(report: Report, config: EnvCoverageConfig, cwd: Path) -> str:
    assert config.source_root is not None and config.terraform_dir is not None
    lines = [
        f"env-coverage: {len(report.results)} aws_lambda_function block(s) in "
        f"{_display(config.terraform_dir, cwd)}, {report.modules} Python module(s) under "
        f"{_display(config.source_root, cwd)}"
    ]
    if report.results:
        rows = []
        for r in report.results:
            if r.status == MISSING:
                status = f"{MISSING} {', '.join(m.env_var for m in r.missing)}"
            else:
                status = r.status
            rows.append([r.block.address, r.module or "-", str(r.checked), status])
        lines += ["", format_table(["FUNCTION", "HANDLER MODULE", "SETTINGS READ", "RESULT"], rows)]

    for r in report.results:
        where = f"{r.block.file.name}:{r.block.line}"
        if r.status == MISSING:
            lines += ["", f"{r.block.address} ({where}): environment block does not set"]
            width = max(len(m.env_var) for m in r.missing)
            for m in r.missing:
                lines.append(
                    f"  {m.env_var.ljust(width)}  setting {m.read.attribute!r} is read at "
                    f"{_display(m.read.path, config.source_root)}:{m.read.line}"
                )
        elif r.status == UNCHECKED:
            lines += ["", f"{r.block.address} ({where}): could not be checked: {r.detail}"]

    for error in report.errors:
        lines += ["", f"error: {error}"]

    lines.append("")
    missing = sum(1 for r in report.results if r.status == MISSING)
    unchecked = sum(1 for r in report.results if r.status == UNCHECKED)
    if report.exit_code == 0:
        lines.append("ok: every checked function sets every setting its code can reach.")
    else:
        parts = []
        if missing:
            parts.append(
                f"{missing} function(s) read a setting their environment block does not set"
            )
        if unchecked:
            parts.append(
                f"{unchecked} function(s) could not be checked "
                "(fix the shape or list them in skip-functions)"
            )
        if report.errors:
            parts.append(f"{len(report.errors)} discovery error(s)")
        lines.append("FAIL: " + "; ".join(parts) + ".")
    return "\n".join(lines)
