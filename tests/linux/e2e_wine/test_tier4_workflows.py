"""Tier 4 real-world end-to-end workflow tests (T4-01..T4-08)."""

from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import desktopSession
import harness
import keydStandIn
import pytest
import webSession

from . import build_apps
from .build_apps import Toolchain, WineBins
from .wine_session import (
	BrailleRecorder,
	ProtonPrefix,
	WineApp,
	WineDesktop,
	flush_wineserver,
)

SESSION_CONFIG = harness.HERE / "fixtures" / "sessionConfig" / "nvda.ini"
TIMED_SPEECH = {"LINDA_TRANSCRIPT_MODE": "timed", "LINDA_TRANSCRIPT_MS_PER_CHAR": "10"}
STARTUP_TIMEOUT = 60.0
STEP_TIMEOUT = 8.0
CANCEL_BOUND = 0.2
SETTLE = 0.4
SECRET_MARKER = "HunterSec9"
RC_RE = re.compile(r"^rc=(-?\d+)\s+hex=0x([0-9a-fA-F]+)(?:\s+(.*))?$")


def _parse_rc(reply: str) -> tuple[int, dict[str, str]]:
	match = RC_RE.match(reply.strip())
	assert match is not None, f"Unexpected controller reply: {reply!r}"
	rc = int(match.group(1))
	if rc == 0xFFFFFFFF:
		rc = -1
	extra: dict[str, str] = {}
	if match.group(3):
		for token in match.group(3).split():
			if "=" in token:
				key, val = token.split("=", 1)
				extra[key] = val
	return rc, extra


def _activate_foreground(app: WineApp, timeout: float = 5.0) -> None:
	app.activate(timeout=timeout)
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		if app.cmd("is_foreground", timeout=2.0) == "1":
			return
		time.sleep(0.05)
	raise AssertionError(f"App {app.command} did not reach foreground within {timeout} s")


def _wait_fragments(
	desktop: WineDesktop,
	*fragments: str,
	since: int,
	timeout: float = STEP_TIMEOUT,
) -> list[str]:
	deadline = time.monotonic() + timeout
	while True:
		spoken = desktop.spoken_since(since)
		idx = 0
		for text in spoken:
			pos = 0
			while idx < len(fragments):
				found = text.find(fragments[idx], pos)
				if found == -1:
					break
				pos = found + len(fragments[idx])
				idx += 1
		if idx == len(fragments):
			return spoken
		if time.monotonic() >= deadline:
			raise AssertionError(f"Timed out waiting for fragments {fragments!r}; spoken={spoken!r}")
		time.sleep(0.05)


def _step_fragment(
	desktop: WineDesktop,
	chord: str,
	*fragments: str,
	timeout: float = STEP_TIMEOUT,
) -> int:
	mark = desktop.mark()
	desktop.press(chord)
	_wait_fragments(desktop, *fragments, since=mark, timeout=timeout)
	return mark


def _type_timed(desktop: WineDesktop, text: str) -> None:
	for letter in text:
		mark = desktop.mark()
		desktop.type_text(letter)
		desktop.expect(letter, since=mark)


def _switch_to_wine(desktop: WineDesktop, app: WineApp, *, use_alt_tab_on_x11: bool = False) -> int:
	mark = desktop.mark()
	if desktopSession.compositor() is None and use_alt_tab_on_x11:
		desktop.press("alt+Tab")
		deadline = time.monotonic() + STEP_TIMEOUT
		while time.monotonic() < deadline:
			if app.cmd("is_foreground", timeout=2.0) == "1":
				return mark
			time.sleep(0.05)
		raise AssertionError(f"Alt+Tab did not activate {app.command}")
	_activate_foreground(app)
	return mark


def _close_and_check(
	desktop: WineDesktop,
	launch: harness.Launch,
	*,
	ignoring: tuple[str, ...] = (),
	secret_markers: tuple[str, ...] = (),
) -> None:
	desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	desktop.assert_clean(
		launch,
		ignoring=ignoring,
		log_names=("nvda.log",),
		secret_markers=secret_markers,
	)


def _wait_for_linda_ready(
	wine_desktop: WineDesktop,
	launch: harness.Launch,
	info_path: Path | None = None,
) -> None:
	target_info = info_path or (Path(os.environ["XDG_RUNTIME_DIR"]) / "linda" / "wine-bridge.json")
	deadline = time.monotonic() + STARTUP_TIMEOUT
	while not target_info.is_file():
		assert launch.process.poll() is None, f"Linda exited early:\n{launch.describe()}"
		assert time.monotonic() < deadline, f"Timed out waiting for {target_info}\n{launch.describe()}"
		time.sleep(0.05)

	while time.monotonic() < deadline:
		mark = wine_desktop.mark()
		wine_desktop.press("Insert+F12", gap=0.1)
		inner_deadline = min(deadline, time.monotonic() + 2.0)
		while time.monotonic() < inner_deadline:
			assert launch.process.poll() is None, f"Linda exited early:\n{launch.describe()}"
			if wine_desktop.spoken_since(mark):
				return
			time.sleep(0.05)
	raise AssertionError(f"Linda did not become responsive within {STARTUP_TIMEOUT}s\n{launch.describe()}")


def _copy_app_bundle(dst_dir: Path, exe: Path, dll: Path | None = None) -> Path:
	dst_dir.mkdir(parents=True, exist_ok=True)
	dst_exe = dst_dir / exe.name
	shutil.copy2(exe, dst_exe)
	if dll is not None:
		shutil.copy2(dll, dst_dir / dll.name)
	return dst_exe


def _require_browse_libs_no_skip() -> None:
	for var in webSession.BROWSE_LIBRARY_VARIABLES:
		val = os.environ.get(var)
		if not val:
			pytest.fail(f"{var} must be set for Firefox AtSpiBuffer tests", pytrace=False)
		if not Path(val).is_file():
			pytest.fail(f"{var} points to missing file: {val}", pytrace=False)


def _compile_cxx_pe(
	toolchain: Toolchain,
	out_dir: Path,
	name: str,
	source: str,
	libs: tuple[str, ...] = ("-luser32", "-lkernel32"),
) -> Path:
	arch = toolchain.mingw64
	assert arch is not None, "64-bit MinGW toolchain is required"
	src_path = out_dir / f"{name}.cpp"
	exe_path = out_dir / f"{name}.exe"
	src_path.write_text(source, encoding="utf-8")
	inc_flags = ["-isystem", str(arch.mcf_inc)] if arch.mcf_inc is not None else []
	cmd = [
		str(arch.gxx),
		"-std=c++17",
		"-O2",
		"-Wall",
		"-Wextra",
		"-mconsole",
		"-municode",
		"-static",
		*inc_flags,
		f"-L{arch.mcf_lib}",
		f"-I{build_apps.APPS_DIR}",
		str(src_path),
		"-o",
		str(exe_path),
		*libs,
	]
	proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
	assert proc.returncode == 0, f"Compile failed: {' '.join(cmd)}\n{proc.stdout}\n{proc.stderr}"
	return exe_path


@contextlib.contextmanager
def _with_table_keys_stand_in(desktop: WineDesktop) -> Iterator[None]:
	"""Ensure Control+Alt+arrows reach Linda even when X11 marco binds workspace keys."""
	if desktop.stand_in is not None or desktopSession.compositor() is not None:
		yield
		return
	sock_dir = Path(tempfile.mkdtemp(prefix="keyd", dir="/tmp"))
	stand_in = keydStandIn.StandIn(sock_dir / "socket").start()
	desktop.stand_in = stand_in
	desktop.session.standIn = stand_in
	try:
		yield
	finally:
		desktop.stand_in = None
		desktop.session.standIn = None
		stand_in.close()
		shutil.rmtree(sock_dir, ignore_errors=True)


_PROTON_RUNNER_PY = """\
import json
import os
import subprocess
import sys
import threading

specs = json.loads(sys.argv[1])
wineserver = sys.argv[2] if len(sys.argv) > 2 else ""
procs = []
lock = threading.Lock()


def pump(idx, proc):
	assert proc.stdout is not None
	for raw in proc.stdout:
		line = raw.rstrip("\\r\\n")
		with lock:
			sys.stdout.write(f"{idx}:{line}\\n")
			sys.stdout.flush()
	with lock:
		sys.stdout.write(f"{idx}:__EOF__\\n")
		sys.stdout.flush()


for idx, spec in enumerate(specs):
	env = dict(os.environ)
	env["LINDA_E2E_APP_TOKEN"] = spec["token"]
	err_f = open(spec["stderr"], "w", encoding="utf-8")
	p = subprocess.Popen(
		spec["cmd"],
		stdin=subprocess.PIPE,
		stdout=subprocess.PIPE,
		stderr=err_f,
		text=True,
		bufsize=1,
		env=env,
	)
	procs.append((p, err_f))
	threading.Thread(target=pump, args=(idx, p), daemon=True).start()

for raw in sys.stdin:
	line = raw.rstrip("\\r\\n")
	if line == "__QUIT_ALL__":
		break
	if ":" not in line:
		continue
	idx_s, payload = line.split(":", 1)
	idx = int(idx_s)
	p, _ = procs[idx]
	if p.poll() is None and p.stdin and not p.stdin.closed:
		try:
			p.stdin.write(payload + "\\n")
			p.stdin.flush()
		except BrokenPipeError:
			pass

for p, err_f in procs:
	if p.poll() is None and p.stdin and not p.stdin.closed:
		try:
			p.stdin.write("quit\\n")
			p.stdin.flush()
			p.stdin.close()
		except BrokenPipeError:
			pass
for p, err_f in procs:
	try:
		p.wait(timeout=5.0)
	except subprocess.TimeoutExpired:
		p.kill()
		p.wait()
	err_f.close()
if wineserver:
	try:
		subprocess.run(
			[wineserver, "-k"],
			stdout=subprocess.DEVNULL,
			stderr=subprocess.DEVNULL,
			check=False,
			timeout=5.0,
		)
	except subprocess.TimeoutExpired:
		pass
"""


class _ContainerWineApp:
	"""Proxy for one Wine app running inside a shared Proton bwrap container."""

	def __init__(
		self,
		mux: _ProtonContainerMux,
		idx: int,
		token: str,
		command: Sequence[str],
		title: str | None = None,
	) -> None:
		self._mux = mux
		self._idx = idx
		self._app_token = token
		self.command = list(command)
		self.title = title
		self.hwnd = 0
		self.win_pid = 0
		self.window_id: str | None = None
		self._queue: queue.Queue[str | None] = queue.Queue()
		self._closed = False

	def wait_ready(self, timeout: float = 20.0) -> tuple[int, int]:
		deadline = time.monotonic() + timeout
		while True:
			rem = deadline - time.monotonic()
			if rem <= 0:
				raise AssertionError(f"Timed out waiting for READY from {self.command}")
			try:
				line = self._queue.get(timeout=min(rem, 0.5))
			except queue.Empty:
				continue
			if line is None:
				rc = self._mux.process.poll()
				err = ""
				if self._mux.process.stderr is not None:
					try:
						err = self._mux.process.stderr.read()
					except ValueError:
						pass
				raise AssertionError(f"EOF before READY from {self.command} (bwrap rc={rc})\n{err}")
			if line.startswith("READY "):
				parts = line.split()
				self.hwnd = int(parts[1].split("=", 1)[1], 16)
				self.win_pid = int(parts[2].split("=", 1)[1])
				return self.hwnd, self.win_pid

	def cmd(self, command: str, timeout: float = 10.0) -> str:
		self._mux.send(self._idx, command)
		deadline = time.monotonic() + timeout
		while True:
			rem = deadline - time.monotonic()
			if rem <= 0:
				raise AssertionError(f"Timeout waiting reply for {command!r}")
			try:
				line = self._queue.get(timeout=min(rem, 0.5))
			except queue.Empty:
				continue
			if line is None:
				raise AssertionError(f"EOF waiting reply for {command!r}")
			if line == "OK":
				return ""
			if line.startswith("OK "):
				return line[3:]
			if line.startswith("ERR"):
				raise AssertionError(f"{command!r} -> {line}")

	def _matching_pids(self) -> set[int]:
		marker = f"LINDA_E2E_APP_TOKEN={self._app_token}".encode()
		pids: set[int] = set()
		try:
			entries = list(os.scandir("/proc"))
		except OSError:
			return pids
		for entry in entries:
			if not entry.name.isdecimal():
				continue
			try:
				pid = int(entry.name)
				raw_env = Path(f"/proc/{pid}/environ").read_bytes()
			except (ValueError, OSError):
				continue
			if marker in raw_env.split(b"\0"):
				pids.add(pid)
		return pids

	def activate(self, timeout: float = 10.0) -> None:
		comp = desktopSession.compositor()
		deadline = time.monotonic() + timeout
		if comp is None:
			while time.monotonic() < deadline:
				proc = subprocess.run(["wmctrl", "-l", "-p"], capture_output=True, text=True, check=False)
				pids = self._matching_pids()
				for line in proc.stdout.splitlines():
					parts = line.split(None, 4)
					if len(parts) < 4:
						continue
					xid = parts[0]
					try:
						wpid = int(parts[2])
					except ValueError:
						wpid = -1
					wtitle = parts[4] if len(parts) >= 5 else ""
					if (wpid in pids and (self.title is None or wtitle == self.title)) or (
						not pids and self.title is not None and wtitle == self.title
					):
						subprocess.run(["wmctrl", "-i", "-a", xid], check=False, capture_output=True)
						if self.cmd("is_foreground", timeout=2.0) == "1":
							return
				time.sleep(0.15)
		elif comp == "sway":
			while time.monotonic() < deadline:
				proc = subprocess.run(
					["swaymsg", "-t", "get_tree"], capture_output=True, text=True, check=False
				)
				try:
					tree = json.loads(proc.stdout)
				except json.JSONDecodeError:
					tree = None
				if tree is not None:
					pids = self._matching_pids()
					stack = [tree]
					while stack:
						node = stack.pop()
						if node.get("pid") in pids and (self.title is None or node.get("name") == self.title):
							subprocess.run(
								["swaymsg", f"[con_id={node['id']}] focus"],
								check=False,
								capture_output=True,
							)
							if self.cmd("is_foreground", timeout=2.0) == "1":
								return
						stack.extend(node.get("nodes", []))
						stack.extend(node.get("floating_nodes", []))
				time.sleep(0.15)
		raise AssertionError(f"Container window {self.title!r} did not activate within {timeout} s")

	def close(self, timeout: float = 5.0) -> int:
		if not self._closed:
			self._closed = True
			self._mux.send(self._idx, "quit")
			self._mux.notify_closed(timeout=timeout)
		return 0


class _ProtonContainerMux:
	"""Runs multiple 32-bit/64-bit Wine apps inside a single Proton bwrap container."""

	def __init__(
		self,
		proton: ProtonPrefix,
		specs: list[tuple[Path, Sequence[str], str | None]],
		*,
		bins_root: Path,
		extra_binds: Sequence[Path],
		work_dir: Path,
	) -> None:
		runner_path = proton.home / "proton_runner.py"
		runner_path.write_text(_PROTON_RUNNER_PY, encoding="utf-8")

		self.apps: list[_ContainerWineApp] = []
		wire_specs: list[dict[str, Any]] = []
		for idx, (exe, args, title) in enumerate(specs):
			token = f"{os.getpid()}_{id(self)}_{idx}_{time.monotonic_ns()}"
			cmd_vec = [str(proton.toolchain.wine), str(exe), *args]
			err_path = work_dir / f"proton_child_{idx}.stderr.txt"
			wire_specs.append({"cmd": cmd_vec, "token": token, "stderr": str(err_path)})
			self.apps.append(_ContainerWineApp(self, idx, token, cmd_vec, title=title))

		template = proton.launch_command(
			specs[0][0],
			bins_root=bins_root,
			extra_binds=extra_binds,
		)
		sep_idx = template.index("--")
		bwrap_cmd = template[: sep_idx + 1] + [
			sys.executable,
			"-u",
			str(runner_path),
			json.dumps(wire_specs),
			str(proton.toolchain.wineserver),
		]
		self._write_lock = threading.Lock()
		self._remaining_close = len(self.apps)
		self.process = subprocess.Popen(
			bwrap_cmd,
			stdin=subprocess.PIPE,
			stdout=subprocess.PIPE,
			stderr=subprocess.PIPE,
			text=True,
			bufsize=1,
			env=proton.env(),
		)
		self._reader = threading.Thread(target=self._read_loop, daemon=True)
		self._reader.start()

	def _read_loop(self) -> None:
		assert self.process.stdout is not None
		try:
			for raw in self.process.stdout:
				line = raw.rstrip("\r\n")
				if ":" not in line:
					continue
				idx_s, payload = line.split(":", 1)
				if not idx_s.isdigit():
					continue
				idx = int(idx_s)
				if 0 <= idx < len(self.apps):
					self.apps[idx]._queue.put(None if payload == "__EOF__" else payload)
		finally:
			for app in self.apps:
				app._queue.put(None)

	def send(self, idx: int, command: str) -> None:
		with self._write_lock:
			if self.process.stdin and not self.process.stdin.closed:
				try:
					self.process.stdin.write(f"{idx}:{command}\n")
					self.process.stdin.flush()
				except BrokenPipeError:
					pass

	def notify_closed(self, timeout: float = 5.0) -> None:
		with self._write_lock:
			self._remaining_close -= 1
			if self._remaining_close > 0:
				return
			if self.process.stdin and not self.process.stdin.closed:
				try:
					self.process.stdin.write("__QUIT_ALL__\n")
					self.process.stdin.flush()
					self.process.stdin.close()
				except BrokenPipeError:
					pass
		try:
			self.process.wait(timeout=timeout)
		except subprocess.TimeoutExpired:
			self.process.kill()
			self.process.wait()
		finally:
			self._reader.join(timeout=1.0)
			if self.process.stdout is not None:
				self.process.stdout.close()
			if self.process.stderr is not None:
				self.process.stderr.close()


# ---------------------------------------------------------------------------
# Tier 4: Real-World End-to-End Application Workflows (T4-01..T4-08)
# ---------------------------------------------------------------------------


# T4-01
def test_e2eMultiDialogWin32FormAndSettingsWorkflow(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T4-01: Fresh prefix -> Linda auto-discovery -> modal settings dialog -> Win32 form -> clean exit."""
	launch = wine_desktop.start_nvda(SESSION_CONFIG, env=TIMED_SPEECH)
	launch.waitForLog("NVDA initialized", STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me button", since=mark, timeout=15.0)

	_step_fragment(wine_desktop, "F10", "File")
	_step_fragment(wine_desktop, "Right", "Edit")
	_step_fragment(wine_desktop, "Down", "Alert")
	_step_fragment(wine_desktop, "Down", "Modal Dialog")
	_step_fragment(wine_desktop, "Return", "Win 32 Modal Settings", "Modal input")

	wine_desktop.press("Home", "shift+End", "BackSpace")
	_type_timed(wine_desktop, "Custom")
	_step_fragment(wine_desktop, "Tab", "OK button")
	_step_fragment(wine_desktop, "Return", "Win 32 MSAA Test App")

	_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")
	_step_fragment(wine_desktop, "space", "checked")
	_step_fragment(wine_desktop, "Tab", "Size grouping", "Small radio button checked 1 of 3")
	_step_fragment(wine_desktop, "Down", "Medium radio button checked 2 of 3")
	_step_fragment(wine_desktop, "Down", "Large radio button checked 3 of 3")

	_step_fragment(wine_desktop, "Tab", "Name:", "Alice")
	wine_desktop.press("Home", "shift+End", "BackSpace")
	_type_timed(wine_desktop, "Bob")

	f_cmb = wine_desktop.mark()
	app.cmd("focus combobox")
	_wait_fragments(wine_desktop, "combo box", "Red", since=f_cmb)
	_step_fragment(wine_desktop, "Down", "Green")
	_step_fragment(wine_desktop, "Down", "Blue")

	f_tab = wine_desktop.mark()
	app.cmd("focus tab")
	_wait_fragments(wine_desktop, "General tab selected 1 of 2", since=f_tab)
	_step_fragment(wine_desktop, "Right", "Advanced tab selected 2 of 2")

	f_trk = wine_desktop.mark()
	app.cmd("focus trackbar")
	_wait_fragments(wine_desktop, "Volume", "50", since=f_trk)
	_step_fragment(wine_desktop, "Right", "51")

	f_up = wine_desktop.mark()
	app.cmd("focus updown")
	_wait_fragments(wine_desktop, "10", since=f_up)
	_step_fragment(wine_desktop, "Up", "11")

	amark = wine_desktop.mark()
	app.cmd("alert Settings saved")
	_wait_fragments(wine_desktop, "Settings saved", since=amark)
	_step_fragment(wine_desktop, "Insert+End", "Settings saved")

	_step_fragment(wine_desktop, "F10", "File")
	_step_fragment(wine_desktop, "Down", "Open")
	_step_fragment(wine_desktop, "Down", "Exit")
	wine_desktop.press("Return")
	assert app.process.wait(timeout=5.0) == 0

	_close_and_check(wine_desktop, launch)


# T4-02
def test_e2eStructuredDocumentReadingAndFormSubmission(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T4-02: Structured UIA document sayAll, Elements List, table nav, form submission, and password mask."""
	with _with_table_keys_stand_in(wine_desktop):
		doc = wine_desktop.start_app(
			wine_bins.uia_document_64,
			prefix=wine_prefix,
			title="UIA Document Test App",
		)
		msaa = wine_desktop.start_app(
			wine_bins.win32_msaa_64,
			prefix=wine_prefix,
			title="Win32 MSAA Test App",
		)
		_activate_foreground(doc)
		launch = wine_desktop.start_nvda(webSession.BROWSE_CONFIG, env=TIMED_SPEECH)
		_wait_fragments(
			wine_desktop, "Sample Accessible Document", "Welcome Document", since=0, timeout=STARTUP_TIMEOUT
		)

		pressed = time.monotonic()
		wine_desktop.press("Control_L", gap=0)
		time.sleep(SETTLE)
		records = harness.transcriptRecords().readRecords(launch.directory / "transcript.jsonl")
		cancels = [r for r in records if r["kind"] == "cancel" and r["t"] >= pressed]
		assert cancels and cancels[0]["t"] - pressed <= CANCEL_BOUND, records[-10:]

		_step_fragment(wine_desktop, "control+Home", "Welcome Document")
		_step_fragment(wine_desktop, "h", "Polish", "Unicode Section", "heading level 2")
		_step_fragment(wine_desktop, "shift+h", "Welcome Document", "heading level 1")
		_step_fragment(wine_desktop, "2", "Polish", "Unicode Section", "heading level 2")

		_step_fragment(wine_desktop, "Insert+F7", "Elements List dialog")
		_step_fragment(wine_desktop, "alt+h", "Headings")
		_step_fragment(wine_desktop, "alt+y", "Filter by:")
		wine_desktop.type_text("Navigation")
		time.sleep(0.5)
		wine_desktop.press("shift+Tab")
		_step_fragment(wine_desktop, "Return", "Navigation", "Lists")

		_step_fragment(wine_desktop, "control+Home", "Welcome Document")
		_step_fragment(wine_desktop, "t", "Users Table", "3 rows", "2 columns")
		_step_fragment(wine_desktop, "control+alt+Right", "column 2", "Role")
		_step_fragment(wine_desktop, "control+alt+Down", "row 2", "Admin")

		_step_fragment(wine_desktop, "e", "Email", "edit")
		_step_fragment(wine_desktop, "Return", "Focus mode")
		_type_timed(wine_desktop, "Bob")
		_step_fragment(wine_desktop, "Escape", "Browse mode")
		_step_fragment(wine_desktop, "x", "Subscribe", "check box")
		_step_fragment(wine_desktop, "c", "Country", "combo box")
		_step_fragment(wine_desktop, "b", "Send Form", "button")
		wine_desktop.press("Return")
		lmark = wine_desktop.mark()
		doc.cmd("live-update Registration complete")
		_wait_fragments(wine_desktop, "Registration complete", since=lmark)

		_step_fragment(wine_desktop, "control+Home", "Welcome Document")
		_step_fragment(wine_desktop, "k", "Read More", "link")
		wine_desktop.press("Return")
		time.sleep(0.5)
		_step_fragment(wine_desktop, "control+Home", "Welcome Document")
		_step_fragment(wine_desktop, "k", "Read More", "visited link")

		sw_msaa = _switch_to_wine(wine_desktop, msaa)
		_wait_fragments(wine_desktop, "Win 32 MSAA Test App", since=sw_msaa)
		pmark = wine_desktop.mark()
		msaa.cmd("focus password")
		_wait_fragments(wine_desktop, "edit", "protected", since=pmark)
		wine_desktop.press("Home", "shift+End", "BackSpace")
		smark = wine_desktop.mark()
		wine_desktop.type_text(SECRET_MARKER)
		time.sleep(SETTLE)
		spoken_pw = wine_desktop.spoken_since(smark)
		assert not any(SECRET_MARKER in s for s in spoken_pw), spoken_pw

		_close_and_check(wine_desktop, launch, ignoring=("stderr",), secret_markers=(SECRET_MARKER,))


# T4-03
def test_e2eSelfVoicingGameWithControllerV1ToV3AndMenus(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	braille_recorder: BrailleRecorder,
	tmp_path: Path,
) -> None:
	"""T4-03: Single-process self-voicing game combines Controller v1-v3, sleepMode=True, and UIA menu."""
	src = r"""
#include "common.h"
#include "nvdaController.h"
#include <ole2.h>
#include <uiautomation.h>
#include <atomic>
#include <vector>

#ifndef UIA_AutomationFocusChangedEventId
#define UIA_AutomationFocusChangedEventId 20005
#endif
#ifndef UIA_ToggleToggleStatePropertyId
#define UIA_ToggleToggleStatePropertyId 30041
#endif
#ifndef UIA_Invoke_InvokedEventId
#define UIA_Invoke_InvokedEventId 20009
#endif

typedef error_status_t(__stdcall *fn_testIfRunning_t)(void);
typedef error_status_t(__stdcall *fn_speakText_t)(const wchar_t *);
typedef error_status_t(__stdcall *fn_cancelSpeech_t)(void);
typedef error_status_t(__stdcall *fn_brailleMessage_t)(const wchar_t *);
typedef error_status_t(__stdcall *fn_speakSsml_t)(
	const wchar_t *, SYMBOL_LEVEL, SPEECH_PRIORITY, boolean
);
typedef error_status_t(__stdcall *fn_setMarkCb_t)(onSsmlMarkReachedFuncType);
typedef error_status_t(__stdcall *fn_getProcessId_t)(unsigned long *);
typedef error_status_t(__stdcall *fn_isSpeaking_t)(boolean *);

static HMODULE g_dll = nullptr;
static fn_testIfRunning_t p_testIfRunning = nullptr;
static fn_speakText_t p_speakText = nullptr;
static fn_cancelSpeech_t p_cancelSpeech = nullptr;
static fn_brailleMessage_t p_brailleMessage = nullptr;
static fn_speakSsml_t p_speakSsml = nullptr;
static fn_setMarkCb_t p_setMarkCb = nullptr;
static fn_getProcessId_t p_getProcessId = nullptr;
static fn_isSpeaking_t p_isSpeaking = nullptr;

static CRITICAL_SECTION g_marks_cs;
static wchar_t g_marks_buf[2048] = L"";
static HWND g_hwnd = nullptr;
static int g_focus_id = 1;  // 1=Resume Game, 2=Subtitles, 3=Quit Game
static ToggleState g_subs = ToggleState_Off;

static error_status_t __stdcall on_mark(const wchar_t *mark) {
	EnterCriticalSection(&g_marks_cs);
	if (mark && mark[0]) {
		size_t cur = wcslen(g_marks_buf);
		size_t cap = sizeof(g_marks_buf) / sizeof(g_marks_buf[0]) - 1;
		if (cur > 0 && cur < cap) {
			g_marks_buf[cur++] = L',';
			g_marks_buf[cur] = L'\0';
		}
		if (cur < cap) {
			wcsncat(g_marks_buf, mark, cap - cur);
		}
	}
	LeaveCriticalSection(&g_marks_cs);
	return ERROR_SUCCESS;
}

class GameProv final :
	public IRawElementProviderSimple,
	public IRawElementProviderFragment,
	public IRawElementProviderFragmentRoot,
	public IInvokeProvider,
	public IToggleProvider {
public:
	explicit GameProv(int id) : m_ref(1), m_id(id) {}
	~GameProv() = default;
	static GameProv *get(int id);

	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) return E_POINTER;
		if (riid == IID_IUnknown || riid == IID_IRawElementProviderSimple) {
			*ppv = static_cast<IRawElementProviderSimple *>(this); AddRef(); return S_OK;
		}
		if (riid == IID_IRawElementProviderFragment) {
			*ppv = static_cast<IRawElementProviderFragment *>(this); AddRef(); return S_OK;
		}
		if (riid == IID_IRawElementProviderFragmentRoot && m_id == 0) {
			*ppv = static_cast<IRawElementProviderFragmentRoot *>(this); AddRef(); return S_OK;
		}
		if (riid == IID_IInvokeProvider && (m_id == 1 || m_id == 3)) {
			*ppv = static_cast<IInvokeProvider *>(this); AddRef(); return S_OK;
		}
		if (riid == IID_IToggleProvider && m_id == 2) {
			*ppv = static_cast<IToggleProvider *>(this); AddRef(); return S_OK;
		}
		*ppv = nullptr;
		return E_NOINTERFACE;
	}
	ULONG STDMETHODCALLTYPE AddRef() override { return static_cast<ULONG>(++m_ref); }
	ULONG STDMETHODCALLTYPE Release() override {
		ULONG c = static_cast<ULONG>(--m_ref);
		if (c == 0) delete this;
		return c;
	}
	HRESULT STDMETHODCALLTYPE get_ProviderOptions(enum ProviderOptions *p) override {
		if (!p) return E_POINTER;
		*p = static_cast<enum ProviderOptions>(
			ProviderOptions_ServerSideProvider | ProviderOptions_UseComThreading
		);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetPatternProvider(PATTERNID pid, IUnknown **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		if (pid == UIA_InvokePatternId && (m_id == 1 || m_id == 3)) *p = static_cast<IInvokeProvider *>(this);
		else if (pid == UIA_TogglePatternId && m_id == 2) *p = static_cast<IToggleProvider *>(this);
		if (*p) (*p)->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetPropertyValue(PROPERTYID pid, VARIANT *p) override {
		if (!p) return E_POINTER;
		VariantInit(p);
		if (pid == UIA_ControlTypePropertyId) {
			p->vt = VT_I4;
			if (m_id == 0) p->lVal = UIA_WindowControlTypeId;
			else if (m_id == 2) p->lVal = UIA_CheckBoxControlTypeId;
			else p->lVal = UIA_ButtonControlTypeId;
		} else if (pid == UIA_NamePropertyId) {
			p->vt = VT_BSTR;
			if (m_id == 0) p->bstrVal = SysAllocString(L"Self Voicing Game");
			else if (m_id == 1) p->bstrVal = SysAllocString(L"Resume Game");
			else if (m_id == 2) p->bstrVal = SysAllocString(L"Subtitles");
			else p->bstrVal = SysAllocString(L"Quit Game");
		} else if (pid == UIA_IsControlElementPropertyId || pid == UIA_IsContentElementPropertyId ||
		           pid == UIA_IsEnabledPropertyId) {
			p->vt = VT_BOOL; p->boolVal = VARIANT_TRUE;
		} else if (pid == UIA_IsKeyboardFocusablePropertyId) {
			p->vt = VT_BOOL; p->boolVal = (m_id > 0) ? VARIANT_TRUE : VARIANT_FALSE;
		} else if (pid == UIA_HasKeyboardFocusPropertyId) {
			p->vt = VT_BOOL; p->boolVal = (g_focus_id == m_id) ? VARIANT_TRUE : VARIANT_FALSE;
		} else if (pid == UIA_NativeWindowHandlePropertyId && m_id == 0) {
			p->vt = VT_I4; p->lVal = static_cast<LONG>(reinterpret_cast<intptr_t>(g_hwnd));
		} else if (pid == UIA_ToggleToggleStatePropertyId && m_id == 2) {
			p->vt = VT_I4; p->lVal = g_subs;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_HostRawElementProvider(IRawElementProviderSimple **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		if (m_id == 0 && g_hwnd) return UiaHostProviderFromHwnd(g_hwnd, p);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Navigate(enum NavigateDirection dir, IRawElementProviderFragment **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		int t = -1;
		if (m_id == 0) {
			if (dir == NavigateDirection_FirstChild) t = 1;
			else if (dir == NavigateDirection_LastChild) t = 3;
		} else {
			if (dir == NavigateDirection_Parent) t = 0;
			else if (dir == NavigateDirection_NextSibling && m_id < 3) t = m_id + 1;
			else if (dir == NavigateDirection_PreviousSibling && m_id > 1) t = m_id - 1;
		}
		if (t >= 0) {
			*p = static_cast<IRawElementProviderFragment *>(get(t));
			(*p)->AddRef();
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetRuntimeId(SAFEARRAY **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		if (m_id == 0) return S_OK;
		SAFEARRAY *sa = SafeArrayCreateVector(VT_I4, 0, 2);
		LONG i0 = 0, i1 = 1;
		int v0 = UiaAppendRuntimeId, v1 = 300 + m_id;
		SafeArrayPutElement(sa, &i0, &v0);
		SafeArrayPutElement(sa, &i1, &v1);
		*p = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_BoundingRectangle(struct UiaRect *p) override {
		if (!p) return E_POINTER;
		POINT pt{20, 20 + m_id * 30};
		ClientToScreen(g_hwnd, &pt);
		p->left = static_cast<double>(pt.x); p->top = static_cast<double>(pt.y);
		p->width = 200.0; p->height = 24.0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetEmbeddedFragmentRoots(SAFEARRAY **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE SetFocus() override {
		if (m_id == 0) return E_INVALIDARG;
		g_focus_id = m_id;
		UiaRaiseAutomationEvent(static_cast<IRawElementProviderSimple *>(this), UIA_AutomationFocusChangedEventId);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_FragmentRoot(IRawElementProviderFragmentRoot **p) override {
		if (!p) return E_POINTER;
		*p = static_cast<IRawElementProviderFragmentRoot *>(get(0));
		(*p)->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE ElementProviderFromPoint(double, double, IRawElementProviderFragment **p) override {
		if (!p) return E_POINTER;
		*p = static_cast<IRawElementProviderFragment *>(get(0));
		(*p)->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetFocus(IRawElementProviderFragment **p) override {
		if (!p) return E_POINTER;
		*p = static_cast<IRawElementProviderFragment *>(get(g_focus_id));
		(*p)->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Invoke() override {
		UiaRaiseAutomationEvent(static_cast<IRawElementProviderSimple *>(this), UIA_Invoke_InvokedEventId);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Toggle() override {
		VARIANT ov{}, nv{};
		ov.vt = VT_I4; ov.lVal = g_subs;
		g_subs = (g_subs == ToggleState_On) ? ToggleState_Off : ToggleState_On;
		nv.vt = VT_I4; nv.lVal = g_subs;
		UiaRaiseAutomationPropertyChangedEvent(
			static_cast<IRawElementProviderSimple *>(this), UIA_ToggleToggleStatePropertyId, ov, nv
		);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_ToggleState(enum ToggleState *p) override {
		if (!p) return E_POINTER;
		*p = g_subs;
		return S_OK;
	}
private:
	std::atomic<LONG> m_ref;
	int m_id;
};

static GameProv *g_provs[4] = {};
GameProv *GameProv::get(int id) {
	if (!g_provs[id]) g_provs[id] = new GameProv(id);
	return g_provs[id];
}

static std::string fmt_rc(error_status_t rc, const char *extra = nullptr) {
	char buf[128];
	if (extra && extra[0]) {
		sprintf(buf, "OK rc=%lu hex=0x%lx %s", (unsigned long)rc, (unsigned long)rc, extra);
	} else {
		sprintf(buf, "OK rc=%lu hex=0x%lx", (unsigned long)rc, (unsigned long)rc);
	}
	return buf;
}

static const std::string &on_cmd(const std::string &line, bool &quit, void *) {
	static std::string r;
	std::string cmd, arg;
	e2e::split_command(line, cmd, arg);
	if (cmd == "ping") r = "OK";
	else if (cmd == "is_foreground") r = (GetForegroundWindow() == g_hwnd) ? "OK 1" : "OK 0";
	else if (cmd == "load") {
		g_dll = LoadLibraryW(L"nvdaControllerClient64.dll");
		if (!g_dll) r = "ERR load_failed";
		else {
			p_testIfRunning = (fn_testIfRunning_t)(void *)GetProcAddress(g_dll, "nvdaController_testIfRunning");
			p_speakText = (fn_speakText_t)(void *)GetProcAddress(g_dll, "nvdaController_speakText");
			p_cancelSpeech = (fn_cancelSpeech_t)(void *)GetProcAddress(g_dll, "nvdaController_cancelSpeech");
			p_brailleMessage = (fn_brailleMessage_t)(void *)GetProcAddress(g_dll, "nvdaController_brailleMessage");
			p_speakSsml = (fn_speakSsml_t)(void *)GetProcAddress(g_dll, "nvdaController_speakSsml");
			p_setMarkCb = (fn_setMarkCb_t)(void *)GetProcAddress(g_dll, "nvdaController_setOnSsmlMarkReachedCallback");
			p_getProcessId = (fn_getProcessId_t)(void *)GetProcAddress(g_dll, "nvdaController_getProcessId");
			p_isSpeaking = (fn_isSpeaking_t)(void *)GetProcAddress(g_dll, "nvdaController_isSpeaking");
			r = (p_testIfRunning && p_speakSsml && p_isSpeaking) ? "OK v1=1 v2=1 v3=1" : "ERR missing_sym";
		}
	} else if (cmd == "test_running") r = fmt_rc(p_testIfRunning());
	else if (cmd == "get_pid") {
		unsigned long pid = 0;
		error_status_t rc = p_getProcessId(&pid);
		char extra[64];
		sprintf(extra, "pid=%lu", pid);
		r = fmt_rc(rc, extra);
	} else if (cmd == "set_mark_cb") {
		r = fmt_rc(p_setMarkCb((atoi(arg.c_str()) != 0) ? on_mark : nullptr));
	} else if (cmd == "clear_marks") {
		EnterCriticalSection(&g_marks_cs); g_marks_buf[0] = L'\0'; LeaveCriticalSection(&g_marks_cs);
		r = "OK";
	} else if (cmd == "get_marks") {
		EnterCriticalSection(&g_marks_cs); std::wstring w(g_marks_buf); LeaveCriticalSection(&g_marks_cs);
		r = "OK marks=" + e2e::wide_to_utf8(w);
	} else if (cmd == "speak_ssml_sync") {
		std::wstring w = e2e::utf8_to_wide(arg);
		r = fmt_rc(p_speakSsml(w.c_str(), (SYMBOL_LEVEL)-1, (SPEECH_PRIORITY)0, (boolean)0));
	} else if (cmd == "speak_big") {
		size_t cnt = arg.empty() ? 250u : static_cast<size_t>(atoi(arg.c_str()));
		std::wstring big(cnt, L'A');
		r = fmt_rc(p_speakText(big.c_str()));
	} else if (cmd == "braille") {
		std::wstring w = e2e::utf8_to_wide(arg);
		r = fmt_rc(p_brailleMessage(w.c_str()));
	} else if (cmd == "cancel") r = fmt_rc(p_cancelSpeech());
	else if (cmd == "is_speaking") {
		boolean spk = 0;
		error_status_t rc = p_isSpeaking(&spk);
		char extra[32];
		sprintf(extra, "speaking=%d", spk ? 1 : 0);
		r = fmt_rc(rc, extra);
	} else if (cmd == "quit") { quit = true; r = "OK"; }
	else r = "ERR unknown";
	return r;
}

static LRESULT CALLBACK main_wp(HWND h, UINT m, WPARAM w, LPARAM l) {
	if (m == WM_GETOBJECT && static_cast<long>(l) == UiaRootObjectId) {
		return UiaReturnRawElementProvider(h, w, l, static_cast<IRawElementProviderSimple *>(GameProv::get(0)));
	}
	if (m == WM_KEYDOWN) {
		if (w == VK_TAB || w == VK_DOWN) {
			g_focus_id = (g_focus_id % 3) + 1;
			GameProv::get(g_focus_id)->SetFocus();
			return 0;
		}
		if (w == VK_UP) {
			g_focus_id = (g_focus_id == 1) ? 3 : (g_focus_id - 1);
			GameProv::get(g_focus_id)->SetFocus();
			return 0;
		}
	}
	if (m == E2E_WM_APP_CMD) { e2e::StdinHarness::handle_wm_cmd(l, on_cmd, nullptr); return 0; }
	if (m == WM_DESTROY) { PostQuitMessage(0); return 0; }
	return DefWindowProcW(h, m, w, l);
}

int wmain() {
	e2e::init_stdio();
	InitializeCriticalSection(&g_marks_cs);
	CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
	HINSTANCE hi = GetModuleHandleW(nullptr);
	WNDCLASSEXW wc{};
	wc.cbSize = sizeof(wc);
	wc.lpfnWndProc = main_wp;
	wc.hInstance = hi;
	wc.lpszClassName = L"E2E_SELFVOICE_GAME";
	RegisterClassExW(&wc);
	g_hwnd = CreateWindowExW(
		0, L"E2E_SELFVOICE_GAME", L"Self Voicing Game", WS_OVERLAPPEDWINDOW,
		CW_USEDEFAULT, CW_USEDEFAULT, 420, 240, nullptr, nullptr, hi, nullptr
	);
	ShowWindow(g_hwnd, SW_SHOW);
	UpdateWindow(g_hwnd);
	e2e::StdinHarness harness(g_hwnd);
	harness.start();
	e2e::emit_ready(g_hwnd);
	MSG msg;
	while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	if (g_dll) FreeLibrary(g_dll);
	DeleteCriticalSection(&g_marks_cs);
	return 0;
}
"""
	game_dir = tmp_path / "game"
	game_dir.mkdir()
	shutil.copy2(wine_bins.controller_dll_64, game_dir / wine_bins.controller_dll_64.name)
	exe = _compile_cxx_pe(
		wine_desktop.toolchain,
		game_dir,
		"game_selfvoice_64",
		src,
		("-lole32", "-loleaut32", "-luuid", "-luiautomationcore", "-luser32", "-lgdi32"),
	)

	game = wine_desktop.start_app(exe, prefix=wine_prefix, title="Self Voicing Game")
	_activate_foreground(game)
	launch = wine_desktop.start_nvda(SESSION_CONFIG, env=TIMED_SPEECH)
	_wait_fragments(wine_desktop, "Self Voicing Game", "Resume Game button", since=0, timeout=STARTUP_TIMEOUT)

	assert "v1=1 v2=1 v3=1" in game.cmd("load")
	assert _parse_rc(game.cmd("test_running"))[0] == 0
	rc_pid, extra_pid = _parse_rc(game.cmd("get_pid"))
	assert rc_pid == 0 and int(extra_pid.get("pid", "0")) == launch.process.pid

	assert _parse_rc(game.cmd("set_mark_cb 1"))[0] == 0
	game.cmd("clear_marks")
	assert (
		_parse_rc(game.cmd("speak_ssml_sync <speak><mark name='title'/>Intro<mark name='ready'/></speak>"))[0]
		== 0
	)
	assert game.cmd("get_marks") == "marks=title,ready"

	bmark = braille_recorder.mark()
	assert _parse_rc(game.cmd("braille Press Enter"))[0] == 0
	braille_recorder.wait_for("Press Enter", since=bmark)

	smark = wine_desktop.mark()
	wine_desktop.press("Insert+shift+s")
	wine_desktop.expect("Sleep mode on", since=smark)

	quiet_mark = wine_desktop.mark()
	wine_desktop.press("Tab")
	time.sleep(SETTLE)
	assert wine_desktop.spoken_since(quiet_mark) == []

	bmark_hp = braille_recorder.mark()
	assert _parse_rc(game.cmd("speak_big 250"))[0] == 0
	assert _parse_rc(game.cmd("braille HP 100"))[0] == 0
	braille_recorder.wait_for("HP 100", since=bmark_hp)
	saw_spk = False
	deadline = time.monotonic() + 4.0
	while time.monotonic() < deadline:
		rc_s, extra_s = _parse_rc(game.cmd("is_speaking"))
		assert rc_s == 0
		if extra_s.get("speaking") == "1":
			saw_spk = True
			break
		time.sleep(0.05)
	assert saw_spk
	assert _parse_rc(game.cmd("cancel"))[0] == 0
	time.sleep(SETTLE)
	rc_idle, extra_idle = _parse_rc(game.cmd("is_speaking"))
	assert rc_idle == 0 and extra_idle.get("speaking") == "0"

	off_mark = wine_desktop.mark()
	wine_desktop.press("Insert+shift+s")
	wine_desktop.expect("Sleep mode off", since=off_mark)
	_step_fragment(wine_desktop, "Down", "Quit Game button")

	_close_and_check(wine_desktop, launch)


# T4-04
def test_e2eProtonStyleContainerLaunchWithBundledController(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	proton_prefix: ProtonPrefix,
	braille_recorder: BrailleRecorder,
) -> None:
	"""T4-04: Proton bwrap container runs bundled 32/64-bit apps + Win32 UI seamlessly."""
	exe32 = _copy_app_bundle(
		proton_prefix.home / "app32",
		wine_bins.controller_app_32,
		wine_bins.controller_dll_32,
	)
	exe64 = _copy_app_bundle(
		proton_prefix.home / "app64",
		wine_bins.controller_app_64,
		wine_bins.controller_dll_64,
	)
	msaa64 = _copy_app_bundle(
		proton_prefix.home / "app64",
		wine_bins.win32_msaa_64,
		dll=None,
	)

	launch = wine_desktop.start_nvda(SESSION_CONFIG, env=TIMED_SPEECH, isolate=False)
	_wait_for_linda_ready(wine_desktop, launch)

	mux = _ProtonContainerMux(
		proton_prefix,
		[
			(exe32, ("--no-hwnd",), None),
			(exe64, ("--no-hwnd",), None),
			(msaa64, (), "Win32 MSAA Test App"),
		],
		bins_root=wine_bins.root,
		extra_binds=(),
		work_dir=proton_prefix.home,
	)
	wine_desktop._wine_apps.extend(mux.apps)
	ctrl32, ctrl64, msaa = mux.apps
	ctrl32.wait_ready(timeout=20.0)
	ctrl64.wait_ready(timeout=20.0)
	msaa.wait_ready(timeout=20.0)

	ui_mark = wine_desktop.mark()
	msaa.activate(timeout=10.0)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me button", since=ui_mark)
	_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")
	_step_fragment(wine_desktop, "space", "checked")

	assert "v1=1 v2=1 v3=1" in ctrl32.cmd("load")
	assert "v1=1 v2=1 v3=1" in ctrl64.cmd("load")
	assert _parse_rc(ctrl32.cmd("test_running"))[0] == 0
	assert _parse_rc(ctrl64.cmd("test_running"))[0] == 0

	smark = wine_desktop.mark()
	bmark = braille_recorder.mark()
	assert _parse_rc(ctrl32.cmd("speak Proton container 32"))[0] == 0
	assert _parse_rc(ctrl64.cmd("speak Proton container 64"))[0] == 0
	assert _parse_rc(ctrl64.cmd("braille Proton 64"))[0] == 0
	_wait_fragments(wine_desktop, "Proton container 32", "Proton container 64", since=smark)
	braille_recorder.wait_for("Proton 64", since=bmark)

	assert _parse_rc(ctrl64.cmd("set_mark_cb 1"))[0] == 0
	ctrl64.cmd("clear_marks")
	assert _parse_rc(ctrl64.cmd("speak_ssml -1 0 0 <speak>Go<mark name='p1'/>Done</speak>"))[0] == 0
	assert ctrl64.cmd("get_marks") == "marks=p1"

	_close_and_check(wine_desktop, launch)


# T4-05
def test_e2eMixedLinuxAndWindowsDesktopWorkflow(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T4-05: GTK, Terminal, Firefox, Wine MSAA, WineDocument, and Linda Settings GUI coexist."""
	_require_browse_libs_no_skip()

	gtk_app = wine_desktop.session.startApp(
		wine_desktop.session.fixture("gtkFixture"),
		title="Fixture window",
	)
	assert gtk_app.stdout is not None
	assert gtk_app.stdout.readline() == "ready\n"

	wine_desktop.session.startApp(
		wine_desktop.session.fixture("terminal"),
		title="Terminal fixture",
	)
	ff = webSession.startFirefox(wine_desktop.session, "usable.html")
	webSession.waitForDocument("Usable page")

	msaa = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	doc = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)

	desktopSession.activate("Fixture window")
	launch = wine_desktop.start_nvda(webSession.BROWSE_CONFIG, env=TIMED_SPEECH)
	_wait_fragments(wine_desktop, "Fixture window", "Press me button", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")
	_step_fragment(wine_desktop, "Tab", "Size grouping")
	_step_fragment(wine_desktop, "Tab", "Colour:", "combo box")
	_step_fragment(wine_desktop, "Tab", "Name:", "Alice")
	_type_timed(wine_desktop, "Bob")

	m_term = wine_desktop.mark()
	desktopSession.activate("Terminal fixture")
	_wait_fragments(wine_desktop, "Terminal fixture", "terminal $", since=m_term)
	t_term = wine_desktop.mark()
	wine_desktop.type_text("echo hi")
	wine_desktop.press("Return")
	_wait_fragments(wine_desktop, "hi", "$", since=t_term)

	assert ff.window is not None
	m_ff = wine_desktop.mark()
	desktopSession.activate(ff.window)
	launch.waitForLog("Buffer rendered", timeout=STARTUP_TIMEOUT)
	_wait_fragments(wine_desktop, "Usable page", since=m_ff)
	_step_fragment(wine_desktop, "control+Home", "heading level 1", "Welcome")
	_step_fragment(wine_desktop, "h", "News", "heading level 2")

	m_msaa = _switch_to_wine(wine_desktop, msaa)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", since=m_msaa)
	_step_fragment(wine_desktop, "Insert+control+F1", "win 32 msaa  64 dot exe is currently running")
	_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")

	m_doc = _switch_to_wine(wine_desktop, doc)
	_wait_fragments(wine_desktop, "Sample Accessible Document", since=m_doc)
	_step_fragment(wine_desktop, "control+Home", "Welcome Document")
	_step_fragment(wine_desktop, "h", "Polish", "Unicode Section", "heading level 2")
	_step_fragment(wine_desktop, "t", "Users Table")

	_step_fragment(wine_desktop, "Insert+n", "Preferences sub Menu P 1 of 9")
	_step_fragment(wine_desktop, "Return", "Settings...")
	_step_fragment(wine_desktop, "Return", "Linda Settings: General (normal configuration) dialog")
	_step_fragment(wine_desktop, "Escape", "Sample Accessible Document")

	_step_fragment(wine_desktop, "Insert+q", "Exit Linda dialog")
	wine_desktop.press("Return")
	launch.waitForExit(10.0)
	assert launch.process.returncode == 0, launch.describe()

	_close_and_check(wine_desktop, launch)


# T4-06
def test_e2eFreshPrefixZeroTouchSetupAndRebootPersistence(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""T4-06: Live auto-discovery on fresh prefix and persistent --setup-wine across prefix restarts."""
	pfx2 = tmp_path / "pfx_setup"
	shutil.copytree(wine_prefix, pfx2, symlinks=True)

	try:
		launch = wine_desktop.start_nvda(SESSION_CONFIG)
		launch.waitForLog("NVDA initialized", STARTUP_TIMEOUT)

		mark1 = wine_desktop.mark()
		msaa = wine_desktop.start_app(
			wine_bins.win32_msaa_64,
			prefix=wine_prefix,
			title="Win32 MSAA Test App",
		)
		_activate_foreground(msaa)
		_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me button", since=mark1, timeout=15.0)
		_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")
		msaa.close()

		setup_cmd = [
			sys.executable,
			str(harness.ROOT / "source" / "linda.py"),
			"--setup-wine",
			str(pfx2),
		]
		res = subprocess.run(setup_cmd, capture_output=True, text=True, check=False)
		assert res.returncode == 0, res.stdout + res.stderr

		ctrl32 = wine_desktop.start_app(
			wine_bins.controller_app_32,
			"--no-hwnd",
			prefix=pfx2,
			wait_win=False,
		)
		assert "v1=1" in ctrl32.cmd("load")
		assert _parse_rc(ctrl32.cmd("test_running"))[0] == 0
		cmark = wine_desktop.mark()
		assert _parse_rc(ctrl32.cmd("speak Setup prefix ok"))[0] == 0
		wine_desktop.expect("Setup prefix ok", since=cmark)

		mark2 = wine_desktop.mark()
		uia1 = wine_desktop.start_app(
			wine_bins.uia_controls_64,
			prefix=pfx2,
			title="UIA Controls Test App",
		)
		_activate_foreground(uia1)
		_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit button", since=mark2, timeout=15.0)
		ctrl32.close()
		uia1.close()
		flush_wineserver(wine_desktop.toolchain, pfx2, timeout=10.0, kill_on_timeout=True)

		mark3 = wine_desktop.mark()
		uia2 = wine_desktop.start_app(
			wine_bins.uia_controls_64,
			prefix=pfx2,
			title="UIA Controls Test App",
		)
		_activate_foreground(uia2)
		_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit button", since=mark3, timeout=15.0)
		_step_fragment(wine_desktop, "Tab", "Accept terms check box not checked")

		_close_and_check(wine_desktop, launch)
	finally:
		flush_wineserver(wine_desktop.toolchain, pfx2, timeout=10.0, kill_on_timeout=True)


# T4-07
def test_e2e32BitLegacyAnd64BitModernAppsSideBySide(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	braille_recorder: BrailleRecorder,
) -> None:
	"""T4-07: 32-bit MSAA+Controller and 64-bit UIA+Document apps work together in one WoW64 prefix."""
	with _with_table_keys_stand_in(wine_desktop):
		msaa32 = wine_desktop.start_app(
			wine_bins.win32_msaa_32,
			prefix=wine_prefix,
			title="Win32 MSAA Test App",
		)
		ctrl32 = wine_desktop.start_app(
			wine_bins.controller_app_32,
			"--no-hwnd",
			prefix=wine_prefix,
			wine_path=[wine_bins.dll_dir],
			wait_win=False,
		)
		uia64 = wine_desktop.start_app(
			wine_bins.uia_controls_64,
			prefix=wine_prefix,
			title="UIA Controls Test App",
		)
		doc64 = wine_desktop.start_app(
			wine_bins.uia_document_64,
			prefix=wine_prefix,
			title="UIA Document Test App",
		)

		_activate_foreground(msaa32)
		launch = wine_desktop.start_nvda(webSession.BROWSE_CONFIG)
		_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

		_step_fragment(wine_desktop, "Insert+control+F1", "win 32 msaa  32 dot exe is currently running")
		f_ed = wine_desktop.mark()
		msaa32.cmd("focus edit")
		_wait_fragments(wine_desktop, "Name:", "Alice", since=f_ed)
		wine_desktop.press("Home", "shift+End", "control+c")

		sw_uia = _switch_to_wine(wine_desktop, uia64)
		_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit", since=sw_uia)
		_step_fragment(wine_desktop, "Insert+control+F1", "uia controls  64 dot exe is currently running")

		f_cell = wine_desktop.mark()
		uia64.cmd("focus cell_0_0")
		_wait_fragments(wine_desktop, "CPU", "Metric", since=f_cell)

		assert "v1=1" in ctrl32.cmd("load")
		cmark = wine_desktop.mark()
		bmark = braille_recorder.mark()
		assert _parse_rc(ctrl32.cmd("speak Alert from legacy app"))[0] == 0
		assert _parse_rc(ctrl32.cmd("braille 32-bit OK"))[0] == 0
		wine_desktop.expect("Alert from legacy app", since=cmark)
		braille_recorder.wait_for("32-bit OK", since=bmark)

		sw_doc = _switch_to_wine(wine_desktop, doc64)
		_wait_fragments(wine_desktop, "Sample Accessible Document", since=sw_doc)
		_step_fragment(wine_desktop, "Insert+control+F1", "uia document  64 dot exe is currently running")
		wine_desktop.press("control+Home")
		_step_fragment(wine_desktop, "h", "Polish", "Unicode Section")
		_step_fragment(wine_desktop, "t", "Users Table")
		_step_fragment(wine_desktop, "control+alt+Right", "column 2", "Role")

		_close_and_check(wine_desktop, launch, ignoring=("stderr",))


# T4-08
def test_e2eMultilingualUnicodeRichTextAndDocumentWorkflow(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	braille_recorder: BrailleRecorder,
	tmp_path: Path,
) -> None:
	"""T4-08: Multilingual RichEdit + UIA document, CLDR emoji, lang switching, braille, and password safety."""
	braille_recorder.cols = 80
	cfg = tmp_path / "lang_nvda.ini"
	cfg.write_text(
		SESSION_CONFIG.read_text(encoding="utf-8").replace(
			"[speech]\n",
			"[speech]\n\tautoLanguageSwitching = True\n",
		),
		encoding="utf-8",
	)

	msaa64 = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	doc64 = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	_activate_foreground(msaa64)
	launch = wine_desktop.start_nvda(cfg, env=TIMED_SPEECH)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	rmark = wine_desktop.mark()
	msaa64.cmd("focus richedit")
	_wait_fragments(wine_desktop, "Bold Normal Italic", since=rmark)
	wine_desktop.press("control+Home")
	lmark = _step_fragment(
		wine_desktop,
		"Insert+Up",
		"Bold Normal Italic Red",
		"zażółć gęślą jaźń",
		"中文",
	)
	_step_fragment(wine_desktop, "Down", "日本語", "grinning face")
	assert not any("\ufffd" in s for s in wine_desktop.spoken_since(lmark))

	wine_desktop.press("control+Home")
	_step_fragment(wine_desktop, "Insert+f", "bold")
	_step_fragment(wine_desktop, "control+shift+Right", "Bold", "selected")
	bmark = braille_recorder.mark()
	_step_fragment(wine_desktop, "Insert+shift+Up", "Bold")
	braille_recorder.wait_for("Bold", since=bmark)

	wine_desktop.press("Home")
	_step_fragment(wine_desktop, "KP_Up", "Bold")
	_step_fragment(wine_desktop, "KP_Down", "B")
	_step_fragment(wine_desktop, "KP_Next", "o")
	_step_fragment(wine_desktop, "KP_Right", "Normal")
	wine_desktop.press("control+End")
	_step_fragment(wine_desktop, "Left", "grinning face")

	pmark = wine_desktop.mark()
	msaa64.cmd("focus password")
	_wait_fragments(wine_desktop, "edit", "protected", since=pmark)
	wine_desktop.press("Home", "shift+End", "BackSpace")
	tmark = wine_desktop.mark()
	wine_desktop.type_text(SECRET_MARKER)
	time.sleep(SETTLE)
	assert not any(SECRET_MARKER in s for s in wine_desktop.spoken_since(tmark))

	sw_doc = _switch_to_wine(wine_desktop, doc64)
	_wait_fragments(wine_desktop, "Sample Accessible Document", since=sw_doc)
	_step_fragment(wine_desktop, "control+Home", "Welcome Document")
	_step_fragment(wine_desktop, "2", "Polish", "Unicode Section")
	_step_fragment(wine_desktop, "Down", "Zażółć gęślą jaźń", "szeroko uśmiechnięta twarz")

	transcript_lines = launch.text("transcript.jsonl").splitlines()
	langs = [
		item.get("lang")
		for line in transcript_lines
		if line.strip()
		for data in (json.loads(line).get("data"),)
		if isinstance(data, list)
		for item in data
		if isinstance(item, dict) and "lang" in item
	]
	assert any(isinstance(lang, str) and lang.startswith("pl") for lang in langs), langs
	assert any(isinstance(lang, str) and lang.startswith("en") for lang in langs), langs
	assert any(any(c != 0 for c in rec.get("cells", [])) for rec in braille_recorder.records())

	_close_and_check(wine_desktop, launch, secret_markers=(SECRET_MARKER,))
