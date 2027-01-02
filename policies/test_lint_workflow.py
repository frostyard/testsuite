"""One shared Ruff lint path for the pull request gate and the nightly.
``ci.yml`` -> ``make ci`` in the required ``Repository gate`` job and
``nightly-compliance.yml`` -> ``make lint`` in ``Repository compliance`` must
run the single ``make lint`` target, which holds the one
``ruff check --select E,F`` invocation and takes Ruff from the
``mise.toml``/``mise.lock`` pin.
The guard reads a deliberately small YAML subset: plain or quoted mapping
keys, block mappings, block scalars and step lists. It validates workflow,
job and step own-level keys, rejects defaults, explicit, tagged and anchored
keys, custom shells and working directories, and allows only the known
checkout, pinned mise and prerequisite commands before the gate. It also
binds every supported Ruff platform to the exact official URL, API asset and
sha256 digest.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from unittest import mock
try:  # `unittest discover -s policies` imports this file from the policies dir.
    import mise_pins
except ModuleNotFoundError:  # `python3 -m unittest policies.test_lint_workflow`.
    from policies import mise_pins
ROOT = Path(__file__).resolve().parents[1]
MAKEFILE = "Makefile"
CI = ".github/workflows/ci.yml"
NIGHTLY = ".github/workflows/nightly-compliance.yml"
MISE_TOML = "mise.toml"
MISE_LOCK = "mise.lock"
PIN_READER = "policies/mise_pins.py"
FILES = (MAKEFILE, CI, NIGHTLY, MISE_TOML, MISE_LOCK)
SHARED_TARGET = "lint"
RUFF_COMMAND = "ruff check --select E,F"
RUFF_VERSION = "0.17.7"
NODE_VERSION = "24.24.0"
RUFF_BACKEND = "aqua:astral-sh/ruff"
REQUIRED_JOB = "Repository gate"
COMPLIANCE_JOB = "Repository compliance"
RUFF_INVOCATION = re.compile(r"^@?ruff\s+")
CI_PREFIX = re.compile(r"^make\s+ci(?:\s|$)")
NIGHTLY_PREFIX = re.compile(r"^make\s+lint(?:\s|$)")
CHECKOUT_USES = re.compile(r"^actions/checkout@[0-9a-fA-F]{40}$")
MISE_USES = re.compile(r"^jdx/mise-action@[0-9a-fA-F]{40}$")
CHECKOUT_WITH = {"persist-credentials", "fetch-depth"}
MISE_WITH = {"install", "install_args", "cache"}
CI_PRIOR_RUNS = (
    "sudo apt-get update -qq\n"
    "sudo apt-get install -y -qq --no-install-recommends python3-behave python3-pytest",
)
NIGHTLY_PRIOR_RUNS = (
    "python3 -m unittest discover -s policies -p 'test_*.py'",
    "python3 policies/check_repository.py",
)
CONTEXT_MARKERS = ("GITHUB_ENV", "GITHUB_PATH", "GITHUB_OUTPUT", "BASH_ENV")
BASE_ENV = re.compile(
    r"^\$\{\{\s*github\.event\.pull_request\.base\.sha\s*\|\|\s*''\s*\}\}$"
)
BLOCKS = ("|", ">", "|-", ">-", "|+", ">+")
# name: (release file, sha256, GitHub API asset id). Digests were checked with
# sha256sum against the 7 files downloaded from the Ruff 0.17.7 release.
RUFF_RELEASE = "https://github.com/astral-sh/ruff/releases/download/0.17.7"
RUFF_API = "https://api.github.com/repos/astral-sh/ruff/releases/assets/"
_ARTIFACTS = """
linux-x64 ruff-x86_64-unknown-linux-gnu.tar.gz
1dedddb9cf7cf14b1e15192a5b8fc916a0fcab9517ada3a1a861f9cbcdd3a3cf 861230388
linux-arm64 ruff-aarch64-unknown-linux-gnu.tar.gz
e89128ab7eee13d3d641b40098146ad7d4171f70bbb11a358838dc019a9dede3 861229926
linux-x64-musl ruff-x86_64-unknown-linux-musl.tar.gz
f1be1196d663ca7cb4809fdb9fa1739987e6b4bde5a34b3b699d489199cdc212 861230413
linux-arm64-musl ruff-aarch64-unknown-linux-musl.tar.gz
884bfa9e9b31a667ae92354a9ed8726db026202dd7e4acc8796c705c288793e9 861229948
macos-x64 ruff-x86_64-apple-darwin.tar.gz
bc02f80afc48d0ff3d07c1eab066901f5119283eda815a315ac0c6cfbfb604a3 861230254
macos-arm64 ruff-aarch64-apple-darwin.tar.gz
85eeaf4bebec0a151e030f923096612a2a4eb6b55c676a8842f407ad2fac5ccf 861229879
windows-x64 ruff-x86_64-pc-windows-msvc.zip
e19951c2aaa3df1a94259d2f56e02e3e7eeffa4d275c094b559d1adf9dd0d7a1 861230293
""".split()
RUFF_ARTIFACTS = {
    _ARTIFACTS[i]: (_ARTIFACTS[i + 1], _ARTIFACTS[i + 2], _ARTIFACTS[i + 3])
    for i in range(0, len(_ARTIFACTS), 4)
}
RUNNER_PLATFORMS = ("linux-x64", "linux-arm64", "macos-x64", "macos-arm64", "windows-x64")
def read(relative_path: str) -> str:
    return (ROOT / relative_path).read_text(encoding="utf-8")
def make_dependencies(text: str, target: str) -> list[str]:
    for line in text.splitlines():
        stripped = line.split("#", 1)[0].rstrip()
        match = re.match(rf"^{re.escape(target)}\s*:\s*(.*)$", stripped)
        if match:
            return match.group(1).split()
    raise AssertionError(f"Makefile is missing the {target} target")
def make_recipe(text: str, target: str) -> list[str]:
    lines = text.splitlines()
    header = None
    for index, line in enumerate(lines):
        if re.match(rf"^{re.escape(target)}\s*:", line.split("#", 1)[0]):
            header = index
            break
    if header is None:
        raise AssertionError(f"Makefile is missing the {target} target")
    recipe = []
    for line in lines[header + 1:]:
        if not line.startswith("\t"):
            break
        recipe.append(line[1:].rstrip())
    return recipe
def ruff_invocations(text: str) -> list[str]:
    commands = []
    for line in text.splitlines():
        command = line.strip().lstrip("@")
        if RUFF_INVOCATION.match(command):
            commands.append(command)
    return commands
def lint_command(makefile: str) -> str:
    recipe = make_recipe(makefile, SHARED_TARGET)
    commands = [line.strip().lstrip("@") for line in recipe if RUFF_INVOCATION.match(line.strip())]
    if len(commands) != 1:
        raise AssertionError(
            f"the {SHARED_TARGET} recipe must hold exactly 1 ruff invocation, found {len(commands)}"
        )
    if commands[0] != RUFF_COMMAND:
        raise AssertionError(
            f"the {SHARED_TARGET} target must run exactly {RUFF_COMMAND!r}, found {commands[0]!r}"
        )
    return commands[0]
def assert_single_definition(makefile: str) -> None:
    commands = ruff_invocations(makefile)
    if len(commands) != 1:
        raise AssertionError(
            "Makefile must define the Ruff check once, in the shared "
            f"{SHARED_TARGET} target; found {len(commands)} invocations: {commands}"
        )
def indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))
def unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value
def strip_comment(value: str) -> str:
    quote = ""
    for index, character in enumerate(value):
        if quote:
            if character == quote:
                quote = ""
        elif character in "\"'":
            quote = character
        elif character == "#" and (index == 0 or value[index - 1].isspace()):
            return value[:index].rstrip()
    return value.rstrip()
def block_after(lines: list[str], index: int, base_indent: int) -> str:
    block = []
    for later in lines[index + 1:]:
        if not later.strip():
            block.append("")
            continue
        if indent_of(later) <= base_indent:
            break
        block.append(strip_comment(later.strip()))
    return "\n".join(block).strip()
KEY = re.compile(r'^(?P<quote>["\']?)(?P<key>[A-Za-z0-9_.-]+)(?P=quote)\s*:\s*(?P<value>.*)$')
def mapping(line: str):
    """Return (logical indent, actual indent, key, value) for a plain or quoted key."""
    actual = indent_of(line)
    body = line.strip()
    prefix = re.match(r"^-\s+", body)
    logical = actual
    if prefix:
        body = body[prefix.end():]
        logical += prefix.end()
    if body.startswith("?"):
        return None
    match = KEY.match(body)
    if match is None:
        return None
    return logical, actual, match.group("key"), strip_comment(match.group("value")).strip()
def scalar_key(lines: list[str], key: str, indent: int) -> str | None:
    for index, line in enumerate(lines):
        item = mapping(line)
        if item is None or item[0] != indent or item[2] != key:
            continue
        if item[3] in BLOCKS:
            return block_after(lines, index, item[0])
        return unquote(item[3])
    return None
def assert_mapping_keys(lines: list[str], indent: int, source: str) -> None:
    """Reject ambiguous, tagged, anchored or repeated keys at one mapping level."""
    seen = set()
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        actual = indent_of(line)
        if actual != indent and not (actual == indent - 2 and line.strip().startswith("-")):
            continue
        item = mapping(line)
        if item is None:
            raise AssertionError(f"{source} has an unsupported or ambiguous key: {line.strip()!r}")
        if item[2] in seen:
            raise AssertionError(f"{source} repeats the key {item[2]!r}")
        seen.add(item[2])

def own_keys(lines: list[str], indent: int) -> list[tuple[str, str]]:
    """Return the keys and values at one mapping level, in source order."""
    return [
        (item[2], item[3])
        for line in lines
        if (item := mapping(line)) is not None and item[0] == indent
    ]

def assert_no_defaults(lines: list[str], indent: int, source: str) -> None:
    if any(key == "defaults" for key, _ in own_keys(lines, indent)):
        raise AssertionError(f"{source} must not define defaults")

def assert_no_project_env(mise_toml: str) -> None:
    if re.search(r"(?m)^\s*[\"']?env[\"']?\s*=", mise_toml):
        raise AssertionError("mise.toml must not export project env into the gate")
    for header in re.findall(r"(?m)^\s*\[\[?([^\]]+)\]\]?\s*(?:#.*)?$", mise_toml):
        name = header.strip().strip("\"'")
        if name == "env" or name.startswith("env."):
            raise AssertionError("mise.toml must not export project env into the gate")
@dataclass(frozen=True)
class Step:
    index: int
    text: str
    key_indent: int
    @property
    def uses(self) -> str | None:
        return scalar_key(self.text.splitlines(), "uses", self.key_indent)
    @property
    def run(self) -> str:
        return scalar_key(self.text.splitlines(), "run", self.key_indent) or ""
    def keys(self) -> list[tuple[str, str]]:
        return own_keys(self.text.splitlines(), self.key_indent)
    def value(self, key: str, indent: int | None = None) -> str | None:
        target = self.key_indent if indent is None else indent
        return scalar_key(self.text.splitlines(), key, target)
@dataclass
class Job:
    key: str
    text: str
    key_indent: int
    steps: list[Step] = field(default_factory=list)
    def header(self, key: str) -> str | None:
        return scalar_key(self.text.splitlines(), key, self.key_indent)
    @property
    def name(self) -> str | None:
        return self.header("name")
    def needs(self) -> list[str]:
        for index, line in enumerate(self.text.splitlines()):
            item = mapping(line)
            if item is None or item[0] != self.key_indent or item[2] != "needs":
                continue
            if item[3]:
                if not (item[3].startswith("[") and item[3].endswith("]")):
                    return item[3].split()
                return [unquote(name.strip()) for name in item[3][1:-1].split(",") if name.strip()]
            names = []
            for later in self.text.splitlines()[index + 1:]:
                if not later.strip():
                    continue
                if indent_of(later) <= self.key_indent:
                    break
                entry = re.match(r"^-\s*(\S+)\s*$", later.strip())
                if entry:
                    names.append(unquote(entry.group(1)))
            return names
        return []
def build_step(index: int, lines: list[str]) -> Step:
    item = mapping(lines[0])
    actual = indent_of(lines[0])
    return Step(index, "\n".join(lines), item[0] if item is not None else actual + 2)
def build_job(key: str, lines: list[str]) -> Job:
    job_indent = indent_of(lines[0])
    nested = [item[0] for line in lines[1:] if (item := mapping(line)) is not None]
    key_indent = min(nested) if nested else job_indent + 2
    steps: list[Step] = []
    start = next(
        (
            index
            for index, line in enumerate(lines)
            if (item := mapping(line)) is not None
            and item[0] == key_indent
            and item[2] == "steps"
        ),
        None,
    )
    if start is not None:
        steps_actual = indent_of(lines[start])
        step_actual = None
        current: list[str] | None = None
        for line in lines[start + 1:]:
            if not line.strip():
                if current is not None:
                    current.append(line)
                continue
            actual = indent_of(line)
            if actual <= steps_actual:
                break
            if step_actual is None:
                step_actual = actual
            if actual == step_actual and line.strip().startswith("-"):
                if current is not None:
                    steps.append(build_step(len(steps), current))
                current = [line]
            elif current is not None:
                current.append(line)
        if current is not None:
            steps.append(build_step(len(steps), current))
    return Job(key, "\n".join(lines), key_indent, steps)
def parse_workflow(text: str) -> list[Job]:
    lines = text.splitlines()
    jobs_index = next(
        (
            index
            for index, line in enumerate(lines)
            if (item := mapping(line)) is not None and item[0] == 0 and item[2] == "jobs"
        ),
        None,
    )
    if jobs_index is None:
        raise AssertionError("workflow has no jobs mapping")
    body = lines[jobs_index + 1:]
    job_indent = min(
        (item[0] for line in body if (item := mapping(line)) is not None and item[0] > 0),
        default=None,
    )
    if job_indent is None:
        raise AssertionError("workflow has no jobs")
    blocks: list[tuple[str, list[str]]] = []
    current: list[str] | None = None
    key = None
    for line in body:
        if line.strip() and indent_of(line) == 0:
            break
        item = mapping(line)
        if item is not None and item[0] == job_indent:
            if current is not None and key is not None:
                blocks.append((key, current))
            key = item[2]
            current = [line]
        elif current is not None:
            current.append(line)
    if current is not None and key is not None:
        blocks.append((key, current))
    return [build_job(name, block) for name, block in blocks]
def is_true(value: str | None) -> bool:
    if value is None:
        return False
    normalized = re.sub(r"^\$\{\{\s*|\s*\}\}$", "", value.strip().lower())
    return normalized in {"true", "yes", "on", "1"}
def is_false(value: str | None) -> bool:
    if value is None:
        return False
    normalized = re.sub(r"^\$\{\{\s*|\s*\}\}$", "", value.strip().lower())
    return normalized in {"false", "no", "off", "0", "''", '""'}
def named_job(workflow: str, name: str, source: str) -> Job:
    jobs = [job for job in parse_workflow(workflow) if job.name == name]
    if len(jobs) != 1:
        raise AssertionError(f"{source} must keep exactly 1 job named {name!r}, found {len(jobs)}")
    return jobs[0]
def accepted_ci_run(run: str) -> bool:
    lines = [line.strip() for line in run.splitlines() if line.strip()]
    if len(lines) != 1:
        return False
    tokens = lines[0].split()
    if tokens[:2] != ["make", "ci"]:
        return False
    seen = set()
    for token in tokens[2:]:
        if "=" not in token:
            return False
        name, value = token.split("=", 1)
        if name in seen:
            return False
        seen.add(name)
        if name == "PYTHON" and value == "/usr/bin/python3":
            continue
        if name == "BASE" and value == '"$BASE"':
            continue
        return False
    return "BASE" in seen
def accepted_nightly_run(run: str) -> bool:
    return [line.strip() for line in run.splitlines() if line.strip()] == ["make lint"]
def gate_steps(job: Job, prefix: re.Pattern) -> list[Step]:
    return [
        step
        for step in job.steps
        if any(prefix.match(line.strip()) for line in step.run.splitlines() if line.strip())
    ]
def assert_gate(step: Step, accepted, command: str, source: str) -> None:
    assert_mapping_keys(step.text.splitlines(), step.key_indent, source)
    condition = step.value("if")
    if condition is not None and not is_true(condition):
        raise AssertionError(f"{source} must not skip the `{command}` step; found {condition!r}")
    tolerated = step.value("continue-on-error")
    if tolerated is not None and not is_false(tolerated):
        raise AssertionError(f"{source} must not tolerate failure on the `{command}` step")
    shell = step.value("shell")
    if shell is not None and unquote(shell) != "bash":
        raise AssertionError(f"{source} must not use a custom shell for `{command}`")
    if step.value("working-directory") is not None:
        raise AssertionError(f"{source} must not change the `{command}` working directory")
    if not accepted(step.run):
        raise AssertionError(
            f"{source} must run `{command}` as one accepted command; found {step.run!r}"
        )
def env_mapping(lines: list[str], parent_indent: int, source: str) -> dict[str, str]:
    """Read one strict plain block env mapping; reject flow or quoted entries."""
    for index, line in enumerate(lines):
        item = mapping(line)
        if item is None or item[0] != parent_indent or item[2] != "env":
            continue
        if item[3]:
            raise AssertionError(f"{source} must use a plain block env mapping")
        result: dict[str, str] = {}
        child = None
        for later in lines[index + 1:]:
            if not later.strip() or later.lstrip().startswith("#"):
                continue
            actual = indent_of(later)
            if actual <= parent_indent:
                break
            if child is None:
                child = actual
            if actual != child:
                raise AssertionError(f"{source} env has an unsupported nested entry")
            entry = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.+)$", later.strip())
            if entry is None:
                raise AssertionError(f"{source} env has a quoted, flow or unparsed entry")
            result[entry.group(1)] = entry.group(2).strip()
        return result
    return {}
def assert_env_scope(job: Job, step: Step, source: str, nightly: bool) -> None:
    if env_mapping(job.text.splitlines(), job.key_indent, source):
        raise AssertionError(f"{source} must not define env on the {job.name} job")
    env = env_mapping(step.text.splitlines(), step.key_indent, source)
    if nightly:
        if env:
            raise AssertionError(f"{source} must not set env on the `make lint` step")
        return
    if set(env) != {"BASE"} or BASE_ENV.fullmatch(env["BASE"]) is None:
        raise AssertionError(
            f"{source} must set only BASE from the pull request base SHA on the `make ci` step"
        )
def assert_no_env_writes(job: Job, gate_index: int, source: str) -> None:
    for step in job.steps[:gate_index]:
        if "GITHUB_ENV" in step.run:
            raise AssertionError(f"{source} must not let an earlier step write to GITHUB_ENV")
def assert_job_cannot_skip(job: Job, source: str) -> None:
    condition = job.header("if")
    if condition is not None and not is_true(condition):
        raise AssertionError(f"the {job.name} job in {source} must not be skipped")
    tolerated = job.header("continue-on-error")
    if tolerated is not None and not is_false(tolerated):
        raise AssertionError(f"the {job.name} job in {source} must not tolerate failure")
    if job.needs():
        raise AssertionError(
            f"the {job.name} job in {source} must not depend on other jobs through needs"
        )
def assert_job_shell(job: Job, source: str) -> None:
    shell = job.header("shell")
    if shell is not None and unquote(shell) != "bash":
        raise AssertionError(f"{source} must not set a custom shell on the {job.name} job")
    if job.header("working-directory") is not None:
        raise AssertionError(f"{source} must not set a working directory on the {job.name} job")
def action_inputs(step: Step, source: str) -> dict[str, str]:
    """Read a plain block with mapping; reject flow or block forms."""
    assert_mapping_keys(step.text.splitlines(), step.key_indent, source)
    keys = step.keys()
    unknown = {name for name, _ in keys} - {"name", "uses", "with"}
    if unknown:
        raise AssertionError(
            f"{source} must not set {sorted(unknown)} on an action before the gate"
        )
    with_values = [value for name, value in keys if name == "with"]
    if not with_values:
        return {}
    if with_values[0]:
        raise AssertionError(f"{source} must use a plain block with mapping")
    child = step.key_indent + 2
    assert_mapping_keys(step.text.splitlines(), child, source)
    return dict(own_keys(step.text.splitlines(), child))

def assert_prior_action(step: Step, source: str, allowed: set[str]) -> dict[str, str]:
    inputs = action_inputs(step, source)
    unknown = set(inputs) - allowed
    if unknown:
        raise AssertionError(
            f"{source} has an unexpected action input before the gate: {sorted(unknown)}"
        )
    return inputs

def assert_pre_gate_steps(
    job: Job, gate_index: int, source: str, expected_runs: tuple[str, ...]
) -> None:
    """Allow only the known checkout, pinned mise and legitimate run commands."""
    for step in job.steps[:gate_index]:
        assert_mapping_keys(step.text.splitlines(), step.key_indent, source)
        names = [name for name, _ in step.keys()]
        if len(names) != len(set(names)):
            raise AssertionError(f"{source} repeats a key on a step before the gate")
        if "env" in names:
            raise AssertionError(f"{source} must not set env on a step before the gate")
        if "shell" in names or "working-directory" in names:
            raise AssertionError(
                f"{source} must not set shell or working-directory before the gate"
            )
        if "uses" in names:
            if "run" in names:
                raise AssertionError(f"{source} must not combine run and uses before the gate")
            uses = step.uses or ""
            if CHECKOUT_USES.fullmatch(uses):
                inputs = assert_prior_action(step, source, CHECKOUT_WITH)
                if unquote(inputs.get("persist-credentials", "")) != "false":
                    raise AssertionError(f"{source} checkout must not persist credentials")
                if "fetch-depth" in inputs and unquote(inputs["fetch-depth"]) != "0":
                    raise AssertionError(f"{source} checkout must fetch the full history only")
            elif MISE_USES.fullmatch(uses):
                inputs = assert_prior_action(step, source, MISE_WITH)
                if unquote(inputs.get("install", "")) != "true":
                    raise AssertionError(f"{source} mise-action must install the pinned tools")
                args = unquote(inputs.get("install_args", "")).split()
                if "ruff" not in args or set(args) - {"node", "ruff"}:
                    raise AssertionError(f"{source} mise-action must install only node and ruff")
                if "cache" in inputs and unquote(inputs["cache"]) != "true":
                    raise AssertionError(f"{source} mise-action cache must be true")
            else:
                raise AssertionError(f"{source} has an unexpected action before the gate: {uses!r}")
        elif "run" in names:
            unknown = set(names) - {"name", "run"}
            if unknown:
                raise AssertionError(
                    f"{source} has an unexpected field before the gate: {sorted(unknown)}"
                )
            run = step.run
            if any(marker in run for marker in CONTEXT_MARKERS):
                raise AssertionError(f"{source} must not modify the gate execution context")
            if run not in expected_runs:
                raise AssertionError(f"{source} has an unexpected command before the gate: {run!r}")
        else:
            raise AssertionError(f"{source} has an unsupported step before the gate")

def assertion_mise_step(job: Job, source: str, command: str) -> int:
    steps = [step for step in job.steps if (step.uses or "").startswith("jdx/mise-action")]
    if len(steps) != 1:
        raise AssertionError(f"{source} must provision the pinned tools before `{command}` once")
    step = steps[0]
    uses = step.uses or ""
    if re.fullmatch(r"jdx/mise-action@[0-9a-fA-F]{40}", uses) is None:
        raise AssertionError(f"{source} must pin mise-action to a 40-hex SHA")
    with_indent = step.key_indent + 2
    if step.value("install", with_indent) != "true":
        raise AssertionError(f"{source} mise-action must install the pinned tools")
    args = step.value("install_args", with_indent)
    if args is None or "ruff" not in args.split():
        raise AssertionError(f"{source} mise-action must install ruff from mise.toml")
    return step.index
def assertion_no_direct_ruff(workflow: str, source: str) -> None:
    if "astral-sh/ruff-action" in workflow:
        raise AssertionError(f"{source} must not use ruff-action")
    for job in parse_workflow(workflow):
        for step in job.steps:
            for line in step.run.splitlines():
                if RUFF_INVOCATION.match(line.strip().lstrip("- ").strip()):
                    raise AssertionError(
                        f"{source} must run Ruff through make, found {line.strip()!r}"
                    )
def assert_ruff_pin_source(makefile: str) -> None:
    """The Make pin lookup must be the shared TOML reader, not a line rule."""
    match = re.search(r"(?m)^RUFF_PIN\s*:?=(.*)$", makefile)
    if match is None or "mise.toml" not in match.group(1):
        raise AssertionError("Makefile must read the Ruff version gate from the mise.toml pin")
    if PIN_READER not in match.group(1):
        raise AssertionError(
            f"Makefile must read the Ruff pin through the shared TOML "
            f"interpretation in {PIN_READER}"
        )
def assert_supported_python() -> None:
    """The retained floor diagnostic, which must run before tomllib is imported."""
    try:
        mise_pins.assert_supported_python()
    except mise_pins.PinError as error:
        raise AssertionError(str(error)) from error
def assert_mise_toml(mise_toml: str) -> str:
    """Allow only the documented pin file: the lockfile setting and plain tools.

    ``policies/mise_pins.py`` owns the documented spelling and ``make lint``
    runs it too; this guard adds the pinned versions this repository requires.
    """
    assert_supported_python()
    try:
        pins = mise_pins.tool_pins(mise_toml)
    except mise_pins.PinError as error:
        raise AssertionError(str(error)) from error
    if pins != {"node": NODE_VERSION, "ruff": RUFF_VERSION}:
        raise AssertionError(
            f"mise.toml must pin only plain node {NODE_VERSION} and ruff {RUFF_VERSION}"
        )
    return pins["ruff"]
def ruff_lock_body(mise_lock: str) -> str:
    entries = re.findall(r"(?ms)^\[\[tools\.ruff\]\](.*?)(?=^\[\[|\Z)", mise_lock)
    if len(entries) != 1:
        raise AssertionError(f"mise.lock must carry exactly 1 ruff entry, found {len(entries)}")
    return entries[0]
def assert_mise_pin(mise_toml: str, mise_lock: str) -> str:
    version = assert_mise_toml(mise_toml)
    body = ruff_lock_body(mise_lock)
    if re.search(rf'(?m)^version = "{re.escape(RUFF_VERSION)}"$', body) is None:
        raise AssertionError(f"mise.lock must lock ruff {RUFF_VERSION}")
    backends = re.findall(r'(?m)^backend = "([^"]+)"$', body)
    if backends != [RUFF_BACKEND]:
        raise AssertionError(f"mise.lock must use the {RUFF_BACKEND} backend, found {backends}")
    sections = {
        platform: section
        for platform, section in re.findall(
            r'(?ms)^\[tools\.ruff\."platforms\.([^"]+)"\]\s*\n(.*?)(?=^\[|\Z)', body
        )
    }
    for platform in RUNNER_PLATFORMS:
        if platform not in sections:
            raise AssertionError(f"mise.lock must carry the exact ruff {platform} entry")
    unknown = sorted(set(sections) - set(RUFF_ARTIFACTS))
    if unknown:
        raise AssertionError(f"mise.lock has unpinned ruff platforms: {unknown}")
    for platform, section in sections.items():
        artifact, digest, asset = RUFF_ARTIFACTS[platform]
        checksum = re.search(r'(?m)^checksum = "([^"]+)"$', section)
        if checksum is None or checksum.group(1) != f"sha256:{digest}":
            raise AssertionError(f"mise.lock must carry the locked sha256 checksum for {platform}")
        url = re.search(r'(?m)^url = "([^"]+)"$', section)
        if url is None or url.group(1) != f"{RUFF_RELEASE}/{artifact}":
            raise AssertionError(f"mise.lock must use the exact official URL for {platform}")
        api = re.search(r'(?m)^url_api = "([^"]+)"$', section)
        if api is None or api.group(1) != f"{RUFF_API}{asset}":
            raise AssertionError(f"mise.lock must use the official asset locator for {platform}")
    return version
def evaluate(files: dict[str, str]) -> dict[str, object]:
    makefile, ci, nightly = files[MAKEFILE], files[CI], files[NIGHTLY]
    command = lint_command(makefile)
    assert_single_definition(makefile)
    assert_ruff_pin_source(makefile)
    if SHARED_TARGET not in make_dependencies(makefile, "ci"):
        raise AssertionError(f"the Makefile ci target must depend on {SHARED_TARGET}")
    assert_no_project_env(files[MISE_TOML])
    for workflow, source in ((ci, CI), (nightly, NIGHTLY)):
        assert_mapping_keys(workflow.splitlines(), 0, source)
        assert_no_defaults(workflow.splitlines(), 0, source)
        if env_mapping(workflow.splitlines(), 0, source):
            raise AssertionError(f"{source} must not define workflow env")
        for job in parse_workflow(workflow):
            assert_mapping_keys(job.text.splitlines(), job.key_indent, source)
            assert_no_defaults(job.text.splitlines(), job.key_indent, source)
    ci_job = named_job(ci, REQUIRED_JOB, CI)
    nightly_job = named_job(nightly, COMPLIANCE_JOB, NIGHTLY)
    for job, source in ((ci_job, CI), (nightly_job, NIGHTLY)):
        assert_job_cannot_skip(job, source)
        assert_job_shell(job, source)
        assertion_no_direct_ruff(ci if source == CI else nightly, source)
        if env_mapping(job.text.splitlines(), job.key_indent, source):
            raise AssertionError(f"{source} must not define env on the {job.name} job")
    ci_steps = gate_steps(ci_job, CI_PREFIX)
    nightly_steps = gate_steps(nightly_job, NIGHTLY_PREFIX)
    if len(ci_steps) != 1:
        raise AssertionError(f"{CI} must run `make ci` exactly once in the {REQUIRED_JOB} job")
    if len(nightly_steps) != 1:
        raise AssertionError(f"{NIGHTLY} must run the shared `make lint` target exactly once")
    ci_step, nightly_step = ci_steps[0], nightly_steps[0]
    assert_gate(ci_step, accepted_ci_run, "make ci", CI)
    assert_gate(nightly_step, accepted_nightly_run, "make lint", NIGHTLY)
    assert_env_scope(ci_job, ci_step, CI, nightly=False)
    assert_env_scope(nightly_job, nightly_step, NIGHTLY, nightly=True)
    assert_no_env_writes(ci_job, ci_step.index, CI)
    assert_no_env_writes(nightly_job, nightly_step.index, NIGHTLY)
    mise_ci = assertion_mise_step(ci_job, CI, "make ci")
    mise_nightly = assertion_mise_step(nightly_job, NIGHTLY, "make lint")
    if mise_ci > ci_step.index:
        raise AssertionError(f"{CI} must install the pinned tools before `make ci`")
    if mise_nightly > nightly_step.index:
        raise AssertionError(f"{NIGHTLY} must install the pinned tools before `make lint`")
    assert_pre_gate_steps(ci_job, ci_step.index, CI, CI_PRIOR_RUNS)
    assert_pre_gate_steps(nightly_job, nightly_step.index, NIGHTLY, NIGHTLY_PRIOR_RUNS)
    return {
        "command": command,
        "version": assert_mise_pin(files[MISE_TOML], files[MISE_LOCK]),
        "ci_job": ci_job.name,
        "nightly_job": nightly_job.name,
    }
class LintWorkflowTests(unittest.TestCase):
    CI_RUN = '      - run: make ci PYTHON=/usr/bin/python3 BASE="$BASE"'
    NIGHTLY_RUN = "        run: make lint"
    GOOD = 'make ci PYTHON=/usr/bin/python3 BASE="$BASE"'
    def files(self) -> dict[str, str]:
        return {name: read(name) for name in FILES}
    def pinned_ci_mise_step(self, ci: str) -> Step:
        matches = [
            step for job in parse_workflow(ci) for step in job.steps
            if MISE_USES.fullmatch(step.uses or "")
        ]
        self.assertEqual(len(matches), 1, "expected exactly one pinned mise step in CI")
        return matches[0]
    def reject(self, files: dict[str, str], pattern: str) -> None:
        with self.assertRaisesRegex(AssertionError, pattern):
            evaluate(files)
    def set_ci(self, files: dict[str, str], run: str, block: bool = False) -> None:
        if block:
            replacement = "      - run: |\n          make ci PYTHON=/usr/bin/python3 BASE=\"$BASE\""
        else:
            replacement = f"      - run: {run}"
        files[CI] = files[CI].replace(self.CI_RUN, replacement, 1)
    def test_repository_contract_holds(self) -> None:
        contract = evaluate(self.files())
        self.assertEqual((contract["command"], contract["version"]), (RUFF_COMMAND, RUFF_VERSION))
    def test_gate_invocation_grammar(self) -> None:
        for run in (
            self.GOOD,
            'make ci BASE="$BASE" PYTHON=/usr/bin/python3',
            'make ci BASE="$BASE"',
            f"{self.GOOD}  # gate",
        ):
            with self.subTest(accepted=run):
                files = self.files()
                self.set_ci(files, run)
                evaluate(files)
        for suffix in (
            "-n",
            "-i",
            "-t",
            "-f other.mk",
            "SHELL=/bin/false",
            "MAKELEVEL=0",
            "EXTRA=1",
            "&",
            "|| echo ok",
            "|| /bin/true",
            "; true",
        ):
            with self.subTest(rejected=suffix):
                files = self.files()
                self.set_ci(files, f"{self.GOOD} {suffix}")
                self.reject(files, "must run `make ci`")
        for run in (
            self.GOOD.replace("/usr/bin/python3", "/usr/bin/python"),
            'make ci BASE="$BASE" -n',
            "make verify",
        ):
            with self.subTest(rejected=run):
                files = self.files()
                self.set_ci(files, run)
                self.reject(files, "must run `make ci`")
        files = self.files()
        self.set_ci(files, "", block=True)
        evaluate(files)
        files = self.files()
        files[CI] = files[CI].replace(
            self.CI_RUN,
            "      - run: |\n          set +e\n          " + self.GOOD + "\n          exit 0",
            1,
        )
        self.reject(files, "must run `make ci`")
    def test_unknown_assignment_rule(self) -> None:
        self.assertFalse(accepted_ci_run(f"{self.GOOD} EXTRA=1"))
    def test_nightly_invocation_grammar(self) -> None:
        for run in ("make lint", "make lint  # nightly"):
            with self.subTest(accepted=run):
                files = self.files()
                files[NIGHTLY] = files[NIGHTLY].replace(self.NIGHTLY_RUN, f"        run: {run}")
                evaluate(files)
        for run in ("make lint -n", "make -n lint", "make lint &", "make lint || true"):
            with self.subTest(rejected=run):
                files = self.files()
                files[NIGHTLY] = files[NIGHTLY].replace(self.NIGHTLY_RUN, f"        run: {run}")
                self.reject(files, "must run.*`make lint`")
    def test_conditions_cannot_hide_in_quotes_or_after_steps(self) -> None:
        cases = (
            ("      - run: make ci", '      - "if": false\n        run: make ci', "must not skip", CI),  # noqa: E501
            ("    name: Repository gate", '    "if": false\n    name: Repository gate', "must not be skipped", CI),  # noqa: E501
            ("    name: Repository gate", '    "continue-on-error": true\n    name: Repository gate', "must not tolerate", CI),  # noqa: E501
            ("    name: Repository gate", '    "needs": [prepare]\n    name: Repository gate', "must not depend", CI),  # noqa: E501
            ("      - run: make ci", "      - run: make ci\n        shell: true {0}", "must not", CI),  # noqa: E501
            ("      - run: make ci", "      - run: make ci\n        working-directory: x", "must not", CI),  # noqa: E501
            (
                "      - name: Lint Python\n        run: make lint",
                "      - name: Lint Python\n        ? if\n        : false\n        run: make lint",
                "unsupported",
                NIGHTLY,
            ),
        )
        for old, new, pattern, path in cases:
            with self.subTest(pattern=pattern, path=path):
                files = self.files()
                files[path] = files[path].replace(old, new, 1)
                self.reject(files, pattern)
        for key in ("    if: false\n", "    continue-on-error: true\n", "    needs: [x]\n"):
            with self.subTest(key=key.strip()):
                files = self.files()
                files[CI] = files[CI] + key
                self.reject(files, "Repository gate")
    def test_own_level_keys_fail_closed(self) -> None:
        for path, old, new in (
            (CI, "name: CI", '"name": CI'),
            (CI, "    name: Repository gate", '    "name": Repository gate'),
            (NIGHTLY, "name: Nightly compliance", '"name": Nightly compliance'),
            (NIGHTLY, "    name: Repository compliance", '    "name": Repository compliance'),
        ):
            files = self.files()
            files[path] = files[path].replace(old, new, 1)
            evaluate(files)
        files = self.files()
        files[CI] = files[CI].replace(
            self.CI_RUN, '      - "run": make ci PYTHON=/usr/bin/python3 BASE="$BASE"', 1
        )
        evaluate(files)
        files = self.files()
        mise = self.pinned_ci_mise_step(files[CI])
        uses = mise.uses
        assert uses is not None
        files[CI] = files[CI].replace(mise.text, mise.text.replace(uses, f'"{uses}"', 1), 1)
        evaluate(files)
        cases = (
            (CI, "name: CI", "? name\n: CI", "ambiguous"),
            (CI, "    name: Repository gate", "    !!str name: Repository gate", "ambiguous"),
            (
                NIGHTLY,
                "    name: Repository compliance",
                "    &job name: Repository compliance",
                "ambiguous",
            ),
            (NIGHTLY, "name: Nightly compliance", "!!map\nname: Nightly compliance", "ambiguous"),
        )
        for path, old, new, pattern in cases:
            files = self.files()
            files[path] = files[path].replace(old, new, 1)
            self.reject(files, pattern)

    def test_step_run_stays_at_the_step_indent(self) -> None:
        for command in ('make ci PYTHON=/usr/bin/python3 BASE="$BASE"', "make lint"):
            nested = (
                "      - name: gate\n"
                "        env:\n"
                "          VALUE: |\n"
                "            run: make ci\n"
                f"        run: {command}\n"
            )
            self.assertEqual(Step(0, nested, 8).run, command)
        only_run = build_step(0, ["      - run: |", "          run: make ci"])
        self.assertEqual(only_run.key_indent, 8)
        self.assertEqual(only_run.run, "run: make ci")
        files = self.files()
        files[NIGHTLY] = files[NIGHTLY].replace(
            self.NIGHTLY_RUN, "        run: |\n          make lint", 1
        )
        evaluate(files)
        files = self.files()
        files[CI] = files[CI].replace(
            self.CI_RUN,
            '      - run: |\n          run: make ci PYTHON=/usr/bin/python3 BASE="$BASE"',
            1,
        )
        self.reject(files, "must run `make ci`")

    def test_workflow_and_job_defaults_are_rejected(self) -> None:
        cases = (
            (
                CI,
                "jobs:\n",
                "defaults:\n  run:\n    shell: bash\njobs:\n",
                "must not define defaults",
            ),
            (
                NIGHTLY,
                "jobs:\n",
                '"defaults": {run: {shell: zsh}}\njobs:\n',
                "must not define defaults",
            ),
            (
                CI,
                "    name: Repository gate\n",
                "    name: Repository gate\n    defaults:\n      run:\n        shell: bash\n",
                "must not define defaults",
            ),
            (
                NIGHTLY,
                "    name: Repository compliance\n",
                '    name: Repository compliance\n    "defaults": {run: {working-directory: x}}\n',
                "must not define defaults",
            ),
        )
        for path, old, new, pattern in cases:
            files = self.files()
            files[path] = files[path].replace(old, new, 1)
            self.reject(files, pattern)

    def test_gate_shell_forms_are_rejected(self) -> None:
        cases = (
            ("        shell: zsh\n", "must not use a custom shell"),
            ('        "shell": zsh\n', "must not use a custom shell"),
            ("        shell: {zsh: true}\n", "must not use a custom shell"),
            ("        shell: |\n          zsh\n", "must not use a custom shell"),
            ("        working-directory: sub\n", "must not change"),
            ('        "working-directory": sub\n', "must not change"),
            ("        working-directory: {path: sub}\n", "must not change"),
        )
        for suffix, pattern in cases:
            files = self.files()
            files[CI] = files[CI].replace(self.CI_RUN, self.CI_RUN + "\n" + suffix, 1)
            self.reject(files, pattern)
        files = self.files()
        files[NIGHTLY] = files[NIGHTLY].replace(
            self.NIGHTLY_RUN, self.NIGHTLY_RUN + '\n        "shell": zsh', 1
        )
        self.reject(files, "must not use a custom shell")
        files = self.files()
        files[NIGHTLY] = files[NIGHTLY].replace(
            self.NIGHTLY_RUN, self.NIGHTLY_RUN + "\n        shell: |\n          zsh", 1
        )
        self.reject(files, "must not use a custom shell")
        files = self.files()
        files[NIGHTLY] = files[NIGHTLY].replace(
            "    name: Repository compliance\n",
            "    name: Repository compliance\n    working-directory: sub\n",
            1,
        )
        self.reject(files, "must not set a working directory")
        for suffix, pattern in (
            ("    shell: zsh\n", "must not set a custom shell"),
            ("    working-directory: sub\n", "must not set a working directory"),
        ):
            files = self.files()
            files[CI] = files[CI].replace(
                "    name: Repository gate\n", "    name: Repository gate\n" + suffix, 1
            )
            self.reject(files, pattern)

    def test_step_cannot_tolerate_failure(self) -> None:
        for path, anchor in ((CI, self.CI_RUN), (NIGHTLY, self.NIGHTLY_RUN)):
            files = self.files()
            files[path] = files[path].replace(
                anchor, anchor + "\n        continue-on-error: true", 1
            )
            self.reject(files, "must not tolerate")

    def test_provisioning_in_the_wrong_job_is_rejected(self) -> None:
        files = self.files()
        mise = self.pinned_ci_mise_step(files[CI]).text + "\n"
        files[CI] = files[CI].replace(mise, "", 1)
        files[CI] += "\n  prepare:\n    runs-on: ubuntu-latest\n    steps:\n" + mise
        self.reject(files, "must provision")

    def test_prior_context_is_restricted(self) -> None:
        cases = (
            ("mise-env", "          cache: true\n", "          cache: true\n        env:\n          MISE_X: 1\n", "must not set env"),  # noqa: E501
            ("mise-tool", "          install_args: node ruff\n", "          install_args: node ruff evil\n", "only node and ruff"),  # noqa: E501
            ("mise-input", "          install_args: node ruff\n", "          install_args: node ruff\n          tool_versions: latest\n", "unexpected action input"),  # noqa: E501
            ("checkout-input", "          persist-credentials: false\n", "          persist-credentials: false\n          ref: main\n", "unexpected action input"),  # noqa: E501
            ("checkout-persist", "          persist-credentials: false\n", "          persist-credentials: true\n", "must not persist credentials"),  # noqa: E501
            ("prior-action", "      - uses: actions/checkout@", "      - uses: actions/cache@0123456789abcdef0123456789abcdef01234567\n      - uses: actions/checkout@", "unexpected action"),  # noqa: E501
            ("prior-command", "      - uses: actions/checkout@", "      - run: echo hi\n      - uses: actions/checkout@", "unexpected command"),  # noqa: E501
            ("prior-shell", "      - name: Install test dependencies\n        run: |\n", "      - name: Install test dependencies\n        shell: bash\n        run: |\n", "must not set shell"),  # noqa: E501
            ("prior-path", "      - uses: actions/checkout@", '      - run: echo x >> "$GITHUB_PATH"\n      - uses: actions/checkout@', "must not modify"),  # noqa: E501
        )
        for name, old, new, pattern in cases:
            with self.subTest(case=name):
                files = self.files()
                files[CI] = files[CI].replace(old, new, 1)
                self.reject(files, pattern)
        files = self.files()
        files[MISE_TOML] += '\n[env]\nMAKEFLAGS = "-n"\n'
        self.reject(files, "must not export project env")
        files = self.files()
        files[MISE_TOML] = files[MISE_TOML].replace(
            "[settings]\n", 'env = { MAKEFLAGS = "-n" }\n[settings]\n', 1
        )
        self.reject(files, "must not export project env")
        files = self.files()
        files[NIGHTLY] = files[NIGHTLY].replace(
            "      - name: Lint Python\n",
            "      - uses: actions/cache@0123456789abcdef0123456789abcdef01234567\n"
            "      - name: Lint Python\n",
            1,
        )
        self.reject(files, "unexpected action")

    def test_env_is_a_narrow_allowlist(self) -> None:
        base = "          BASE: ${{ github.event.pull_request.base.sha || '' }}"
        cases = (
            ("workflow", "env:\n  FOO: bar\n\n", "must not define workflow env"),
            ("job", None, "must not define env on the"),
            ("nightly", None, "must not set env on the `make lint` step"),
            ("extra", "          EXTRA: 1\n", "must set only BASE"),
            ("quoted", '          "MAKEFLAGS": -n\n', "quoted, flow or unparsed"),
            ("bash-env", "          BASH_ENV: /tmp/x\n", "must set only BASE"),
            ("bash-func", "          BASH_FUNC_make%%: x\n", "quoted, flow or unparsed"),
        )
        for name, block, pattern in cases:
            with self.subTest(case=name):
                files = self.files()
                if name == "workflow":
                    files[CI] = files[CI].replace("jobs:\n", block + "jobs:\n", 1)
                elif name == "job":
                    files[CI] = files[CI].replace(
                        "    name: Repository gate\n",
                        "    name: Repository gate\n    env:\n      MAKEFLAGS: -n\n",
                        1,
                    )
                elif name == "nightly":
                    files[NIGHTLY] = files[NIGHTLY].replace(
                        self.NIGHTLY_RUN, self.NIGHTLY_RUN + "\n        env:\n          MAKEFLAGS: -n", 1  # noqa: E501
                    )
                else:
                    files[CI] = files[CI].replace(base, block + base, 1)
                self.reject(files, pattern)
        existing = (
            "        env:\n"
            "          BASE: ${{ github.event.pull_request.base.sha || '' }}"
        )
        for flow in (
            "        env: {BASE: ${{ github.event.pull_request.base.sha || '' }}}",
            "        env: {MAKEFLAGS: -n}",
        ):
            with self.subTest(flow=flow):
                files = self.files()
                files[CI] = files[CI].replace(existing, flow, 1)
                self.reject(files, "plain block env")
    def test_prior_github_env_write_is_rejected(self) -> None:
        poison = '      - name: Poison\n        run: echo x >> "$GITHUB_ENV"\n'
        files = self.files()
        files[CI] = files[CI].replace(self.CI_RUN, poison + self.CI_RUN, 1)
        self.reject(files, "GITHUB_ENV")
        files = self.files()
        lint = "      - name: Lint Python\n"
        files[NIGHTLY] = files[NIGHTLY].replace(lint, poison + lint, 1)
        self.reject(files, "GITHUB_ENV")
    def test_step_value_stays_at_the_step_indent(self) -> None:
        nested = (
            "      - run: make lint\n"
            "        env:\n"
            "          VALUE: |\n"
            "            if: false\n"
            "            shell: false\n"
            "            continue-on-error: true\n"
            "        if: true\n"
            "        shell: bash\n"
        )
        step = Step(0, nested, 8)
        self.assertEqual(step.value("if"), "true")
        self.assertEqual(step.value("shell"), "bash")
        self.assertIsNone(step.value("continue-on-error"))
        block = "      - run: |\n          if: false\n        if: true\n"
        self.assertEqual(Step(0, block, 8).value("if"), "true")
    def test_mise_toml_rejects_execution_context(self) -> None:
        files = self.files()
        files[MISE_TOML] += '\n[hooks]\npostinstall = "echo no"\n'
        self.reject(files, "only settings and tools")
        files = self.files()
        files[MISE_TOML] = files[MISE_TOML].replace(
            'ruff = "0.17.7"',
            'ruff = { version = "0.17.7", postinstall = "echo no" }',
            1,
        )
        self.reject(files, "plain node")
        files = self.files()
        files[MISE_TOML] = files[MISE_TOML].replace(
            'node = "24.24.0"',
            'node = { version = "24.24.0", postinstall = "echo no" }',
            1,
        )
        self.reject(files, "plain node")
        files = self.files()
        files[MISE_TOML] = files[MISE_TOML].replace(
            "lockfile = true\n", "lockfile = true\nenv_file = \".env\"\n", 1
        )
        self.reject(files, "enable the lockfile")
        files = self.files()
        files[MISE_TOML] = (
            "settings.lockfile = true\n"
            "tools.node = \"24.24.0\"\n"
            "tools.ruff = \"0.17.7\"\n"
        )
        evaluate(files)

    PIN_SPELLINGS = {
        "stock-table": None,
        "dotted-keys": (
            "settings.lockfile = true\n"
            'tools.node = "24.24.0"\n'
            'tools.ruff = "0.17.7"\n'
        ),
        "quoted-keys": (
            "[settings]\n"
            "lockfile = true\n"
            "\n"
            "[tools]\n"
            "'node' = '24.24.0'\n"
            '"ruff" = "0.17.7"\n'
        ),
        "inline-tables": (
            "settings = { lockfile = true }\n"
            'tools = { node = "24.24.0", ruff = "0.17.7" }\n'
        ),
    }

    def test_pin_spellings_agree_at_both_entry_points(self) -> None:
        """make lint and the policy accept the same documented TOML spellings."""
        for spelling, mise_toml in self.PIN_SPELLINGS.items():
            with self.subTest(spelling=spelling):
                files = self.files()
                if mise_toml is not None:
                    files[MISE_TOML] = mise_toml
                self.assertEqual(evaluate(files)["version"], RUFF_VERSION)
                completed, calls = self.run_make_lint("exact", mise_toml=mise_toml)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(calls, ["--version", "check --select E,F"])

    REJECTED_PIN_FORMS = (
        (
            "ruff-tool-table",
            '[settings]\nlockfile = true\n\n[tools]\nnode = "24.24.0"\n'
            'ruff = { version = "0.17.7" }\n',
            "plain node",
            [],
            "FAIL: mise.toml must pin only plain node and ruff strings",
        ),
        (
            "node-tool-table",
            '[settings]\nlockfile = true\n\n[tools]\nnode = { version = "24.24.0" }\n'
            'ruff = "0.17.7"\n',
            "plain node",
            [],
            "found node as a table",
        ),
        (
            "ruff-array-of-tables",
            '[settings]\nlockfile = true\n\n[tools]\nnode = "24.24.0"\n\n'
            '[[tools.ruff]]\nversion = "0.17.7"\n',
            "plain node",
            [],
            "found ruff as an array",
        ),
        (
            "ruff-array",
            '[settings]\nlockfile = true\n\n[tools]\nnode = "24.24.0"\n'
            'ruff = ["0.17.7"]\n',
            "plain node",
            [],
            "found ruff as an array",
        ),
        (
            "extra-tool",
            '[settings]\nlockfile = true\n\n[tools]\nnode = "24.24.0"\n'
            'ruff = "0.17.7"\npython = "3.12"\n',
            "the tools table holds",
            [],
            "the tools table holds ['node', 'python', 'ruff']",
        ),
        (
            "settings-integer-lockfile",
            '[settings]\nlockfile = 1\n\n[tools]\nnode = "24.24.0"\nruff = "0.17.7"\n',
            "enable the lockfile",
            [],
            "FAIL: mise.toml must enable the lockfile",
        ),
        (
            "settings-float-lockfile",
            '[settings]\nlockfile = 1.0\n\n[tools]\nnode = "24.24.0"\nruff = "0.17.7"\n',
            "enable the lockfile",
            [],
            "FAIL: mise.toml must enable the lockfile",
        ),
        (
            "pin-outside-tools",
            'settings.lockfile = true\nruff = "0.17.7"\ntools.node = "24.24.0"\n',
            "only settings and tools",
            [],
            "FAIL: mise.toml must define only settings and tools",
        ),
        (
            "wrong-version",
            '[settings]\nlockfile = true\n\n[tools]\nnode = "24.24.0"\nruff = "0.0.0"\n',
            "plain node 24.24.0 and ruff 0.17.7",
            ["--version", "--version"],
            "requires Ruff 0.0.0",
        ),
        (
            "ruff-trailing-lf",
            '[settings]\nlockfile = true\n\n[tools]\nnode = "24.24.0"\nruff = "0.17.7\\n"\n',
            "must pin an exact version",
            [],
            "must pin an exact version",
        ),
        (
            "node-trailing-lf",
            '[settings]\nlockfile = true\n\n[tools]\nnode = "24.24.0\\n"\nruff = "0.17.7"\n',
            "must pin an exact version",
            [],
            "must pin an exact version",
        ),
    )

    def test_unsupported_pin_forms_are_rejected_at_both_entry_points(self) -> None:
        """A form the policy rejects is fail-closed in make lint too."""
        for name, mise_toml, pattern, calls, message in self.REJECTED_PIN_FORMS:
            with self.subTest(form=name):
                files = self.files()
                files[MISE_TOML] = mise_toml
                self.reject(files, pattern)
                completed, invoked = self.run_make_lint("exact", mise_toml=mise_toml)
                output = completed.stdout + completed.stderr
                self.assertNotEqual(completed.returncode, 0, output)
                self.assertIn(message, output)
                self.assertEqual(invoked, calls)
                self.assertNotIn("check --select E,F", output)

    def test_reader_requires_boolean_lockfile(self) -> None:
        """lockfile must be the TOML boolean true, never 1 or 1.0."""
        tools = '[tools]\nnode = "24.24.0"\nruff = "0.17.7"\n'
        for value, described in (("1", "int 1"), ("1.0", "float 1.0")):
            with self.subTest(value=value):
                with self.assertRaises(mise_pins.PinError) as caught:
                    mise_pins.tool_pins(f"[settings]\nlockfile = {value}\n\n" + tools)
                message = str(caught.exception)
                self.assertIn("boolean true", message)
                self.assertIn(described, message)
        self.assertEqual(
            mise_pins.tool_pins("[settings]\nlockfile = true\n\n" + tools),
            {"node": "24.24.0", "ruff": "0.17.7"},
        )

    def test_reader_rejects_inexact_versions(self) -> None:
        """A pin that is not an exact version is no pin at either entry point."""
        cases = (
            ('ruff = "0.17.7\\n"', "trailing line break"),
            ('ruff = " 0.17.7"', "leading space"),
            ('ruff = "0.17.7 "', "trailing space"),
            ('ruff = "0.17.7\\t"', "tab"),
            ('ruff = "latest"', "floating alias"),
            ('ruff = "0.17.7\\"; : \\""', "shell syntax"),
            ('ruff = "$(touch pwned)"', "make function"),
        )
        for line, description in cases:
            with self.subTest(case=description):
                text = f'[settings]\nlockfile = true\n\n[tools]\nnode = "24.24.0"\n{line}\n'
                with self.assertRaisesRegex(mise_pins.PinError, "exact version"):
                    mise_pins.tool_pins(text)
        for value in ("0.17.7", "24.24.0", "0.17.7-rc1", "0.17.7+build.1"):
            with self.subTest(accepted=value):
                text = '[settings]\nlockfile = true\n\n[tools]\nnode = "24.24.0"\n'
                pins = mise_pins.tool_pins(text + f'ruff = "{value}"\n')
                self.assertEqual(pins["ruff"], value)

    def test_pin_text_is_never_shell_source(self) -> None:
        """Decoded TOML text cannot reach the shell as source in make lint."""
        payload = 'ruff = "0.17.7\\"; echo pwned >> \\"$RUFF_MARKER\\"; : \\""\n'
        mise_toml = '[settings]\nlockfile = true\n\n[tools]\nnode = "24.24.0"\n' + payload
        files = self.files()
        files[MISE_TOML] = mise_toml
        self.reject(files, "must pin an exact version")
        completed, calls = self.run_make_lint("exact", mise_toml=mise_toml)
        output = completed.stdout + completed.stderr
        self.assertNotEqual(completed.returncode, 0, output)
        self.assertIn("must pin an exact version", output)
        self.assertEqual(calls, [], "make lint must stop before it runs Ruff")

    def test_floor_diagnostic_runs_before_tomllib(self) -> None:
        """An unsupported interpreter gets the floor message, not an ImportError."""
        with mock.patch.object(mise_pins.sys, "version_info", (3, 10, 0, "final", 0)):
            with mock.patch.dict(sys.modules, {"tomllib": None}):
                with self.assertRaises(mise_pins.PinError) as caught:
                    mise_pins.tool_pins(read(MISE_TOML))
        self.assertEqual(str(caught.exception), mise_pins.FLOOR_DIAGNOSTIC)

    def test_ruff_pin_is_bound_per_platform(self) -> None:
        replacements = (
            ("1dedddb9cf7cf14b1e15192a5b8fc916a0fcab9517ada3a1a861f9cbcdd3a3cf", "f" * 64, "checksum for linux-x64"),  # noqa: E501
            ("https://github.com/astral-sh/ruff", "https://example.com/ruff", "official URL"),
            (RUFF_BACKEND, "aqua:example/ruff", "backend"),
            ("lockfile = true", "lockfile = false", "enable the lockfile"),
        )
        for old, new, pattern in replacements:
            with self.subTest(pattern=pattern):
                files = self.files()
                path = MISE_TOML if "lockfile" in old else MISE_LOCK
                files[path] = files[path].replace(old, new)
                self.reject(files, pattern)
        linux = "1dedddb9cf7cf14b1e15192a5b8fc916a0fcab9517ada3a1a861f9cbcdd3a3cf"
        macos = "85eeaf4bebec0a151e030f923096612a2a4eb6b55c676a8842f407ad2fac5ccf"
        files = self.files()
        files[MISE_LOCK] = files[MISE_LOCK].replace(linux, "SWAP").replace(macos, linux).replace(
            "SWAP", macos
        )
        self.reject(files, "checksum for")
        files = self.files()
        files[MISE_LOCK] = re.sub(
            r'(?ms)^\[tools\.ruff\."platforms\.linux-x64"\].*?(?=^\[|\Z)', "", files[MISE_LOCK]
        )
        self.reject(files, "linux-x64")
        files = self.files()
        files[MISE_LOCK] += '\n[[tools.ruff]]\nversion = "0.17.7"\n'
        self.reject(files, "exactly 1 ruff entry")
    def test_shared_and_make_guards(self) -> None:
        for path, old, new, pattern in (
            (MAKEFILE, "\truff check --select E,F", "\truff check --select E", "must run exactly"),
            (MAKEFILE, "ci: verify lint", "ci: verify", "must depend on"),
            (MAKEFILE, None, "\nother-lint:\n\truff check --select E,F\n", "define the Ruff check once"),  # noqa: E501
            (MAKEFILE, "policies/mise_pins.py mise.toml", "sed -n 's/^ruff.*//p' mise.toml", "must read the Ruff pin through"),  # noqa: E501
            (CI, "      - uses: actions/checkout@", "      - run: ruff check --select E,F\n      - uses: actions/checkout@", "must run Ruff"),  # noqa: E501
        ):
            files = self.files()
            files[path] = files[path] + new if old is None else files[path].replace(old, new, 1)
            self.reject(files, pattern)
    def test_required_job_and_placement(self) -> None:
        files = self.files()
        files[CI] = files[CI].replace("name: Repository gate", "name: Gate")
        self.reject(files, "must keep exactly 1 job named")
        files = self.files()
        files[NIGHTLY] = files[NIGHTLY].replace(self.NIGHTLY_RUN, "        run: make verify")
        self.reject(files, "must run the shared `make lint`")
        files = self.files()
        files[NIGHTLY] = files[NIGHTLY].replace(
            "      - name: Lint Python\n        run: make lint\n", ""
        )
        files[NIGHTLY] = files[NIGHTLY].replace(
            "      - name: Initialize CodeQL\n",
            "      - name: Lint Python\n        run: make lint\n      - name: Initialize CodeQL\n",
            1,
        )
        self.reject(files, "exactly once")
    RUFF_SCRIPT = r"""#!/bin/sh
printf '%s\n' "$*" >> "$RUFF_MARKER"
case "$1:${RUFF_MODE}" in
  --version:old) echo "ruff 0.0.0" ;;
  --version:stderr) echo "ruff 0.17.7" >&2 ;;
  --version:*) echo "ruff 0.17.7" ;;
  check:fail) echo "E501 Line too long" >&2; exit 1 ;;
esac
exit 0
"""
    def run_make_lint(self, mode: str, extra: tuple[str, ...] = (), mise_toml: str | None = None):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in (MAKEFILE, MISE_TOML):
                shutil.copy(ROOT / name, root / name)
            if mise_toml is not None:
                (root / MISE_TOML).write_text(mise_toml, encoding="utf-8")
            # The Makefile reads the pin through this shared reader.
            (root / "policies").mkdir()
            shutil.copy(ROOT / PIN_READER, root / PIN_READER)
            (root / "bin").mkdir()
            ruff = root / "bin" / "ruff"
            ruff.write_text(self.RUFF_SCRIPT, encoding="utf-8")
            ruff.chmod(0o755)
            marker = root / "invocations"
            denied = {"GNUMAKEFLAGS", "MAKEFLAGS", "MAKELEVEL", "MAKEOVERRIDES", "MFLAGS", "RUFF_MARKER", "RUFF_MODE", "RUFF_PIN"}  # noqa: E501
            env = {key: value for key, value in os.environ.items() if key not in denied}
            env.update(
                MAKEFLAGS="", MFLAGS="", RUFF_MARKER=str(marker), RUFF_MODE=mode,
                PATH=os.pathsep.join((str(root / "bin"), env.get("PATH", ""))).rstrip(os.pathsep),
            )
            completed = subprocess.run(
                ["make", "-s", "--no-print-directory", "lint", *extra],
                cwd=root, env=env, text=True, capture_output=True, timeout=60,
            )
            calls = marker.read_text(encoding="utf-8").splitlines() if marker.exists() else []
            return completed, calls
    def test_real_make_probes(self) -> None:
        for mode, expected in (("old", "requires Ruff 0.17.7"), ("stderr", None)):
            completed, calls = self.run_make_lint(mode)
            self.assertNotEqual(completed.returncode, 0)
            if expected:
                self.assertIn(expected, completed.stdout + completed.stderr)
            self.assertTrue(all(line == "--version" for line in calls))
        completed, calls = self.run_make_lint("exact")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(calls, ["--version", "check --select E,F"])
        completed, calls = self.run_make_lint("fail")
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("E501", completed.stdout + completed.stderr)
        self.assertEqual(calls, ["--version", "check --select E,F"])
        completed, calls = self.run_make_lint("exact", ("RUFF_PIN=9.9.9",))
        self.assertIn("must come from mise.toml", completed.stdout + completed.stderr)
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(calls, [])
if __name__ == "__main__":
    unittest.main()