"""Command line entry point.

Exit codes, the same for all three commands:

  0  the check passed
  1  the check ran and found the failure it exists to catch
  2  the check could not run properly (bad config, nothing discovered,
     unreadable input, AWS error). Treat it as a failure, not a skip.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import __version__, env_coverage, plan_guard, verify_code
from .config import Config, ConfigError, load_config

ClientFactory = Callable[[str | None, str | None], Any]


def _default_client_factory(region: str | None, profile: str | None) -> Any:
    try:
        import boto3
    except ImportError as exc:
        raise ConfigError(
            "verify-code needs boto3. Install it with: pip install 'lambda-deploy-checks[aws]'"
        ) from exc
    return boto3.Session(region_name=region, profile_name=profile).client("lambda")


def _cmd_verify_code(args: argparse.Namespace, config: Config, factory: ClientFactory) -> int:
    cfg = config.verify_code
    zip_path = Path(args.zip) if args.zip else cfg.zip
    functions = list(dict.fromkeys(cfg.functions + (args.function or [])))
    prefix = args.prefix if args.prefix is not None else cfg.prefix
    if zip_path is None:
        raise ConfigError("verify-code needs --zip (or zip in config)")
    if not zip_path.is_file():
        raise ConfigError(f"zip file {zip_path} does not exist")
    if not functions and not prefix:
        raise ConfigError("verify-code needs at least one --function or a --prefix")

    expected = verify_code.zip_sha256_b64(zip_path)
    try:
        client = factory(args.region or cfg.region, args.profile or cfg.profile)
        if prefix:
            matched = verify_code.list_functions_with_prefix(client, prefix)
            if not matched:
                # Guard the guard: zero functions compared is not a pass.
                print(
                    f"verify-code: error: no functions start with {prefix!r} in this "
                    "account and region. Nothing was verified.",
                    file=sys.stderr,
                )
                return 2
            functions = list(dict.fromkeys(functions + matched))
        results = verify_code.verify_functions(
            client, expected, functions, args.qualifier or cfg.qualifier
        )
    except ConfigError:
        raise
    except Exception as exc:  # credentials, network, throttling on ListFunctions
        print(f"verify-code: error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    print(verify_code.render(results, expected, zip_path))
    return 0 if all(r.ok for r in results) else 1


def _cmd_env_coverage(args: argparse.Namespace, config: Config, _factory: ClientFactory) -> int:
    cfg = config.env_coverage
    if args.source_root:
        cfg.source_root = Path(args.source_root)
    if args.terraform_dir:
        cfg.terraform_dir = Path(args.terraform_dir)
    if args.settings_name:
        cfg.settings_names = args.settings_name
    if args.settings_factory:
        cfg.settings_factories = args.settings_factory
    if args.attribute_pattern is not None:
        cfg.attribute_pattern = args.attribute_pattern
    if args.handler_pattern is not None:
        cfg.handler_pattern = args.handler_pattern
    if args.env_prefix is not None:
        cfg.env_prefix = args.env_prefix
    if args.min_functions is not None:
        cfg.min_functions = args.min_functions
    cfg.ignore = cfg.ignore + (args.ignore or [])
    cfg.skip_functions = cfg.skip_functions + (args.skip_function or [])

    report = env_coverage.run(cfg)
    if cfg.source_root.is_dir() and cfg.terraform_dir.is_dir():
        print(env_coverage.render(report, cfg, Path.cwd()))
    else:
        for error in report.errors:
            print(f"env-coverage: error: {error}", file=sys.stderr)
    return report.exit_code


def _cmd_plan_guard(args: argparse.Namespace, config: Config, _factory: ClientFactory) -> int:
    cfg = config.plan_guard
    cfg.allowed_resource_types = cfg.allowed_resource_types + (args.allow_type or [])
    cfg.config_allowed_functions = cfg.config_allowed_functions + (
        args.config_allowed_function or []
    )
    if args.apply_command is not None:
        cfg.apply_command = args.apply_command

    try:
        if args.plan_json and args.plan_json != "-":
            text = Path(args.plan_json).read_text(encoding="utf-8")
        else:
            text = sys.stdin.read()
        plan = plan_guard.load_plan(text)
    except (OSError, plan_guard.PlanError) as exc:
        print(f"plan-guard: error: {exc}", file=sys.stderr)
        return 2

    result = plan_guard.check_plan(plan, cfg)
    annotations = os.environ.get("GITHUB_ACTIONS") == "true"
    print(plan_guard.render(result, cfg, github_annotations=annotations))
    return 0 if result.ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lambda-deploy-checks",
        description="Checks for Lambda + Terraform deploys that report success while the "
        "outcome is wrong.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--config",
        metavar="FILE",
        help="config file (TOML or .json). Default: ./lambda-deploy-checks.toml, then "
        "[tool.lambda-deploy-checks] in ./pyproject.toml",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p = sub.add_parser(
        "verify-code",
        parents=[common],
        help="compare the live CodeSha256 of each function to a local zip",
    )
    p.add_argument("--zip", metavar="PATH", help="the deployment zip that was built")
    p.add_argument(
        "--function",
        action="append",
        metavar="NAME",
        help="function name or ARN to check (repeatable, added to config)",
    )
    p.add_argument("--prefix", metavar="PREFIX", help="also check every function with this prefix")
    p.add_argument("--qualifier", metavar="Q", help="version or alias to check instead of $LATEST")
    p.add_argument("--region", help="AWS region")
    p.add_argument("--profile", help="AWS named profile")
    p.set_defaults(func=_cmd_verify_code)

    p = sub.add_parser(
        "env-coverage",
        parents=[common],
        help="check each function's environment block sets every setting its code reads",
    )
    p.add_argument("--source-root", metavar="DIR", help="directory Lambda handler paths start at")
    p.add_argument("--terraform-dir", metavar="DIR", help="directory holding the .tf files")
    p.add_argument(
        "--settings-name",
        action="append",
        metavar="NAME",
        help="name of the settings object (repeatable, replaces config; default: settings)",
    )
    p.add_argument(
        "--settings-factory",
        action="append",
        metavar="NAME",
        help="function whose return value is the settings object, e.g. get_settings "
        "(repeatable, replaces config)",
    )
    p.add_argument(
        "--attribute-pattern",
        metavar="REGEX",
        help="only check attributes matching this regex (default: all), e.g. '_table$'",
    )
    p.add_argument(
        "--handler-pattern",
        metavar="REGEX",
        help="regex with a (?P<module>...) group applied to the Terraform handler string",
    )
    p.add_argument(
        "--ignore",
        action="append",
        metavar="ATTR",
        help="settings attribute (glob) that is safe to leave unset (repeatable, added to config)",
    )
    p.add_argument(
        "--skip-function",
        action="append",
        metavar="NAME",
        help="Terraform resource name to skip (repeatable, added to config)",
    )
    p.add_argument("--env-prefix", metavar="PREFIX", help="prefix on every environment variable")
    p.add_argument(
        "--min-functions", type=int, metavar="N", help="fail if fewer functions were checked"
    )
    p.set_defaults(func=_cmd_env_coverage)

    p = sub.add_parser(
        "plan-guard",
        parents=[common],
        help="fail before apply if a plan holds changes the deploy role cannot make",
    )
    p.add_argument(
        "--plan-json",
        metavar="FILE",
        help="file holding `terraform show -json <planfile>` output (default: stdin)",
    )
    p.add_argument(
        "--allow-type",
        action="append",
        metavar="TYPE",
        help="resource type the role fully manages (repeatable, added to config)",
    )
    p.add_argument(
        "--config-allowed-function",
        action="append",
        metavar="GLOB",
        help="function name or resource address whose configuration may change "
        "(repeatable, added to config)",
    )
    p.add_argument("--apply-command", metavar="CMD", help="command shown in the unblock hint")
    p.set_defaults(func=_cmd_plan_guard)
    return parser


def main(argv: list[str] | None = None, *, client_factory: ClientFactory | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config = load_config(Path(args.config) if args.config else None, Path.cwd())
        return args.func(args, config, client_factory or _default_client_factory)
    except ConfigError as exc:
        print(f"lambda-deploy-checks: config error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
