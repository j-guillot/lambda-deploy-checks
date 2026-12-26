# lambda-deploy-checks

Three checks for AWS Lambda projects deployed with Terraform. Each one catches a deploy that reports success while the outcome is wrong.

| Command | Runs | Catches |
| --- | --- | --- |
| `env-coverage` | before deploy, static | A handler reads a setting that Terraform never puts in that function's environment, so it runs on a default. |
| `plan-guard` | between `plan` and `apply` | The plan holds a change the CI deploy role is not allowed to make, so apply would fail with a 403 partway through. |
| `verify-code` | after `apply` | Apply was a no-op for the code, and the functions still run the previous build. |

Exit codes are the same for all three: `0` passed, `1` the check found the failure it exists to catch, `2` the check could not run properly (bad config, nothing discovered, unreadable input, AWS error). Treat `2` as a failure, not a skip.

## Install

Python 3.10 or newer. The package is not published on PyPI. Install from a clone:

```
git clone https://github.com/j-guillot/lambda-deploy-checks.git
cd lambda-deploy-checks
pip install .            # env-coverage and plan-guard, standard library only (plus tomli on Python 3.10)
pip install ".[aws]"     # adds boto3, needed by verify-code
```

## verify-code

### The failure

A common way to ship Lambda code with Terraform is:

```hcl
resource "aws_lambda_function" "orders" {
  filename         = "build/lambda.zip"
  source_code_hash = filebase64sha256("build/lambda.zip")
}
```

Terraform compares that hash to the value in its own state. It does not ask Lambda what is deployed. If state already holds the new hash while Lambda holds the old code (for example after an interrupted apply, a state edit or import, or a code change made outside Terraform), `terraform apply` reports "No changes", which is correct from its point of view. The CI job is green and every function runs old code.

### What the command does

It computes `base64(sha256(zip bytes))` for the local zip, which is the same value `filebase64sha256` produces, and compares it to the `CodeSha256` that Lambda returns from `GetFunctionConfiguration` for each function. Any mismatch, missing function or API error makes it exit non-zero.

```
lambda-deploy-checks verify-code --zip build/lambda.zip --function myapp-orders-prod --function myapp-reports-prod
lambda-deploy-checks verify-code --zip build/lambda.zip --prefix myapp- --region us-east-1 --profile deploy
lambda-deploy-checks verify-code --zip build/lambda.zip --function myapp-orders-prod --qualifier live
```

`--function` is repeatable and accepts a name or ARN. `--prefix` lists every function in the region and keeps the names that start with the prefix. A prefix that matches nothing exits `2`, because zero functions compared is not a pass. `--qualifier` checks a version or alias instead of `$LATEST`.

IAM needed: `lambda:GetFunctionConfiguration` on the functions, plus `lambda:ListFunctions` if you use `--prefix`.

### Sample output

This output comes from `examples/verify_code_stub_demo.py`, which runs the real CLI against a fake in-process Lambda client. It was not captured from an AWS account.

Pass (exit 0):

```
verify-code: local zip build/lambda.zip
  expected CodeSha256: eb+nJqqnFHmdlOKiF+Th6gmWZwo0wUgAsnttxJ7eBws=

FUNCTION          LIVE CodeSha256                               LAST MODIFIED                 RESULT
shop-orders-dev   eb+nJqqnFHmdlOKiF+Th6gmWZwo0wUgAsnttxJ7eBws=  2026-01-01T00:00:00.000+0000  match
shop-reports-dev  eb+nJqqnFHmdlOKiF+Th6gmWZwo0wUgAsnttxJ7eBws=  2026-01-01T00:00:00.000+0000  match

ok: 2 function(s) are running the code in the local zip.
```

Fail (exit 1):

```
verify-code: local zip build/lambda.zip
  expected CodeSha256: eb+nJqqnFHmdlOKiF+Th6gmWZwo0wUgAsnttxJ7eBws=

FUNCTION          LIVE CodeSha256                               LAST MODIFIED                 RESULT
shop-orders-dev   eb+nJqqnFHmdlOKiF+Th6gmWZwo0wUgAsnttxJ7eBws=  2026-01-01T00:00:00.000+0000  match
shop-reports-dev  s2UWjXKS93yUn0FCXYhhJ5pgpYb8Lfw1c9uQ95dM3vc=  2026-01-01T00:00:00.000+0000  MISMATCH

FAIL: 1 of 2 function(s) are not running the code in the local zip.
```

## env-coverage

### The failure

A settings class with defaults:

```python
class Settings:
    audit_table = os.environ.get("AUDIT_TABLE", "audit")
```

A function whose Terraform `environment` block never sets `AUDIT_TABLE` still deploys and still starts. It is wrong only on the code path that uses the default: it addresses a table that does not exist, or the wrong one, or a localhost URL. If the handler catches the error and carries on, the invocation reports success. The gap usually sits in a shared module that one handler imports and another does not, which is why review misses it.

### What the command does

No AWS calls, no Terraform binary, and your code is parsed, never imported.

1. Finds every `resource "aws_lambda_function"` block in the `*.tf` files of `terraform-dir`.
2. Maps each block's `handler = "src.orders.handler.handler"` to a Python module under `source-root` (by default, everything before the last dot).
3. Walks the import graph from that module using `ast`. Relative imports, imports inside functions and package `__init__.py` files are followed.
4. Collects every attribute read from the settings object in the reachable modules.
5. Fails if the matching environment variable (upper-cased attribute name by default) is not a key in that function's `environment { variables = { ... } }` block.

```
lambda-deploy-checks env-coverage --source-root backend --terraform-dir infra
lambda-deploy-checks env-coverage --source-root backend --terraform-dir infra --attribute-pattern '_table$' --ignore aws_region
```

The check also checks itself. It exits `2` if it found zero Lambda blocks, zero Python modules, fewer checked functions than `min-functions`, or a function it could not read. A pattern that matches nothing proves nothing, so none of those count as a pass. Set `min-functions` close to your real function count.

### Sample output

Captured by running the tool in `tests/fixtures/project`, a small fixture with two functions. `reports` reads `audit_table` through a shared module but its Terraform block does not set `AUDIT_TABLE`.

Fail (exit 1), `lambda-deploy-checks env-coverage`:

```
env-coverage: 2 aws_lambda_function block(s) in infra, 9 Python module(s) under backend

FUNCTION                     HANDLER MODULE       SETTINGS READ  RESULT
aws_lambda_function.orders   src.orders.handler   2              ok
aws_lambda_function.reports  src.reports.handler  2              MISSING AUDIT_TABLE

aws_lambda_function.reports (reports.tf:1): environment block does not set
  AUDIT_TABLE  setting 'audit_table' is read at src/shared/audit.py:6

FAIL: 1 function(s) read a setting their environment block does not set.
```

Pass (exit 0), `lambda-deploy-checks env-coverage --terraform-dir infra_fixed`:

```
env-coverage: 2 aws_lambda_function block(s) in infra_fixed, 9 Python module(s) under backend

FUNCTION                     HANDLER MODULE       SETTINGS READ  RESULT
aws_lambda_function.orders   src.orders.handler   2              ok
aws_lambda_function.reports  src.reports.handler  2              ok

ok: every checked function sets every setting its code can reach.
```

## plan-guard

### The failure

A CI deploy role should be narrow: update function code anywhere, change configuration on a short list of functions, manage a few monitoring resource types, and nothing else. Terraform does not know those limits. When a commit also adds an IAM statement, a new function, a schedule, or an environment variable on a function outside the list, `terraform apply` starts, changes some resources, then receives a 403 and stops. The environment is now partly applied and the job is red for a reason that was knowable before apply began.

### What the command does

It reads the JSON form of a saved plan and checks every change that would make a write call:

- a resource whose type is in `allowed-resource-types` passes,
- an `update` to an `aws_lambda_function` that changes only code attributes (`source_code_hash`, `s3_key`, `filename`, `image_uri`, tags and the computed attributes that follow them) passes on every function,
- an `update` that changes any other attribute (`environment`, `timeout`, `memory_size`, `layers`, ...) passes only if the function matches `config-allowed-functions`,
- everything else is blocked, including creating, deleting or replacing a function.

If anything is blocked it exits `1` before apply and prints the `terraform apply -target=...` command for a person with a wider role to run first.

```
terraform plan -out=tfplan
terraform show -json tfplan > tfplan.json
lambda-deploy-checks plan-guard --plan-json tfplan.json
terraform apply tfplan
```

It also reads stdin: `terraform show -json tfplan | lambda-deploy-checks plan-guard`. Empty input, non-JSON input and JSON that is not plan output all exit `2`. In a pipe, use `set -o pipefail` so a failing `terraform show` is not hidden. When `GITHUB_ACTIONS=true` the failure headline is emitted as an `::error::` annotation.

The allowed scope is declared in config. It is a statement of what the role may do that you keep in step with the IAM policy by hand. The tool does not read IAM.

### Sample output

Captured by running the tool in `tests/fixtures/project` against the plan files in `tests/fixtures/plans`. Those files are hand-built in the shape of `terraform show -json` output. They were not produced by Terraform.

Pass (exit 0), `lambda-deploy-checks plan-guard --plan-json ../plans/code_only.json`:

```
plan-guard: ok. 2 planned change(s), all within the deploy role's declared scope.
```

Fail (exit 1), a configuration change on a function that is not listed, `--plan-json ../plans/config_unlisted.json`:

```
plan-guard: BLOCKED. 1 of 2 planned change(s) are outside the deploy role's declared scope. Nothing has been applied.

  aws_lambda_function.reports: configuration change [environment, timeout] on a function (shop-reports-dev) that is not in config-allowed-functions

Apply these with a role that is allowed to, then re-run the deploy:

  AWS_PROFILE=admin terraform apply -target=aws_lambda_function.reports
```

Fail (exit 1), resources outside the role, `--plan-json ../plans/out_of_scope.json`:

```
plan-guard: BLOCKED. 3 of 4 planned change(s) are outside the deploy role's declared scope. Nothing has been applied.

  aws_iam_role_policy.lambda_exec: update of aws_iam_role_policy, not in allowed-resource-types
  aws_lambda_function.exports: create of aws_lambda_function, not in allowed-resource-types
  aws_cloudwatch_event_rule.nightly["exports"]: create of aws_cloudwatch_event_rule, not in allowed-resource-types

Apply these with a role that is allowed to, then re-run the deploy:

  AWS_PROFILE=admin terraform apply -target=aws_iam_role_policy.lambda_exec -target=aws_lambda_function.exports -target='aws_cloudwatch_event_rule.nightly["exports"]'
```

## Configuration reference

Every option can be given as a flag. A config file saves repeating them. Lookup order, first hit wins:

1. `--config FILE` (TOML, or JSON if the name ends in `.json`)
2. `lambda-deploy-checks.toml` in the current directory
3. `[tool.lambda-deploy-checks]` in `pyproject.toml` in the current directory

Relative paths in a config file resolve against that file's directory. Keys may be written with dashes or underscores. Unknown sections, unknown keys and wrong types are errors (exit `2`), so a misspelled `ignore` cannot silently change what a check proves. YAML is not supported. A full sample is in `examples/lambda-deploy-checks.toml`.

### `[verify-code]`

| Key | Flag | Default | Meaning |
| --- | --- | --- | --- |
| `zip` | `--zip` | required | The deployment zip that was built and uploaded. |
| `functions` | `--function` (repeatable, added to config) | `[]` | Function names or ARNs. |
| `prefix` | `--prefix` | none | Also check every function whose name starts with this. |
| `qualifier` | `--qualifier` | `$LATEST` | Version or alias to check. |
| `region` | `--region` | boto3 default chain | AWS region. |
| `profile` | `--profile` | boto3 default chain | AWS named profile. |

### `[env-coverage]`

| Key | Flag | Default | Meaning |
| --- | --- | --- | --- |
| `source-root` | `--source-root` | required | Directory that handler strings are relative to. |
| `terraform-dir` | `--terraform-dir` | required | Directory whose `*.tf` files are read (not recursive). |
| `settings-names` | `--settings-name` (repeatable, replaces config) | `["settings"]` | Names of the settings object. `settings.x`, `anything.settings.x` and `getattr(settings, "x")` count as reads of `x`. |
| `settings-factories` | `--settings-factory` (repeatable, replaces config) | `[]` | Functions that return the settings object, so `get_settings().x` counts. |
| `attribute-pattern` | `--attribute-pattern` | all attributes | Regex (`re.search`). Only matching attributes are checked, for example `_table$`. |
| `handler-pattern` | `--handler-pattern` | `^(?P<module>.+)\.[^.]+$` | Regex applied to the Terraform handler string. The `module` group is the module to start from. Slashes in it are read as dots. |
| `ignore` | `--ignore` (repeatable, added to config) | `[]` | Attribute names or globs that are safe to leave unset, for example `aws_region`, which Lambda sets itself. |
| `skip-functions` | `--skip-function` (repeatable, added to config) | `[]` | Terraform resource names to skip. A name that matches no block is an error. |
| `env-prefix` | `--env-prefix` | `""` | Prefix on every variable: attribute `db_url` with prefix `APP_` expects `APP_DB_URL`. |
| `env-map` | config only | `{}` | Per-attribute variable name, for settings fields with an alias. |
| `min-functions` | `--min-functions` | `1` | Exit `2` if fewer functions than this were checked. |

### `[plan-guard]`

| Key | Flag | Default | Meaning |
| --- | --- | --- | --- |
| `allowed-resource-types` | `--allow-type` (repeatable, added to config) | `[]` | Resource types the role fully manages. |
| `config-allowed-functions` | `--config-allowed-function` (repeatable, added to config) | `[]` | Globs matched against `function_name` and against the resource address. Configuration changes are allowed on these. |
| `extra-code-only-attributes` | config only | `[]` | Extra `aws_lambda_function` attributes to treat as code changes. |
| `apply-command` | `--apply-command` | `terraform apply` | Text printed in front of the `-target` flags. |

With no config at all, `plan-guard` allows code-only function updates and blocks everything else.

## Limits

### verify-code

- It compares one zip to many functions. If functions are built from different zips, run it once per zip.
- The local zip must be the exact file that was uploaded. Rebuilding a zip from the same sources usually changes its bytes (timestamps, file order) and so its hash.
- It does not check layers, environment variables, or any configuration. Only the function's own code package.
- Container image functions are reported as `NOT A ZIP PACKAGE` and fail. Their `CodeSha256` is an image digest and cannot be compared to a zip.
- It checks `$LATEST` unless `--qualifier` is given. If traffic goes through an alias pinned to an older version, check that alias.
- It reads one region per run.

### env-coverage

Terraform is read with a character scanner and regexes, not an HCL parser. The scanner tracks comments, quoted strings with `${...}` interpolation, heredocs and bracket depth. It supports exactly this shape, and reads only the keys:

```hcl
resource "aws_lambda_function" "name" {
  handler = "pkg.module.function"   # a literal string
  environment {
    variables = {                    # a literal map
      KEY   = <any expression>
      "KEY" = <any expression>
    }
  }
}
```

Not supported:

- `variables = merge(...)`, `variables = local.x` or any value that is not a literal `{ ... }` map
- `dynamic "environment"` blocks
- computed map keys such as `(var.name) = ...` or `"${var.prefix}_KEY" = ...`
- a `handler` that is a variable or contains interpolation
- functions created through a module call (for example a community Lambda module), which have no `aws_lambda_function` block in your files and are not seen at all
- `.tf.json` files and `.tf` files in subdirectories
- variables injected outside Terraform (console edits, a wrapper script)

A function in one of the first four shapes is reported as `UNCHECKED` and the run exits `2` until you list it in `skip-functions`. The tool does not guess. Functions it cannot see at all are the reason to set `min-functions`.

On the Python side:

- Reachability is by import, not by call. If a handler imports a module, every settings read in that module counts, even in functions this handler never calls. This over-reports. Use `ignore` for attributes with safe defaults.
- Dynamic imports (`importlib.import_module`, `__import__`) are not followed, so reads behind them are missed.
- The settings object is recognised by name. `cfg = settings; cfg.x`, settings passed as an argument under another name, and `getattr(settings, name)` with a computed name are missed.
- Reads of `os.environ` directly are not checked. Only attributes of the settings object.
- The variable name is assumed to be the upper-cased attribute name, with optional prefix or `env-map` entry. It does not read your settings class to learn aliases.
- It checks that a key is present. It does not check that the value is right or non-empty.

### plan-guard

- The allowed scope is your declaration. If it drifts from the real IAM policy, the guard is wrong in whichever direction the drift went.
- Granularity is resource type, plus per-function for Lambda configuration. It cannot express "this role may manage alarms only under this name prefix".
- Only top-level attributes of `aws_lambda_function` are classified. `layers` counts as configuration, because attaching a new layer version calls `UpdateFunctionConfiguration`. If your role allows that on every function, add `layers` to `extra-code-only-attributes`.
- It checks the plan it is given. Apply that same plan file, not a fresh plan.
- A change it allows can still fail at apply for other reasons (service quotas, API validation, a condition in the IAM policy).

## What is and is not tested

Tested:

- All three commands have unit tests that run offline: `pytest` passes with no network and no AWS credentials.
- `env-coverage` is tested against the fixture project in `tests/fixtures/project` and against small Terraform and Python snippets written inside the tests, including the unsupported shapes listed above.
- `plan-guard` is tested against the plan files in `tests/fixtures/plans` and inline plans. Those are hand-built JSON in the shape of `terraform show -json` output.
- `verify-code` is tested with `botocore.stub.Stubber` on a real botocore Lambda client, and with a fake client for the CLI paths.
- `env-coverage` was also run once, read-only, against the private 22-function project these checks were extracted from, with `--attribute-pattern '_table$'`. It parsed all 22 blocks and resolved every handler. That is one project in one Terraform style.
- The sample output in this README was captured from real runs of the tool against those fixtures and the stub demo.

Not tested:

- `verify-code` in this form has not been run against a live AWS account. The API calls and response fields it relies on are exercised only through stubs.
- `plan-guard` has not been run here against plan JSON produced by a real `terraform` binary, and no Terraform version matrix has been tried.
- `env-coverage` has not been tried on a range of real Terraform codebases. Beyond the one project above, the unsupported shapes are only confirmed to be flagged in unit tests.
- The sample GitHub Actions workflow in `examples/` is a snippet. It has not been executed.
- CI for this repository (`.github/workflows/ci.yml`) runs the tests on GitHub on every push. Tests were also run locally on Python 3.10 and 3.12.

## Development

```
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

## License

MIT. See `LICENSE`.
