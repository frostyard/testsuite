# Contributing

Thanks for looking at contributing to the frostyard testsuite. This repo holds
the BDD suites that validate [snosi](https://github.com/frostyard/snosi) bootc
images, run by [`frostyard/lab`](https://github.com/frostyard/lab). Please read
the [execution model](docs/design/execution-model.md) first — it explains how the
suites run, the layout, and the conventions this project follows.

## Before you start

- Scenarios run **inside the image under test**, as a subprocess against the
  local root filesystem. There is no SSH, no serial console, and no remote
  transport. Anything that needs the kernel, a graphical seat, or disk layout
  (EROFS, dm-verity, Secure Boot, TPM/LUKS, A/B updates) belongs to the lab's
  VM lane instead, not here.
- Assert only on the shipped image. The harness installs `python3-behave` into
  the running container and nothing else — a scenario that needs another
  package installed to pass is testing something the image does not ship.

## Making changes

1. Fork the repository and create a branch for your change.
2. Add or update existing `.feature` files under `tests/smoke/features/`. The
   lab also reserves `system` and `sysext` for their documented contracts; follow
   the copyable [scenario-authoring example](docs/authoring-scenarios.md) when
   creating either suite's first feature or adding step vocabulary.
   `tests/e2e/` is an ACMM discovery marker, not a Behave suite. Keep step
   vocabulary in `tests/shared/steps.py` and probe helpers in
   `tests/shared/host.py` where possible, rather than duplicating logic per
   suite.
3. Tag anything that should not gate the pipeline with `@wip`; the lab
   excludes it by default.
4. If you add an entry to `EXPECTED_CONTAINER_FAILURES`, make it empirical
   (observed on a clean nested boot) and document why it cannot pass. Remove
   entries once the underlying unit stops failing.

## Testing your change

Run the suite against a live snosi machine from a checkout:

```bash
PYTHONPATH=. python3 -m behave tests/smoke/features/ --no-capture --tags ~@wip
```

Or against an image the way the lab does — see the "Running it" section of the
[execution model](docs/design/execution-model.md#running-it) for the full
`podman` invocation.

**behave is 1.2.6**, from Debian trixie's `python3-behave`. Install it from the
distro package rather than pip so the harness stays on the image's own Python;
note that tag negation is `~@wip`, not the `not @wip` form from behave 1.3.

## The make gate

The repository gate needs no image and no cluster:

```bash
sudo apt-get install python3-behave python3-pytest    # behave 1.2.6, pytest
eval "$(mise activate bash)"                          # bash; zsh and fish differ
mise install                                          # the pinned Node and Ruff
make verify                                           # the gate `make check` also runs
make lint                                             # Ruff 0.16.2, the shared CI/nightly check
make ci BASE=origin/main                              # verify, lint, corrections vs BASE
```

`mise install` writes the pinned tools but does not put them on `PATH` by
itself: activate mise in your shell, or prefix a command with `mise exec --`.
`make lint` fails closed when the `ruff` on `PATH` is not 0.16.2, and it rejects
a command-line `RUFF_PIN=` override so the project pin remains the one source.

`make verify` runs the template gate and its Node tests, then the repository
policy check, the policy unittests, the pytest unit suite of `tests/unit` and
the behave feature-discovery check of `tests/smoke/features`. `make lint` runs
the shared `ruff check --select E,F` with the mise-pinned Ruff, the same target
the pull request gate and the nightly use. `make ci` runs verify and lint; with
`BASE` it also runs the corrections check against that ref. Passing the unit
suite does not replace a run against a live image.

## Submitting your change

Open a pull request describing what you changed and why, and include the
`behave` output showing the affected scenarios passing. Before requesting
review, check the change against the
[pull request review rubric](docs/review-rubric.md). Keep changes focused —
prefer several small, reviewable pull requests over one large one.

By contributing, you agree that your contributions will be licensed under the
project's [MIT License](LICENSE).
