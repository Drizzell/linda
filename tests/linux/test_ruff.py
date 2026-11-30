"""Linda's Python passes the ruff configuration and release pinned in pyproject.toml.

nix develop . -c tests/linux/rig python -m pytest tests/linux/test_ruff.py
"""

import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
#: Files without a .py extension are checked only when named.
OURS = (
	"source/linuxPlatform",
	"source/linda.py",
	"tests/linux",
	"tools/build-artifacts",
	"tools/cargo-libraries",
	"tools/install-tree",
)
RUFF = shutil.which("ruff")


def pinnedVersion() -> str:
	with open(ROOT / "pyproject.toml", "rb") as f:
		lint = tomllib.load(f)["dependency-groups"]["lint"]
	return next(dep.removeprefix("ruff==") for dep in lint if dep.startswith("ruff=="))


@pytest.fixture(autouse=True, scope="module")
def ruffIsPinned() -> None:
	if RUFF is None:
		pytest.fail("ruff is not on PATH; run the tests in the dev shell", pytrace=False)
	shown = subprocess.run([RUFF, "--version"], capture_output=True, text=True, check=True).stdout
	found = re.fullmatch(r"ruff (\S+)\s*", shown)
	running = found[1] if found else shown.strip()
	pinned = pinnedVersion()
	if running != pinned:
		pytest.fail(
			f"ruff is {running}, pyproject.toml pins {pinned}; move flake.nix's nixpkgs-ruff",
			pytrace=False,
		)


def ruff(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
	return subprocess.run(
		[RUFF, *args, "--no-cache"],
		input=stdin,
		capture_output=True,
		text=True,
		cwd=ROOT,
		check=False,
	)


def test_ourPythonPassesRuff():
	checked = ruff("check", "--output-format", "concise", *OURS)
	assert checked.returncode == 0, checked.stdout + checked.stderr
	formatted = ruff("format", "--check", *OURS)
	assert formatted.returncode == 0, formatted.stdout + formatted.stderr
