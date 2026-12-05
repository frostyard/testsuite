"""One shared Ruff lint path for the pull request gate and the nightly.

The required pull request gate (``ci.yml`` -> ``make ci``) and the nightly
(``nightly-compliance.yml``) both run the single ``make lint`` target. That
target holds the one ``ruff check --select E,F`` invocation and takes Ruff from
the version pinned in ``mise.toml``/``mise.lock``.

This keeps the protection recorded for the earlier Ruff correction (the pull
request gate cannot fall behind the nightly's correctness check) while making
the local gate run the same check.
"""

import re
import unittest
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

RUFF_INVOCATION = re.compile(r"^@?ruff\s+")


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


def workflow_steps(text: str) -> list[str]:
    starts = [match.start() for match in re.finditer(r"(?m)^ {6}- ", text)]
    return [
        text[start:(starts[index + 1] if index + 1 < len(starts) else len(text))]
        for index, start in enumerate(starts)
    ]


def step_uses(step: str) -> str | None:
    match = re.search(r"(?m)^\s*(?:- )?uses:\s*(\S+)", step)
    return match.group(1) if match else None


def step_value(step: str, key: str) -> str | None:
    match = re.search(rf"(?m)^\s+{re.escape(key)}:\s*(.+)$", step)
    return match.group(1).strip() if match else None


def step_run(step: str) -> str:
    lines = step.splitlines()
    for index, line in enumerate(lines):
        match = re.match(r"^ {6}- run:\s*(.*)$", line) or re.match(
            r"^ {8,}run:\s*(.*)$", line
        )
        if match is None:
            continue
        value = match.group(1).strip()
        if value not in ("|", ">", "|-", ">-", "|+", ">+"):
            return value
        indent = line.index("run:")
        block = []
        for later in lines[index + 1:]:
            if not later.strip():
                block.append("")
                continue
            if len(later) - len(later.lstrip()) <= indent:
                break
            block.append(later.strip())
        return "\n".join(block).strip()
    return ""


def assertion_mise_step(workflow: str, source: str) -> int:
    steps = workflow_steps(workflow)
    indices = [
        index
        for index, step in enumerate(steps)
        if (step_uses(step) or "").startswith("jdx/mise-action")
    ]
    if len(indices) != 1:
        raise AssertionError(
            f"{source} must provision tools with exactly 1 mise-action step, found {len(indices)}"
        )
    index = indices[0]
    uses = step_uses(steps[index]) or ""
    if re.fullmatch(r"jdx/mise-action@[0-9a-fA-F]{40}", uses) is None:
        raise AssertionError(f"{source} must pin mise-action to a 40-hex SHA, found {uses!r}")
    if step_value(steps[index], "install") != "true":
        raise AssertionError(f"{source} mise-action must install the pinned tools")
    install_args = step_value(steps[index], "install_args")
    if install_args is None or "ruff" not in install_args.split():
        raise AssertionError(f"{source} mise-action must install ruff from mise.toml")
    return index


def assertion_no_direct_ruff(workflow: str, source: str) -> None:
    if "astral-sh/ruff-action" in workflow:
        raise AssertionError(f"{source} must not use ruff-action; run the shared make target")
    for step in workflow_steps(workflow):
        run = step_run(step)
        for line in run.splitlines():
            if RUFF_INVOCATION.match(line.strip().lstrip("- ").strip()):
                raise AssertionError(
                    f"{source} must run Ruff through the shared make target, found {line.strip()!r}"
                )


def ci_lint_step(workflow: str) -> int:
    steps = workflow_steps(workflow)
    indices = [index for index, step in enumerate(steps) if "make ci" in step_run(step)]
    if not indices:
        raise AssertionError(f"{CI} must run `make ci` in its gate job")
    index = indices[0]
    run = step_run(steps[index])
    if 'BASE="$BASE"' not in run:
        raise AssertionError(f'{CI} `make ci` must still pass BASE="$BASE"')
    if not re.search(
        r"BASE:\s*\$\{\{\s*github\.event\.pull_request\.base\.sha \|\| ''\s*\}\}", workflow
    ):
        raise AssertionError(
            f"{CI} must keep the pull request base SHA as BASE for `make ci`"
        )
    return index


def nightly_lint_step(workflow: str) -> int:
    steps = workflow_steps(workflow)
    indices = [
        index for index, step in enumerate(steps) if step_run(step).strip() == "make lint"
    ]
    if not indices:
        raise AssertionError(
            f"{NIGHTLY} must run the shared `make lint` target, not its own Ruff check"
        )
    return indices[0]


def assert_mise_pin(mise_toml: str, mise_lock: str) -> str:
    pins = re.findall(r'(?m)^ruff\s*=\s*"([^"]+)"\s*$', mise_toml)
    if len(pins) != 1:
        raise AssertionError(f"mise.toml must pin ruff exactly once, found {len(pins)}")
    if pins[0] != RUFF_VERSION:
        raise AssertionError(f"mise.toml must pin ruff {RUFF_VERSION}, found {pins[0]!r}")

    block = re.search(r"(?ms)^\[\[tools\.ruff\]\](.*?)(?=^\[\[|\Z)", mise_lock)
    if block is None:
        raise AssertionError("mise.lock must carry the ruff tool entry")
    body = block.group(1)
    if re.search(rf'(?m)^version = "{re.escape(RUFF_VERSION)}"$', body) is None:
        raise AssertionError(f"mise.lock must lock ruff {RUFF_VERSION}")
    if re.search(r'(?m)^checksum = "sha256:[0-9a-f]{64}"$', body) is None:
        raise AssertionError("mise.lock must carry a ruff sha256 checksum")
    if f"ruff/releases/download/{RUFF_VERSION}/" not in body:
        raise AssertionError(f"mise.lock ruff download URLs must be {RUFF_VERSION}")
    return pins[0]


def assert_lint_version_gate(makefile: str) -> None:
    if re.search(r"(?m)^RUFF_PIN\s*:?=.*mise\.toml", makefile) is None:
        raise AssertionError("Makefile must read the Ruff version gate from the mise.toml pin")
    recipe = "\n".join(make_recipe(makefile, SHARED_TARGET))
    if "ruff --version" not in recipe:
        raise AssertionError(
            "the lint target must fail closed when ruff --version differs from the mise pin"
        )


def evaluate(files: dict[str, str]) -> dict[str, object]:
    """Apply the lint contract to a set of repository files, raising on violation."""
    makefile = files[MAKEFILE]
    ci = files[CI]
    nightly = files[NIGHTLY]

    command = lint_command(makefile)
    assert_single_definition(makefile)
    assert_lint_version_gate(makefile)

    if SHARED_TARGET not in make_dependencies(makefile, "ci"):
        raise AssertionError(
            f"the Makefile ci target must depend on the shared {SHARED_TARGET} target"
        )

    mise_ci = assertion_mise_step(ci, CI)
    mise_nightly = assertion_mise_step(nightly, NIGHTLY)
    assertion_no_direct_ruff(ci, CI)
    assertion_no_direct_ruff(nightly, NIGHTLY)

    ci_index = ci_lint_step(ci)
    nightly_index = nightly_lint_step(nightly)

    if mise_ci > ci_index:
        raise AssertionError(f"{CI} must install the pinned tools before `make ci`")
    if mise_nightly > nightly_index:
        raise AssertionError(f"{NIGHTLY} must install the pinned tools before `make lint`")

    version = assert_mise_pin(files[MISE_TOML], files[MISE_LOCK])
    return {
        "command": command,
        "version": version,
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
        print(
            "workflow lint contract: 1 shared target "
            f"({RUFF_COMMAND}, ruff {RUFF_VERSION}) used by {CI} via make ci and by {NIGHTLY}"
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

    def test_lint_must_reject_a_wrong_ruff(self) -> None:
        files = self.repository_files()
        files[MAKEFILE] = "\n".join(
            line for line in files[MAKEFILE].splitlines() if "ruff --version" not in line
        )
        self.assert_rejected(files, "must fail closed when ruff --version")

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


if __name__ == "__main__":
    unittest.main()
