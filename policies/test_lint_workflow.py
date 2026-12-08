"""One shared Ruff lint path for the pull request gate and the nightly.

The required pull request gate (``ci.yml`` -> ``make ci``) and the nightly
(``nightly-compliance.yml``) both run the single ``make lint`` target. That
target holds the one ``ruff check --select E,F`` invocation and takes Ruff from
the version pinned in ``mise.toml``/``mise.lock``.

This keeps the protection recorded for the earlier Ruff correction (the pull
request gate cannot fall behind the nightly's correctness check) while making
the local gate run the same check.

The guard reads the workflows as a small indentation-based YAML subset (jobs,
job-level keys, steps and their mappings) so it can tell *where* and *how* a
command runs. A gate that is printed, skipped, allowed to fail, given make or
shell options, run through a custom shell, masked by environment variables, or
placed in another job is rejected. YAML that is behaviourally equivalent
(quoting, key order, trailing comments, one-command block scalars) still
passes. Each Ruff platform is bound to the exact official URL, asset locator
and sha256 digest; those digests were checked against the upstream release
assets (see ``RUFF_ARTIFACTS``).
"""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

MAKEFILE = "Makefile"
CI = ".github/workflows/ci.yml"
NIGHTLY = ".github/workflows/nightly-compliance.yml"
MISE_TOML = "mise.toml"
MISE_LOCK = "mise.lock"

FILES = (MAKEFILE, CI, NIGHTLY, MISE_TOML, MISE_LOCK)

SHARED_TARGET = "lint"
RUFF_COMMAND = "ruff check --select E,F"
RUFF_VERSION = "0.16.2"

# The job names branch protection requires, and the job that runs the nightly.
REQUIRED_JOB = "Repository gate"
COMPLIANCE_JOB = "Repository compliance"

RUFF_INVOCATION = re.compile(r"^@?ruff\s+")
CI_PREFIX = re.compile(r"^make\s+ci(?:\s|$)")
NIGHTLY_PREFIX = re.compile(r"^make\s+lint(?:\s|$)")

BLOCK_MARKERS = ("|", ">", "|-", ">-", "|+", ">+")

# The exact release asset, digest and API asset for each supported platform.
# Digests were produced with `sha256sum` from the 7 files downloaded from
# https://github.com/astral-sh/ruff/releases/tag/0.16.2 on 2026-12-08 and match
# mise.lock. A Ruff bump must update this table together with mise.toml/lock.
RUFF_ARTIFACTS = {
    "linux-x64": (
        "https://github.com/astral-sh/ruff/releases/download/0.16.2/"
        "ruff-x86_64-unknown-linux-gnu.tar.gz",
        "3d2c355e641ceb5b608a158c603768fcc908c5009c56c6e78da7487da033b92a",
        "https://api.github.com/repos/astral-sh/ruff/releases/assets/505191728",
    ),
    "linux-arm64": (
        "https://github.com/astral-sh/ruff/releases/download/0.16.2/"
        "ruff-aarch64-unknown-linux-gnu.tar.gz",
        "b2a2a2573455cc33af98f8a8fb49294c02d4e2e4a7f9e81844411f0a57f30318",
        "https://api.github.com/repos/astral-sh/ruff/releases/assets/505191620",
    ),
    "linux-x64-musl": (
        "https://github.com/astral-sh/ruff/releases/download/0.16.2/"
        "ruff-x86_64-unknown-linux-musl.tar.gz",
        "df690c6a80a7c41b6f1154dd0b5dfc152a209cafa06ffd3d4ff30f9751f4965c",
        "https://api.github.com/repos/astral-sh/ruff/releases/assets/505191732",
    ),
    "linux-arm64-musl": (
        "https://github.com/astral-sh/ruff/releases/download/0.16.2/"
        "ruff-aarch64-unknown-linux-musl.tar.gz",
        "7cc696f9d89cfeef02167301feedfc3017061fe45df3688b4f3589cde90a1139",
        "https://api.github.com/repos/astral-sh/ruff/releases/assets/505191631",
    ),
    "macos-x64": (
        "https://github.com/astral-sh/ruff/releases/download/0.16.2/"
        "ruff-x86_64-apple-darwin.tar.gz",
        "6648fa7a7c95b087c5b9d269d8b9a567fae091bdef3993f77cc7531a01bd7266",
        "https://api.github.com/repos/astral-sh/ruff/releases/assets/505191712",
    ),
    "macos-arm64": (
        "https://github.com/astral-sh/ruff/releases/download/0.16.2/"
        "ruff-aarch64-apple-darwin.tar.gz",
        "fbf6cbc23d254b0bc03a6fb2b1b04efb917fe5ce068d027e735ce7ed65b9bed6",
        "https://api.github.com/repos/astral-sh/ruff/releases/assets/505191610",
    ),
    "windows-x64": (
        "https://github.com/astral-sh/ruff/releases/download/0.16.2/"
        "ruff-x86_64-pc-windows-msvc.zip",
        "84d2c6761bef8a299156bd24559aa1499024041b378dcb5e70ee85f7df12b1af",
        "https://api.github.com/repos/astral-sh/ruff/releases/assets/505191722",
    ),
}
RUNNER_PLATFORMS = ("linux-x64", "linux-arm64", "macos-x64", "macos-arm64", "windows-x64")
RUFF_BACKEND = "aqua:astral-sh/ruff"

# Environment variables that can change how make runs or which shell it uses.
DENIED_ENV = {
    "GNUMAKEFLAGS",
    "MAKELEVEL",
    "MAKEFLAGS",
    "MAKEFILES",
    "MAKEOVERRIDES",
    "MFLAGS",
    "SHELL",
}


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
    """Drop a YAML comment, keeping ``#`` inside a quoted scalar."""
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


def scalar_key(
    lines: list[str], key: str, minimum_indent: int = 1, maximum_indent: int = 10**6
) -> str | None:
    pattern = re.compile(rf"^(\s*)(?:- )?{re.escape(key)}:\s*(.*)$")
    for index, line in enumerate(lines):
        match = pattern.match(line)
        if match is None:
            continue
        indentation = len(match.group(1))
        if indentation < minimum_indent or indentation >= maximum_indent:
            continue
        raw = strip_comment(match.group(2)).strip()
        if raw in BLOCK_MARKERS:
            return block_after(lines, index, indentation)
        return unquote(raw)
    return None


def block_body(
    lines: list[str], key: str, parent_indent: int
) -> tuple[list[str] | None, str | None]:
    """Return the body lines under ``key`` at ``parent_indent``, or its inline value."""
    for index, line in enumerate(lines):
        match = re.match(rf"^(\s*){re.escape(key)}:\s*(.*)$", line)
        if match is None or len(match.group(1)) != parent_indent:
            continue
        inline = strip_comment(match.group(2)).strip()
        if inline:
            return None, inline
        body = []
        for later in lines[index + 1:]:
            if not later.strip() or later.lstrip().startswith("#"):
                continue
            if indent_of(later) <= parent_indent:
                break
            body.append(later)
        return body, None
    return None, None


def child_keys(lines: list[str], key: str, parent_indent: int) -> list[str]:
    body, inline = block_body(lines, key, parent_indent)
    if inline is not None:
        if inline.startswith("{") and inline.endswith("}"):
            return re.findall(r"([A-Za-z_][A-Za-z0-9_.-]*)\s*:", inline)
        raise AssertionError(f"unsupported inline {key} mapping: {inline!r}")
    if not body:
        return []
    child_indent = min(indent_of(line) for line in body)
    keys = []
    for line in body:
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_.-]*):", line.strip())
        if indent_of(line) == child_indent and match is not None:
            keys.append(match.group(1))
    return keys


def nested_value(
    lines: list[str], outer: str, inner: str, leaf: str, parent_indent: int
) -> str | None:
    body, inline = block_body(lines, outer, parent_indent)
    if inline is not None:
        raise AssertionError(f"unsupported inline {outer} mapping: {inline!r}")
    if not body:
        return None
    body_indent = min(indent_of(line) for line in body)
    inner_body, inner_inline = block_body(body, inner, body_indent)
    if inner_inline is not None:
        raise AssertionError(f"unsupported inline {inner} mapping: {inner_inline!r}")
    if not inner_body:
        return None
    leaf_indent = min(indent_of(line) for line in inner_body)
    return scalar_key(inner_body, leaf, leaf_indent, leaf_indent + 1)


@dataclass(frozen=True)
class Step:
    index: int
    text: str

    @property
    def lines(self) -> list[str]:
        return self.text.splitlines()

    @property
    def key_indent(self) -> int:
        first = indent_of(self.lines[0])
        if self.lines[0].lstrip().startswith("- "):
            first += 2
        nested = [indent_of(line) for line in self.lines[1:] if line.strip()]
        return min([first, *nested]) if nested else first

    @property
    def uses(self) -> str | None:
        match = re.search(r"(?m)^\s*(?:- )?uses:\s*(\S+)", self.text)
        return match.group(1) if match else None

    @property
    def run(self) -> str:
        return step_run(self.text)

    def value(self, key: str) -> str | None:
        return scalar_key(self.lines, key)


@dataclass
class Job:
    key: str
    text: str
    key_indent: int = 0
    steps: list[Step] = field(default_factory=list)

    @property
    def lines(self) -> list[str]:
        return self.text.splitlines()

    def header(self, key: str) -> str | None:
        return scalar_key(self.lines, key, self.key_indent, self.key_indent + 1)

    def needs(self) -> list[str]:
        for index, line in enumerate(self.lines):
            match = re.match(r"^(\s*)needs:\s*(.*)$", line)
            if match is None or len(match.group(1)) != self.key_indent:
                continue
            value = strip_comment(match.group(2)).strip()
            if value:
                if value.startswith("[") and value.endswith("]"):
                    return [
                        unquote(item.strip())
                        for item in value[1:-1].split(",")
                        if item.strip()
                    ]
                if value.startswith("${{"):
                    raise AssertionError(f"the {self.key} job has dynamic needs")
                return value.split()
            names = []
            for later in self.lines[index + 1:]:
                if not later.strip():
                    continue
                if indent_of(later) <= self.key_indent:
                    break
                item = re.match(r"^-\s*(\S+)\s*$", later.strip())
                if item is not None:
                    names.append(unquote(item.group(1)))
            return names
        return []

    @property
    def name(self) -> str | None:
        return self.header("name")


def step_run(step: str) -> str:
    lines = step.splitlines()
    for index, line in enumerate(lines):
        match = re.match(r"^(\s*)(?:- )?run:\s*(.*)$", line)
        if match is None:
            continue
        raw = strip_comment(match.group(2)).strip()
        if raw in BLOCK_MARKERS:
            return block_after(lines, index, len(match.group(1)))
        return unquote(raw)
    return ""


def build_job(key: str, lines: list[str]) -> Job:
    steps_index = None
    steps_indent = None
    for index, line in enumerate(lines):
        if re.match(r"^\s*steps:\s*(?:#.*)?$", line):
            steps_index = index
            steps_indent = indent_of(line)
            break

    steps: list[Step] = []
    if steps_index is not None:
        step_indent = None
        current: list[str] | None = None
        for line in lines[steps_index + 1:]:
            if not line.strip() or line.lstrip().startswith("#"):
                if current is not None:
                    current.append(line)
                continue
            indentation = indent_of(line)
            if indentation <= steps_indent:
                break
            if step_indent is None:
                step_indent = indentation
            if indentation == step_indent and line.strip().startswith("-"):
                if current is not None:
                    steps.append(Step(len(steps), "\n".join(current)))
                current = [line]
            elif current is not None:
                current.append(line)
        if current is not None:
            steps.append(Step(len(steps), "\n".join(current)))

    job_indent = indent_of(lines[0])
    nested = [
        indent_of(line)
        for line in lines[1:]
        if line.strip() and not line.lstrip().startswith("#")
    ]
    key_indent = min(nested) if nested else job_indent + 2
    return Job(key=key, text="\n".join(lines), key_indent=key_indent, steps=steps)


def parse_workflow(text: str) -> list[Job]:
    """Read the jobs and steps of a workflow without a YAML dependency."""
    lines = text.splitlines()
    jobs_index = None
    for index, line in enumerate(lines):
        if re.match(r"^jobs:\s*(?:#.*)?$", line):
            jobs_index = index
            break
    if jobs_index is None:
        raise AssertionError("workflow has no jobs mapping")

    job_indent = None
    blocks: list[tuple[str, list[str]]] = []
    for line in lines[jobs_index + 1:]:
        if not line.strip() or line.lstrip().startswith("#"):
            if blocks:
                blocks[-1][1].append(line)
            continue
        indentation = indent_of(line)
        if indentation == 0:
            break
        if job_indent is None:
            job_indent = indentation
        key_match = re.match(r"^([A-Za-z0-9_.-]+):\s*(?:#.*)?$", line.strip())
        if indentation == job_indent and key_match is not None:
            blocks.append((key_match.group(1), [line]))
        elif blocks:
            blocks[-1][1].append(line)
    if not blocks:
        raise AssertionError("workflow has no jobs")
    return [build_job(key, block) for key, block in blocks]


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
        raise AssertionError(
            f"{source} must keep exactly 1 job named {name!r}, found {len(jobs)}"
        )
    return jobs[0]


def assert_job_cannot_skip(job: Job, source: str) -> None:
    condition = job.header("if")
    if condition is not None and not is_true(condition):
        raise AssertionError(
            f"the {job.name} job in {source} must not be skipped; found if: {condition!r}"
        )
    tolerated = job.header("continue-on-error")
    if tolerated is not None and not is_false(tolerated):
        raise AssertionError(
            f"the {job.name} job in {source} must not set continue-on-error"
        )
    needs = job.needs()
    if needs:
        raise AssertionError(
            f"the {job.name} job in {source} must not depend on other jobs through needs: "
            f"{needs}"
        )


def assert_at_most_once(
    lines: list[str], keys: tuple[str, ...], parent_indent: int, source: str
) -> None:
    for key in keys:
        pattern = re.compile(rf"^\s{{0,{parent_indent}}}(?:- )?{re.escape(key)}:\s*")
        if sum(1 for line in lines if pattern.match(line)) > 1:
            raise AssertionError(f"{source} must define {key} at most once")


def accepted_shell(value: str | None) -> bool:
    return value is None or unquote(value) == "bash"


def assert_no_denied_env(
    lines: list[str], parent_indent: int, source: str, location: str
) -> None:
    denied = sorted(set(child_keys(lines, "env", parent_indent)) & DENIED_ENV)
    if denied:
        raise AssertionError(
            f"{source} must not set {', '.join(denied)} in the {location} environment"
        )


def accepted_ci_run(run: str) -> bool:
    """Accept exactly `make ci` with the known Python and BASE assignments."""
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
    lines = [line.strip() for line in run.splitlines() if line.strip()]
    return lines == ["make lint"]


def gate_steps(job: Job, prefix: re.Pattern) -> list[Step]:
    found = []
    for step in job.steps:
        commands = [line.strip() for line in step.run.splitlines() if line.strip()]
        if any(prefix.match(command) for command in commands):
            found.append(step)
    return found


def assert_step_is_a_real_gate(
    step: Step, accepted, command: str, source: str
) -> None:
    assert_at_most_once(
        step.lines,
        ("run", "env", "if", "continue-on-error", "shell", "working-directory", "uses"),
        step.key_indent,
        source,
    )
    condition = step.value("if")
    if condition is not None and not is_true(condition):
        raise AssertionError(
            f"{source} must not skip the `{command}` step; found if: {condition!r}"
        )
    tolerated = step.value("continue-on-error")
    if tolerated is not None and not is_false(tolerated):
        raise AssertionError(
            f"{source} must not set continue-on-error on the `{command}` step"
        )
    shell = step.value("shell")
    if not accepted_shell(shell):
        raise AssertionError(
            f"{source} must not run `{command}` through a custom shell; found {shell!r}"
        )
    if step.value("working-directory") is not None:
        raise AssertionError(
            f"{source} must not change the working directory of the `{command}` step"
        )
    assert_no_denied_env(step.lines, step.key_indent, source, f"`{command}` step")

    if not accepted(step.run):
        raise AssertionError(
            f"{source} must run `{command}` as one plain command with only the "
            f"accepted arguments; found {step.run!r}"
        )


def assertion_mise_step(job: Job, source: str, command: str) -> int:
    mise_steps = [
        step for step in job.steps if (step.uses or "").startswith("jdx/mise-action")
    ]
    if len(mise_steps) != 1:
        raise AssertionError(
            f"{source} must install the pinned tools before `{command}` in the "
            f"{job.name} job with exactly 1 mise-action step, found {len(mise_steps)}"
        )
    step = mise_steps[0]
    uses = step.uses or ""
    if re.fullmatch(r"jdx/mise-action@[0-9a-fA-F]{40}", uses) is None:
        raise AssertionError(f"{source} must pin mise-action to a 40-hex SHA, found {uses!r}")
    if step.value("install") != "true":
        raise AssertionError(f"{source} mise-action must install the pinned tools")
    install_args = step.value("install_args")
    if install_args is None or "ruff" not in install_args.split():
        raise AssertionError(f"{source} mise-action must install ruff from mise.toml")
    return step.index


def assert_no_mise_outside(workflow: str, target: Job, source: str, command: str) -> None:
    for job in parse_workflow(workflow):
        if job.key == target.key:
            continue
        if any((step.uses or "").startswith("jdx/mise-action") for step in job.steps):
            raise AssertionError(
                f"{source} must install the pinned tools before `{command}` in the "
                f"{target.name} job, not in {job.key!r}"
            )


def assertion_no_direct_ruff(workflow: str, source: str) -> None:
    if "astral-sh/ruff-action" in workflow:
        raise AssertionError(f"{source} must not use ruff-action; run the shared make target")
    for job in parse_workflow(workflow):
        for step in job.steps:
            for line in step.run.splitlines():
                if RUFF_INVOCATION.match(line.strip().lstrip("- ").strip()):
                    raise AssertionError(
                        f"{source} must run Ruff through the shared make target, "
                        f"found {line.strip()!r}"
                    )


def ci_lint_step(job: Job) -> int:
    steps = gate_steps(job, CI_PREFIX)
    if len(steps) != 1:
        raise AssertionError(
            f"{CI} must run `make ci` exactly once in the {REQUIRED_JOB} job, "
            f"found {len(steps)}"
        )
    step = steps[0]
    return step.index


def nightly_lint_step(job: Job) -> int:
    steps = gate_steps(job, NIGHTLY_PREFIX)
    if len(steps) != 1:
        raise AssertionError(
            f"{NIGHTLY} must run the shared `make lint` target exactly once in the "
            f"{COMPLIANCE_JOB} job, found {len(steps)}"
        )
    return steps[0].index


def assert_ci_base(workflow: str) -> None:
    if not re.search(
        r"BASE:\s*\$\{\{\s*github\.event\.pull_request\.base\.sha \|\| ''\s*\}\}", workflow
    ):
        raise AssertionError(
            f"{CI} must keep the pull request base SHA as BASE for `make ci`"
        )


def assert_workflow_context(text: str, source: str) -> None:
    lines = text.splitlines()
    assert_at_most_once(lines, ("env", "defaults"), 0, source)
    assert_no_denied_env(lines, 0, source, "workflow")
    shell = nested_value(lines, "defaults", "run", "shell", 0)
    if not accepted_shell(shell):
        raise AssertionError(
            f"{source} must not set a custom default run shell; found {shell!r}"
        )
    if nested_value(lines, "defaults", "run", "working-directory", 0) is not None:
        raise AssertionError(f"{source} must not set a default working directory")


def assert_job_context(job: Job, source: str) -> None:
    assert_at_most_once(
        job.lines,
        ("name", "if", "continue-on-error", "needs", "env", "defaults"),
        job.key_indent,
        source,
    )
    assert_no_denied_env(job.lines, job.key_indent, source, f"{job.name} job")
    shell = nested_value(job.lines, "defaults", "run", "shell", job.key_indent)
    if not accepted_shell(shell):
        raise AssertionError(
            f"{source} must not set a custom default run shell in the {job.name} job"
        )
    if nested_value(job.lines, "defaults", "run", "working-directory", job.key_indent):
        raise AssertionError(
            f"{source} must not set a default working directory in the {job.name} job"
        )


def assert_ruff_pin_source(makefile: str) -> None:
    if re.search(r"(?m)^RUFF_PIN\s*:?=.*mise\.toml", makefile) is None:
        raise AssertionError("Makefile must read the Ruff version gate from the mise.toml pin")


def assert_lockfile_enabled(mise_toml: str) -> None:
    block = re.search(r"(?ms)^\[settings\]\s*\n(.*?)(?=^\[|\Z)", mise_toml)
    if block is None or re.search(
        r"(?m)^lockfile\s*=\s*true\s*(?:#.*)?$", block.group(1)
    ) is None:
        raise AssertionError("mise.toml must enable the lockfile")


def ruff_lock_body(mise_lock: str) -> str:
    entries = re.findall(r"(?ms)^\[\[tools\.ruff\]\](.*?)(?=^\[\[|\Z)", mise_lock)
    if len(entries) != 1:
        raise AssertionError(
            f"mise.lock must carry exactly 1 ruff tool entry, found {len(entries)}"
        )
    return entries[0]


def ruff_lock_platforms(mise_lock: str) -> dict[str, str]:
    body = ruff_lock_body(mise_lock)
    sections: dict[str, str] = {}
    for match in re.finditer(
        r'(?ms)^\[tools\.ruff\."platforms\.([^"]+)"\]\s*\n(.*?)(?=^\[|\Z)', body
    ):
        platform, section = match.group(1), match.group(2)
        if platform in sections:
            raise AssertionError(f"mise.lock repeats the ruff {platform} platform")
        sections[platform] = section
    return sections


def assert_mise_pin(mise_toml: str, mise_lock: str) -> str:
    pins = re.findall(r'(?m)^ruff\s*=\s*"([^"]+)"\s*$', mise_toml)
    if len(pins) != 1:
        raise AssertionError(f"mise.toml must pin ruff exactly once, found {len(pins)}")
    if pins[0] != RUFF_VERSION:
        raise AssertionError(f"mise.toml must pin ruff {RUFF_VERSION}, found {pins[0]!r}")
    assert_lockfile_enabled(mise_toml)

    body = ruff_lock_body(mise_lock)
    if re.search(rf'(?m)^version = "{re.escape(RUFF_VERSION)}"$', body) is None:
        raise AssertionError(f"mise.lock must lock ruff {RUFF_VERSION}")
    backends = re.findall(r'(?m)^backend = "([^"]+)"$', body)
    if backends != [RUFF_BACKEND]:
        raise AssertionError(
            f"mise.lock must use the {RUFF_BACKEND} backend, found {backends}"
        )

    platforms = ruff_lock_platforms(mise_lock)
    for platform in RUNNER_PLATFORMS:
        if platform not in platforms:
            raise AssertionError(
                f"mise.lock must carry the exact official ruff {platform} entry"
            )
    unknown = sorted(set(platforms) - set(RUFF_ARTIFACTS))
    if unknown:
        raise AssertionError(
            f"mise.lock has ruff platforms without a verified pin: {unknown}"
        )

    for platform, section in platforms.items():
        url, digest, api_url = RUFF_ARTIFACTS[platform]
        checksum = re.search(r'(?m)^checksum = "([^"]+)"$', section)
        if checksum is None or checksum.group(1) != f"sha256:{digest}":
            raise AssertionError(
                f"mise.lock must carry the locked sha256 checksum for ruff {platform}"
            )
        download = re.search(r'(?m)^url = "([^"]+)"$', section)
        if download is None or download.group(1) != url:
            raise AssertionError(
                f"mise.lock must use the exact official download URL for ruff {platform}"
            )
        asset = re.search(r'(?m)^url_api = "([^"]+)"$', section)
        if asset is None or asset.group(1) != api_url:
            raise AssertionError(
                f"mise.lock must use the exact official asset locator for ruff {platform}"
            )
    return pins[0]


def evaluate(files: dict[str, str]) -> dict[str, object]:
    """Apply the lint contract to a set of repository files, raising on violation."""
    makefile = files[MAKEFILE]
    ci = files[CI]
    nightly = files[NIGHTLY]

    command = lint_command(makefile)
    assert_single_definition(makefile)
    assert_ruff_pin_source(makefile)

    if SHARED_TARGET not in make_dependencies(makefile, "ci"):
        raise AssertionError(
            f"the Makefile ci target must depend on the shared {SHARED_TARGET} target"
        )

    assert_workflow_context(ci, CI)
    assert_workflow_context(nightly, NIGHTLY)
    ci_job = named_job(ci, REQUIRED_JOB, CI)
    nightly_job = named_job(nightly, COMPLIANCE_JOB, NIGHTLY)
    assert_job_cannot_skip(ci_job, CI)
    assert_job_cannot_skip(nightly_job, NIGHTLY)
    assert_job_context(ci_job, CI)
    assert_job_context(nightly_job, NIGHTLY)

    assertion_no_direct_ruff(ci, CI)
    assertion_no_direct_ruff(nightly, NIGHTLY)

    ci_index = ci_lint_step(ci_job)
    assert_step_is_a_real_gate(ci_job.steps[ci_index], accepted_ci_run, "make ci", CI)
    assert_ci_base(ci)

    nightly_index = nightly_lint_step(nightly_job)
    assert_step_is_a_real_gate(
        nightly_job.steps[nightly_index], accepted_nightly_run, "make lint", NIGHTLY
    )

    mise_ci = assertion_mise_step(ci_job, CI, "make ci")
    mise_nightly = assertion_mise_step(nightly_job, NIGHTLY, "make lint")
    assert_no_mise_outside(ci, ci_job, CI, "make ci")
    assert_no_mise_outside(nightly, nightly_job, NIGHTLY, "make lint")

    if mise_ci > ci_index:
        raise AssertionError(f"{CI} must install the pinned tools before `make ci`")
    if mise_nightly > nightly_index:
        raise AssertionError(f"{NIGHTLY} must install the pinned tools before `make lint`")

    version = assert_mise_pin(files[MISE_TOML], files[MISE_LOCK])
    return {
        "command": command,
        "version": version,
        "ci_job": ci_job.name,
        "nightly_job": nightly_job.name,
        "ci_step": ci_index,
        "nightly_step": nightly_index,
    }


class LintWorkflowTests(unittest.TestCase):
    CI_RUN = '      - run: make ci PYTHON=/usr/bin/python3 BASE="$BASE"'
    NIGHTLY_RUN = "        run: make lint"

    def repository_files(self) -> dict[str, str]:
        return {relative_path: read(relative_path) for relative_path in FILES}

    def assert_contract(self, files: dict[str, str]) -> dict[str, object]:
        return evaluate(files)

    def assert_rejected(self, files: dict[str, str], pattern: str) -> None:
        with self.assertRaisesRegex(AssertionError, pattern):
            self.assert_contract(files)

    def set_ci_run(self, files: dict[str, str], run: str) -> None:
        if "\n" in run:
            replacement = "      - run: |\n" + "\n".join(
                f"          {line}" for line in run.splitlines()
            )
        else:
            replacement = f"      - run: {run}"
        files[CI] = files[CI].replace(self.CI_RUN, replacement, 1)

    def test_repository_contract_holds(self) -> None:
        contract = self.assert_contract(self.repository_files())
        self.assertEqual(contract["command"], RUFF_COMMAND)
        self.assertEqual(contract["version"], RUFF_VERSION)
        self.assertEqual(contract["ci_job"], REQUIRED_JOB)
        self.assertEqual(contract["nightly_job"], COMPLIANCE_JOB)
        print(
            "workflow lint contract: 1 shared target "
            f"({RUFF_COMMAND}, ruff {RUFF_VERSION}) run by the {REQUIRED_JOB} job "
            f"via make ci and by the {COMPLIANCE_JOB} job"
        )

    def test_pr_and_nightly_share_one_definition(self) -> None:
        files = self.repository_files()
        contract = self.assert_contract(files)
        self.assertEqual(contract["command"], RUFF_COMMAND)
        self.assertEqual(len(ruff_invocations(files[MAKEFILE])), 1)
        self.assertIn(RUFF_COMMAND, make_recipe(files[MAKEFILE], SHARED_TARGET)[-1])
        self.assertNotIn("astral-sh/ruff-action", files[CI] + files[NIGHTLY])

    def test_ci_must_run_make_ci(self) -> None:
        files = self.repository_files()
        files[CI] = files[CI].replace('make ci PYTHON=/usr/bin/python3 BASE="$BASE"', "make verify")
        self.assert_rejected(files, "must run `make ci`")

    def test_gate_invocation_grammar(self) -> None:
        accepted = (
            'make ci PYTHON=/usr/bin/python3 BASE="$BASE"',
            'make ci BASE="$BASE" PYTHON=/usr/bin/python3',
            'make ci BASE="$BASE"',
            'make ci PYTHON=/usr/bin/python3 BASE="$BASE"  # gate',
        )
        for run in accepted:
            with self.subTest(accepted=run):
                files = self.repository_files()
                self.set_ci_run(files, run)
                self.assert_contract(files)

        rejected = (
            "make ci -n",
            "make ci -i",
            "make ci -t",
            "make ci -f other.mk",
            "make ci SHELL=/bin/false",
            "make ci MAKELEVEL=0",
            "make ci &",
            "make ci || echo ok",
            "make ci || /bin/true",
            "make ci; true",
            "make -n ci",
            'echo "make ci"',
            "set +e\nmake ci PYTHON=/usr/bin/python3 BASE=\"$BASE\"\nexit 0",
        )
        for run in rejected:
            with self.subTest(rejected=run):
                files = self.repository_files()
                self.set_ci_run(files, run)
                self.assert_rejected(files, "must run `make ci`")

    def test_nightly_invocation_grammar(self) -> None:
        accepted = ("make lint", "make lint  # nightly", "make lint")
        for run in accepted:
            with self.subTest(accepted=run):
                files = self.repository_files()
                files[NIGHTLY] = files[NIGHTLY].replace(self.NIGHTLY_RUN, f"        run: {run}")
                self.assert_contract(files)
        rejected = (
            "make lint -n",
            "make -n lint",
            "make lint &",
            "make lint || true",
            "make lint; true",
        )
        for run in rejected:
            with self.subTest(rejected=run):
                files = self.repository_files()
                files[NIGHTLY] = files[NIGHTLY].replace(self.NIGHTLY_RUN, f"        run: {run}")
                self.assert_rejected(files, "must run.*`make lint`")

    def test_ci_cannot_tolerate_a_failure(self) -> None:
        files = self.repository_files()
        files[CI] = files[CI].replace(
            'run: make ci PYTHON=/usr/bin/python3 BASE="$BASE"',
            'run: make ci PYTHON=/usr/bin/python3 BASE="$BASE" || true',
        )
        self.assert_rejected(files, "must run `make ci`")

    def test_ci_cannot_continue_on_error(self) -> None:
        files = self.repository_files()
        files[CI] = files[CI].replace(
            self.CI_RUN,
            '      - continue-on-error: true\n'
            '        run: make ci PYTHON=/usr/bin/python3 BASE="$BASE"',
        )
        self.assert_rejected(files, "must not set continue-on-error on the `make ci` step")

    def test_ci_cannot_skip_the_gate_step(self) -> None:
        files = self.repository_files()
        files[CI] = files[CI].replace(
            self.CI_RUN,
            '      - if: false\n'
            '        run: make ci PYTHON=/usr/bin/python3 BASE="$BASE"',
        )
        self.assert_rejected(files, "must not skip the `make ci` step")

    def test_ci_gate_step_keys_after_the_run_are_read(self) -> None:
        files = self.repository_files()
        files[CI] = files[CI].replace(
            self.CI_RUN,
            self.CI_RUN + "\n        if: false",
        )
        self.assert_rejected(files, "must not skip the `make ci` step")

    def test_ci_gate_job_cannot_be_skipped(self) -> None:
        files = self.repository_files()
        files[CI] = files[CI].replace(
            "  gate:\n    name: Repository gate\n",
            "  gate:\n    name: Repository gate\n    if: false\n",
        )
        self.assert_rejected(files, "must not be skipped")

    def test_ci_gate_job_keys_after_steps_are_read(self) -> None:
        for key in ("    if: false\n", "    continue-on-error: true\n"):
            with self.subTest(key=key.strip()):
                files = self.repository_files()
                files[CI] = files[CI] + key
                self.assert_rejected(files, "Repository gate")

    def test_ci_gate_job_cannot_depend_on_another_job(self) -> None:
        files = self.repository_files()
        files[CI] = files[CI].replace(
            "  gate:\n    name: Repository gate\n",
            "  gate:\n    name: Repository gate\n    needs: [prepare]\n",
        )
        self.assert_rejected(files, "must not depend on other jobs")

    def test_nightly_gate_cannot_needs_a_skipped_job(self) -> None:
        files = self.repository_files()
        files[NIGHTLY] = files[NIGHTLY].replace(
            "  repository-compliance:\n    name: Repository compliance\n",
            "  repository-compliance:\n    name: Repository compliance\n    needs: [codeql]\n",
        )
        files[NIGHTLY] = files[NIGHTLY].replace(
            "  codeql:\n    name: Python security scan\n",
            "  codeql:\n    name: Python security scan\n    if: false\n",
        )
        self.assert_rejected(files, "must not depend on other jobs")

    def test_ci_must_keep_the_required_job_name(self) -> None:
        files = self.repository_files()
        files[CI] = files[CI].replace("name: Repository gate", "name: Gate")
        self.assert_rejected(files, "must keep exactly 1 job named 'Repository gate'")

    def test_nightly_must_run_the_shared_target(self) -> None:
        files = self.repository_files()
        files[NIGHTLY] = files[NIGHTLY].replace("run: make lint", "run: make verify")
        self.assert_rejected(files, "must run the shared `make lint` target")

    def test_direct_ruff_invocation_is_rejected(self) -> None:
        files = self.repository_files()
        injected = (
            "      - name: Lint Python\n"
            "        run: ruff check --select E,F\n"
        )
        checkout = "      - uses: actions/checkout@"
        files[CI] = files[CI].replace(checkout, injected + checkout, 1)
        self.assert_rejected(files, "must run Ruff through the shared make target")

    def test_ci_target_must_depend_on_the_shared_target(self) -> None:
        files = self.repository_files()
        files[MAKEFILE] = files[MAKEFILE].replace("ci: verify lint", "ci: verify")
        self.assert_rejected(files, "must depend on the shared lint target")

    def test_lint_recipe_cannot_weaken_the_check(self) -> None:
        files = self.repository_files()
        files[MAKEFILE] = files[MAKEFILE].replace(RUFF_COMMAND, "ruff check --select E")
        self.assert_rejected(files, "must run exactly")

    def test_nightly_lint_must_stay_in_the_compliance_job(self) -> None:
        files = self.repository_files()
        files[NIGHTLY] = files[NIGHTLY].replace(
            "      # The same shared target `make ci` uses in ci.yml.\n"
            "      - name: Lint Python\n"
            "        run: make lint\n",
            "",
        )
        files[NIGHTLY] = files[NIGHTLY].replace(
            "      - name: Initialize CodeQL\n",
            "      - name: Lint Python\n"
            "        run: make lint\n"
            "      - name: Initialize CodeQL\n",
        )
        self.assert_rejected(files, "must run the shared `make lint` target exactly once")

    def test_step_shell_context_is_rejected(self) -> None:
        for extra in ("\n        shell: true {0}", "\n        working-directory: elsewhere"):
            with self.subTest(extra=extra.strip()):
                files = self.repository_files()
                files[CI] = files[CI].replace(self.CI_RUN, self.CI_RUN + extra, 1)
                self.assert_rejected(files, "must not")

    def test_workflow_shell_context_is_rejected(self) -> None:
        for block in (
            "defaults:\n  run:\n    shell: true {0}\n\n",
            "defaults:\n  run:\n    working-directory: elsewhere\n\n",
        ):
            with self.subTest(block=block.strip()):
                files = self.repository_files()
                files[CI] = files[CI].replace("jobs:\n", block + "jobs:\n", 1)
                self.assert_rejected(files, "must not")

    def test_job_shell_context_is_rejected(self) -> None:
        for block in (
            "    defaults:\n      run:\n        shell: true {0}\n",
            "    defaults:\n      run:\n        working-directory: elsewhere\n",
        ):
            with self.subTest(block=block.strip()):
                files = self.repository_files()
                files[CI] = files[CI].replace(
                    "    name: Repository gate\n",
                    "    name: Repository gate\n" + block,
                    1,
                )
                self.assert_rejected(files, "must not")

    def test_make_environment_cannot_mask_the_gate(self) -> None:
        cases = (
            ("workflow", "env:\n  MAKEFLAGS: -n\n\n"),
            ("job", None),
            ("step", "          MAKEFLAGS: -n\n"),
        )
        for location, block in cases:
            with self.subTest(location=location):
                files = self.repository_files()
                if location == "workflow":
                    files[CI] = files[CI].replace("jobs:\n", block + "jobs:\n", 1)
                elif location == "job":
                    files[CI] = files[CI].replace(
                        "    name: Repository gate\n",
                        "    name: Repository gate\n    env:\n      MFLAGS: -i\n",
                        1,
                    )
                else:
                    base = "          BASE: ${{ github.event.pull_request.base.sha || '' }}"
                    files[CI] = files[CI].replace(base, block + base, 1)
                self.assert_rejected(files, "must not set")

    RUFF_SCRIPT = r"""#!/bin/sh
marker="${RUFF_MARKER:?}"
printf '%s\n' "$*" >> "$marker"
case "$1" in
  --version)
    case "${RUFF_MODE:?}" in
      old) echo "ruff 0.0.0" ;;
      stderr) echo "ruff 0.16.2" >&2 ;;
      exact) echo "ruff 0.16.2" ;;
      fail) echo "ruff 0.16.2" ;;
      *) echo "unknown mode" >&2; exit 3 ;;
    esac
    ;;
  check)
    case "${RUFF_MODE:?}" in
      fail) echo "E501 Line too long (120 > 100)" >&2; exit 1 ;;
    esac
    ;;
esac
exit 0
"""

    def run_make_lint(
        self, mode: str, extra_arguments: tuple[str, ...] = ()
    ) -> tuple[subprocess.CompletedProcess, list[str]]:
        """Run the real lint target with an executable scratch ruff first on PATH."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shutil.copy(ROOT / MAKEFILE, root / MAKEFILE)
            shutil.copy(ROOT / MISE_TOML, root / MISE_TOML)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            ruff = bin_dir / "ruff"
            ruff.write_text(self.RUFF_SCRIPT, encoding="utf-8")
            ruff.chmod(0o755)
            marker = root / "ruff-invocations"
            environment = {
                key: value
                for key, value in os.environ.items()
                if key
                not in {
                    "GNUMAKEFLAGS",
                    "MAKEFLAGS",
                    "MAKELEVEL",
                    "MAKEOVERRIDES",
                    "MFLAGS",
                    "RUFF_MARKER",
                    "RUFF_MODE",
                    "RUFF_PIN",
                }
            }
            environment["MAKEFLAGS"] = ""
            environment["MFLAGS"] = ""
            environment["PATH"] = os.pathsep.join(
                (str(bin_dir), environment.get("PATH", ""))
            ).rstrip(os.pathsep)
            environment["RUFF_MARKER"] = str(marker)
            environment["RUFF_MODE"] = mode
            completed = subprocess.run(
                ["make", "-s", "--no-print-directory", "lint", *extra_arguments],
                cwd=root,
                env=environment,
                text=True,
                capture_output=True,
                timeout=60,
            )
            invocations = (
                marker.read_text(encoding="utf-8").splitlines() if marker.exists() else []
            )
            return completed, invocations

    def test_lint_rejects_an_older_ruff_without_running_check(self) -> None:
        completed, invocations = self.run_make_lint("old")
        output = completed.stdout + completed.stderr
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("requires Ruff 0.16.2", output)
        self.assertIn("0.0.0", output)
        self.assertNotIn("check --select E,F", invocations)
        self.assertTrue(all(line == "--version" for line in invocations))

    def test_lint_rejects_a_version_on_stderr_without_running_check(self) -> None:
        completed, invocations = self.run_make_lint("stderr")
        output = completed.stdout + completed.stderr
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("requires Ruff 0.16.2", output)
        self.assertNotIn("check --select E,F", invocations)
        self.assertTrue(all(line == "--version" for line in invocations))

    def test_lint_runs_check_with_the_pinned_ruff(self) -> None:
        completed, invocations = self.run_make_lint("exact")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(invocations, ["--version", "check --select E,F"])

    def test_lint_propagates_a_failing_ruff_check(self) -> None:
        completed, invocations = self.run_make_lint("fail")
        output = completed.stdout + completed.stderr
        self.assertNotEqual(completed.returncode, 0, output)
        self.assertIn("E501", output)
        self.assertEqual(invocations, ["--version", "check --select E,F"])

    def test_lint_rejects_a_command_line_pin_override(self) -> None:
        completed, invocations = self.run_make_lint("exact", ("RUFF_PIN=9.9.9",))
        output = completed.stdout + completed.stderr
        self.assertIn("must come from mise.toml", output)
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(invocations, [])

    def test_duplicate_ruff_definition_is_rejected(self) -> None:
        files = self.repository_files()
        files[MAKEFILE] += "\nother-lint:\n\truff check --select E,F\n"
        self.assert_rejected(files, "must define the Ruff check once")

    def test_mise_pin_must_be_exact(self) -> None:
        files = self.repository_files()
        files[MISE_TOML] = files[MISE_TOML].replace('ruff = "0.16.2"', 'ruff = "0.16"')
        self.assert_rejected(files, "must pin ruff 0.16.2")

    def test_mise_lock_must_carry_a_checksum(self) -> None:
        files = self.repository_files()
        head, separator, tail = files[MISE_LOCK].partition("[[tools.ruff]]")
        self.assertTrue(separator)
        files[MISE_LOCK] = head + separator + re.sub(
            r'(?m)^checksum = "sha256:[0-9a-f]{64}"$',
            'checksum = "md5:none"',
            tail,
        )
        self.assert_rejected(files, "sha256 checksum")

    def test_mise_lock_requires_a_checksum_for_each_runner_platform(self) -> None:
        files = self.repository_files()
        files[MISE_LOCK] = re.sub(
            r'(?ms)^\[tools\.ruff\."platforms\.linux-x64"\].*?(?=^\[|\Z)',
            "",
            files[MISE_LOCK],
        )
        self.assert_rejected(files, "linux-x64")

    def test_mise_lock_rejects_a_changed_checksum(self) -> None:
        files = self.repository_files()
        files[MISE_LOCK] = files[MISE_LOCK].replace(
            "3d2c355e641ceb5b608a158c603768fcc908c5009c56c6e78da7487da033b92a",
            "f" * 64,
        )
        self.assert_rejected(files, "checksum for ruff linux-x64")

    def test_mise_lock_rejects_swapped_checksums(self) -> None:
        files = self.repository_files()
        linux = "3d2c355e641ceb5b608a158c603768fcc908c5009c56c6e78da7487da033b92a"
        macos = "fbf6cbc23d254b0bc03a6fb2b1b04efb917fe5ce068d027e735ce7ed65b9bed6"
        files[MISE_LOCK] = files[MISE_LOCK].replace(linux, "SWAP").replace(macos, linux).replace(
            "SWAP", macos
        )
        self.assert_rejected(files, "checksum for ruff")

    def test_mise_lock_rejects_a_changed_host(self) -> None:
        files = self.repository_files()
        files[MISE_LOCK] = files[MISE_LOCK].replace(
            "https://github.com/astral-sh/ruff/releases/download/0.16.2/",
            "https://example.com/astral-sh/ruff/releases/download/0.16.2/",
        )
        self.assert_rejected(files, "official download URL")

    def test_mise_lock_rejects_a_changed_backend(self) -> None:
        files = self.repository_files()
        files[MISE_LOCK] = files[MISE_LOCK].replace(RUFF_BACKEND, "aqua:example/ruff")
        self.assert_rejected(files, "backend")

    def test_mise_lock_rejects_a_duplicate_ruff_entry(self) -> None:
        files = self.repository_files()
        files[MISE_LOCK] += '\n[[tools.ruff]]\nversion = "0.16.2"\n'
        self.assert_rejected(files, "exactly 1 ruff tool entry")

    def test_mise_toml_must_enable_the_lockfile(self) -> None:
        files = self.repository_files()
        files[MISE_TOML] = files[MISE_TOML].replace("lockfile = true", "lockfile = false")
        self.assert_rejected(files, "enable the lockfile")

    def test_tools_must_be_provisioned_before_lint(self) -> None:
        files = self.repository_files()
        mise_step = re.search(
            r"(?ms)^      # Node and Ruff come from mise\.toml.*?^          cache: true\n",
            files[NIGHTLY],
        )
        self.assertIsNotNone(mise_step)
        files[NIGHTLY] = files[NIGHTLY].replace(mise_step.group(0), "")
        files[NIGHTLY] += mise_step.group(0)
        self.assert_rejected(files, "must install the pinned tools before `make lint`")

    def test_tools_must_be_provisioned_in_the_gate_job(self) -> None:
        files = self.repository_files()
        mise_step = re.search(
            r"(?ms)^      # Node and Ruff come from mise\.toml.*?^          cache: true\n",
            files[NIGHTLY],
        )
        self.assertIsNotNone(mise_step)
        files[NIGHTLY] = files[NIGHTLY].replace(mise_step.group(0), "")
        files[NIGHTLY] = files[NIGHTLY].replace(
            "      - name: Initialize CodeQL\n",
            mise_step.group(0) + "      - name: Initialize CodeQL\n",
        )
        self.assert_rejected(files, "must install the pinned tools before `make lint`")


if __name__ == "__main__":
    unittest.main()
