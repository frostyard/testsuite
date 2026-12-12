# Repository policy

[`repository.json`](repository.json) is the source of truth for structural
repository requirements. `required_paths` lists assets that must exist, while
each `required_globs` entry declares a file pattern and its minimum match count.

Run the policy locally from the repository root:

```bash
python3 policies/check_repository.py
```

The evaluator uses only the Python standard library. It returns zero when the
repository complies, one for policy violations, and two for an invalid policy
document. Pull-request CI and nightly compliance both run the evaluator and its
unit tests.

## mise tool pins

`make lint` and the lint policy gate read the Node and Ruff pins from
[`mise.toml`](../mise.toml) with one shared TOML interpretation,
[`mise_pins.py`](mise_pins.py). The Makefile runs it for the Ruff pin
(`python3 policies/mise_pins.py mise.toml`) and `test_lint_workflow.py` calls
it for the same tool table, so a spelling cannot pass the policy and then
leave the lint target without a pin.

The accepted spelling is any TOML spelling of exactly the `lockfile` setting
and the plain `node` and `ruff` strings: the `[settings]` and `[tools]`
tables, dotted keys (`tools.ruff = "0.16.2"`), quoted keys, literal strings
(`ruff = '0.16.2'`) or inline tables (`tools = { node = "…", ruff = "…" }`). A
tool table or array (`ruff = { version = "0.16.2" }`, `[[tools.ruff]]`), another
tool name, another setting or a pin outside `[tools]` is rejected by both
readers, and `make lint` then stops before it runs Ruff. The `lockfile`
setting must be the TOML boolean `true`: `lockfile = 1` and `lockfile = 1.0`
parse as a number, not a boolean, and are rejected by both readers, as mise
rejects them. The version floor
diagnostic runs before `tomllib` is imported, so Python 3.10 and older gets
that message rather than an `ImportError`.

A pin must also be an exact version (digits and dots, optionally a `-` or `+`
suffix). A value with surrounding whitespace or a line break, a floating alias
such as `latest`, or any shell or make syntax has no pin at either entry
point, and the shared reader rejects it before the value is carried anywhere.
The lint target reads the pin into a shell variable and compares that data;
no recipe expands the decoded value, so file text never becomes shell source
and a trailing line break cannot be stripped into an accepted version by
GNU Make's `$(shell)`.
