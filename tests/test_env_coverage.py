import textwrap
from pathlib import Path

import pytest

from lambda_deploy_checks import env_coverage as ec
from lambda_deploy_checks.cli import main
from lambda_deploy_checks.config import ConfigError, EnvCoverageConfig, load_config


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body))


def _tf(body: str) -> list[ec.LambdaBlock]:
    return ec.parse_terraform(textwrap.dedent(body), Path("main.tf"))


def _function(name: str, handler: str, variables: str) -> str:
    return (
        f'resource "aws_lambda_function" "{name}" {{\n'
        f'  handler = "{handler}"\n'
        f"  environment {{\n    variables = {variables}\n  }}\n}}\n"
    )


@pytest.fixture
def mini(tmp_path):
    """A one-function project that tests reshape. Returns (config, root)."""
    _write(
        tmp_path,
        {
            "app/config.py": "settings = object()\n",
            "app/handler.py": """\
                from app.config import settings

                def handler(event, context):
                    return settings.queue_url, settings.orders_table
                """,
            "tf/main.tf": _function("fn", "app.handler.handler", '{ QUEUE_URL = "q" }'),
        },
    )
    config = EnvCoverageConfig(source_root=tmp_path, terraform_dir=tmp_path / "tf")
    return config, tmp_path


def _only(report: ec.Report) -> ec.FunctionResult:
    assert len(report.results) == 1
    return report.results[0]


# ---- the fixture project ---------------------------------------------------


def test_fixture_project_reports_the_function_that_misses_a_variable(project):
    config = load_config(None, project).env_coverage
    report = ec.run(config)
    by_name = {r.block.name: r for r in report.results}

    assert report.exit_code == 1
    assert by_name["orders"].status == ec.OK
    assert by_name["orders"].module == "src.orders.handler"
    assert by_name["orders"].checked == 2  # audit_table, orders_table; aws_region is ignored

    reports = by_name["reports"]
    assert reports.status == ec.MISSING
    assert [m.env_var for m in reports.missing] == ["AUDIT_TABLE"]
    read = reports.missing[0].read
    # Reached through a lazy relative import of a shared module, read as
    # config.settings.audit_table.
    assert (read.module, read.path.name, read.line) == ("src.shared.audit", "audit.py", 6)
    assert reports.block.file.name == "reports.tf"  # functions outside main.tf are seen


def test_fixture_project_passes_once_the_variable_is_set(project):
    config = load_config(None, project).env_coverage
    config.terraform_dir = project / "infra_fixed"
    report = ec.run(config)
    assert report.exit_code == 0
    assert [r.status for r in report.results] == [ec.OK, ec.OK]


def test_without_the_ignore_entry_aws_region_is_reported(project):
    config = load_config(None, project).env_coverage
    config.terraform_dir = project / "infra_fixed"
    config.ignore = []
    report = ec.run(config)
    missing = {r.block.name: [m.env_var for m in r.missing] for r in report.results}
    # Only orders imports the module that reads aws_region.
    assert missing == {"orders": ["AWS_REGION"], "reports": []}


def test_attribute_pattern_narrows_the_check(project):
    config = load_config(None, project).env_coverage
    config.attribute_pattern = "_bucket$"
    report = ec.run(config)
    assert report.exit_code == 0
    assert {r.block.name: r.checked for r in report.results} == {"orders": 0, "reports": 1}


def test_cli_on_fixture_project(project, monkeypatch, capsys):
    monkeypatch.chdir(project)
    assert main(["env-coverage"]) == 1
    out = capsys.readouterr().out
    assert (
        "aws_lambda_function.reports  src.reports.handler  2              MISSING AUDIT_TABLE"
        in out
    )
    assert "src/shared/audit.py:6" in out
    assert "FAIL: 1 function(s) read a setting" in out

    assert main(["env-coverage", "--terraform-dir", "infra_fixed"]) == 0
    assert "ok: every checked function" in capsys.readouterr().out

    assert main(["env-coverage", "--ignore", "audit_*"]) == 0
    assert main(["env-coverage", "--skip-function", "reports"]) == 0
    assert main(["env-coverage", "--terraform-dir", "infra_fixed", "--min-functions", "3"]) == 2


def test_cli_flags_alone_without_config(project, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["env-coverage"]) == 2
    assert "needs both source-root and terraform-dir" in capsys.readouterr().err
    args = ["env-coverage", "--source-root", str(project / "backend")]
    assert (
        main([*args, "--terraform-dir", str(project / "infra"), "--attribute-pattern", "_table$"])
        == 1
    )
    assert main([*args, "--terraform-dir", str(tmp_path / "absent")]) == 2
    assert "is not a directory" in capsys.readouterr().err


# ---- guard the guard -------------------------------------------------------


def test_zero_lambda_blocks_is_an_error(mini):
    config, root = mini
    (root / "tf" / "main.tf").write_text('resource "aws_s3_bucket" "b" {}\n')
    report = ec.run(config)
    assert report.exit_code == 2
    assert any("no aws_lambda_function blocks" in e for e in report.errors)


def test_zero_python_modules_is_an_error(mini, tmp_path):
    config, _ = mini
    empty = tmp_path / "empty"
    empty.mkdir()
    config.source_root = empty
    report = ec.run(config)
    assert report.exit_code == 2
    assert any("no Python modules" in e for e in report.errors)


def test_handler_that_maps_to_no_module_is_unchecked_not_passed(mini):
    config, root = mini
    (root / "tf" / "main.tf").write_text(_function("fn", "nope.handler.handler", "{}"))
    result = _only(ec.run(config))
    assert result.status == ec.UNCHECKED
    assert "handler module nope.handler not found" in result.detail
    assert ec.run(config).exit_code == 2


def test_min_functions(mini):
    config, _ = mini
    config.ignore = ["orders_table"]
    assert ec.run(config).exit_code == 0
    config.min_functions = 2
    report = ec.run(config)
    assert report.exit_code == 2
    assert "only 1 function(s) could be checked" in report.errors[0]


def test_skip_functions_must_name_real_blocks(mini):
    config, _ = mini
    config.skip_functions = ["fn"]
    config.min_functions = 0
    report = ec.run(config)
    assert _only(report).status == ec.SKIPPED and report.exit_code == 0
    config.skip_functions = ["fnn"]
    assert any("skip-functions lists 'fnn'" in e for e in ec.run(config).errors)


def test_reachable_module_with_syntax_error_is_unchecked(mini):
    config, root = mini
    (root / "app" / "config.py").write_text("settings = (\n")
    result = _only(ec.run(config))
    assert result.status == ec.UNCHECKED and "failed to parse" in result.detail


def test_bad_patterns_are_config_errors(mini):
    config, _ = mini
    config.handler_pattern = r"^(.+)\.[^.]+$"
    with pytest.raises(ConfigError, match="named group"):
        ec.run(config)
    config.handler_pattern = "("
    with pytest.raises(ConfigError, match="invalid regex"):
        ec.run(config)


# ---- options ---------------------------------------------------------------


def test_missing_variable_then_env_prefix_and_env_map(mini):
    config, root = mini
    assert [m.env_var for m in _only(ec.run(config)).missing] == ["ORDERS_TABLE"]

    config.env_prefix = "APP_"
    (root / "tf" / "main.tf").write_text(
        _function("fn", "app.handler.handler", '{\n APP_QUEUE_URL = "q"\n DDB_ORDERS = "t"\n }')
    )
    assert [m.env_var for m in _only(ec.run(config)).missing] == ["APP_ORDERS_TABLE"]
    config.env_map = {"orders_table": "DDB_ORDERS"}
    assert ec.run(config).exit_code == 0


def test_handler_pattern_and_slash_handlers(mini):
    config, root = mini
    tf = root / "tf" / "main.tf"
    tf.write_text(_function("fn", "app/handler.handler", '{ QUEUE_URL = "q", ORDERS_TABLE = "t" }'))
    assert _only(ec.run(config)).module == "app.handler"

    # Deployed zip is rooted one level down: handler string has no "app." prefix.
    tf.write_text(_function("fn", "handler.handler", '{ QUEUE_URL = "q", ORDERS_TABLE = "t" }'))
    assert _only(ec.run(config)).status == ec.UNCHECKED
    config.source_root = root / "app"
    (root / "app" / "handler.py").write_text(
        "from config import settings\n\ndef handler(e, c):\n    return settings.queue_url\n"
    )
    assert _only(ec.run(config)).status == ec.OK


def test_settings_names_and_factories(mini):
    config, root = mini
    (root / "app" / "handler.py").write_text(
        textwrap.dedent(
            """\
            from app.config import get_settings, CONFIG

            def handler(event, context):
                return get_settings().api_url, CONFIG.orders_table
            """
        )
    )
    assert _only(ec.run(config)).checked == 0  # default name "settings" sees neither
    config.settings_names = ["CONFIG"]
    config.settings_factories = ["get_settings"]
    assert [m.env_var for m in _only(ec.run(config)).missing] == ["API_URL", "ORDERS_TABLE"]


# ---- Python side -----------------------------------------------------------


def _reads(source: str, names=("settings",), factories=()) -> dict[str, int]:
    import ast

    return ec._settings_reads(ast.parse(textwrap.dedent(source)), set(names), set(factories))


def test_settings_read_shapes():
    reads = _reads(
        """\
        from cfg import settings as s
        import cfg

        a = settings.alpha
        b = cfg.settings.beta
        c = getattr(settings, "gamma", None)
        d = s.delta
        e = self.settings.epsilon
        settings.zeta = 1                 # assignment, not a read
        settings.model_dump()             # method call, not a read
        f = settings._private             # private, skipped
        g = getattr(settings, name)       # computed name, invisible
        h = other.alpha2
        i = settings.alpha                # second read keeps the first line
        """
    )
    assert reads == {"alpha": 4, "beta": 5, "gamma": 6, "delta": 7, "epsilon": 8}


def test_import_resolution(tmp_path):
    _write(
        tmp_path,
        {
            "pkg/__init__.py": "from .boot import *\n",
            "pkg/boot.py": "from pkg.cfg import settings\nsettings.from_package_init\n",
            "pkg/cfg.py": "settings = None\n",
            "pkg/a/__init__.py": "",
            "pkg/a/handler.py": """\
                import pkg.util.deep
                from . import sibling
                from .. import cfg
                from ...outside import nothing   # escapes the root: ignored
                import json
                """,
            "pkg/a/sibling.py": "from ..cfg import settings\nsettings.from_sibling\n",
            "pkg/util/__init__.py": "from pkg.cfg import settings\nsettings.from_util_init\n",
            "pkg/util/deep.py": "from pkg.cfg import settings\nsettings.from_deep\n",
            "pkg/unrelated.py": "from pkg.cfg import settings\nsettings.never_imported\n",
            ".venv/lib/thing.py": "settings.in_venv\n",
        },
    )
    index = ec.build_index(tmp_path, ["settings"], [])
    assert ".venv.lib.thing" not in index and "pkg" in index and "pkg.a" in index
    reads, unparsed = ec.reachable_reads("pkg.a.handler", index)
    assert unparsed == []
    assert sorted(reads) == ["from_deep", "from_package_init", "from_sibling", "from_util_init"]


def test_import_cycles_terminate(tmp_path):
    _write(
        tmp_path,
        {
            "a.py": "import b\nfrom c import settings\nsettings.one\n",
            "b.py": "import a\nfrom c import settings\nsettings.two\n",
            "c.py": "settings = None\n",
        },
    )
    reads, _ = ec.reachable_reads("a", ec.build_index(tmp_path, ["settings"], []))
    assert sorted(reads) == ["one", "two"]


# ---- Terraform side --------------------------------------------------------


def test_supported_shape_keys_only():
    (block,) = _tf(
        """\
        resource "aws_lambda_function" "fn" {
          function_name = "${var.project}-fn-${var.environment}"
          handler       = "src.fn.handler.handler"
          tags          = { handler = "not-this", FAKE_KEY = "tag, not env" }

          environment {
            variables = {
              PLAIN        = var.a
              "QUOTED"     = "x"
              WITH_BRACES  = "{not} a } block {"
              INTERPOLATED = "${var.project}-${lookup(var.m, "k", "}")}"
              NESTED       = jsonencode({ INNER_KEY = 1, list = [1, 2] })
              MULTILINE    = join(",", [
                "a",
                "b",
              ])
              # COMMENTED = "out"
              // ALSO_COMMENTED = "out"
              /* BLOCK_COMMENTED = "out" */
              HEREDOC = <<-EOT
                FAKE_IN_HEREDOC = 1
                }
              EOT
              AFTER_HEREDOC = "still parsed"
              ONE = 1, TWO = 2
            }
          }
        }

        resource "aws_sqs_queue" "q" {
          name = "x"
        }
        """
    )
    assert block.problem is None
    assert block.handler == "src.fn.handler.handler"
    assert block.line == 1
    assert block.env_keys == {
        "PLAIN", "QUOTED", "WITH_BRACES", "INTERPOLATED", "NESTED", "MULTILINE",
        "HEREDOC", "AFTER_HEREDOC", "ONE", "TWO",
    }  # fmt: skip


def test_blocks_do_not_leak_into_each_other():
    first, second = _tf(
        _function("a", "m.a.handler", '{ A_ONLY = "1" }')
        + '# resource "aws_lambda_function" "commented_out" {\n'
        + _function("b", "m.b.handler", '{ B_ONLY = "1" }')
    )
    assert (first.name, first.env_keys) == ("a", {"A_ONLY"})
    assert (second.name, second.env_keys) == ("b", {"B_ONLY"})


def test_no_environment_block_means_no_variables():
    (block,) = _tf('resource "aws_lambda_function" "fn" {\n  handler = "m.h"\n}\n')
    assert block.problem is None and block.env_keys == set()


@pytest.mark.parametrize(
    "body, message",
    [
        (
            'handler = "m.h"\n environment {\n variables = merge(local.common, { A = 1 })\n }',
            "not a literal map",
        ),
        ('handler = "m.h"\n environment {\n variables = local.env\n }', "not a literal map"),
        (
            'handler = "m.h"\n dynamic "environment" {\n for_each = [1]\n'
            " content {\n variables = { A = 1 }\n }\n }",
            'dynamic "environment"',
        ),
        (
            'handler = "m.h"\n environment {\n variables = {\n (var.name) = 1\n }\n }',
            "computed key",
        ),
        (
            'handler = "m.h"\n environment {\n variables = {\n "${var.p}_KEY" = 1\n }\n }',
            "computed key",
        ),
        ("handler = var.handler", "handler is an expression"),
        ('handler = "${var.module}.handler"', "interpolated"),
    ],
)
def test_unsupported_shapes_are_flagged_not_guessed(body, message):
    (block,) = _tf(f'resource "aws_lambda_function" "fn" {{\n {body}\n}}\n')
    assert block.problem is not None and message in block.problem


def test_unsupported_shape_fails_the_run_until_skipped(mini):
    config, root = mini
    (root / "tf" / "main.tf").write_text(
        _function("fn", "app.handler.handler", "merge(local.common, {})")
    )
    report = ec.run(config)
    assert _only(report).status == ec.UNCHECKED
    assert report.exit_code == 2
    assert "could not be checked" in ec.render(report, config, root)


def test_image_function_without_handler_is_unchecked(mini):
    config, root = mini
    (root / "tf" / "main.tf").write_text(
        'resource "aws_lambda_function" "img" {\n  package_type = "Image"\n}\n'
    )
    assert "no handler attribute" in _only(ec.run(config)).detail


def test_only_top_level_tf_files_are_read(mini):
    config, root = mini
    _write(root, {"tf/modules/x/main.tf": _function("nested", "nope.h", "{}")})
    assert [r.block.name for r in ec.run(config).results] == ["fn"]
