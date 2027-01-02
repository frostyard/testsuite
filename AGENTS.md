# Agent instructions

This file is the canonical instruction file. `CLAUDE.md`, `GEMINI.md`,
`.cursorrules` and `.github/copilot-instructions.md` are symlinks to it, and
`.claude/skills` links to `.agents/skills/` (core ADR-0018, ADR-0029).

- Keep changes focused and reviewable; do not modify unrelated scenarios or helper code.
- Tests run inside the image under test. Assert only on what the shipped image provides, and do not add dependencies that must be installed for a scenario to pass.
- Put shared step vocabulary in `tests/shared/steps.py` and probe helpers in `tests/shared/host.py` when adding or updating scenarios.
- Tag scenarios that should not gate the pipeline with `@wip`; the lab excludes those by default.
- Validate test changes with `PYTHONPATH=. python3 -m behave tests/smoke/features/ --no-capture --tags ~@wip` when a live snosi machine or suitable container is available, and with `make verify` before you open a pull request.
- Record unfinished-work handoffs in `.claude/session-summary.md`; keep entries concise and remove them when the follow-up is complete.

## Gate and guards

- `make verify` is the gate: the template gate and its Node tests
  (`verify-template`), then the repository policy check, the policy unittests,
  the pytest suite of `tests/unit` and the behave feature-discovery check
  (`verify-python`). `make check` is the same thing, for developers. `make ci`
  is `verify` plus the corrections records check against `BASE`
  (`make ci BASE=origin/main`): no record removed or renamed, only an empty
  `promoted_to` filled, and the old corrections file does not come back.
- CI (`ci.yml`) and the nightly both run the shared `make lint` target, the
  single `ruff check --select E,F` invocation, with Ruff 0.17.7 from
  `mise.toml`/`mise.lock`. `policies/test_lint_workflow.py` keeps both on that
  one target so a pull request cannot fall behind the nightly. Run
  `make lint` before you push; it fails closed when the `ruff` on PATH is not
  the pinned version, and `make verify` does not run Ruff.
- behave and pytest come from the distribution packages `python3-behave` and
  `python3-pytest`; mise pins Node and Ruff. No Python comes from pip.
- A blocking review point adds a guard in the pull request that fixes it: a
  test that fails without the fix, or a rule here when no test can catch it,
  plus 1 record file under `.memory/corrections/` (name
  `<date>-pr-<N>-<words>.json`; core ADR-0018, ADR-0081; `make verify`
  validates it).
- A path in `.github/risk-paths.json` gives the pull request 1 level label,
  `level:L1` to `level:L4`, and the `risk:high` label at L1 and L2 (core
  ADR-0078). Do not remove `risk:high` to make a pull request ready: the change
  leaves the pull request, with the reason in it. Core's `pr-triage` workflow,
  which the caller runs, also removes `ready-for-human` when the head commit
  moves (core ADR-0077).

## Releases and dependencies

- Tag format: none. The repository has no tags and no GitHub releases.
- How a release starts: there is no release and no deploy workflow. A merge
  to `main` is how a change reaches lab, on the next run that applies:
  frostyard/lab clones this repository's default branch, `main`, and the
  `testsuite-branch` parameter overrides it when a run validates another
  branch.
- Who tags: nobody; there is no version to tag. Agents never tag, push tags
  or release.
- Version rule: none.
- For dependency updates, verify the upstream publication time and release
  notes before claiming a security exception to the seven-day wait. Do not
  cite a fix to take a younger release if a release at least seven days old
  already includes that fix.
- Internal dependencies:
  - frostyard/core's pr-triage workflow, pinned to a commit in
    `.github/workflows/risk-paths.yml`;
  - core's `scripts/lib/risk-paths.mjs` and
    `scripts/check-corrections.mjs`, copied and sha256-pinned in
    `scripts/check-template.mjs`.
- Who uses this repository: frostyard/lab's Argo templates
  (`snosi-qa-pipeline.yaml`, `run-container-tests.yaml`,
  `image-poller.yaml`), which run these suites from `main` when the poller
  sees a changed digest on a configured tag (`latest` or `forky`) and
  `run-qa` is true. snosi moves the `forky` tag only through its forky
  promote dispatch (snosi ADR-0040) and publishes other Forky builds
  separately, so a published digest alone does not queue a run.
- Write each fact here from the workflow, script or config that decides
  it, and use `only` or `nothing` only after checking every path that
  reaches the outcome.

## Docs

- Docs live in `docs/`, in its 4 categories (ADR-0025): `adr/`, `design/`,
  `specs/` and `plans/`. Each new doc starts from its category's `TEMPLATE.md`
  and is indexed in `docs/README.md`; `make verify` fails on an unindexed doc.
- The root `README.md` follows core's README standard (ADR-0072): it declares
  the kind `infrastructure`. Check a change to it with core's
  `check-readme.mjs` from the `frostyard-readme` skill.
- `docs/plans/` holds only open work. A plan for finished work is removed once
  its record is in `docs/quality.md` or an ADR.
