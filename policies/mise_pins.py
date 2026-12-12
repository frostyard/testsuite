"""The one documented reading of the mise tool pins in ``mise.toml``.

``make lint`` and the policy gate in ``policies/test_lint_workflow.py`` read the
tool pins through this module instead of each parsing the file their own way:
the Makefile runs ``python3 policies/mise_pins.py mise.toml`` for the Ruff pin,
and the policy calls :func:`tool_pins` for the same tool table. One spelling
therefore cannot pass the policy and then leave ``make lint`` without a pin
(frostyard/testsuite issue #108).

Accepted spelling
=================

The accepted file is any TOML spelling of exactly these 2 tables, as
``tomllib`` (Python 3.11 or later) reads them::

    [settings]
    lockfile = true

    [tools]
    node = "24.22.2"
    ruff = "0.16.2"

The same tables are accepted when they are written with dotted keys
(``tools.ruff = "0.16.2"``), with quoted keys (``"ruff" = "0.16.2"``), with
literal strings (``ruff = '0.16.2'``), or as inline tables
(``tools = { node = "...", ruff = "..." }``): every spelling parses to the same
2 mappings and is read the same way. Comments and blank lines are free.

The ``lockfile`` setting is only the TOML boolean ``true``. ``lockfile = 1``
and ``lockfile = 1.0`` parse as an integer and a float, not as a boolean, and
mise itself rejects both, so this reader does too; Python's ``1 == True``
equality must not let them through either entry point.

A tool is pinned only as a plain string. A tool table or array
(``ruff = { version = "0.16.2" }``, ``[[tools.ruff]]``, ``ruff = ["0.16.2"]``),
another tool name, another top-level table or another setting is rejected, so
an install hook, a second Ruff source or a project env cannot slip into the
gates. A pin outside ``[tools]`` does not count as a pin. A ``lockfile`` value
that is not the boolean ``true`` is rejected the same way.

A pin is also an exact version: digits and dots, with an optional ``-`` or
``+`` suffix (``0.16.2``, ``24.22.2``, ``0.16.2-rc1``). A value with a leading
or trailing space, a tab, a line break, a floating alias such as ``latest`` or
any shell or make syntax is rejected here, in this 1 reader, so it has no pin
at either entry point. That check runs before the value is carried anywhere:
GNU Make's ``$(shell)`` strips trailing line breaks from what it captures, and
``make lint`` compares the pin as shell data rather than splicing it into
shell source, so a lossy transport cannot turn a rejected pin into an accepted
one.

Both readers fail closed: a file this module rejects has no pin, and the Make
target stops before it runs Ruff.

The version floor diagnostic runs before ``tomllib`` is imported, so an
interpreter older than Python 3.11 gets that message rather than an
``ImportError``. The module uses the standard library only.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Sequence

MINIMUM_PYTHON = (3, 11)
FLOOR_DIAGNOSTIC = "mise.toml parsing needs Python 3.11+ on the runner and locally"
SETTINGS = {"lockfile": True}
TOOLS = ("node", "ruff")
PLAIN_TOOLS = "mise.toml must pin only plain node and ruff strings"
EXACT_VERSION = re.compile(r"^[0-9]+(?:\.[0-9]+)*(?:-[0-9A-Za-z.]+)?(?:\+[0-9A-Za-z.]+)?$")
INEXACT_TOOL = (
    "mise.toml must pin an exact version (digits and dots, optionally a - or + suffix)"
)
USAGE = "Usage: python3 policies/mise_pins.py MISE_TOML"


class PinError(ValueError):
    """``mise.toml`` is not the documented pin file."""


def assert_supported_python(version: tuple[int, ...] | None = None) -> None:
    """Reject an interpreter that cannot parse the pins, before importing tomllib."""
    if (version if version is not None else sys.version_info) < MINIMUM_PYTHON:
        raise PinError(FLOOR_DIAGNOSTIC)


def _load(text: str) -> dict:
    # The floor diagnostic runs first: an older interpreter has no tomllib, and
    # must get this message instead of an ImportError.
    assert_supported_python()
    import tomllib

    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise PinError(f"mise.toml must be valid TOML: {error}") from error


def _describe(value: object) -> str:
    if isinstance(value, dict):
        return f"a table {sorted(value)}"
    if isinstance(value, list):
        return "an array"
    return f"{type(value).__name__} {value!r}"


def tool_pins(text: str) -> dict[str, str]:
    """Return the node and Ruff pins of a ``mise.toml``, or raise ``PinError``."""
    data = _load(text)
    if not isinstance(data, dict) or set(data) != {"settings", "tools"}:
        found = sorted(data) if isinstance(data, dict) else _describe(data)
        raise PinError(f"mise.toml must define only settings and tools, found {found}")
    settings = data["settings"]
    if not isinstance(settings, dict) or set(settings) != set(SETTINGS):
        raise PinError("mise.toml must enable the lockfile and nothing else in [settings]")
    # tomllib maps TOML integers and floats to Python int and float, and
    # ``1 == True``, so a dict comparison or a truthiness test would accept
    # ``lockfile = 1`` and ``lockfile = 1.0`` where mise rejects them.
    if settings["lockfile"] is not True:
        raise PinError(
            "mise.toml must enable the lockfile as the boolean true, found "
            f"{_describe(settings['lockfile'])}"
        )
    tools = data["tools"]
    if not isinstance(tools, dict):
        raise PinError(f"{PLAIN_TOOLS}, found tools as {_describe(tools)}")
    if set(tools) != set(TOOLS):
        raise PinError(f"{PLAIN_TOOLS}, the tools table holds {sorted(tools)}")
    for name in TOOLS:
        value = tools[name]
        if not isinstance(value, str) or not value:
            raise PinError(f"{PLAIN_TOOLS}, found {name} as {_describe(value)}")
        if EXACT_VERSION.fullmatch(value) is None:
            raise PinError(f"{INEXACT_TOOL}, found {name} as {value!r}")
    return {name: tools[name] for name in TOOLS}


def ruff_pin(text: str) -> str:
    """Return the Ruff pin both gates compare against."""
    return tool_pins(text)["ruff"]


def main(argv: Sequence[str]) -> int:
    """Print the Ruff pin for ``make lint``, or the diagnostic on stderr."""
    if len(argv) != 1 or not argv[0] or argv[0].startswith("--"):
        print(USAGE, file=sys.stderr)
        return 2
    try:
        text = Path(argv[0]).read_text(encoding="utf-8")
        pin = ruff_pin(text)
    except (OSError, PinError) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    print(pin)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
