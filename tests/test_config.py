import json
from pathlib import Path

import pytest

from lambda_deploy_checks.config import ConfigError, load_config, parse_config


def test_no_config_file_gives_defaults(tmp_path):
    config = load_config(None, tmp_path)
    assert config.source is None
    assert config.env_coverage.settings_names == ["settings"]
    assert config.env_coverage.attribute_pattern == ""
    assert config.plan_guard.allowed_resource_types == []


def test_default_file_is_found_and_paths_resolve_against_it(project):
    config = load_config(None, project)
    assert config.source == project / "lambda-deploy-checks.toml"
    assert config.env_coverage.source_root == project / "backend"
    assert config.env_coverage.terraform_dir == project / "infra"
    assert config.env_coverage.ignore == ["aws_region"]
    assert config.plan_guard.config_allowed_functions == ["shop-orders-*"]


def test_explicit_file_resolves_paths_against_its_own_directory(project, tmp_path):
    config = load_config(project / "lambda-deploy-checks.toml", tmp_path)
    assert config.env_coverage.source_root == project / "backend"


def test_pyproject_table(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname = 'x'\n\n"
        "[tool.lambda-deploy-checks.env-coverage]\n"
        "source-root = 'app'\nterraform_dir = 'tf'\nmin-functions = 3\n\n"
        "[tool.lambda-deploy-checks.env-coverage.env-map]\ndb_url = 'DATABASE_URL'\n"
    )
    config = load_config(None, tmp_path)
    assert config.env_coverage.source_root == tmp_path / "app"
    assert config.env_coverage.terraform_dir == tmp_path / "tf"  # underscores accepted too
    assert config.env_coverage.min_functions == 3
    assert config.env_coverage.env_map == {"db_url": "DATABASE_URL"}


def test_pyproject_without_tool_table_is_ignored(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    assert load_config(None, tmp_path).source is None


def test_json_config(tmp_path):
    path = tmp_path / "checks.json"
    path.write_text(json.dumps({"plan-guard": {"allowed-resource-types": ["aws_s3_object"]}}))
    assert load_config(path, tmp_path).plan_guard.allowed_resource_types == ["aws_s3_object"]


@pytest.mark.parametrize(
    "data, message",
    [
        ({"env-coverage": {"ignroe": ["x"]}}, "unknown key 'ignroe'"),
        ({"plan-gaurd": {}}, "unknown section"),
        ({"env-coverage": {"ignore": "aws_region"}}, "must be a list of strings"),
        ({"env-coverage": {"min-functions": "3"}}, "must be an integer"),
        ({"env-coverage": {"env-map": {"a": 1}}}, "string to string"),
        ({"plan-guard": {"apply-command": ["terraform"]}}, "must be a string"),
        ({"verify-code": "zip"}, "must be a table"),
    ],
)
def test_typos_and_wrong_types_are_errors(data, message):
    with pytest.raises(ConfigError, match=message):
        parse_config(data, Path("."))


def test_unparseable_file_is_a_config_error(tmp_path):
    path = tmp_path / "bad.toml"
    path.write_text("[env-coverage\n")
    with pytest.raises(ConfigError, match="cannot parse"):
        load_config(path, tmp_path)
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(tmp_path / "absent.toml", tmp_path)
