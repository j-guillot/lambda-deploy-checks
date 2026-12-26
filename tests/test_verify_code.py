import base64
import hashlib
import zipfile

import botocore.session
import pytest
from botocore.stub import Stubber

from lambda_deploy_checks import verify_code as vc
from lambda_deploy_checks.cli import main

OLD_SHA = base64.b64encode(hashlib.sha256(b"old code").digest()).decode()


@pytest.fixture
def zip_path(tmp_path):
    path = tmp_path / "lambda.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            zipfile.ZipInfo("handler.py", (2020, 1, 1, 0, 0, 0)), "def handler(e, c): ...\n"
        )
    return path


@pytest.fixture
def sha(zip_path):
    return vc.zip_sha256_b64(zip_path)


@pytest.fixture
def stubbed():
    """A real botocore Lambda client that can only answer from the stub queue."""
    client = botocore.session.get_session().create_client(
        "lambda",
        region_name="us-east-1",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
    )
    with Stubber(client) as stubber:
        yield client, stubber
        stubber.assert_no_pending_responses()


def _conf(name, sha, **extra):
    return {
        "FunctionName": name,
        "CodeSha256": sha,
        "LastModified": "2026-01-01T00:00:00.000+0000",
        "PackageType": "Zip",
        **extra,
    }


def test_zip_hash_matches_what_terraform_and_lambda_compute(zip_path):
    expected = base64.b64encode(hashlib.sha256(zip_path.read_bytes()).digest()).decode()
    assert vc.zip_sha256_b64(zip_path) == expected
    assert len(base64.b64decode(expected)) == 32


def test_match_and_mismatch(stubbed, sha):
    client, stubber = stubbed
    stubber.add_response("get_function_configuration", _conf("a", sha), {"FunctionName": "a"})
    stubber.add_response("get_function_configuration", _conf("b", OLD_SHA), {"FunctionName": "b"})
    results = vc.verify_functions(client, sha, ["a", "b"])
    assert [(r.function, r.status, r.ok) for r in results] == [
        ("a", vc.MATCH, True),
        ("b", vc.MISMATCH, False),
    ]
    assert results[1].live_sha256 == OLD_SHA


def test_missing_function_and_api_error_fail_without_stopping_the_run(stubbed, sha):
    client, stubber = stubbed
    stubber.add_client_error(
        "get_function_configuration", "ResourceNotFoundException", "Function not found: gone"
    )
    stubber.add_client_error("get_function_configuration", "AccessDeniedException", "not allowed")
    stubber.add_response("get_function_configuration", _conf("c", sha), {"FunctionName": "c"})
    results = vc.verify_functions(client, sha, ["gone", "locked", "c"])
    assert [r.status for r in results] == [vc.NOT_FOUND, vc.ERROR, vc.MATCH]
    assert "AccessDeniedException" in results[1].detail


def test_image_function_is_not_reported_as_a_match(stubbed, sha):
    client, stubber = stubbed
    stubber.add_response(
        "get_function_configuration",
        _conf("img", sha, PackageType="Image"),
        {"FunctionName": "img"},
    )
    assert vc.verify_functions(client, sha, ["img"])[0].status == vc.NOT_ZIP


def test_qualifier_is_passed_through(stubbed, sha):
    client, stubber = stubbed
    stubber.add_response(
        "get_function_configuration",
        _conf("a", OLD_SHA),
        {"FunctionName": "a", "Qualifier": "live"},
    )
    assert vc.verify_functions(client, sha, ["a"], qualifier="live")[0].status == vc.MISMATCH


def test_prefix_listing_follows_pagination(stubbed):
    client, stubber = stubbed
    page1 = {
        "Functions": [{"FunctionName": "shop-orders"}, {"FunctionName": "other"}],
        "NextMarker": "m",
    }
    page2 = {"Functions": [{"FunctionName": "shop-audit"}]}
    stubber.add_response("list_functions", page1, {})
    stubber.add_response("list_functions", page2, {"Marker": "m"})
    assert vc.list_functions_with_prefix(client, "shop-") == ["shop-audit", "shop-orders"]


def test_non_api_errors_propagate(sha):
    class Offline:
        def get_function_configuration(self, **kwargs):
            raise ConnectionError("no network")

    with pytest.raises(ConnectionError):
        vc.verify_functions(Offline(), sha, ["a"])


class FakeLambda:
    """Minimal fake for CLI tests: name -> CodeSha256."""

    def __init__(self, live):
        self.live = live

    def list_functions(self, **kwargs):
        return {"Functions": [{"FunctionName": n} for n in self.live]}

    def get_function_configuration(self, FunctionName, **kwargs):
        if FunctionName not in self.live:
            error = LookupError(FunctionName)
            error.response = {
                "Error": {
                    "Code": "ResourceNotFoundException",
                    "Message": f"Function not found: {FunctionName}",
                }
            }
            raise error
        return _conf(FunctionName, self.live[FunctionName])


def _factory(live, seen=None):
    def factory(region, profile):
        if seen is not None:
            seen.append((region, profile))
        return FakeLambda(live)

    return factory


def test_cli_pass(zip_path, sha, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    seen = []
    code = main(
        [
            "verify-code",
            "--zip",
            str(zip_path),
            "--function",
            "shop-orders-dev",
            "--function",
            "shop-reports-dev",
            "--region",
            "eu-west-1",
            "--profile",
            "deploy",
        ],
        client_factory=_factory({"shop-orders-dev": sha, "shop-reports-dev": sha}, seen),
    )
    out = capsys.readouterr().out
    assert code == 0
    assert seen == [("eu-west-1", "deploy")]
    assert f"expected CodeSha256: {sha}" in out
    assert "ok: 2 function(s) are running the code in the local zip." in out


def test_cli_fails_on_stale_function_found_by_prefix(zip_path, sha, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    live = {"shop-orders-dev": sha, "shop-reports-dev": OLD_SHA, "unrelated": OLD_SHA}
    code = main(
        ["verify-code", "--zip", str(zip_path), "--prefix", "shop-", "--function", "shop-new-dev"],
        client_factory=_factory(live),
    )
    out = capsys.readouterr().out
    assert code == 1
    assert "unrelated" not in out
    assert "MISMATCH" in out and "NOT FOUND" in out
    assert "FAIL: 2 of 3 function(s)" in out


def test_cli_prefix_matching_nothing_is_an_error_not_a_pass(
    zip_path, tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    code = main(
        ["verify-code", "--zip", str(zip_path), "--prefix", "shop-"], client_factory=_factory({})
    )
    assert code == 2
    assert "Nothing was verified" in capsys.readouterr().err


def test_cli_usage_errors_exit_2(zip_path, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    factory = _factory({})
    assert main(["verify-code", "--function", "a"], client_factory=factory) == 2
    assert (
        main(["verify-code", "--zip", "absent.zip", "--function", "a"], client_factory=factory) == 2
    )
    assert main(["verify-code", "--zip", str(zip_path)], client_factory=factory) == 2
    err = capsys.readouterr().err
    assert "needs --zip" in err and "does not exist" in err and "at least one --function" in err


def test_cli_reports_client_failures_as_exit_2(zip_path, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    def broken(region, profile):
        raise RuntimeError("Unable to locate credentials")

    assert (
        main(["verify-code", "--zip", str(zip_path), "--function", "a"], client_factory=broken) == 2
    )
    assert "Unable to locate credentials" in capsys.readouterr().err


def test_cli_takes_zip_and_functions_from_config(zip_path, sha, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "lambda-deploy-checks.toml").write_text(
        '[verify-code]\nzip = "lambda.zip"\nfunctions = ["a"]\nregion = "us-west-2"\n'
    )
    seen = []
    assert main(["verify-code"], client_factory=_factory({"a": sha}, seen)) == 0
    assert seen == [("us-west-2", None)]
