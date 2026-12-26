import json

import pytest

from lambda_deploy_checks import plan_guard
from lambda_deploy_checks.cli import main
from lambda_deploy_checks.config import PlanGuardConfig, load_config


@pytest.fixture
def config(project):
    return load_config(None, project).plan_guard


def _plan(plans, name):
    return plan_guard.load_plan((plans / f"{name}.json").read_text())


def _update(before, after, unknown=None, address="aws_lambda_function.f"):
    return {
        "format_version": "1.2",
        "resource_changes": [
            {
                "address": address,
                "mode": "managed",
                "type": "aws_lambda_function",
                "change": {
                    "actions": ["update"],
                    "before": before,
                    "after": after,
                    "after_unknown": unknown or {},
                },
            }
        ],
    }


@pytest.mark.parametrize("name, examined", [("allowed", 3), ("code_only", 2), ("config_listed", 1)])
def test_plans_within_scope_pass(plans, config, name, examined):
    result = plan_guard.check_plan(_plan(plans, name), config)
    assert result.ok
    assert result.examined == examined  # no-op and data reads are not counted


def test_config_change_on_unlisted_function_is_blocked(plans, config):
    result = plan_guard.check_plan(_plan(plans, "config_unlisted"), config)
    assert [b.address for b in result.blocked] == ["aws_lambda_function.reports"]
    reason = result.blocked[0].reason
    assert "[environment, timeout]" in reason  # source_code_hash is not listed: it is code
    assert "shop-reports-dev" in reason


def test_out_of_scope_resources_are_blocked(plans, config):
    result = plan_guard.check_plan(_plan(plans, "out_of_scope"), config)
    assert [b.address for b in result.blocked] == [
        "aws_iam_role_policy.lambda_exec",
        "aws_lambda_function.exports",  # creating a function is not a code deploy
        'aws_cloudwatch_event_rule.nightly["exports"]',
    ]
    text = plan_guard.render(result, config)
    assert "Nothing has been applied" in text
    # The address with quotes must survive a copy-paste into a shell.
    assert """-target='aws_cloudwatch_event_rule.nightly["exports"]'""" in text
    assert "AWS_PROFILE=admin terraform apply -target=aws_iam_role_policy.lambda_exec" in text


def test_with_no_config_only_code_changes_pass(plans):
    empty = PlanGuardConfig()
    assert plan_guard.check_plan(_plan(plans, "code_only"), empty).ok
    assert not plan_guard.check_plan(_plan(plans, "config_listed"), empty).ok
    assert len(plan_guard.check_plan(_plan(plans, "allowed"), empty).blocked) == 3


def test_function_can_be_listed_by_resource_address():
    plan = _update({"function_name": "a", "timeout": 3}, {"function_name": "a", "timeout": 9})
    assert not plan_guard.check_plan(plan, PlanGuardConfig()).ok
    by_address = PlanGuardConfig(config_allowed_functions=["aws_lambda_function.f"])
    assert plan_guard.check_plan(plan, by_address).ok
    by_name = PlanGuardConfig(config_allowed_functions=["a"])
    assert plan_guard.check_plan(plan, by_name).ok


def test_unknown_after_value_counts_as_a_change():
    same = {"function_name": "a", "kms_key_arn": None}
    plan = _update(same, dict(same), unknown={"kms_key_arn": True})
    result = plan_guard.check_plan(plan, PlanGuardConfig())
    assert "[kms_key_arn]" in result.blocked[0].reason


def test_layers_change_is_configuration_not_code():
    # Attaching a new layer version is UpdateFunctionConfiguration.
    plan = _update(
        {"function_name": "a", "layers": ["v1"]}, {"function_name": "a", "layers": ["v2"]}
    )
    assert not plan_guard.check_plan(plan, PlanGuardConfig()).ok
    relaxed = PlanGuardConfig(extra_code_only_attributes=["layers"])
    assert plan_guard.check_plan(plan, relaxed).ok


def test_replacing_a_function_is_blocked_even_if_listed():
    plan = _update({"function_name": "a"}, {"function_name": "b"})
    plan["resource_changes"][0]["change"]["actions"] = ["delete", "create"]
    config = PlanGuardConfig(config_allowed_functions=["*"])
    result = plan_guard.check_plan(plan, config)
    assert "delete/create of aws_lambda_function" in result.blocked[0].reason


@pytest.mark.parametrize(
    "text, message",
    [
        ("", "no input"),
        ("   \n", "no input"),
        ("Error: Failed to load plan", "not JSON"),
        ("[]", "not `terraform show -json`"),
        ('{"resource_changes": []}', "no format_version"),
        ('{"format_version": "1.2", "resource_changes": {}}', "not a list"),
    ],
)
def test_input_that_is_not_a_plan_is_an_error_not_a_pass(text, message):
    with pytest.raises(plan_guard.PlanError, match=message):
        plan_guard.load_plan(text)


def test_plan_with_no_resource_changes_passes():
    result = plan_guard.check_plan(
        plan_guard.load_plan('{"format_version": "1.2"}'), PlanGuardConfig()
    )
    assert result.ok and result.examined == 0


def test_cli_reads_stdin_and_sets_exit_code(plans, project, monkeypatch, capsys):
    monkeypatch.chdir(project)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)

    monkeypatch.setattr("sys.stdin", (plans / "code_only.json").open())
    assert main(["plan-guard"]) == 0
    assert "plan-guard: ok. 2 planned change(s)" in capsys.readouterr().out

    monkeypatch.setattr("sys.stdin", (plans / "out_of_scope.json").open())
    assert main(["plan-guard"]) == 1
    out = capsys.readouterr().out
    assert out.startswith("plan-guard: BLOCKED. 3 of 4")


def test_cli_file_input_flags_and_github_annotation(plans, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)  # no config file here
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    args = ["plan-guard", "--plan-json", str(plans / "config_unlisted.json")]
    assert main(args) == 1
    assert capsys.readouterr().out.startswith("::error::plan-guard: BLOCKED")
    assert main([*args, "--config-allowed-function", "shop-reports-*"]) == 0

    args = ["plan-guard", "--plan-json", str(plans / "allowed.json")]
    assert main(args) == 1
    allow = ["aws_cloudwatch_metric_alarm", "aws_lambda_layer_version", "aws_s3_object"]
    assert main(args + [x for t in allow for x in ("--allow-type", t)]) == 0


def test_cli_bad_input_exits_2(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    bad = tmp_path / "plan.json"
    bad.write_text(json.dumps({"hello": "world"}))
    assert main(["plan-guard", "--plan-json", str(bad)]) == 2
    assert main(["plan-guard", "--plan-json", str(tmp_path / "absent.json")]) == 2
    assert "plan-guard: error:" in capsys.readouterr().err
