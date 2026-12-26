"""verify-code: prove the code that is live is the code that was built.

With ``source_code_hash = filebase64sha256("build/lambda.zip")`` Terraform
compares the hash of the local zip to the hash recorded in its own state. It
does not ask Lambda what is deployed. If state already holds the new hash (a
partial apply, a state edit, an import, a previous run that wrote state but
whose upload did not land) the next ``terraform apply`` is a legitimate no-op,
the job is green, and every function still runs the old code.

This command asks Lambda directly. ``CodeSha256`` on a zip-packaged function is
the base64-encoded SHA-256 of the deployment package, which is the same value
``filebase64sha256`` computes locally, so the two can be compared byte for
byte.

The boto3 client is passed in, so tests use ``botocore.stub.Stubber`` or a
fake and never touch the network.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .table import format_table

MATCH = "match"
MISMATCH = "MISMATCH"
NOT_FOUND = "NOT FOUND"
NOT_ZIP = "NOT A ZIP PACKAGE"
ERROR = "ERROR"


@dataclass
class FunctionResult:
    function: str
    status: str
    live_sha256: str = ""
    last_modified: str = ""
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == MATCH


def zip_sha256_b64(path: Path) -> str:
    """base64(sha256(file bytes)): what Lambda reports as CodeSha256."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return base64.b64encode(digest.digest()).decode("ascii")


def list_functions_with_prefix(client: Any, prefix: str) -> list[str]:
    """Every function name in the client's region that starts with ``prefix``."""
    names: list[str] = []
    kwargs: dict[str, Any] = {}
    while True:
        page = client.list_functions(**kwargs)
        for fn in page.get("Functions", []):
            if fn.get("FunctionName", "").startswith(prefix):
                names.append(fn["FunctionName"])
        marker = page.get("NextMarker")
        if not marker:
            return sorted(names)
        kwargs = {"Marker": marker}


def _error_code(exc: Exception) -> tuple[str, str] | None:
    """(code, message) for a botocore ClientError, None for anything else.

    Duck-typed on ``.response`` so a fake client in a test does not need
    botocore installed.
    """
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return None
    error = response.get("Error") or {}
    return str(error.get("Code", "")), str(error.get("Message", ""))


def verify_functions(
    client: Any, expected_sha256: str, functions: list[str], qualifier: str | None = None
) -> list[FunctionResult]:
    results = []
    for name in functions:
        kwargs = {"FunctionName": name}
        if qualifier:
            kwargs["Qualifier"] = qualifier
        try:
            conf = client.get_function_configuration(**kwargs)
        except Exception as exc:
            error = _error_code(exc)
            if error is None:
                # Not an API error (no credentials, no network): it will hit
                # every function the same way, so let the caller report it once.
                raise
            code, message = error
            if code == "ResourceNotFoundException":
                results.append(FunctionResult(name, NOT_FOUND, detail=message))
            else:
                results.append(FunctionResult(name, ERROR, detail=f"{code}: {message}"))
            continue

        live = conf.get("CodeSha256", "")
        modified = conf.get("LastModified", "")
        if conf.get("PackageType", "Zip") != "Zip":
            results.append(
                FunctionResult(
                    name,
                    NOT_ZIP,
                    live,
                    modified,
                    "container image functions report the image digest, not a zip hash",
                )
            )
        elif live == expected_sha256:
            results.append(FunctionResult(name, MATCH, live, modified))
        else:
            results.append(FunctionResult(name, MISMATCH, live, modified))
    return results


def render(results: list[FunctionResult], expected_sha256: str, zip_path: Path | str) -> str:
    lines = [f"verify-code: local zip {zip_path}", f"  expected CodeSha256: {expected_sha256}", ""]
    rows = [[r.function, r.live_sha256 or "-", r.last_modified or "-", r.status] for r in results]
    lines.append(format_table(["FUNCTION", "LIVE CodeSha256", "LAST MODIFIED", "RESULT"], rows))
    details = [r for r in results if r.detail]
    if details:
        lines.append("")
        lines.extend(f"  {r.function}: {r.detail}" for r in details)
    bad = [r for r in results if not r.ok]
    lines.append("")
    if bad:
        lines.append(
            f"FAIL: {len(bad)} of {len(results)} function(s) are not running the code in the "
            "local zip."
        )
    else:
        lines.append(f"ok: {len(results)} function(s) are running the code in the local zip.")
    return "\n".join(lines)
