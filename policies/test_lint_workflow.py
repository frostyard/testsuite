"""One shared Ruff lint path for the pull request gate and the nightly.

The required pull request gate (``ci.yml`` -> ``make ci``) and the nightly
(``nightly-compliance.yml``) both run the single ``make lint`` target. That
target holds the one ``ruff check --select E,F`` invocation and takes Ruff from
the version pinned in ``mise.toml``/``mise.lock``.

This keeps the protection recorded for the earlier Ruff correction (the pull
request gate cannot fall behind the nightly's correctness check) while making
the local gate run the same check.

The guard reads the workflows as a small indentation-based YAML subset (jobs,
job-level keys and steps) so it can tell *where* a command runs. A gate that is
printed instead of run, skipped, allowed to fail, or placed in another job is
rejected, while YAML that is behaviourally equivalent (quoting, key order, and
trailing comments) still passes. The Ruff lock is checked per runner platform,
and the lint probe runs a real failing ``ruff check`` through the real Makefile.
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
CI_COMMAND = re.compile(r"^make\s+ci(?:\s|$)")
NIGHTLY_COMMAND = re.compile(r"^make\s+lint$")

BLOCK_MARKERS = ("|", ">", "|-", ">-", "|+", ">+")

# Every platform a GitHub-hosted runner can use needs a locked artifact. The
# Linux x64 archive is the one ubuntu-latest installs.
RUFF_PLATFORMS = {
    "linux-x64": "ruff-x86_64-unknown-linux-gnu.tar.gz",
    "linux-arm64": "ruff-aarch64-unknown-linux-gnu.tar.gz",
    "linux-x64-musl": "ruff-x86_64-unknown-linux-musl.tar.gz",
    "linux-arm64-musl": "ruff-aarch64-unknown-linux-musl.tar.gz",
    "macos-x64": "ruff-x86_64-apple-darwin.tar.gz",
    "macos-arm64": "ruff-aarch64-apple-darwin.tar.gz",
    "windows-x64": "ruff-x86_64-pc-windows-msvc.zip",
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


@dataclass(frozen=True)
class Step:
    index: int
    text: str

    @property
    def uses(self) -> str | None:
        match = re.search(r"(?m)^\s*(?:- )?uses:\s*(\S+)", self.text)
        return match.group(1) if match else None

    @property
    def run(self) -> str:
        return step_run(self.text)

    def value(self, key: str) -> str | None:
        return scalar_key(self.text.splitlines(), key)


@dataclass
class Job:
    key: str
    text: str
    steps: list[Step] = field(default_factory=list)

    def header(self, key: str) -> str | None:
        lines = self.text.splitlines()[1:]
        stop = len(lines)
        for index, line in enumerate(lines):
            if re.match(r"^\s*steps:\s*(?:#.*)?$", line):
                stop = index
                break
        return scalar_key(lines[:stop], key)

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
    return Job(key=key, text="\n".join(lines), steps=steps)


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


MASKING = (
    re.compile(r"\|\|\s*(?:true|:|exit\s+0)\b"),
    re.compile(r";\s*exit\s+0\b"),
    re.compile(r";\s*true\s*$"),
)


def gate_steps(job: Job, pattern: re.Pattern) -> list[Step]:
    found = []
    for step in job.steps:
        commands = [line.strip() for line in step.run.splitlines() if line.strip()]
        if any(pattern.match(command) for command in commands):
            found.append(step)
    return found


def assert_step_is_a_real_gate(
    step: Step, pattern: re.Pattern, command: str, source: str
) -> None:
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

    commands = [line.strip() for line in step.run.splitlines() if line.strip()]
    matches = [line for line in commands if pattern.match(line)]
    if not matches:
        raise AssertionError(
            f"{source} must run `{command}` as a command, not print or dry-run it"
        )
    for line in matches:
        for masking in MASKING:
            if masking.search(line):
                raise AssertionError(
                    f"{source} must not tolerate a failing `{command}`: {line!r}"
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
    steps = gate_steps(job, CI_COMMAND)
    if len(steps) != 1:
        raise AssertionError(
            f"{CI} must run `make ci` exactly once in the {REQUIRED_JOB} job, "
            f"found {len(steps)}"
        )
    step = steps[0]
    run = step.run
    if 'BASE="$BASE"' not in run:
        raise AssertionError(f'{CI} `make ci` must still pass BASE="$BASE"')
    return step.index


def nightly_lint_step(job: Job) -> int:
    steps = gate_steps(job, NIGHTLY_COMMAND)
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


def assert_ruff_pin_source(makefile: str) -> None:
    if re.search(r"(?m)^RUFF_PIN\s*:?=.*mise\.toml", makefile) is None:
        raise AssertionError("Makefile must read the Ruff version gate from the mise.toml pin")


def ruff_lock_body(mise_lock: str) -> str:
    block = re.search(r"(?ms)^\[\[tools\.ruff\]\](.*?)(?=^\[\[|\Z)", mise_lock)
    if block is None:
        raise AssertionError("mise.lock must carry the ruff tool entry")
    return block.group(1)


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

    body = ruff_lock_body(mise_lock)
    if re.search(rf'(?m)^version = "{re.escape(RUFF_VERSION)}"$', body) is None:
        raise AssertionError(f"mise.lock must lock ruff {RUFF_VERSION}")

    platforms = ruff_lock_platforms(mise_lock)
    for platform in RUNNER_PLATFORMS:
        if platform not in platforms:
            raise AssertionError(
                f"mise.lock must carry a sha256 checksum for the ruff {platform} platform"
            )
    for platform, section in platforms.items():
        checksum = re.search(r'(?m)^checksum = "sha256:([0-9a-f]{64})"$', section)
        if checksum is None:
            raise AssertionError(
                f"mise.lock must carry a sha256 checksum for the ruff {platform} platform"
            )
        if set(checksum.group(1)) == {"0"}:
            raise AssertionError(f"mise.lock ruff {platform} checksum is a placeholder")
        url = re.search(r'(?m)^url = "([^"]+)"$', section)
        if url is None or f"ruff/releases/download/{RUFF_VERSION}/" not in url.group(1):
            raise AssertionError(
                f"mise.lock ruff {platform} download URL must be {RUFF_VERSION}"
            )
        artifact = RUFF_PLATFORMS.get(platform)
        if artifact is not None and not url.group(1).endswith(artifact):
            raise AssertionError(
                f"mise.lock ruff {platform} checksum must describe {artifact}"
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

    ci_job = named_job(ci, REQUIRED_JOB, CI)
    nightly_job = named_job(nightly, COMPLIANCE_JOB, NIGHTLY)
    assert_job_cannot_skip(ci_job, CI)
    assert_job_cannot_skip(nightly_job, NIGHTLY)

    assertion_no_direct_ruff(ci, CI)
    assertion_no_direct_ruff(nightly, NIGHTLY)

    ci_index = ci_lint_step(ci_job)
    assert_step_is_a_real_gate(ci_job.steps[ci_index], CI_COMMAND, "make ci", CI)
    assert_ci_base(ci)

    nightly_index = nightly_lint_step(nightly_job)
    assert_step_is_a_real_gate(
        nightly_job.steps[nightly_index], NIGHTLY_COMMAND, "make lint", NIGHTLY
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
    def repository_files(self) -> dict[str, str]:
        return {relative_path: read(relative_path) for relative_path in FILES}

    def assert_contract(self, files: dict[str, str]) -> dict[str, object]:
        return evaluate(files)

    def assert_rejected(self, files: dict[str, str], pattern: str) -> None:
        with self.assertRaisesRegex(AssertionError, pattern):
            self.assert_contract(files)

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

    def test_ci_cannot_print_make_ci(self) -> None:
        files = self.repository_files()
        files[CI] = files[CI].replace(
            'run: make ci PYTHON=/usr/bin/python3 BASE="$BASE"',
            'run: echo "make ci PYTHON=/usr/bin/python3 BASE=\\"$BASE\\""',
        )
        self.assert_rejected(files, "must run `make ci`")

    def test_ci_cannot_dry_run_make_ci(self) -> None:
        files = self.repository_files()
        files[CI] = files[CI].replace(
            'run: make ci PYTHON=/usr/bin/python3 BASE="$BASE"',
            'run: make -n ci PYTHON=/usr/bin/python3 BASE="$BASE"',
        )
        self.assert_rejected(files, "must run `make ci`")

    def test_ci_cannot_tolerate_a_failure(self) -> None:
        files = self.repository_files()
        files[CI] = files[CI].replace(
            'run: make ci PYTHON=/usr/bin/python3 BASE="$BASE"',
            'run: make ci PYTHON=/usr/bin/python3 BASE="$BASE" || true',
        )
        self.assert_rejected(files, "must not tolerate a failing `make ci`")

    def test_ci_cannot_continue_on_error(self) -> None:
        files = self.repository_files()
        files[CI] = files[CI].replace(
            '      - run: make ci PYTHON=/usr/bin/python3 BASE="$BASE"',
            '      - continue-on-error: true\n'
            '        run: make ci PYTHON=/usr/bin/python3 BASE="$BASE"',
        )
        self.assert_rejected(files, "must not set continue-on-error on the `make ci` step")

    def test_ci_cannot_skip_the_gate_step(self) -> None:
        files = self.repository_files()
        files[CI] = files[CI].replace(
            '      - run: make ci PYTHON=/usr/bin/python3 BASE="$BASE"',
            '      - if: false\n'
            '        run: make ci PYTHON=/usr/bin/python3 BASE="$BASE"',
        )
        self.assert_rejected(files, "must not skip the `make ci` step")

    def test_ci_gate_job_cannot_be_skipped(self) -> None:
        files = self.repository_files()
        files[CI] = files[CI].replace(
            "  gate:\n    name: Repository gate\n",
            "  gate:\n    name: Repository gate\n    if: false\n",
        )
        self.assert_rejected(files, "must not be skipped")

    def test_ci_must_keep_the_required_job_name(self) -> None:
        files = self.repository_files()
        files[CI] = files[CI].replace("name: Repository gate", "name: Gate")
        self.assert_rejected(files, "must keep exactly 1 job named 'Repository gate'")

    def test_nightly_must_run_the_shared_target(self) -> None:
        files = self.repository_files()
        files[NIGHTLY] = files[NIGHTLY].replace("run: make lint", "run: make verify")
        self.assert_rejected(files, "must run the shared `make lint` target")

    def test_nightly_target_accepts_a_trailing_comment(self) -> None:
        files = self.repository_files()
        files[NIGHTLY] = files[NIGHTLY].replace(
            "run: make lint", "run: make lint  # the shared gate"
        )
        contract = self.assert_contract(files)
        self.assertEqual(contract["command"], RUFF_COMMAND)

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

    def test_mise_lock_rejects_a_wrong_version_download(self) -> None:
        files = self.repository_files()
        files[MISE_LOCK] = files[MISE_LOCK].replace(
            "ruff/releases/download/0.16.2/ruff-x86_64-unknown-linux-gnu.tar.gz",
            "ruff/releases/download/0.15.0/ruff-x86_64-unknown-linux-gnu.tar.gz",
        )
        self.assert_rejected(files, "linux-x64 download URL must be 0.16.2")

    def test_mise_lock_rejects_a_checksum_for_the_wrong_artifact(self) -> None:
        files = self.repository_files()
        files[MISE_LOCK] = files[MISE_LOCK].replace(
            "ruff/releases/download/0.16.2/ruff-x86_64-unknown-linux-gnu.tar.gz",
            "ruff/releases/download/0.16.2/ruff-aarch64-unknown-linux-gnu.tar.gz",
        )
        self.assert_rejected(files, "linux-x64 checksum must describe")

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
