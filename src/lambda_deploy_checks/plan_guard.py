"""plan-guard: refuse a plan the CI deploy role cannot apply, before apply.

A deploy role that is deliberately narrow (function code everywhere, function
configuration on a short list, a few monitoring resource types) is good
practice, but Terraform does not know the role's limits. A plan that also
holds an IAM change, a new function or an environment variable on a function
outside the list starts applying, changes some resources, then hits a 403 and
stops halfway.

This reads ``terraform show -json <planfile>`` and either passes, in which case
the apply step applies exactly that plan file, or fails and prints the
``terraform apply -target=...`` command a human with a wider role should run
first.

What the role may do is declared in config. It is a statement of intent that
you keep in step with the IAM policy by hand; this module does not read IAM.
"""

from __future__ import annotations

import fnmatch
import json
import shlex
from dataclasses import dataclass
from typing import Any

from .config import DEFAULT_CODE_ONLY_ATTRIBUTES, PlanGuardConfig

LAMBDA_FUNCTION = "aws_lambda_function"

# Actions that make no write call to the provider.
_NO_WRITE_ACTIONS = (["no-op"], ["read"], ["forget"])


class PlanError(Exception):
    """The input is not usable ``terraform show -json`` plan output."""


@dataclass
class BlockedChange:
    address: str
    reason: str


@dataclass
class GuardResult:
    blocked: list[BlockedChange]
    examined: int  # resource changes that would make a write call

    @property
    def ok(self) -> bool:
        return not self.blocked


def load_plan(text: str) -> dict[str, Any]:
    """Parse plan JSON, failing loudly on anything that is not a plan.

    An empty stdin is the common case: ``terraform show`` failed upstream in a
    pipe without ``pipefail``. Treating that as "no changes" would pass the
    guard on no evidence.
    """
    if not text.strip():
        raise PlanError(
            "no input. Expected the output of `terraform show -json <planfile>`. "
            "If this ran in a pipe, check that terraform itself succeeded."
        )
    try:
        plan = json.loads(text)
    except ValueError as exc:
        raise PlanError(f"input is not JSON: {exc}") from exc
    if not isinstance(plan, dict) or "format_version" not in plan:
        raise PlanError(
            "input is JSON but not `terraform show -json` plan output (no format_version key)"
        )
    changes = plan.get("resource_changes", [])
    if not isinstance(changes, list):
        raise PlanError("resource_changes is not a list")
    return plan


def changed_attributes(change: dict[str, Any]) -> set[str]:
    """Top-level attribute names whose value differs or is not yet known."""
    before = change.get("before") or {}
    after = change.get("after") or {}
    unknown = change.get("after_unknown") or {}
    out = set()
    for key in set(before) | set(after) | set(unknown):
        if unknown.get(key) is True or before.get(key) != after.get(key):
            out.add(key)
    return out


def _function_name(change: dict[str, Any]) -> str:
    for side in ("after", "before"):
        name = (change.get(side) or {}).get("function_name")
        if isinstance(name, str) and name:
            return name
    return ""


def _config_allowed(name: str, address: str, patterns: list[str]) -> bool:
    return any(
        fnmatch.fnmatchcase(candidate, pattern)
        for pattern in patterns
        for candidate in (name, address)
        if candidate
    )


def check_plan(plan: dict[str, Any], config: PlanGuardConfig) -> GuardResult:
    allowed_types = set(config.allowed_resource_types)
    code_only = set(DEFAULT_CODE_ONLY_ATTRIBUTES) | set(config.extra_code_only_attributes)
    blocked: list[BlockedChange] = []
    examined = 0

    for rc in plan.get("resource_changes") or []:
        change = rc.get("change") or {}
        actions = change.get("actions") or []
        if not actions or actions in _NO_WRITE_ACTIONS or rc.get("mode") == "data":
            continue
        examined += 1
        address = rc.get("address", "<unknown address>")
        rtype = rc.get("type", "")
        if rtype in allowed_types:
            continue

        if rtype == LAMBDA_FUNCTION and actions == ["update"]:
            config_attrs = sorted(changed_attributes(change) - code_only)
            if not config_attrs:
                continue  # code-only update: always within a code deploy role
            name = _function_name(change)
            if _config_allowed(name, address, config.config_allowed_functions):
                continue
            label = f" ({name})" if name else ""
            blocked.append(
                BlockedChange(
                    address,
                    f"configuration change [{', '.join(config_attrs)}] on a function{label} "
                    "that is not in config-allowed-functions",
                )
            )
            continue

        blocked.append(
            BlockedChange(address, f"{'/'.join(actions)} of {rtype}, not in allowed-resource-types")
        )

    return GuardResult(blocked, examined)


def render(result: GuardResult, config: PlanGuardConfig, github_annotations: bool = False) -> str:
    if result.ok:
        return (
            f"plan-guard: ok. {result.examined} planned change(s), all within the deploy "
            "role's declared scope."
        )
    headline = (
        f"plan-guard: BLOCKED. {len(result.blocked)} of {result.examined} planned change(s) "
        "are outside the deploy role's declared scope. Nothing has been applied."
    )
    lines = [f"::error::{headline}" if github_annotations else headline, ""]
    lines.extend(f"  {b.address}: {b.reason}" for b in result.blocked)
    targets = " ".join(f"-target={shlex.quote(b.address)}" for b in result.blocked)
    lines.extend(
        [
            "",
            "Apply these with a role that is allowed to, then re-run the deploy:",
            "",
            f"  {config.apply_command} {targets}",
        ]
    )
    return "\n".join(lines)
