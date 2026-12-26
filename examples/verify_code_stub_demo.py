"""Run `verify-code` against a fake Lambda client. No AWS account, no network.

This is how the sample output in the README was produced:

    python examples/verify_code_stub_demo.py pass
    python examples/verify_code_stub_demo.py fail

It builds a small deterministic zip in a temp directory, then calls the real
CLI entry point with a client factory that answers from a dict.
"""

from __future__ import annotations

import base64
import hashlib
import os
import sys
import tempfile
import zipfile
from pathlib import Path

from lambda_deploy_checks.cli import main
from lambda_deploy_checks.verify_code import zip_sha256_b64

OLD_SHA = base64.b64encode(hashlib.sha256(b"the previous build").digest()).decode()


class FakeLambda:
    def __init__(self, live: dict[str, str]) -> None:
        self.live = live

    def list_functions(self, **kwargs):
        return {"Functions": [{"FunctionName": name} for name in self.live]}

    def get_function_configuration(self, FunctionName, **kwargs):
        return {
            "FunctionName": FunctionName,
            "CodeSha256": self.live[FunctionName],
            "LastModified": "2026-01-01T00:00:00.000+0000",
            "PackageType": "Zip",
        }


def run(scenario: str) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        Path("build").mkdir()
        with zipfile.ZipFile("build/lambda.zip", "w") as archive:
            info = zipfile.ZipInfo("src/orders/handler.py", (2020, 1, 1, 0, 0, 0))
            archive.writestr(info, "def handler(event, context):\n    return 'new build'\n")
        new_sha = zip_sha256_b64(Path("build/lambda.zip"))

        live = {"shop-orders-dev": new_sha, "shop-reports-dev": new_sha}
        if scenario == "fail":
            # The apply was a no-op for this function: it still runs the old zip.
            live["shop-reports-dev"] = OLD_SHA

        return main(
            ["verify-code", "--zip", "build/lambda.zip", "--prefix", "shop-"],
            client_factory=lambda region, profile: FakeLambda(live),
        )


if __name__ == "__main__":
    sys.exit(run(sys.argv[1] if len(sys.argv) > 1 else "pass"))
