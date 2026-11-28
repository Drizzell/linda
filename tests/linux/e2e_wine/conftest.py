"""Pytest collection gating and session/prefix/desktop/braille fixtures for Wine E2E tests."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

E2E_DIR = Path(__file__).resolve().parent
LINUX_TESTS_DIR = E2E_DIR.parent
if str(LINUX_TESTS_DIR) not in sys.path:
	sys.path.insert(0, str(LINUX_TESTS_DIR))

import desktopSession
import keydStandIn

from . import build_apps, wine_session


def _e2e_explicitly_targeted(config: pytest.Config) -> bool:
	base = Path(config.invocation_params.dir).resolve()
	inspected = False
	for arg in config.args:
		raw = str(arg).split("::", 1)[0]
		if not raw or raw.startswith("-"):
			continue
		inspected = True
		candidate = (base / raw).resolve()
		if candidate == E2E_DIR or E2E_DIR in candidate.parents:
			return True
	if not inspected:
		return base == E2E_DIR or E2E_DIR in base.parents
	return False


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
	resolved = collection_path.resolve()
	if resolved != E2E_DIR and E2E_DIR not in resolved.parents:
		return None
	if os.environ.get("LINDA_WINE_E2E") == "1":
		return False
	return not _e2e_explicitly_targeted(config)


@pytest.fixture(scope="session")
def wine_toolchain() -> build_apps.Toolchain:
	require_mingw = not bool(os.environ.get("LINDA_WINE_FIXTURES_DIR"))
	try:
		return build_apps.discover_toolchain(require_mingw=require_mingw)
	except build_apps.ToolchainError as exc:
		pytest.fail(str(exc), pytrace=False)


@pytest.fixture(scope="session")
def wine_bins(
	tmp_path_factory: pytest.TempPathFactory,
	wine_toolchain: build_apps.Toolchain,
) -> build_apps.WineBins:
	out_dir = tmp_path_factory.mktemp("wine_bins")
	try:
		return build_apps.ensure_apps(out_dir=out_dir, toolchain=wine_toolchain)
	except (build_apps.ToolchainError, subprocess.CalledProcessError) as exc:
		pytest.fail(str(exc), pytrace=False)


@pytest.fixture(scope="session")
def _wine_prefix_template(
	tmp_path_factory: pytest.TempPathFactory,
	wine_toolchain: build_apps.Toolchain,
) -> Path:
	prefix = tmp_path_factory.mktemp("wine_prefix_template") / "pfx"
	prefix.mkdir(parents=True, exist_ok=True)
	env = wine_session.build_wine_env(prefix)
	proc = subprocess.run(
		[str(wine_toolchain.wineboot), "--init"],
		env=env,
		capture_output=True,
		text=True,
		timeout=60.0,
		check=False,
	)
	if proc.returncode != 0:
		pytest.fail(
			f"wineboot --init failed ({proc.returncode}): {proc.stdout}\n{proc.stderr}",
			pytrace=False,
		)
	wine_session.flush_wineserver(wine_toolchain, prefix, timeout=20.0, kill_on_timeout=True)
	return prefix


@pytest.fixture
def wine_prefix(
	tmp_path: Path,
	_wine_prefix_template: Path,
	wine_toolchain: build_apps.Toolchain,
) -> Iterator[Path]:
	prefix = tmp_path / "wineprefix"
	shutil.copytree(_wine_prefix_template, prefix, symlinks=True)
	try:
		yield prefix
	finally:
		wine_session.flush_wineserver(wine_toolchain, prefix, timeout=10.0, kill_on_timeout=True)


@pytest.fixture
def braille_recorder(tmp_path: Path) -> wine_session.BrailleRecorder:
	braille_file = tmp_path / "braille.jsonl"
	hooks_dir = wine_session.create_hooks_dir(tmp_path / "testHooks")
	return wine_session.BrailleRecorder(path=braille_file, hooks_dir=hooks_dir)


@pytest.fixture
def wine_desktop(
	tmp_path: Path,
	wine_toolchain: build_apps.Toolchain,
	braille_recorder: wine_session.BrailleRecorder,
) -> Iterator[wine_session.WineDesktop]:
	sock_dir: Path | None = None
	sink = None
	stand_in: keydStandIn.StandIn | None = None
	session: desktopSession.DesktopSession | None = None
	desktop: wine_session.WineDesktop | None = None
	try:
		if desktopSession.compositor() is not None:
			sock_dir = Path(tempfile.mkdtemp(prefix="keyd", dir="/tmp"))
			sink = keydStandIn.compositorSink()
			stand_in = keydStandIn.StandIn(sock_dir / "socket", sink=sink).start()
			sink = None

		desk_dir = tmp_path / "desktop"
		session = desktopSession.DesktopSession(desk_dir, standIn=stand_in)
		desktop = wine_session.WineDesktop(
			session=session,
			toolchain=wine_toolchain,
			braille=braille_recorder,
			directory=desk_dir,
			stand_in=stand_in,
		)
		yield desktop
	finally:
		try:
			if desktop is not None:
				desktop.close()
			elif session is not None:
				session.close()
		finally:
			try:
				if stand_in is not None:
					stand_in.close()
				elif sink is not None:
					sink.close()
			finally:
				if sock_dir is not None:
					shutil.rmtree(sock_dir, ignore_errors=True)


@pytest.fixture
def proton_prefix(
	tmp_path: Path,
	_wine_prefix_template: Path,
	wine_toolchain: build_apps.Toolchain,
) -> Iterator[wine_session.ProtonPrefix]:
	compat_data = tmp_path / "steamapps" / "compatdata" / "123450"
	pfx = compat_data / "pfx"
	pfx.parent.mkdir(parents=True, exist_ok=True)
	shutil.copytree(_wine_prefix_template, pfx, symlinks=True)
	home = tmp_path / "proton_home"
	steam_root = tmp_path / "steam"
	home.mkdir(parents=True, exist_ok=True)
	steam_root.mkdir(parents=True, exist_ok=True)
	proton = wine_session.ProtonPrefix(
		compat_data=compat_data,
		pfx=pfx,
		home=home,
		steam_root=steam_root,
		toolchain=wine_toolchain,
	)
	try:
		yield proton
	finally:
		wine_session.flush_wineserver(wine_toolchain, pfx, timeout=10.0, kill_on_timeout=True)
