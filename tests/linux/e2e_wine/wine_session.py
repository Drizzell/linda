"""Wine/Proton process, window management, braille recording, and DesktopSession helpers."""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

import desktopSession
import harness
import keydStandIn
import waylandKeyboard

from .build_apps import HERE as E2E_HERE
from .build_apps import Toolchain

if TYPE_CHECKING:
	from keydStandIn import StandIn

READY_RE = re.compile(r"^READY HWND=0x([0-9a-fA-F]+) PID=(\d+)$")
ACTIVE_WIN_RE = re.compile(r"_NET_ACTIVE_WINDOW\(WINDOW\):\s*window id #\s*(0x[0-9a-fA-F]+)")
SWAYMSG_TIMEOUT = 5.0


class WineAppError(RuntimeError):
	"""Raised when a Wine test application returns ERR or fails to respond."""


def to_wine_path(path: Path | str) -> str:
	resolved = str(Path(path).resolve())
	return "Z:" + resolved.replace("/", "\\")


def flush_wineserver(
	toolchain: Toolchain,
	prefix: Path,
	*,
	timeout: float = 10.0,
	kill_on_timeout: bool = False,
) -> None:
	env = {**os.environ, "WINEPREFIX": str(prefix)}
	try:
		subprocess.run([str(toolchain.wineserver), "-w"], env=env, timeout=timeout, check=False)
	except subprocess.TimeoutExpired:
		if not kill_on_timeout:
			raise
		subprocess.run([str(toolchain.wineserver), "-k"], env=env, timeout=5.0, check=False)


def create_hooks_dir(
	hooks_dir: Path,
	*,
	extra_plugins: Sequence[Path] = (),
	app_modules_dir: Path | None = None,
) -> Path:
	if hooks_dir.exists():
		shutil.rmtree(hooks_dir)
	hooks_dir.mkdir(parents=True, exist_ok=True)
	(hooks_dir / "synthDrivers").symlink_to(harness.HERE / "synthDrivers")

	plugins_dir = hooks_dir / "globalPlugins"
	plugins_dir.mkdir()
	for source_dir in (
		harness.HERE / "fixtures" / "globalPlugins",
		E2E_HERE / "test_hooks" / "globalPlugins",
	):
		if not source_dir.is_dir():
			continue
		for entry in sorted(source_dir.iterdir()):
			if entry.name == "__pycache__" or entry.name.startswith("."):
				continue
			target = plugins_dir / entry.name
			if not target.exists():
				target.symlink_to(entry)
	for extra in extra_plugins:
		target = plugins_dir / extra.name
		if target.exists() or target.is_symlink():
			target.unlink()
		target.symlink_to(extra)

	if app_modules_dir is not None:
		(hooks_dir / "appModules").symlink_to(app_modules_dir)
	return hooks_dir


@dataclass
class BrailleRecorder:
	path: Path
	hooks_dir: Path
	cols: int = 40

	def env(self, app_modules_dir: Path | None = None) -> dict[str, str]:
		result = {
			"LINDA_TEST_HOOKS_DIR": str(self.hooks_dir),
			"LINDA_BRAILLE_FILE": str(self.path),
			"LINDA_BRAILLE_COLS": str(self.cols),
		}
		if app_modules_dir is not None:
			result["LINDA_TEST_APP_MODULES_DIR"] = str(app_modules_dir)
		return result

	def records(self) -> list[dict[str, Any]]:
		if not self.path.is_file():
			return []
		lines = self.path.read_text(encoding="utf-8").splitlines()
		return [json.loads(line) for line in lines if line.strip()]

	def texts(self) -> list[str]:
		return [str(r.get("rawText", "")) for r in self.records()]

	def mark(self) -> int:
		return len(self.records())

	def since(self, mark: int) -> list[dict[str, Any]]:
		return self.records()[mark:]

	def texts_since(self, mark: int) -> list[str]:
		return self.texts()[mark:]

	def wait_for(self, expected: str, *, since: int = 0, timeout: float = 5.0) -> str:
		deadline = time.monotonic() + timeout
		while True:
			seen = self.texts_since(since)
			for text in seen:
				if expected in text:
					return text
			if time.monotonic() >= deadline:
				raise AssertionError(f"Braille did not show {expected!r} within {timeout} s; got {seen}")
			time.sleep(0.05)


def _sway_tree_windows(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
	if node.get("pid"):
		yield node
	for child in node.get("nodes", []) + node.get("floating_nodes", []):
		yield from _sway_tree_windows(child)


def _sway_tree() -> dict[str, Any] | None:
	try:
		proc = subprocess.run(
			["swaymsg", "-t", "get_tree"],
			capture_output=True,
			text=True,
			check=False,
			timeout=SWAYMSG_TIMEOUT,
		)
		return json.loads(proc.stdout)
	except (subprocess.TimeoutExpired, json.JSONDecodeError):
		return None


def _descendant_pids(root_pid: int) -> set[int]:
	"""Return root_pid and all descendant PIDs currently visible in /proc."""
	parents: dict[int, int] = {}
	try:
		entries = list(os.scandir("/proc"))
	except OSError:
		return {root_pid}
	for entry in entries:
		if not entry.name.isdecimal():
			continue
		try:
			with open(f"/proc/{entry.name}/stat", "rb") as stat_file:
				parents[int(entry.name)] = int(stat_file.read().rsplit(b")", 1)[1].split()[1])
		except (OSError, ValueError, IndexError):
			continue
	tree = {root_pid}
	grew = True
	while grew:
		grew = False
		for pid, parent in parents.items():
			if parent in tree and pid not in tree:
				tree.add(pid)
				grew = True
	return tree


class WineApp:
	"""Managed Wine Windows PE subprocess speaking stdout READY + stdin commands."""

	def __init__(
		self,
		command: Sequence[str],
		*,
		env: Mapping[str, str],
		stderr_path: Path,
		title: str | None = None,
	) -> None:
		self.command = list(command)
		self.title = title
		self.stderr_path = stderr_path
		self.hwnd: int = 0
		self.win_pid: int = 0
		self.window_id: str | None = None
		self.stdout_lines: list[str] = []
		self._queue: queue.Queue[str | None] = queue.Queue()
		self._closed = False
		self._app_token = f"{os.getpid()}_{id(self)}_{time.monotonic_ns()}"
		launch_env = dict(env)
		launch_env["LINDA_E2E_APP_TOKEN"] = self._app_token

		stderr_path.parent.mkdir(parents=True, exist_ok=True)
		self._stderr_file = stderr_path.open("w", encoding="utf-8")
		self.process = subprocess.Popen(
			self.command,
			stdin=subprocess.PIPE,
			stdout=subprocess.PIPE,
			stderr=self._stderr_file,
			text=True,
			bufsize=1,
			env=launch_env,
		)
		self._reader = threading.Thread(target=self._read_stdout, daemon=True)
		self._reader.start()

	def _read_stdout(self) -> None:
		assert self.process.stdout is not None
		try:
			for raw in self.process.stdout:
				line = raw.rstrip("\r\n")
				self.stdout_lines.append(line)
				self._queue.put(line)
		finally:
			self._queue.put(None)

	def _stderr_tail(self) -> str:
		if not self.stderr_path.is_file():
			return ""
		return self.stderr_path.read_text(encoding="utf-8", errors="replace")[-3000:]

	def wait_ready(self, timeout: float = 20.0) -> tuple[int, int]:
		deadline = time.monotonic() + timeout
		while True:
			rem = deadline - time.monotonic()
			if rem <= 0:
				raise AssertionError(
					f"Timed out waiting for READY from {self.command}; "
					f"rc={self.process.poll()} stdout={self.stdout_lines}\n{self._stderr_tail()}"
				)
			try:
				line = self._queue.get(timeout=min(rem, 0.5))
			except queue.Empty:
				if self.process.poll() is not None:
					raise AssertionError(
						f"Process exited before READY ({self.process.returncode}): {self.command}\n"
						f"stdout={self.stdout_lines}\n{self._stderr_tail()}"
					) from None
				continue
			if line is None:
				raise AssertionError(
					f"EOF before READY from {self.command}; rc={self.process.poll()}\n"
					f"stdout={self.stdout_lines}\n{self._stderr_tail()}"
				)
			if match := READY_RE.match(line):
				self.hwnd = int(match.group(1), 16)
				self.win_pid = int(match.group(2))
				return self.hwnd, self.win_pid

	def cmd(self, command: str, timeout: float = 10.0) -> str:
		if self.process.stdin is None or self.process.stdin.closed:
			raise WineAppError(f"stdin closed before sending {command!r}")
		try:
			self.process.stdin.write(command + "\n")
			self.process.stdin.flush()
		except BrokenPipeError as exc:
			raise WineAppError(f"Broken pipe sending {command!r}") from exc

		deadline = time.monotonic() + timeout
		while True:
			rem = deadline - time.monotonic()
			if rem <= 0:
				raise WineAppError(f"Timeout waiting reply for {command!r}")
			try:
				line = self._queue.get(timeout=min(rem, 0.5))
			except queue.Empty as exc:
				if self.process.poll() is not None:
					raise WineAppError(
						f"Process exited during {command!r}: rc={self.process.returncode}"
					) from exc
				continue
			if line is None:
				raise WineAppError(f"EOF waiting reply for {command!r}")
			if line == "OK":
				return ""
			if line.startswith("OK "):
				return line[3:]
			if line.startswith("ERR"):
				raise WineAppError(f"{command!r} -> {line}")

	def _matching_pids(self) -> set[int]:
		pids = _descendant_pids(self.process.pid)
		marker = f"LINDA_E2E_APP_TOKEN={self._app_token}".encode()
		try:
			entries = list(os.scandir("/proc"))
		except OSError:
			return pids
		for entry in entries:
			if not entry.name.isdecimal():
				continue
			try:
				pid = int(entry.name)
			except ValueError:
				continue
			if pid in pids:
				continue
			try:
				raw_env = Path(f"/proc/{pid}/environ").read_bytes()
			except OSError:
				continue
			if marker in raw_env.split(b"\0"):
				pids.add(pid)
		return pids

	def _find_x11_window(self) -> str | None:
		proc = subprocess.run(["wmctrl", "-l", "-p"], capture_output=True, text=True, check=False)
		pids = self._matching_pids()
		pid_matches: list[tuple[str, str]] = []
		title_matches: list[str] = []
		for line in proc.stdout.splitlines():
			parts = line.split(None, 4)
			if len(parts) < 4:
				continue
			xid = parts[0]
			pid_col = parts[2]
			wtitle = parts[4] if len(parts) >= 5 else ""
			try:
				win_pid = int(pid_col)
			except ValueError:
				win_pid = -1
			if win_pid in pids:
				pid_matches.append((xid, wtitle))
			elif self.title is not None and wtitle == self.title:
				title_matches.append(xid)
		if pid_matches:
			if self.title is not None:
				for xid, wtitle in pid_matches:
					if wtitle == self.title:
						return xid
				return None
			return pid_matches[0][0]
		if title_matches:
			return title_matches[0]
		return None

	def _find_sway_con_id(self) -> str | None:
		tree = _sway_tree()
		if tree is None:
			return None
		pids = self._matching_pids()
		pid_matches: list[dict[str, Any]] = []
		title_matches: list[str] = []
		for win in _sway_tree_windows(tree):
			if win.get("pid") in pids:
				pid_matches.append(win)
			elif self.title is not None and win.get("name") == self.title:
				title_matches.append(str(win["id"]))
		if pid_matches:
			if self.title is not None:
				for win in pid_matches:
					if win.get("name") == self.title:
						return str(win["id"])
				return None
			return str(pid_matches[0]["id"])
		if title_matches:
			return title_matches[0]
		return None

	def wait_window(self, timeout: float = 15.0) -> str | None:
		if self.hwnd == 0:
			return None
		comp = desktopSession.compositor()
		if comp == "mutter":
			return None
		deadline = time.monotonic() + timeout
		while time.monotonic() < deadline:
			win_id = self._find_sway_con_id() if comp == "sway" else self._find_x11_window()
			if win_id is not None:
				self.window_id = win_id
				return win_id
			if self.process.poll() is not None:
				raise AssertionError(f"App exited while waiting for window: rc={self.process.returncode}")
			time.sleep(0.1)
		raise AssertionError(f"No {comp or 'X11'} window appeared for {self.command} within {timeout} s")

	def activate(self, timeout: float = 10.0) -> None:
		comp = desktopSession.compositor()
		if comp is None:
			self._activate_x11(timeout)
		elif comp == "sway":
			self._activate_sway(timeout)
		else:
			self._activate_mutter(timeout)

	def _activate_x11(self, timeout: float) -> None:
		xid = self.window_id or self.wait_window(timeout=timeout)
		assert xid is not None
		target_num = int(xid, 16)
		deadline = time.monotonic() + timeout
		while time.monotonic() < deadline:
			subprocess.run(["wmctrl", "-i", "-a", xid], check=False, capture_output=True)
			out = subprocess.run(
				["xprop", "-root", "_NET_ACTIVE_WINDOW"], capture_output=True, text=True, check=False
			).stdout
			if (m := ACTIVE_WIN_RE.search(out)) and int(m.group(1), 16) == target_num:
				return
			time.sleep(0.15)
		raise AssertionError(f"X11 window {xid} did not become active within {timeout} s")

	def _activate_sway(self, timeout: float) -> None:
		con_id = self.window_id or self.wait_window(timeout=timeout)
		assert con_id is not None
		deadline = time.monotonic() + timeout
		while time.monotonic() < deadline:
			subprocess.run(
				["swaymsg", f"[con_id={con_id}] focus"],
				check=False,
				capture_output=True,
				timeout=SWAYMSG_TIMEOUT,
			)
			tree = _sway_tree()
			if tree is not None:
				for win in _sway_tree_windows(tree):
					if str(win["id"]) == con_id and win.get("focused") is True:
						return
			time.sleep(0.15)
		raise AssertionError(f"sway con_id={con_id} did not focus within {timeout} s")

	def _activate_mutter(self, timeout: float) -> None:
		deadline = time.monotonic() + timeout
		while time.monotonic() < deadline:
			if self.cmd("is_foreground", timeout=2.0) == "1":
				return
			waylandKeyboard.press(desktopSession.MUTTER_SWITCH_BACK, gap=0)
			time.sleep(0.2)
		raise AssertionError(f"Mutter window did not become foreground within {timeout} s")

	def close(self, timeout: float = 5.0) -> int:
		if self._closed:
			return self.process.returncode if self.process.returncode is not None else 0
		self._closed = True
		if self.process.poll() is None:
			if self.process.stdin and not self.process.stdin.closed:
				try:
					self.process.stdin.write("quit\n")
					self.process.stdin.flush()
				except BrokenPipeError:
					pass
				try:
					self.process.stdin.close()
				except BrokenPipeError:
					pass
			try:
				self.process.wait(timeout=timeout)
			except subprocess.TimeoutExpired:
				self.process.send_signal(signal.SIGTERM)
				try:
					self.process.wait(timeout=3.0)
				except subprocess.TimeoutExpired:
					self.process.kill()
					self.process.wait()
		self._stderr_file.close()
		return self.process.returncode


@dataclass
class ProtonPrefix:
	compat_data: Path
	pfx: Path
	home: Path
	steam_root: Path
	toolchain: Toolchain

	def env(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
		result = {
			**os.environ,
			"STEAM_COMPAT_DATA_PATH": str(self.compat_data),
			"STEAM_COMPAT_CLIENT_INSTALL_PATH": str(self.steam_root),
			"WINEPREFIX": str(self.pfx),
			"WINEARCH": "win64",
			"WINEDLLOVERRIDES": "mscoree,mshtml=",
			"WINEDEBUG": "-all",
			"HOME": str(self.home),
		}
		if extra:
			result.update(extra)
		return result

	def launch_command(
		self,
		exe: Path,
		*args: str,
		bins_root: Path,
		extra_binds: Sequence[Path] = (),
		env: Mapping[str, str] | None = None,
	) -> list[str]:
		merged = self.env(env)
		xdg_runtime = merged.get("XDG_RUNTIME_DIR", "")
		cmd = [
			"bwrap",
			"--die-with-parent",
			"--new-session",
			"--ro-bind",
			"/nix",
			"/nix",
			"--ro-bind",
			"/etc",
			"/etc",
			"--ro-bind",
			"/sys",
			"/sys",
			"--ro-bind",
			"/bin",
			"/bin",
			"--ro-bind",
			"/usr",
			"/usr",
		]
		for sys_lib in ("/lib", "/lib64"):
			if Path(sys_lib).exists():
				cmd.extend(["--ro-bind", sys_lib, sys_lib])
		cmd.extend(
			[
				"--dev",
				"/dev",
				"--proc",
				"/proc",
				"--tmpfs",
				"/tmp",
				"--dir",
				"/tmp/.X11-unix",
				"--tmpfs",
				"/run",
				"--bind",
				str(self.compat_data),
				str(self.compat_data),
				"--bind",
				str(self.home),
				str(self.home),
				"--ro-bind",
				str(bins_root),
				str(bins_root),
			]
		)
		for bind_path in extra_binds:
			cmd.extend(["--bind", str(bind_path), str(bind_path)])
		if xdg_runtime:
			cmd.extend(["--bind", xdg_runtime, xdg_runtime])
		if display := merged.get("DISPLAY"):
			x_num = display.lstrip(":").split(".")[0]
			x_sock = f"/tmp/.X11-unix/X{x_num}"
			if os.path.exists(x_sock):
				cmd.extend(["--ro-bind", x_sock, x_sock])
		cmd.extend(["--", str(self.toolchain.wine), str(exe), *args])
		return cmd


def build_wine_env(
	prefix: Path,
	*,
	wine_path: Sequence[Path | str] = (),
	arch: str = "win64",
	dll_overrides: str = "mscoree,mshtml=",
	debug: str = "-all",
	extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
	env = dict(os.environ)
	env["WINEPREFIX"] = str(prefix)
	env["WINEARCH"] = arch
	env["WINEDLLOVERRIDES"] = dll_overrides
	env["WINEDEBUG"] = debug
	if wine_path:
		env["WINEPATH"] = ";".join(to_wine_path(p) for p in wine_path)
	if extra:
		env.update(extra)
	return env


@dataclass
class WineDesktop:
	session: desktopSession.DesktopSession
	toolchain: Toolchain
	braille: BrailleRecorder
	directory: Path
	stand_in: StandIn | None = None
	_wine_apps: list[WineApp] = field(default_factory=list)

	def __enter__(self) -> Self:
		return self

	def __exit__(self, *exception: object) -> None:
		self.close()

	@property
	def nvda(self) -> harness.Launch | None:
		return self.session.nvda

	def start_app(
		self,
		exe: Path,
		*args: str,
		prefix: Path,
		wine_path: Sequence[Path | str] = (),
		env: Mapping[str, str] | None = None,
		title: str | None = None,
		wait_win: bool = True,
		ready_timeout: float = 20.0,
	) -> WineApp:
		merged = build_wine_env(prefix, wine_path=wine_path, extra=env)
		stderr_path = self.directory / f"wine_app_{len(self._wine_apps)}.stderr.txt"
		app = WineApp(
			[str(self.toolchain.wine), str(exe), *args], env=merged, stderr_path=stderr_path, title=title
		)
		self._wine_apps.append(app)
		app.wait_ready(timeout=ready_timeout)
		if wait_win and app.hwnd != 0:
			app.wait_window(timeout=ready_timeout)
		return app

	def start_proton_app(
		self,
		proton: ProtonPrefix,
		exe: Path,
		*args: str,
		bins_root: Path,
		extra_binds: Sequence[Path] = (),
		env: Mapping[str, str] | None = None,
		title: str | None = None,
		wait_win: bool = True,
		ready_timeout: float = 20.0,
	) -> WineApp:
		merged = proton.env(env)
		cmd = proton.launch_command(exe, *args, bins_root=bins_root, extra_binds=extra_binds, env=env)
		stderr_path = self.directory / f"proton_app_{len(self._wine_apps)}.stderr.txt"
		app = WineApp(cmd, env=merged, stderr_path=stderr_path, title=title)
		self._wine_apps.append(app)
		app.wait_ready(timeout=ready_timeout)
		if wait_win and app.hwnd != 0:
			app.wait_window(timeout=ready_timeout)
		return app

	def start_nvda(
		self,
		config: Path,
		*arguments: str,
		env: Mapping[str, str | None] | None = None,
		app_modules_dir: Path | None = None,
		extra_plugins: Sequence[Path] = (),
		isolate: bool = True,
	) -> harness.Launch:
		hooks_dir = self.braille.hooks_dir
		if extra_plugins or app_modules_dir is not None:
			custom_hooks = self.directory / f"hooks_{len(self.session._launches)}"
			hooks_dir = create_hooks_dir(
				custom_hooks, extra_plugins=extra_plugins, app_modules_dir=app_modules_dir
			)
		merged: dict[str, str | None] = {
			**self.braille.env(app_modules_dir=app_modules_dir),
			"LINDA_TEST_HOOKS_DIR": str(hooks_dir),
		}
		if self.stand_in is not None:
			merged["LINDA_TEST_KEYD_SOCKET"] = str(self.stand_in.path)
			merged["LINDA_TEST_KEYD_VIRTUAL"] = keydStandIn.virtualKeyboardName()
			merged["XKB_DEFAULT_LAYOUT"] = waylandKeyboard.LAYOUT
		if env:
			merged.update(env)
		if isolate:
			return self.session.startNVDA(config, *arguments, env=merged)
		directory = self.session.directory / f"nvda{len(self.session._launches)}"
		configDir = directory / "config"
		if config.is_dir():
			shutil.copytree(config, configDir)
		else:
			configDir.mkdir(parents=True)
			shutil.copyfile(config, configDir / "nvda.ini")
		launch = harness.startLauncher(
			directory,
			"-c",
			str(configDir),
			"-f",
			str(directory / "nvda.log"),
			"--debug-logging",
			*arguments,
			env=merged,
			isolate=False,
		)
		self.session._launches.append(launch)
		return launch

	def press(self, *chords: str, gap: float = 0.15) -> None:
		self.session.press(*chords, gap=gap)

	def type_text(self, text: str) -> None:
		self.session.typeText(text)

	def mark(self) -> int:
		return self.session.mark()

	def spoken_since(self, mark: int) -> list[str]:
		return self.session.spokenSince(mark)

	def expect(self, *texts: str, since: int, timeout: float = 5.0) -> None:
		self.session.expect(*texts, since=since, timeout=timeout)

	def assert_clean(
		self,
		launch: harness.Launch,
		*,
		ignoring: Collection[str] = (),
		log_names: Collection[str] = ("nvda.log",),
		secret_markers: Collection[str] = (),
	) -> None:
		launch.assertClean(ignoring=ignoring, logNames=log_names)
		if secret_markers:
			texts = {"nvda.log": launch.text("nvda.log"), "transcript.jsonl": launch.text("transcript.jsonl")}
			for marker in secret_markers:
				harness.assertMarkerAbsent(marker, texts)

	def close(self) -> None:
		for app in reversed(self._wine_apps):
			app.close()
		self._wine_apps.clear()
		self.session.close()
