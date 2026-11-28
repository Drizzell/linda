"""Tier 3 cross-feature pairwise combinatorial E2E tests (T3-01..T3-16)."""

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
from .wine_session import BrailleRecorder, ProtonPrefix, WineApp, WineDesktop

SESSION_CONFIG = harness.HERE / "fixtures" / "sessionConfig" / "nvda.ini"
TIMED_SPEECH = {"LINDA_TRANSCRIPT_MODE": "timed", "LINDA_TRANSCRIPT_MS_PER_CHAR": "10"}
STARTUP_TIMEOUT = 60.0
STEP_TIMEOUT = 8.0
SETTLE = 0.4
FREEZE_RECORD = "Recovered from freeze"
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


def _step(desktop: WineDesktop, chord: str, *expected: str, timeout: float = STEP_TIMEOUT) -> int:
	mark = desktop.mark()
	desktop.press(chord)
	desktop.expect(*expected, since=mark, timeout=timeout)
	return mark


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


def _switch_to_wine(desktop: WineDesktop, app: WineApp, *, use_alt_tab_on_x11: bool = True) -> int:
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


def _switch_to_native(desktop: WineDesktop, title: str, *, use_alt_tab_on_x11: bool = True) -> int:
	mark = desktop.mark()
	if desktopSession.compositor() is None and use_alt_tab_on_x11:
		desktop.press("alt+Tab")
		deadline = time.monotonic() + STEP_TIMEOUT
		while time.monotonic() < deadline:
			if desktopSession.activeTopLevelNames() == [title]:
				return mark
			time.sleep(0.05)
		raise AssertionError(f"Alt+Tab did not activate native window {title!r}")
	desktopSession.activate(title)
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
# Tier 3: Cross-Feature Pairwise Combinations (T3-01..T3-16)
# ---------------------------------------------------------------------------


# T3-01
def test_concurrent32And64BitAppsSwitchAndInspect(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""F6+F8+F11: 32-bit and 64-bit Win32 apps switch cleanly and report distinct identities."""
	app32 = wine_desktop.start_app(
		wine_bins.win32_msaa_32,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	app64 = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app32)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me button", since=0, timeout=STARTUP_TIMEOUT)

	mark32 = _step_fragment(wine_desktop, "Insert+control+F1", "win 32 msaa  32 dot exe is currently running")
	spoken32 = wine_desktop.spoken_since(mark32)
	assert not any("preloader" in s.lower() or "wineserver" in s.lower() for s in spoken32), spoken32
	_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")
	_step_fragment(wine_desktop, "Insert+Tab", "Enable sound", "check box", "not checked")

	sw = _switch_to_wine(wine_desktop, app64)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me button", since=sw)
	assert app64.cmd("is_foreground") == "1"

	mark64 = _step_fragment(wine_desktop, "Insert+control+F1", "win 32 msaa  64 dot exe is currently running")
	spoken64 = wine_desktop.spoken_since(mark64)
	assert not any("preloader" in s.lower() or "wineserver" in s.lower() for s in spoken64), spoken64
	_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")
	_step_fragment(wine_desktop, "Insert+Tab", "Enable sound", "check box", "not checked")

	_close_and_check(wine_desktop, launch)


# T3-02
def test_mixedMsaaAndUiaControlsInSingleWindow(
	wine_desktop: WineDesktop,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""F7+F9: Single window mixing Win32 MSAA controls and child UIA Toggle/Table traverses cleanly."""
	src = r"""
#include "common.h"
#include <commctrl.h>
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

static HWND g_main = nullptr, g_btn = nullptr, g_uia_panel = nullptr, g_status = nullptr;
static int g_focus_id = 0;  // 0=none, 2=chk, 4=cell_0_0
static ToggleState g_chk_state = ToggleState_Off;

class MixProvider final :
	public IRawElementProviderSimple,
	public IRawElementProviderFragment,
	public IRawElementProviderFragmentRoot,
	public IToggleProvider,
	public IGridProvider,
	public ITableProvider,
	public IGridItemProvider,
	public ITableItemProvider {
public:
	explicit MixProvider(int id) : m_ref(1), m_id(id) {}
	~MixProvider() = default;

	static MixProvider *get(int id);

	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) return E_POINTER;
		if (riid == IID_IUnknown || riid == IID_IRawElementProviderSimple) {
			*ppv = static_cast<IRawElementProviderSimple *>(this);
			AddRef();
			return S_OK;
		}
		if (riid == IID_IRawElementProviderFragment) {
			*ppv = static_cast<IRawElementProviderFragment *>(this);
			AddRef();
			return S_OK;
		}
		if (riid == IID_IRawElementProviderFragmentRoot && m_id == 1) {
			*ppv = static_cast<IRawElementProviderFragmentRoot *>(this);
			AddRef();
			return S_OK;
		}
		if (riid == IID_IToggleProvider && m_id == 2) {
			*ppv = static_cast<IToggleProvider *>(this);
			AddRef();
			return S_OK;
		}
		if ((riid == IID_IGridProvider || riid == IID_ITableProvider) && m_id == 3) {
			*ppv = (riid == IID_IGridProvider)
			           ? static_cast<void *>(static_cast<IGridProvider *>(this))
			           : static_cast<void *>(static_cast<ITableProvider *>(this));
			AddRef();
			return S_OK;
		}
		if ((riid == IID_IGridItemProvider || riid == IID_ITableItemProvider) && (m_id == 4 || m_id == 5)) {
			*ppv = (riid == IID_IGridItemProvider)
			           ? static_cast<void *>(static_cast<IGridItemProvider *>(this))
			           : static_cast<void *>(static_cast<ITableItemProvider *>(this));
			AddRef();
			return S_OK;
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
		if (pid == UIA_TogglePatternId && m_id == 2) *p = static_cast<IToggleProvider *>(this);
		else if (pid == UIA_GridPatternId && m_id == 3) *p = static_cast<IGridProvider *>(this);
		else if (pid == UIA_TablePatternId && m_id == 3) *p = static_cast<ITableProvider *>(this);
		else if (pid == UIA_GridItemPatternId && (m_id == 4 || m_id == 5)) *p = static_cast<IGridItemProvider *>(this);
		else if (pid == UIA_TableItemPatternId && (m_id == 4 || m_id == 5)) *p = static_cast<ITableItemProvider *>(this);
		if (*p) (*p)->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetPropertyValue(PROPERTYID pid, VARIANT *p) override {
		if (!p) return E_POINTER;
		VariantInit(p);
		if (pid == UIA_ControlTypePropertyId) {
			p->vt = VT_I4;
			if (m_id == 1) p->lVal = UIA_PaneControlTypeId;
			else if (m_id == 2) p->lVal = UIA_CheckBoxControlTypeId;
			else if (m_id == 3) p->lVal = UIA_TableControlTypeId;
			else if (m_id == 5) p->lVal = UIA_HeaderItemControlTypeId;
			else p->lVal = UIA_DataItemControlTypeId;
		} else if (pid == UIA_NamePropertyId) {
			p->vt = VT_BSTR;
			if (m_id == 1) p->bstrVal = SysAllocString(L"UIA Panel");
			else if (m_id == 2) p->bstrVal = SysAllocString(L"Enable grid");
			else if (m_id == 3) p->bstrVal = SysAllocString(L"Metrics");
			else if (m_id == 5) p->bstrVal = SysAllocString(L"Metric");
			else p->bstrVal = SysAllocString(L"CPU");
		} else if (pid == UIA_IsControlElementPropertyId || pid == UIA_IsContentElementPropertyId ||
		           pid == UIA_IsEnabledPropertyId) {
			p->vt = VT_BOOL;
			p->boolVal = VARIANT_TRUE;
		} else if (pid == UIA_IsKeyboardFocusablePropertyId) {
			p->vt = VT_BOOL;
			p->boolVal = (m_id == 2 || m_id == 4) ? VARIANT_TRUE : VARIANT_FALSE;
		} else if (pid == UIA_HasKeyboardFocusPropertyId) {
			p->vt = VT_BOOL;
			p->boolVal = (::GetFocus() == g_uia_panel && g_focus_id == m_id) ? VARIANT_TRUE : VARIANT_FALSE;
		} else if (pid == UIA_NativeWindowHandlePropertyId && m_id == 1) {
			p->vt = VT_I4;
			p->lVal = static_cast<LONG>(reinterpret_cast<intptr_t>(g_uia_panel));
		} else if (pid == UIA_ToggleToggleStatePropertyId && m_id == 2) {
			p->vt = VT_I4;
			p->lVal = g_chk_state;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_HostRawElementProvider(IRawElementProviderSimple **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		if (m_id == 1 && g_uia_panel) return UiaHostProviderFromHwnd(g_uia_panel, p);
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE Navigate(enum NavigateDirection dir, IRawElementProviderFragment **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		int target = 0;
		if (m_id == 1) {
			if (dir == NavigateDirection_FirstChild) target = 2;
			else if (dir == NavigateDirection_LastChild) target = 3;
		} else if (m_id == 2) {
			if (dir == NavigateDirection_Parent) target = 1;
			else if (dir == NavigateDirection_NextSibling) target = 3;
		} else if (m_id == 3) {
			if (dir == NavigateDirection_Parent) target = 1;
			else if (dir == NavigateDirection_PreviousSibling) target = 2;
			else if (dir == NavigateDirection_FirstChild) target = 5;
			else if (dir == NavigateDirection_LastChild) target = 4;
		} else if (m_id == 5) {
			if (dir == NavigateDirection_Parent) target = 3;
			else if (dir == NavigateDirection_NextSibling) target = 4;
		} else if (m_id == 4) {
			if (dir == NavigateDirection_Parent) target = 3;
			else if (dir == NavigateDirection_PreviousSibling) target = 5;
		}
		if (target > 0) {
			*p = static_cast<IRawElementProviderFragment *>(get(target));
			(*p)->AddRef();
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetRuntimeId(SAFEARRAY **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		if (m_id == 1) return S_OK;
		SAFEARRAY *sa = SafeArrayCreateVector(VT_I4, 0, 2);
		LONG i0 = 0, i1 = 1;
		int v0 = UiaAppendRuntimeId, v1 = m_id;
		SafeArrayPutElement(sa, &i0, &v0);
		SafeArrayPutElement(sa, &i1, &v1);
		*p = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_BoundingRectangle(struct UiaRect *p) override {
		if (!p) return E_POINTER;
		RECT rc{};
		GetWindowRect(g_uia_panel, &rc);
		p->left = static_cast<double>(rc.left + 8);
		p->top = static_cast<double>(rc.top + (m_id - 1) * 24);
		p->width = 220.0;
		p->height = 22.0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetEmbeddedFragmentRoots(SAFEARRAY **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE SetFocus() override {
		if (m_id != 2 && m_id != 4) return E_INVALIDARG;
		g_focus_id = m_id;
		if (::GetFocus() != g_uia_panel) ::SetFocus(g_uia_panel);
		UiaRaiseAutomationEvent(static_cast<IRawElementProviderSimple *>(this), UIA_AutomationFocusChangedEventId);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_FragmentRoot(IRawElementProviderFragmentRoot **p) override {
		if (!p) return E_POINTER;
		*p = static_cast<IRawElementProviderFragmentRoot *>(get(1));
		(*p)->AddRef();
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE ElementProviderFromPoint(double, double, IRawElementProviderFragment **p) override {
		if (!p) return E_POINTER;
		*p = static_cast<IRawElementProviderFragment *>(get(1));
		(*p)->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetFocus(IRawElementProviderFragment **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		if (g_focus_id == 2 || g_focus_id == 4) {
			*p = static_cast<IRawElementProviderFragment *>(get(g_focus_id));
			(*p)->AddRef();
		}
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE Toggle() override {
		VARIANT ov{}, nv{};
		ov.vt = VT_I4;
		ov.lVal = g_chk_state;
		g_chk_state = (g_chk_state == ToggleState_On) ? ToggleState_Off : ToggleState_On;
		nv.vt = VT_I4;
		nv.lVal = g_chk_state;
		UiaRaiseAutomationPropertyChangedEvent(
			static_cast<IRawElementProviderSimple *>(this), UIA_ToggleToggleStatePropertyId, ov, nv
		);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_ToggleState(enum ToggleState *p) override {
		if (!p) return E_POINTER;
		*p = g_chk_state;
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE GetItem(int row, int col, IRawElementProviderSimple **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		if (col == 0 && (row == 0 || row == 1)) {
			*p = static_cast<IRawElementProviderSimple *>(get(row == 0 ? 5 : 4));
			(*p)->AddRef();
			return S_OK;
		}
		return E_INVALIDARG;
	}
	HRESULT STDMETHODCALLTYPE get_RowCount(int *p) override { if (!p) return E_POINTER; *p = 2; return S_OK; }
	HRESULT STDMETHODCALLTYPE get_ColumnCount(int *p) override { if (!p) return E_POINTER; *p = 1; return S_OK; }
	HRESULT STDMETHODCALLTYPE GetRowHeaders(SAFEARRAY **p) override {
		if (!p) return E_POINTER;
		*p = SafeArrayCreateVector(VT_UNKNOWN, 0, 0);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetColumnHeaders(SAFEARRAY **p) override {
		if (!p) return E_POINTER;
		SAFEARRAY *sa = SafeArrayCreateVector(VT_UNKNOWN, 0, 1);
		LONG idx = 0;
		auto *hdr = static_cast<IRawElementProviderSimple *>(get(5));
		SafeArrayPutElement(sa, &idx, hdr);
		*p = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_RowOrColumnMajor(enum RowOrColumnMajor *p) override {
		if (!p) return E_POINTER;
		*p = RowOrColumnMajor_RowMajor;
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE get_Row(int *p) override {
		if (!p) return E_POINTER;
		*p = (m_id == 5) ? 0 : 1;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_Column(int *p) override { if (!p) return E_POINTER; *p = 0; return S_OK; }
	HRESULT STDMETHODCALLTYPE get_RowSpan(int *p) override { if (!p) return E_POINTER; *p = 1; return S_OK; }
	HRESULT STDMETHODCALLTYPE get_ColumnSpan(int *p) override { if (!p) return E_POINTER; *p = 1; return S_OK; }
	HRESULT STDMETHODCALLTYPE get_ContainingGrid(IRawElementProviderSimple **p) override {
		if (!p) return E_POINTER;
		*p = static_cast<IRawElementProviderSimple *>(get(3));
		(*p)->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetRowHeaderItems(SAFEARRAY **p) override {
		if (!p) return E_POINTER;
		*p = SafeArrayCreateVector(VT_UNKNOWN, 0, 0);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetColumnHeaderItems(SAFEARRAY **p) override {
		if (!p) return E_POINTER;
		if (m_id == 4) return GetColumnHeaders(p);
		*p = SafeArrayCreateVector(VT_UNKNOWN, 0, 0);
		return S_OK;
	}

private:
	std::atomic<LONG> m_ref;
	int m_id;
};

static MixProvider *g_provs[6] = {};
MixProvider *MixProvider::get(int id) {
	if (!g_provs[id]) g_provs[id] = new MixProvider(id);
	return g_provs[id];
}

static LRESULT CALLBACK uia_wp(HWND h, UINT m, WPARAM w, LPARAM l) {
	if (m == WM_GETOBJECT && static_cast<long>(l) == UiaRootObjectId) {
		return UiaReturnRawElementProvider(h, w, l, static_cast<IRawElementProviderSimple *>(MixProvider::get(1)));
	}
	if (m == WM_SETFOCUS) {
		if (g_focus_id == 0) g_focus_id = 2;
		UiaRaiseAutomationEvent(
			static_cast<IRawElementProviderSimple *>(MixProvider::get(g_focus_id)),
			UIA_AutomationFocusChangedEventId
		);
		return 0;
	}
	if (m == WM_GETDLGCODE) {
		return DLGC_WANTTAB | DLGC_WANTCHARS | DLGC_WANTARROWS;
	}
	if (m == WM_KEYDOWN) {
		if (w == VK_TAB) {
			if (GetKeyState(VK_SHIFT) & 0x8000) {
				if (g_focus_id == 4) {
					MixProvider::get(2)->SetFocus();
				} else {
					g_focus_id = 0;
					SetFocus(g_btn);
				}
			} else {
				if (g_focus_id == 2) {
					MixProvider::get(4)->SetFocus();
				} else {
					g_focus_id = 0;
					SetFocus(g_btn);
				}
			}
			return 0;
		}
		if (w == VK_SPACE && g_focus_id == 2) {
			MixProvider::get(2)->Toggle();
			return 0;
		}
	}
	return DefWindowProcW(h, m, w, l);
}

static const std::string &on_cmd(const std::string &line, bool &quit, void *) {
	static std::string r;
	std::string cmd, arg;
	e2e::split_command(line, cmd, arg);
	if (cmd == "ping") r = "OK";
	else if (cmd == "is_foreground") r = (GetForegroundWindow() == g_main) ? "OK 1" : "OK 0";
	else if (cmd == "focus" && arg == "cell_0_0") { MixProvider::get(4)->SetFocus(); r = "OK"; }
	else if (cmd == "quit") { quit = true; r = "OK"; }
	else r = "ERR unknown";
	return r;
}

static LRESULT CALLBACK main_wp(HWND h, UINT m, WPARAM w, LPARAM l) {
	if (m == WM_CREATE) {
		HINSTANCE hi = GetModuleHandleW(nullptr);
		g_btn = CreateWindowExW(
			0, L"BUTTON", L"Save Toolbar", WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON,
			12, 12, 140, 28, h, (HMENU)1, hi, nullptr
		);
		g_uia_panel = CreateWindowExW(
			0, L"E2E_UIA_PANEL", L"UIA Panel", WS_CHILD | WS_VISIBLE | WS_TABSTOP,
			12, 48, 280, 120, h, (HMENU)2, hi, nullptr
		);
		g_status = CreateWindowExW(
			0, STATUSCLASSNAMEW, L"Ready", WS_CHILD | WS_VISIBLE,
			0, 0, 0, 0, h, (HMENU)3, hi, nullptr
		);
		SetFocus(g_btn);
		return 0;
	}
	if (m == E2E_WM_APP_CMD) { e2e::StdinHarness::handle_wm_cmd(l, on_cmd, nullptr); return 0; }
	if (m == WM_DESTROY) { PostQuitMessage(0); return 0; }
	return DefWindowProcW(h, m, w, l);
}

int wmain() {
	e2e::init_stdio();
	CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
	INITCOMMONCONTROLSEX icc{sizeof(icc), ICC_BAR_CLASSES};
	InitCommonControlsEx(&icc);
	HINSTANCE hi = GetModuleHandleW(nullptr);
	WNDCLASSEXW uwc{};
	uwc.cbSize = sizeof(uwc);
	uwc.lpfnWndProc = uia_wp;
	uwc.hInstance = hi;
	uwc.lpszClassName = L"E2E_UIA_PANEL";
	RegisterClassExW(&uwc);
	WNDCLASSEXW mwc{};
	mwc.cbSize = sizeof(mwc);
	mwc.lpfnWndProc = main_wp;
	mwc.hInstance = hi;
	mwc.lpszClassName = L"E2E_MIX_MAIN";
	RegisterClassExW(&mwc);
	g_main = CreateWindowExW(
		0, L"E2E_MIX_MAIN", L"Mixed MSAA UIA App", WS_OVERLAPPEDWINDOW,
		CW_USEDEFAULT, CW_USEDEFAULT, 420, 260, nullptr, nullptr, hi, nullptr
	);
	ShowWindow(g_main, SW_SHOW);
	UpdateWindow(g_main);
	e2e::StdinHarness harness(g_main);
	harness.start();
	e2e::emit_ready(g_main);
	MSG msg;
	while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
		if (GetFocus() == g_uia_panel && msg.hwnd == g_uia_panel &&
		    (msg.message == WM_KEYDOWN || msg.message == WM_KEYUP || msg.message == WM_CHAR)) {
			TranslateMessage(&msg);
			DispatchMessageW(&msg);
		} else if (!IsDialogMessageW(g_main, &msg)) {
			TranslateMessage(&msg);
			DispatchMessageW(&msg);
		}
	}
	return 0;
}
"""
	exe = _compile_cxx_pe(
		wine_desktop.toolchain,
		tmp_path,
		"mixed_msaa_uia_64",
		src,
		("-lole32", "-loleaut32", "-luuid", "-luiautomationcore", "-lcomctl32", "-luser32", "-lgdi32"),
	)
	app = wine_desktop.start_app(exe, prefix=wine_prefix, title="Mixed MSAA UIA App")
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(
		wine_desktop, "Mixed MSAA UIA App", "Save Toolbar button", since=0, timeout=STARTUP_TIMEOUT
	)

	tab_mark = _step_fragment(wine_desktop, "Tab", "Enable grid", "check box", "not checked")
	time.sleep(SETTLE)
	tab_spoken = wine_desktop.spoken_since(tab_mark)
	assert sum("Enable grid" in s for s in tab_spoken) == 1, tab_spoken

	tog_mark = _step_fragment(wine_desktop, "space", "checked")
	time.sleep(SETTLE)
	tog_spoken = wine_desktop.spoken_since(tog_mark)
	assert sum("checked" in s for s in tog_spoken) == 1, tog_spoken

	cell_mark = wine_desktop.mark()
	app.cmd("focus cell_0_0")
	_wait_fragments(wine_desktop, "CPU", "Metric", since=cell_mark)

	_step_fragment(wine_desktop, "Tab", "Save Toolbar button")
	_step_fragment(wine_desktop, "Insert+End", "Ready")
	_step_fragment(wine_desktop, "Insert+KP_Begin", "Save Toolbar")
	_step_fragment(wine_desktop, "Insert+KP_Up", "Mixed MSAA UIA App")

	_close_and_check(wine_desktop, launch)


# T3-03
def test_browseModePageAlongsideControllerClientSpeech(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	braille_recorder: BrailleRecorder,
) -> None:
	"""F4+F12+F13: Browse mode navigation coexists with Controller SSML and braille output."""
	doc = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	ctrl = wine_desktop.start_app(
		wine_bins.controller_app_64,
		"--no-hwnd",
		prefix=wine_prefix,
		wine_path=[wine_bins.dll_dir],
		wait_win=False,
	)
	_activate_foreground(doc)
	launch = wine_desktop.start_nvda(webSession.BROWSE_CONFIG, env=TIMED_SPEECH)
	_wait_fragments(wine_desktop, "Sample Accessible Document", since=0, timeout=STARTUP_TIMEOUT)

	assert "v1=1" in ctrl.cmd("load")
	assert _parse_rc(ctrl.cmd("test_running"))[0] == 0

	wine_desktop.press("control+Home")
	_step_fragment(wine_desktop, "h", "Polish", "Unicode Section", "heading level 2")

	cmark = wine_desktop.mark()
	bmark = braille_recorder.mark()
	rc_ssml, _ = _parse_rc(
		ctrl.cmd('speak_ssml -1 0 1 <speak>Quest <prosody pitch="high">updated</prosody></speak>')
	)
	assert rc_ssml == 0
	rc_brl, _ = _parse_rc(ctrl.cmd("braille Quest 42"))
	assert rc_brl == 0
	_wait_fragments(wine_desktop, "Quest", "updated", since=cmark)
	braille_recorder.wait_for("Quest 42", since=bmark)

	_step_fragment(wine_desktop, "t", "Users Table")
	_step_fragment(wine_desktop, "shift+k", "Visited Guide", "visited link")

	_close_and_check(wine_desktop, launch)


# T3-04
def test_switchBetweenWineAppAndNativeGtkAndQtApps(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""F11+Native: Switching across GTK, Qt, and Wine windows keeps AT-SPI and Wine arbitration clean."""
	gtk_app = wine_desktop.session.startApp(
		wine_desktop.session.fixture("gtkFixture"),
		title="Fixture window",
	)
	assert gtk_app.stdout is not None
	assert gtk_app.stdout.readline() == "ready\n"

	wine_app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(wine_app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me button", since=0, timeout=STARTUP_TIMEOUT)

	m_qt_start = wine_desktop.mark()
	qt_app = wine_desktop.session.startApp(
		wine_desktop.session.fixture("qtFixture"),
		title="Qt fixture window",
	)
	assert qt_app.stdout is not None
	assert qt_app.stdout.readline() == "ready\n"
	_wait_fragments(wine_desktop, "Qt fixture window", since=m_qt_start)
	m_back = wine_desktop.mark()
	_activate_foreground(wine_app)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", since=m_back)

	_step_fragment(wine_desktop, "Insert+control+F1", "win 32 msaa  64 dot exe is currently running")
	_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")

	m_gtk = _switch_to_native(wine_desktop, "Fixture window", use_alt_tab_on_x11=False)
	_wait_fragments(wine_desktop, "Fixture window", "Press me button", since=m_gtk)
	_step_fragment(wine_desktop, "Insert+t", "Fixture window")
	_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked Alt plus E")

	m_qt = _switch_to_native(wine_desktop, "Qt fixture window", use_alt_tab_on_x11=False)
	_wait_fragments(wine_desktop, "Qt fixture window", "Press me button", since=m_qt)
	_step_fragment(wine_desktop, "Insert+t", "Qt fixture window")
	_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked Alt plus E")

	m_wine = _switch_to_wine(wine_desktop, wine_app, use_alt_tab_on_x11=False)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", since=m_wine)
	_step_fragment(wine_desktop, "Insert+control+F1", "win 32 msaa  64 dot exe is currently running")

	_close_and_check(wine_desktop, launch)


# T3-05
def test_wineA11yWorksOnBothX11AndWaylandXwayland(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""F11+F14: Focus, Tab, Edit typing, and window switching work identically on X11 and Wayland+XWayland."""
	if desktopSession.compositor() is not None:
		assert harness.rigHasXwayland(), "Wayland session requires LINDA_RIG_XWAYLAND=1 for Wine tests"

	uia = wine_desktop.start_app(
		wine_bins.uia_controls_64,
		prefix=wine_prefix,
		title="UIA Controls Test App",
	)
	_activate_foreground(uia)
	msaa = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(msaa)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me button", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")
	fmark = wine_desktop.mark()
	msaa.cmd("focus edit")
	_wait_fragments(wine_desktop, "Name:", "Alice", since=fmark)
	wine_desktop.press("Home", "shift+End", "BackSpace")
	tmark = wine_desktop.mark()
	wine_desktop.type_text("Bob")
	wine_desktop.expect("B", "o", "b", since=tmark)

	sw_uia = _switch_to_wine(wine_desktop, uia)
	_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit button", since=sw_uia)
	id_mark = _step_fragment(
		wine_desktop, "Insert+control+F1", "uia controls  64 dot exe is currently running"
	)
	assert not any("xwayland" in s.lower() for s in wine_desktop.spoken_since(id_mark))

	sw_msaa = _switch_to_wine(wine_desktop, msaa)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", since=sw_msaa)

	_close_and_check(wine_desktop, launch)


# T3-06
def test_protonContainerPrefixWithBundledControllerDll(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	proton_prefix: ProtonPrefix,
	braille_recorder: BrailleRecorder,
) -> None:
	"""F2+F5+F14: 32-bit and 64-bit bundled controller apps work inside a single Proton bwrap container."""
	exe32 = _copy_app_bundle(
		proton_prefix.home / "apps32",
		wine_bins.controller_app_32,
		wine_bins.controller_dll_32,
	)
	exe64 = _copy_app_bundle(
		proton_prefix.home / "apps64",
		wine_bins.controller_app_64,
		wine_bins.controller_dll_64,
	)

	launch = wine_desktop.start_nvda(SESSION_CONFIG, env=TIMED_SPEECH, isolate=False)
	_wait_for_linda_ready(wine_desktop, launch)

	mux = _ProtonContainerMux(
		proton_prefix,
		[
			(exe32, ("--no-hwnd",), None),
			(exe64, ("--no-hwnd",), None),
		],
		bins_root=wine_bins.root,
		extra_binds=(),
		work_dir=proton_prefix.home,
	)
	wine_desktop._wine_apps.extend(mux.apps)
	app32, app64 = mux.apps
	app32.wait_ready(timeout=20.0)
	app64.wait_ready(timeout=20.0)

	assert "v1=1 v2=1 v3=1" in app32.cmd("load")
	assert "v1=1 v2=1 v3=1" in app64.cmd("load")
	deadline = time.monotonic() + 15.0
	rc32, rc64 = -1, -1
	while time.monotonic() < deadline:
		rc32 = _parse_rc(app32.cmd("test_running"))[0]
		rc64 = _parse_rc(app64.cmd("test_running"))[0]
		if rc32 == 0 and rc64 == 0:
			break
		time.sleep(0.25)
	assert rc32 == 0 and rc64 == 0, (
		f"test_running failed: rc32={rc32} rc64={rc64}\n{launch.text('nvda.log')[-2000:]}"
	)

	smark = wine_desktop.mark()
	assert _parse_rc(app32.cmd("speak Proton 32"))[0] == 0
	assert _parse_rc(app64.cmd("speak Proton 64"))[0] == 0
	_wait_fragments(wine_desktop, "Proton 32", "Proton 64", since=smark)

	assert _parse_rc(app64.cmd("set_mark_cb 1"))[0] == 0
	app64.cmd("clear_marks")
	assert (
		_parse_rc(app64.cmd("speak_ssml -1 0 0 <speak>A<mark name='m1'/>B<mark name='m2'/></speak>"))[0] == 0
	)
	assert app64.cmd("get_marks") == "marks=m1,m2"

	bmark = braille_recorder.mark()
	assert _parse_rc(app64.cmd("braille Proton HUD"))[0] == 0
	braille_recorder.wait_for("Proton HUD", since=bmark)

	assert _parse_rc(app64.cmd("speak_big 250"))[0] == 0
	saw_speaking = False
	deadline = time.monotonic() + 4.0
	while time.monotonic() < deadline:
		rc_s, extra_s = _parse_rc(app64.cmd("is_speaking"))
		assert rc_s == 0
		if extra_s.get("speaking") == "1":
			saw_speaking = True
			break
		time.sleep(0.05)
	assert saw_speaking, "isSpeaking never returned 1 inside Proton container"
	assert _parse_rc(app64.cmd("cancel"))[0] == 0
	time.sleep(SETTLE)
	rc_done, extra_done = _parse_rc(app64.cmd("is_speaking"))
	assert rc_done == 0 and extra_done.get("speaking") == "0", extra_done

	_close_and_check(wine_desktop, launch)


# T3-07
def test_richEditFormattingAndSelectionWithAppModule(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	braille_recorder: BrailleRecorder,
	tmp_path: Path,
) -> None:
	"""F7+F10+F11: Custom AppModule, RichEdit formatting (bold/italic/red), and selection work together."""
	app_mods = tmp_path / "app_mods"
	app_mods.mkdir()
	(app_mods / "win32_msaa_64.py").write_text(
		"import appModuleHandler\n"
		"import ui\n\n\n"
		"class AppModule(appModuleHandler.AppModule):\n"
		"\tdef script_announceCustom(self, gesture):\n"
		'\t\tui.message("Custom Wine AppModule active")\n\n'
		'\t__gestures = {"kb:NVDA+shift+k": "announceCustom"}\n',
		encoding="utf-8",
	)

	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG, app_modules_dir=app_mods)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(
		wine_desktop,
		"Insert+control+F1",
		"win 32 msaa  64 module is loaded",
		"win 32 msaa  64 dot exe is currently running",
	)
	_step(wine_desktop, "Insert+shift+k", "Custom Wine App Module active")

	rmark = wine_desktop.mark()
	app.cmd("focus richedit")
	_wait_fragments(wine_desktop, "Bold Normal Italic", since=rmark)
	wine_desktop.press("control+Home")
	_step_fragment(wine_desktop, "Insert+f", "bold")
	_step_fragment(wine_desktop, "control+shift+Right", "Bold", "selected")

	bmark = braille_recorder.mark()
	_step_fragment(wine_desktop, "Insert+shift+Up", "Bold")
	braille_recorder.wait_for("Bold", since=bmark)

	wine_desktop.press("Home")
	_step(wine_desktop, "control+Right", "Normal")
	_step(wine_desktop, "control+Right", "Italic")
	_step_fragment(wine_desktop, "Insert+f", "italic")
	_step(wine_desktop, "control+Right", "Red")
	_step_fragment(wine_desktop, "Insert+f", "red")

	_close_and_check(wine_desktop, launch)


# T3-08
def test_bundledAndShimAppsInterleavedSsmlAndCancel(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""F3+F4+F5: Cross-client cancel from 32-bit shim cancels 64-bit bundled sync SSML with 0x4C7."""
	exe64 = _copy_app_bundle(tmp_path / "bundled64", wine_bins.controller_app_64, wine_bins.controller_dll_64)
	exe32 = _copy_app_bundle(tmp_path / "unbundled32", wine_bins.controller_app_32, dll=None)

	launch = wine_desktop.start_nvda(SESSION_CONFIG, env=TIMED_SPEECH)
	_wait_for_linda_ready(wine_desktop, launch)

	app_a = wine_desktop.start_app(exe64, "--no-hwnd", prefix=wine_prefix, wait_win=False)
	app_b = wine_desktop.start_app(exe32, "--no-hwnd", prefix=wine_prefix, wait_win=False)
	assert "v1=1 v2=1 v3=1" in app_a.cmd("load")
	assert "v1=1 v2=1 v3=1" in app_b.cmd("load")

	assert _parse_rc(app_a.cmd("set_mark_cb 1"))[0] == 0
	app_a.cmd("clear_marks")

	smark = wine_desktop.mark()
	ssml = (
		"<speak>Alpha word <mark name='m1'/>"
		"beta long tail one two three four five six seven eight "
		"<mark name='m2'/>omega</speak>"
	)
	assert app_a.cmd(f"speak_ssml_bg -1 0 0 {ssml}") == "started"
	_wait_fragments(wine_desktop, "Alpha word", since=smark, timeout=5.0)

	assert _parse_rc(app_b.cmd("cancel"))[0] == 0
	rc_wait, _ = _parse_rc(app_a.cmd("wait_ssml"))
	assert rc_wait == 0x4C7, f"Expected 0x4C7 (1223 ERROR_CANCELLED), got {rc_wait}"

	marks_reply = app_a.cmd("get_marks")
	assert "m2" not in marks_reply, marks_reply
	time.sleep(SETTLE)
	transcript_path = launch.directory / "transcript.jsonl"
	records = harness.transcriptRecords().readRecords(transcript_path) if transcript_path.exists() else []
	cancels = [i for i, rec in enumerate(records) if rec["kind"] == "cancel"]
	assert cancels, f"Expected cancel record in transcript: {records}"
	assert not [
		rec
		for rec in records[cancels[-1] + 1 :]
		if rec["kind"] == "speak" and "omega" in str(rec.get("data"))
	], records[cancels[-1] :]

	_close_and_check(wine_desktop, launch)


# T3-09
def test_sleepModeSelfVoicingToggleWithControllerAndFocus(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	braille_recorder: BrailleRecorder,
) -> None:
	"""F3+F4+F11: sleepMode=True silences UI chatter while allowing Controller speech/braille."""
	ctrl = wine_desktop.start_app(
		wine_bins.controller_app_64,
		prefix=wine_prefix,
		wine_path=[wine_bins.dll_dir],
		title="Controller Test App",
	)
	msaa = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(ctrl)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Controller Test App", since=0, timeout=STARTUP_TIMEOUT)
	assert "v1=1" in ctrl.cmd("load")

	_step(wine_desktop, "Insert+shift+s", "Sleep mode on")
	quiet_mark = wine_desktop.mark()
	wine_desktop.press("Insert+Tab")
	time.sleep(SETTLE)
	assert wine_desktop.spoken_since(quiet_mark) == []

	cmark = wine_desktop.mark()
	bmark = braille_recorder.mark()
	assert _parse_rc(ctrl.cmd("speak Self voice line"))[0] == 0
	assert _parse_rc(ctrl.cmd("braille HUD 99"))[0] == 0
	wine_desktop.expect("Self voice line", since=cmark)
	braille_recorder.wait_for("HUD 99", since=bmark)

	sw_msaa = _switch_to_wine(wine_desktop, msaa)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", since=sw_msaa)
	_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")

	_switch_to_wine(wine_desktop, ctrl)
	time.sleep(0.2)
	_step(wine_desktop, "Insert+shift+s", "Sleep mode off")
	_step_fragment(wine_desktop, "Insert+Tab", "Controller Test App")

	_close_and_check(wine_desktop, launch)


# T3-10
def test_browseModeFormSubmissionTriggersLiveRegionAndUpdate(
	wine_desktop: WineDesktop,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""F6+F12+F13: Form focus-mode typing and Submit button trigger assertive live update and new heading."""
	src = r"""
#include "common.h"
#include <ole2.h>
#include <uiautomation.h>
#include <algorithm>
#include <atomic>
#include <memory>
#include <vector>

#ifndef UIA_DocumentControlTypeId
#define UIA_DocumentControlTypeId 50030
#endif
#ifndef UIA_LiveSettingPropertyId
#define UIA_LiveSettingPropertyId 30135
#endif
#ifndef UIA_HeadingLevelPropertyId
#define UIA_HeadingLevelPropertyId 30173
#endif
#ifndef HeadingLevel_None
#define HeadingLevel_None 80050
#endif
#ifndef HeadingLevel1
#define HeadingLevel1 80051
#endif
#ifndef HeadingLevel2
#define HeadingLevel2 80052
#endif
#ifndef UIA_StyleIdAttributeId
#define UIA_StyleIdAttributeId 40034
#endif
#ifndef StyleId_Normal
#define StyleId_Normal 70000
#endif
#ifndef StyleId_Heading1
#define StyleId_Heading1 70001
#endif
#ifndef StyleId_Heading2
#define StyleId_Heading2 70002
#endif
#ifndef UIA_IsReadOnlyAttributeId
#define UIA_IsReadOnlyAttributeId 40015
#endif
#ifndef UIA_LiveRegionChangedEventId
#define UIA_LiveRegionChangedEventId 20024
#endif
#ifndef UIA_AutomationFocusChangedEventId
#define UIA_AutomationFocusChangedEventId 20005
#endif
#ifndef UIA_Invoke_InvokedEventId
#define UIA_Invoke_InvokedEventId 20009
#endif
#ifndef UIA_Text_TextChangedEventId
#define UIA_Text_TextChangedEventId 20015
#endif

enum class NodeRole { Doc, Heading, Edit, Button, Live };
class FormDocProvider;

struct Node {
	int id = 0;
	NodeRole role = NodeRole::Heading;
	long control_type = UIA_TextControlTypeId;
	std::wstring name;
	std::wstring value;
	int heading_level = 0;
	long style_id = StyleId_Normal;
	int live_setting = 0;
	bool focusable = false;
	int start = 0;
	int end = 0;
	int parent = -1;
	std::vector<int> children;
	FormDocProvider *prov = nullptr;
};

struct Model {
	HWND hwnd = nullptr;
	int focused_id = 0;
	std::wstring buf;
	std::vector<std::unique_ptr<Node>> nodes;
	Node *get(int id) const {
		return (id >= 0 && id < static_cast<int>(nodes.size())) ? nodes[static_cast<size_t>(id)].get() : nullptr;
	}
};

static Model g_m;

class FormDocRange final : public ITextRangeProvider {
public:
	FormDocRange(int s, int e) : m_ref(1), m_s(s), m_e(e) {}
	~FormDocRange() = default;
	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) return E_POINTER;
		if (riid == IID_IUnknown || riid == IID_ITextRangeProvider) {
			*ppv = static_cast<ITextRangeProvider *>(this);
			AddRef();
			return S_OK;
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
	HRESULT STDMETHODCALLTYPE Clone(ITextRangeProvider **p) override {
		if (!p) return E_POINTER;
		*p = new FormDocRange(m_s, m_e);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Compare(ITextRangeProvider *r, WINBOOL *p) override {
		if (!p) return E_POINTER;
		auto *o = static_cast<FormDocRange *>(r);
		*p = (o && o->m_s == m_s && o->m_e == m_e) ? TRUE : FALSE;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE CompareEndpoints(
		enum TextPatternRangeEndpoint ep, ITextRangeProvider *tr, enum TextPatternRangeEndpoint tep, int *p
	) override {
		if (!p || !tr) return E_POINTER;
		auto *o = static_cast<FormDocRange *>(tr);
		int a = (ep == TextPatternRangeEndpoint_Start) ? m_s : m_e;
		int b = (tep == TextPatternRangeEndpoint_Start) ? o->m_s : o->m_e;
		*p = (a < b) ? -1 : (a > b ? 1 : 0);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE ExpandToEnclosingUnit(enum TextUnit unit) override {
		int len = static_cast<int>(g_m.buf.size());
		m_s = std::clamp(m_s, 0, len);
		m_e = std::clamp(m_e, m_s, len);
		if (unit == TextUnit_Character) {
			if (m_s < len) m_e = m_s + 1;
		} else if (unit == TextUnit_Line || unit == TextUnit_Paragraph) {
			while (m_s > 0 && g_m.buf[static_cast<size_t>(m_s - 1)] != L'\n') --m_s;
			m_e = m_s;
			while (m_e < len && g_m.buf[static_cast<size_t>(m_e)] != L'\n') ++m_e;
		} else {
			m_s = 0;
			m_e = len;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE FindAttribute(TEXTATTRIBUTEID, VARIANT, WINBOOL, ITextRangeProvider **p) override {
		if (p) *p = nullptr;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE FindText(BSTR t, WINBOOL, WINBOOL, ITextRangeProvider **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		if (!t) return S_OK;
		size_t pos = g_m.buf.find(t, static_cast<size_t>(m_s));
		if (pos != std::wstring::npos && static_cast<int>(pos) <= m_e) {
			*p = new FormDocRange(static_cast<int>(pos), static_cast<int>(pos + wcslen(t)));
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetAttributeValue(TEXTATTRIBUTEID aid, VARIANT *p) override {
		if (!p) return E_POINTER;
		VariantInit(p);
		const Node *best = g_m.get(0);
		for (const auto &n : g_m.nodes) {
			if (n->id != 0 && m_s >= n->start && m_s <= n->end) { best = n.get(); break; }
		}
		if (aid == UIA_StyleIdAttributeId) {
			p->vt = VT_I4;
			p->lVal = best ? best->style_id : StyleId_Normal;
		} else if (aid == UIA_IsReadOnlyAttributeId) {
			p->vt = VT_BOOL;
			p->boolVal = (best && best->role == NodeRole::Edit) ? VARIANT_FALSE : VARIANT_TRUE;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetBoundingRectangles(SAFEARRAY **p) override {
		if (!p) return E_POINTER;
		SAFEARRAY *sa = SafeArrayCreateVector(VT_R8, 0, 4);
		double vals[4] = {20.0, 20.0, 200.0, 24.0};
		for (LONG i = 0; i < 4; ++i) SafeArrayPutElement(sa, &i, &vals[i]);
		*p = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetEnclosingElement(IRawElementProviderSimple **p) override;
	HRESULT STDMETHODCALLTYPE GetText(int maxLen, BSTR *p) override {
		if (!p) return E_POINTER;
		int len = static_cast<int>(g_m.buf.size());
		int s = std::clamp(m_s, 0, len), e = std::clamp(m_e, s, len);
		std::wstring sub = g_m.buf.substr(static_cast<size_t>(s), static_cast<size_t>(e - s));
		if (maxLen >= 0 && static_cast<int>(sub.size()) > maxLen) sub.resize(static_cast<size_t>(maxLen));
		*p = SysAllocStringLen(sub.data(), static_cast<UINT>(sub.size()));
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Move(enum TextUnit unit, int count, int *p) override {
		int len = static_cast<int>(g_m.buf.size());
		int moved = 0;
		if (count > 0 && m_e < len) { m_s = m_e; ExpandToEnclosingUnit(unit); moved = 1; }
		else if (count < 0 && m_s > 0) { m_s -= 1; ExpandToEnclosingUnit(unit); moved = -1; }
		if (p) *p = moved;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE MoveEndpointByUnit(
		enum TextPatternRangeEndpoint ep, enum TextUnit, int count, int *p
	) override {
		int &pos = (ep == TextPatternRangeEndpoint_Start) ? m_s : m_e;
		int next = std::clamp(pos + count, 0, static_cast<int>(g_m.buf.size()));
		int mv = next - pos;
		pos = next;
		if (m_s > m_e) m_s = m_e;
		if (p) *p = mv;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE MoveEndpointByRange(
		enum TextPatternRangeEndpoint ep, ITextRangeProvider *tr, enum TextPatternRangeEndpoint tep
	) override {
		if (!tr) return E_POINTER;
		auto *o = static_cast<FormDocRange *>(tr);
		int v = (tep == TextPatternRangeEndpoint_Start) ? o->m_s : o->m_e;
		if (ep == TextPatternRangeEndpoint_Start) { m_s = v; if (m_e < m_s) m_e = m_s; }
		else { m_e = v; if (m_s > m_e) m_s = m_e; }
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Select() override { return S_OK; }
	HRESULT STDMETHODCALLTYPE AddToSelection() override { return S_OK; }
	HRESULT STDMETHODCALLTYPE RemoveFromSelection() override { return S_OK; }
	HRESULT STDMETHODCALLTYPE ScrollIntoView(WINBOOL) override { return S_OK; }
	HRESULT STDMETHODCALLTYPE GetChildren(SAFEARRAY **p) override {
		if (!p) return E_POINTER;
		*p = SafeArrayCreateVector(VT_UNKNOWN, 0, 0);
		return S_OK;
	}
private:
	std::atomic<LONG> m_ref;
	int m_s;
	int m_e;
};

static int add_node(
	int parent, NodeRole role, long ct, const std::wstring &name, const std::wstring &txt, bool focusable
);

class FormDocProvider final :
	public IRawElementProviderSimple,
	public IRawElementProviderFragment,
	public IRawElementProviderFragmentRoot,
	public ITextProvider,
	public IValueProvider,
	public IInvokeProvider {
public:
	explicit FormDocProvider(int id) : m_ref(1), m_id(id) {}
	~FormDocProvider() = default;
	Node *node() const { return g_m.get(m_id); }

	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) return E_POINTER;
		Node *n = node();
		if (riid == IID_IUnknown || riid == IID_IRawElementProviderSimple) {
			*ppv = static_cast<IRawElementProviderSimple *>(this);
			AddRef();
			return S_OK;
		}
		if (riid == IID_IRawElementProviderFragment) {
			*ppv = static_cast<IRawElementProviderFragment *>(this);
			AddRef();
			return S_OK;
		}
		if (riid == IID_IRawElementProviderFragmentRoot && n && n->role == NodeRole::Doc) {
			*ppv = static_cast<IRawElementProviderFragmentRoot *>(this);
			AddRef();
			return S_OK;
		}
		if (riid == IID_ITextProvider && n && n->role == NodeRole::Doc) {
			*ppv = static_cast<ITextProvider *>(this);
			AddRef();
			return S_OK;
		}
		if (riid == IID_IValueProvider && n && n->role == NodeRole::Edit) {
			*ppv = static_cast<IValueProvider *>(this);
			AddRef();
			return S_OK;
		}
		if (riid == IID_IInvokeProvider && n && n->role == NodeRole::Button) {
			*ppv = static_cast<IInvokeProvider *>(this);
			AddRef();
			return S_OK;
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
		Node *n = node();
		if (!n) return S_OK;
		if (pid == UIA_TextPatternId && n->role == NodeRole::Doc) *p = static_cast<ITextProvider *>(this);
		else if (pid == UIA_ValuePatternId && n->role == NodeRole::Edit) *p = static_cast<IValueProvider *>(this);
		else if (pid == UIA_InvokePatternId && n->role == NodeRole::Button) *p = static_cast<IInvokeProvider *>(this);
		if (*p) (*p)->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetPropertyValue(PROPERTYID pid, VARIANT *p) override {
		if (!p) return E_POINTER;
		VariantInit(p);
		Node *n = node();
		if (!n) return S_OK;
		if (pid == UIA_ControlTypePropertyId) { p->vt = VT_I4; p->lVal = n->control_type; }
		else if (pid == UIA_NamePropertyId) { p->vt = VT_BSTR; p->bstrVal = SysAllocString(n->name.c_str()); }
		else if (pid == UIA_IsControlElementPropertyId || pid == UIA_IsContentElementPropertyId ||
		         pid == UIA_IsEnabledPropertyId) {
			p->vt = VT_BOOL; p->boolVal = VARIANT_TRUE;
		} else if (pid == UIA_IsKeyboardFocusablePropertyId) {
			p->vt = VT_BOOL; p->boolVal = n->focusable ? VARIANT_TRUE : VARIANT_FALSE;
		} else if (pid == UIA_HasKeyboardFocusPropertyId) {
			p->vt = VT_BOOL; p->boolVal = (g_m.focused_id == m_id) ? VARIANT_TRUE : VARIANT_FALSE;
		} else if (pid == UIA_NativeWindowHandlePropertyId && n->role == NodeRole::Doc) {
			p->vt = VT_I4; p->lVal = static_cast<LONG>(reinterpret_cast<intptr_t>(g_m.hwnd));
		} else if (pid == UIA_HeadingLevelPropertyId) {
			p->vt = VT_I4;
			p->lVal = (n->heading_level > 0) ? (HeadingLevel_None + n->heading_level) : HeadingLevel_None;
		} else if (pid == UIA_LiveSettingPropertyId && n->live_setting > 0) {
			p->vt = VT_I4; p->lVal = n->live_setting;
		} else if (pid == UIA_ValueValuePropertyId && n->role == NodeRole::Edit) {
			p->vt = VT_BSTR; p->bstrVal = SysAllocString(n->value.c_str());
		} else if (pid == UIA_ValueIsReadOnlyPropertyId && n->role == NodeRole::Edit) {
			p->vt = VT_BOOL; p->boolVal = VARIANT_FALSE;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_HostRawElementProvider(IRawElementProviderSimple **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		Node *n = node();
		if (n && n->role == NodeRole::Doc && g_m.hwnd) return UiaHostProviderFromHwnd(g_m.hwnd, p);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Navigate(enum NavigateDirection dir, IRawElementProviderFragment **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		Node *n = node();
		if (!n) return S_OK;
		Node *target = nullptr;
		if (dir == NavigateDirection_Parent) target = g_m.get(n->parent);
		else if (dir == NavigateDirection_FirstChild && !n->children.empty()) target = g_m.get(n->children.front());
		else if (dir == NavigateDirection_LastChild && !n->children.empty()) target = g_m.get(n->children.back());
		else {
			Node *par = g_m.get(n->parent);
			if (par) {
				auto it = std::find(par->children.begin(), par->children.end(), m_id);
				if (it != par->children.end()) {
					if (dir == NavigateDirection_NextSibling && (it + 1) != par->children.end()) target = g_m.get(*(it + 1));
					else if (dir == NavigateDirection_PreviousSibling && it != par->children.begin()) target = g_m.get(*(it - 1));
				}
			}
		}
		if (target && target->prov) {
			*p = static_cast<IRawElementProviderFragment *>(target->prov);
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
		int v0 = UiaAppendRuntimeId, v1 = 100 + m_id;
		SafeArrayPutElement(sa, &i0, &v0);
		SafeArrayPutElement(sa, &i1, &v1);
		*p = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_BoundingRectangle(struct UiaRect *p) override {
		if (!p) return E_POINTER;
		POINT pt{16, 16 + m_id * 26};
		ClientToScreen(g_m.hwnd, &pt);
		p->left = static_cast<double>(pt.x);
		p->top = static_cast<double>(pt.y);
		p->width = 400.0;
		p->height = 24.0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetEmbeddedFragmentRoots(SAFEARRAY **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE SetFocus() override {
		Node *n = node();
		if (!n || !n->focusable) return E_INVALIDARG;
		g_m.focused_id = m_id;
		UiaRaiseAutomationEvent(static_cast<IRawElementProviderSimple *>(this), UIA_AutomationFocusChangedEventId);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_FragmentRoot(IRawElementProviderFragmentRoot **p) override {
		if (!p) return E_POINTER;
		*p = static_cast<IRawElementProviderFragmentRoot *>(g_m.get(0)->prov);
		(*p)->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE ElementProviderFromPoint(double, double, IRawElementProviderFragment **p) override {
		if (!p) return E_POINTER;
		*p = static_cast<IRawElementProviderFragment *>(this);
		AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetFocus(IRawElementProviderFragment **p) override {
		if (!p) return E_POINTER;
		Node *n = g_m.get(g_m.focused_id);
		*p = (n && n->prov) ? static_cast<IRawElementProviderFragment *>(n->prov) : nullptr;
		if (*p) (*p)->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetSelection(SAFEARRAY **p) override {
		if (!p) return E_POINTER;
		SAFEARRAY *sa = SafeArrayCreateVector(VT_UNKNOWN, 0, 1);
		LONG idx = 0;
		ITextRangeProvider *r = new FormDocRange(0, 0);
		SafeArrayPutElement(sa, &idx, r);
		r->Release();
		*p = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetVisibleRanges(SAFEARRAY **p) override {
		if (!p) return E_POINTER;
		SAFEARRAY *sa = SafeArrayCreateVector(VT_UNKNOWN, 0, 1);
		LONG idx = 0;
		ITextRangeProvider *r = new FormDocRange(0, static_cast<int>(g_m.buf.size()));
		SafeArrayPutElement(sa, &idx, r);
		r->Release();
		*p = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE RangeFromChild(IRawElementProviderSimple *ch, ITextRangeProvider **p) override {
		if (!p) return E_POINTER;
		for (const auto &n : g_m.nodes) {
			if (static_cast<IRawElementProviderSimple *>(n->prov) == ch) {
				*p = new FormDocRange(n->start, n->end);
				return S_OK;
			}
		}
		*p = new FormDocRange(0, static_cast<int>(g_m.buf.size()));
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE RangeFromPoint(struct UiaPoint, ITextRangeProvider **p) override {
		if (!p) return E_POINTER;
		*p = new FormDocRange(0, 0);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_DocumentRange(ITextRangeProvider **p) override {
		if (!p) return E_POINTER;
		*p = new FormDocRange(0, static_cast<int>(g_m.buf.size()));
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_SupportedTextSelection(enum SupportedTextSelection *p) override {
		if (!p) return E_POINTER;
		*p = SupportedTextSelection_Single;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE SetValue(LPCWSTR val) override {
		Node *n = node();
		if (n) n->value = val ? val : L"";
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_Value(BSTR *p) override {
		if (!p) return E_POINTER;
		Node *n = node();
		*p = SysAllocString(n ? n->value.c_str() : L"");
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_IsReadOnly(WINBOOL *p) override {
		if (!p) return E_POINTER;
		*p = FALSE;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Invoke() override {
		Node *edit = g_m.get(2);
		Node *live = g_m.get(4);
		std::wstring who = (edit && !edit->value.empty()) ? edit->value : L"Guest";
		std::wstring msg = L"Submitted for " + who;
		if (live && live->prov) {
			live->name = msg;
			live->live_setting = 2;
			live->start = static_cast<int>(g_m.buf.size());
			g_m.buf += msg;
			live->end = static_cast<int>(g_m.buf.size());
			g_m.buf.push_back(L'\n');
			UiaRaiseAutomationEvent(
				static_cast<IRawElementProviderSimple *>(live->prov), UIA_LiveRegionChangedEventId
			);
		}
		int nid = add_node(
			0, NodeRole::Heading, UIA_TextControlTypeId, L"Submission Confirmed", L"Submission Confirmed", false
		);
		g_m.nodes[static_cast<size_t>(nid)]->heading_level = 2;
		g_m.nodes[static_cast<size_t>(nid)]->style_id = StyleId_Heading2;
		g_m.nodes[0]->end = static_cast<int>(g_m.buf.size());
		int rid[2] = {UiaAppendRuntimeId, 100 + nid};
		UiaRaiseStructureChangedEvent(
			static_cast<IRawElementProviderSimple *>(g_m.nodes[static_cast<size_t>(nid)]->prov),
			StructureChangeType_ChildAdded, rid, 2
		);
		UiaRaiseAutomationEvent(
			static_cast<IRawElementProviderSimple *>(g_m.nodes[0]->prov), UIA_Text_TextChangedEventId
		);
		UiaRaiseAutomationEvent(static_cast<IRawElementProviderSimple *>(this), UIA_Invoke_InvokedEventId);
		return S_OK;
	}
private:
	std::atomic<LONG> m_ref;
	int m_id;
};

HRESULT STDMETHODCALLTYPE FormDocRange::GetEnclosingElement(IRawElementProviderSimple **p) {
	if (!p) return E_POINTER;
	for (const auto &n : g_m.nodes) {
		if (n->id != 0 && m_s >= n->start && m_s <= n->end) {
			*p = static_cast<IRawElementProviderSimple *>(n->prov);
			(*p)->AddRef();
			return S_OK;
		}
	}
	*p = static_cast<IRawElementProviderSimple *>(g_m.get(0)->prov);
	(*p)->AddRef();
	return S_OK;
}

static int add_node(
	int parent, NodeRole role, long ct, const std::wstring &name, const std::wstring &txt, bool focusable
) {
	auto n = std::make_unique<Node>();
	int id = static_cast<int>(g_m.nodes.size());
	n->id = id;
	n->role = role;
	n->control_type = ct;
	n->name = name;
	n->focusable = focusable;
	n->parent = parent;
	n->start = static_cast<int>(g_m.buf.size());
	if (!txt.empty()) g_m.buf += txt;
	n->end = static_cast<int>(g_m.buf.size());
	if (!txt.empty()) g_m.buf.push_back(L'\n');
	n->prov = new FormDocProvider(id);
	if (parent >= 0) g_m.nodes[static_cast<size_t>(parent)]->children.push_back(id);
	g_m.nodes.push_back(std::move(n));
	return id;
}

static const std::string &on_cmd(const std::string &line, bool &quit, void *) {
	static std::string r;
	std::string cmd, arg;
	e2e::split_command(line, cmd, arg);
	if (cmd == "ping") r = "OK";
	else if (cmd == "is_foreground") r = (GetForegroundWindow() == g_m.hwnd) ? "OK 1" : "OK 0";
	else if (cmd == "quit") { quit = true; r = "OK"; }
	else r = "ERR unknown";
	return r;
}

static LRESULT CALLBACK main_wp(HWND h, UINT m, WPARAM w, LPARAM l) {
	if (m == WM_GETOBJECT && static_cast<long>(l) == UiaRootObjectId) {
		return UiaReturnRawElementProvider(h, w, l, static_cast<IRawElementProviderSimple *>(g_m.get(0)->prov));
	}
	if (m == WM_CHAR && g_m.focused_id == 2) {
		Node *ed = g_m.get(2);
		wchar_t ch = static_cast<wchar_t>(w);
		if (ch == L'\b') {
			if (!ed->value.empty()) ed->value.pop_back();
		} else if (ch >= 0x20) {
			ed->value.push_back(ch);
		}
		return 0;
	}
	if (m == E2E_WM_APP_CMD) { e2e::StdinHarness::handle_wm_cmd(l, on_cmd, nullptr); return 0; }
	if (m == WM_DESTROY) { PostQuitMessage(0); return 0; }
	return DefWindowProcW(h, m, w, l);
}

int wmain() {
	e2e::init_stdio();
	CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
	add_node(-1, NodeRole::Doc, UIA_DocumentControlTypeId, L"Form Demo Document", L"", true);
	int h1 = add_node(0, NodeRole::Heading, UIA_TextControlTypeId, L"Contact Form", L"Contact Form", false);
	g_m.nodes[static_cast<size_t>(h1)]->heading_level = 1;
	g_m.nodes[static_cast<size_t>(h1)]->style_id = StyleId_Heading1;
	add_node(0, NodeRole::Edit, UIA_EditControlTypeId, L"Name", L"", true);
	add_node(0, NodeRole::Button, UIA_ButtonControlTypeId, L"Submit", L"Submit", true);
	int live = add_node(0, NodeRole::Live, UIA_TextControlTypeId, L"Status", L"Waiting", false);
	g_m.nodes[static_cast<size_t>(live)]->live_setting = 2;
	g_m.nodes[0]->end = static_cast<int>(g_m.buf.size());

	HINSTANCE hi = GetModuleHandleW(nullptr);
	WNDCLASSEXW wc{};
	wc.cbSize = sizeof(wc);
	wc.lpfnWndProc = main_wp;
	wc.hInstance = hi;
	wc.lpszClassName = L"E2E_DOC_FORM";
	RegisterClassExW(&wc);
	g_m.hwnd = CreateWindowExW(
		0, L"E2E_DOC_FORM", L"Interactive UIA Form App", WS_OVERLAPPEDWINDOW,
		CW_USEDEFAULT, CW_USEDEFAULT, 520, 320, nullptr, nullptr, hi, nullptr
	);
	ShowWindow(g_m.hwnd, SW_SHOW);
	UpdateWindow(g_m.hwnd);
	e2e::StdinHarness harness(g_m.hwnd);
	harness.start();
	e2e::emit_ready(g_m.hwnd);
	MSG msg;
	while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	return 0;
}
"""
	exe = _compile_cxx_pe(
		wine_desktop.toolchain,
		tmp_path,
		"doc_form_live_64",
		src,
		("-lole32", "-loleaut32", "-luuid", "-luiautomationcore", "-luser32", "-lgdi32"),
	)
	app = wine_desktop.start_app(exe, prefix=wine_prefix, title="Interactive UIA Form App")
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(webSession.BROWSE_CONFIG)
	_wait_fragments(wine_desktop, "Form Demo Document", "Contact Form", since=0, timeout=STARTUP_TIMEOUT)

	wine_desktop.press("control+Home")
	_step_fragment(wine_desktop, "e", "Name", "edit")
	_step_fragment(wine_desktop, "Return", "Focus mode")
	tmark = wine_desktop.mark()
	wine_desktop.type_text("Bob")
	wine_desktop.expect("B", "o", "b", since=tmark)

	_step_fragment(wine_desktop, "Escape", "Browse mode")
	_step_fragment(wine_desktop, "b", "Submit", "button")
	_step_fragment(wine_desktop, "Return", "Submitted for Bob")
	_step_fragment(wine_desktop, "h", "Submission Confirmed", "heading level 2")

	_close_and_check(wine_desktop, launch)


# T3-11
def test_desktopAndLaptopLayoutsOnWin32Controls(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""F8+F10: Desktop and laptop keyboard layouts drive Win32 multiline Edit and ComboBox."""
	laptop_cfg = tmp_path / "laptop_nvda.ini"
	laptop_cfg.write_text(
		SESSION_CONFIG.read_text(encoding="utf-8").replace(
			"[keyboard]\n",
			"[keyboard]\n\tkeyboardLayout = laptop\n",
		),
		encoding="utf-8",
	)

	app1 = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app1)
	launch1 = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	m1 = wine_desktop.mark()
	app1.cmd("focus multiline")
	_wait_fragments(wine_desktop, "edit", "Line one", since=m1)
	_step(wine_desktop, "Insert+Up", "Line one")
	smark1 = wine_desktop.mark()
	wine_desktop.press("Insert+Down")
	_wait_fragments(wine_desktop, "Line one", "Line two", "Line three", since=smark1)
	_step_fragment(wine_desktop, "Insert+KP_Begin", "edit")

	cmark1 = wine_desktop.mark()
	app1.cmd("focus combobox")
	_wait_fragments(wine_desktop, "combo box", "Red", since=cmark1)
	_step_fragment(wine_desktop, "Down", "Green")
	_close_and_check(wine_desktop, launch1)

	app2 = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app2)
	launch2 = wine_desktop.start_nvda(laptop_cfg)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	m2 = wine_desktop.mark()
	app2.cmd("focus multiline")
	_wait_fragments(wine_desktop, "edit", "Line one", since=m2)
	_step(wine_desktop, "Insert+l", "Line one")
	smark2 = wine_desktop.mark()
	wine_desktop.press("Insert+a")
	_wait_fragments(wine_desktop, "Line one", "Line two", "Line three", since=smark2)
	_step_fragment(wine_desktop, "Insert+shift+Up", "Win 32 MSAA Test App")
	_step_fragment(wine_desktop, "Insert+BackSpace", "Move to focus", "edit")
	wine_desktop.press("Home")
	_step_fragment(wine_desktop, "shift+Right", "L", "selected")
	_step_fragment(wine_desktop, "Insert+shift+s", "L")

	cmark2 = wine_desktop.mark()
	app2.cmd("focus combobox")
	_wait_fragments(wine_desktop, "combo box", "Red", since=cmark2)
	_step_fragment(wine_desktop, "Down", "Green")
	_close_and_check(wine_desktop, launch2)


# T3-12
def test_freshPrefixUiaAppStartedBeforeLindaAttaches(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""F2+F9+F14: Late-starting Linda discovers running UIA app in fresh prefix and tracks patterns."""
	app = wine_desktop.start_app(
		wine_bins.uia_controls_64,
		prefix=wine_prefix,
		title="UIA Controls Test App",
	)
	_activate_foreground(app)

	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit button", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(wine_desktop, "Tab", "Accept terms check box not checked")
	_step_fragment(wine_desktop, "space", "checked")

	smark = wine_desktop.mark()
	app.cmd("focus slider")
	_wait_fragments(wine_desktop, "Volume", "slider", "50", since=smark)
	rmark = wine_desktop.mark()
	app.cmd("range slider 75")
	_wait_fragments(wine_desktop, "75", since=rmark)

	tmark = wine_desktop.mark()
	app.cmd("focus cell_0_0")
	_wait_fragments(wine_desktop, "CPU", "Metric", since=tmark)

	_close_and_check(wine_desktop, launch)


# T3-13
def test_controllerBrailleMessageTemporarilyOverridesThenRestoresFocusBraille(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	braille_recorder: BrailleRecorder,
) -> None:
	"""F3+F7+Braille: brailleMessage overrides focus braille then Tab restores focus braille."""
	msaa = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	ctrl = wine_desktop.start_app(
		wine_bins.controller_app_64,
		"--no-hwnd",
		prefix=wine_prefix,
		wine_path=[wine_bins.dll_dir],
		wait_win=False,
	)
	_activate_foreground(msaa)
	bmark = braille_recorder.mark()
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me button", since=0, timeout=STARTUP_TIMEOUT)
	braille_recorder.wait_for("Push me", since=bmark)

	assert "v1=1" in ctrl.cmd("load")
	bmark2 = braille_recorder.mark()
	assert _parse_rc(ctrl.cmd("braille Quest updated"))[0] == 0
	braille_recorder.wait_for("Quest updated", since=bmark2)

	bmark3 = braille_recorder.mark()
	_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")
	braille_recorder.wait_for("Enable sound", since=bmark3)

	_close_and_check(wine_desktop, launch)


# T3-14
def test_browseModeFindAndMultilineTextareaEditing(
	wine_desktop: WineDesktop,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""F12+F13+F10: Find, Focus-mode multiline ES_MULTILINE Notes editing, and NVDA+f3 next match."""
	src = r"""
#include "common.h"
#include <ole2.h>
#include <uiautomation.h>
#include <algorithm>
#include <atomic>
#include <memory>
#include <vector>

#ifndef UIA_DocumentControlTypeId
#define UIA_DocumentControlTypeId 50030
#endif
#ifndef UIA_HeadingLevelPropertyId
#define UIA_HeadingLevelPropertyId 30173
#endif
#ifndef HeadingLevel_None
#define HeadingLevel_None 80050
#endif
#ifndef HeadingLevel1
#define HeadingLevel1 80051
#endif
#ifndef UIA_StyleIdAttributeId
#define UIA_StyleIdAttributeId 40034
#endif
#ifndef StyleId_Normal
#define StyleId_Normal 70000
#endif
#ifndef StyleId_Heading1
#define StyleId_Heading1 70001
#endif
#ifndef UIA_IsReadOnlyAttributeId
#define UIA_IsReadOnlyAttributeId 40015
#endif
#ifndef UIA_AutomationFocusChangedEventId
#define UIA_AutomationFocusChangedEventId 20005
#endif

enum class NodeRole { Doc, Heading, Paragraph, Edit };
class DocProv;

struct Node {
	int id = 0;
	NodeRole role = NodeRole::Paragraph;
	long control_type = UIA_TextControlTypeId;
	std::wstring name;
	bool focusable = false;
	int start = 0;
	int end = 0;
	int parent = -1;
	std::vector<int> children;
	DocProv *prov = nullptr;
};

struct Model {
	HWND hwnd = nullptr;
	HWND notes_hwnd = nullptr;
	int focused_id = 0;
	std::wstring buf;
	std::vector<std::unique_ptr<Node>> nodes;
	Node *get(int id) const {
		return (id >= 0 && id < static_cast<int>(nodes.size())) ? nodes[static_cast<size_t>(id)].get() : nullptr;
	}
};

static Model g_m;

class DocRange final : public ITextRangeProvider {
public:
	DocRange(int s, int e) : m_ref(1), m_s(s), m_e(e) {}
	~DocRange() = default;
	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) return E_POINTER;
		if (riid == IID_IUnknown || riid == IID_ITextRangeProvider) {
			*ppv = static_cast<ITextRangeProvider *>(this);
			AddRef();
			return S_OK;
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
	HRESULT STDMETHODCALLTYPE Clone(ITextRangeProvider **p) override {
		if (!p) return E_POINTER;
		*p = new DocRange(m_s, m_e);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Compare(ITextRangeProvider *r, WINBOOL *p) override {
		if (!p) return E_POINTER;
		auto *o = static_cast<DocRange *>(r);
		*p = (o && o->m_s == m_s && o->m_e == m_e) ? TRUE : FALSE;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE CompareEndpoints(
		enum TextPatternRangeEndpoint ep, ITextRangeProvider *tr, enum TextPatternRangeEndpoint tep, int *p
	) override {
		if (!p || !tr) return E_POINTER;
		auto *o = static_cast<DocRange *>(tr);
		int a = (ep == TextPatternRangeEndpoint_Start) ? m_s : m_e;
		int b = (tep == TextPatternRangeEndpoint_Start) ? o->m_s : o->m_e;
		*p = (a < b) ? -1 : (a > b ? 1 : 0);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE ExpandToEnclosingUnit(enum TextUnit unit) override {
		int len = static_cast<int>(g_m.buf.size());
		m_s = std::clamp(m_s, 0, len);
		m_e = std::clamp(m_e, m_s, len);
		if (unit == TextUnit_Character) {
			if (m_s < len) m_e = m_s + 1;
		} else if (unit == TextUnit_Line || unit == TextUnit_Paragraph) {
			while (m_s > 0 && g_m.buf[static_cast<size_t>(m_s - 1)] != L'\n') --m_s;
			m_e = m_s;
			while (m_e < len && g_m.buf[static_cast<size_t>(m_e)] != L'\n') ++m_e;
		} else {
			m_s = 0;
			m_e = len;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE FindAttribute(TEXTATTRIBUTEID, VARIANT, WINBOOL, ITextRangeProvider **p) override {
		if (p) *p = nullptr;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE FindText(BSTR t, WINBOOL, WINBOOL, ITextRangeProvider **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		if (!t) return S_OK;
		size_t pos = g_m.buf.find(t, static_cast<size_t>(m_s));
		if (pos != std::wstring::npos && static_cast<int>(pos) <= m_e) {
			*p = new DocRange(static_cast<int>(pos), static_cast<int>(pos + wcslen(t)));
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetAttributeValue(TEXTATTRIBUTEID aid, VARIANT *p) override {
		if (!p) return E_POINTER;
		VariantInit(p);
		const Node *best = g_m.get(0);
		for (const auto &n : g_m.nodes) {
			if (n->id != 0 && m_s >= n->start && m_s <= n->end) { best = n.get(); break; }
		}
		if (aid == UIA_StyleIdAttributeId) {
			p->vt = VT_I4;
			p->lVal = (best && best->role == NodeRole::Heading) ? StyleId_Heading1 : StyleId_Normal;
		} else if (aid == UIA_IsReadOnlyAttributeId) {
			p->vt = VT_BOOL;
			p->boolVal = (best && best->role == NodeRole::Edit) ? VARIANT_FALSE : VARIANT_TRUE;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetBoundingRectangles(SAFEARRAY **p) override {
		if (!p) return E_POINTER;
		SAFEARRAY *sa = SafeArrayCreateVector(VT_R8, 0, 4);
		double vals[4] = {20.0, 20.0, 200.0, 24.0};
		for (LONG i = 0; i < 4; ++i) SafeArrayPutElement(sa, &i, &vals[i]);
		*p = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetEnclosingElement(IRawElementProviderSimple **p) override;
	HRESULT STDMETHODCALLTYPE GetText(int maxLen, BSTR *p) override {
		if (!p) return E_POINTER;
		int len = static_cast<int>(g_m.buf.size());
		int s = std::clamp(m_s, 0, len), e = std::clamp(m_e, s, len);
		std::wstring sub = g_m.buf.substr(static_cast<size_t>(s), static_cast<size_t>(e - s));
		if (maxLen >= 0 && static_cast<int>(sub.size()) > maxLen) sub.resize(static_cast<size_t>(maxLen));
		*p = SysAllocStringLen(sub.data(), static_cast<UINT>(sub.size()));
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Move(enum TextUnit unit, int count, int *p) override {
		int len = static_cast<int>(g_m.buf.size());
		int moved = 0;
		if (count > 0 && m_e < len) { m_s = m_e; ExpandToEnclosingUnit(unit); moved = 1; }
		else if (count < 0 && m_s > 0) { m_s -= 1; ExpandToEnclosingUnit(unit); moved = -1; }
		if (p) *p = moved;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE MoveEndpointByUnit(
		enum TextPatternRangeEndpoint ep, enum TextUnit, int count, int *p
	) override {
		int &pos = (ep == TextPatternRangeEndpoint_Start) ? m_s : m_e;
		int next = std::clamp(pos + count, 0, static_cast<int>(g_m.buf.size()));
		int mv = next - pos;
		pos = next;
		if (m_s > m_e) m_s = m_e;
		if (p) *p = mv;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE MoveEndpointByRange(
		enum TextPatternRangeEndpoint ep, ITextRangeProvider *tr, enum TextPatternRangeEndpoint tep
	) override {
		if (!tr) return E_POINTER;
		auto *o = static_cast<DocRange *>(tr);
		int v = (tep == TextPatternRangeEndpoint_Start) ? o->m_s : o->m_e;
		if (ep == TextPatternRangeEndpoint_Start) { m_s = v; if (m_e < m_s) m_e = m_s; }
		else { m_e = v; if (m_s > m_e) m_s = m_e; }
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Select() override { return S_OK; }
	HRESULT STDMETHODCALLTYPE AddToSelection() override { return S_OK; }
	HRESULT STDMETHODCALLTYPE RemoveFromSelection() override { return S_OK; }
	HRESULT STDMETHODCALLTYPE ScrollIntoView(WINBOOL) override { return S_OK; }
	HRESULT STDMETHODCALLTYPE GetChildren(SAFEARRAY **p) override {
		if (!p) return E_POINTER;
		*p = SafeArrayCreateVector(VT_UNKNOWN, 0, 0);
		return S_OK;
	}
private:
	std::atomic<LONG> m_ref;
	int m_s;
	int m_e;
};

class DocProv final :
	public IRawElementProviderSimple,
	public IRawElementProviderFragment,
	public IRawElementProviderFragmentRoot,
	public ITextProvider,
	public IValueProvider {
public:
	explicit DocProv(int id) : m_ref(1), m_id(id) {}
	~DocProv() = default;
	Node *node() const { return g_m.get(m_id); }

	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) return E_POINTER;
		Node *n = node();
		if (riid == IID_IUnknown || riid == IID_IRawElementProviderSimple) {
			*ppv = static_cast<IRawElementProviderSimple *>(this);
			AddRef();
			return S_OK;
		}
		if (riid == IID_IRawElementProviderFragment) {
			*ppv = static_cast<IRawElementProviderFragment *>(this);
			AddRef();
			return S_OK;
		}
		if (riid == IID_IRawElementProviderFragmentRoot && n && n->role == NodeRole::Doc) {
			*ppv = static_cast<IRawElementProviderFragmentRoot *>(this);
			AddRef();
			return S_OK;
		}
		if (riid == IID_ITextProvider && n && n->role == NodeRole::Doc) {
			*ppv = static_cast<ITextProvider *>(this);
			AddRef();
			return S_OK;
		}
		if (riid == IID_IValueProvider && n && n->role == NodeRole::Edit) {
			*ppv = static_cast<IValueProvider *>(this);
			AddRef();
			return S_OK;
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
		Node *n = node();
		if (!n) return S_OK;
		if (pid == UIA_TextPatternId && n->role == NodeRole::Doc) *p = static_cast<ITextProvider *>(this);
		else if (pid == UIA_ValuePatternId && n->role == NodeRole::Edit) *p = static_cast<IValueProvider *>(this);
		if (*p) (*p)->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetPropertyValue(PROPERTYID pid, VARIANT *p) override {
		if (!p) return E_POINTER;
		VariantInit(p);
		Node *n = node();
		if (!n) return S_OK;
		if (pid == UIA_ControlTypePropertyId) { p->vt = VT_I4; p->lVal = n->control_type; }
		else if (pid == UIA_NamePropertyId) { p->vt = VT_BSTR; p->bstrVal = SysAllocString(n->name.c_str()); }
		else if (pid == UIA_IsControlElementPropertyId || pid == UIA_IsContentElementPropertyId ||
		         pid == UIA_IsEnabledPropertyId) {
			p->vt = VT_BOOL; p->boolVal = VARIANT_TRUE;
		} else if (pid == UIA_IsKeyboardFocusablePropertyId) {
			p->vt = VT_BOOL; p->boolVal = n->focusable ? VARIANT_TRUE : VARIANT_FALSE;
		} else if (pid == UIA_HasKeyboardFocusPropertyId) {
			bool has = (n->role == NodeRole::Edit) ? (::GetFocus() == g_m.notes_hwnd) : (g_m.focused_id == m_id);
			p->vt = VT_BOOL; p->boolVal = has ? VARIANT_TRUE : VARIANT_FALSE;
		} else if (pid == UIA_NativeWindowHandlePropertyId) {
			if (n->role == NodeRole::Doc) {
				p->vt = VT_I4; p->lVal = static_cast<LONG>(reinterpret_cast<intptr_t>(g_m.hwnd));
			} else if (n->role == NodeRole::Edit && g_m.notes_hwnd) {
				p->vt = VT_I4; p->lVal = static_cast<LONG>(reinterpret_cast<intptr_t>(g_m.notes_hwnd));
			}
		} else if (pid == UIA_HeadingLevelPropertyId) {
			p->vt = VT_I4;
			p->lVal = (n->role == NodeRole::Heading) ? HeadingLevel1 : HeadingLevel_None;
		} else if (pid == UIA_ValueValuePropertyId && n->role == NodeRole::Edit) {
			wchar_t buf[512] = {};
			if (g_m.notes_hwnd) GetWindowTextW(g_m.notes_hwnd, buf, 511);
			p->vt = VT_BSTR; p->bstrVal = SysAllocString(buf);
		} else if (pid == UIA_ValueIsReadOnlyPropertyId && n->role == NodeRole::Edit) {
			p->vt = VT_BOOL; p->boolVal = FALSE;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_HostRawElementProvider(IRawElementProviderSimple **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		Node *n = node();
		if (n && n->role == NodeRole::Doc && g_m.hwnd) return UiaHostProviderFromHwnd(g_m.hwnd, p);
		if (n && n->role == NodeRole::Edit && g_m.notes_hwnd) return UiaHostProviderFromHwnd(g_m.notes_hwnd, p);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Navigate(enum NavigateDirection dir, IRawElementProviderFragment **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		Node *n = node();
		if (!n) return S_OK;
		Node *target = nullptr;
		if (dir == NavigateDirection_Parent) target = g_m.get(n->parent);
		else if (dir == NavigateDirection_FirstChild && !n->children.empty()) target = g_m.get(n->children.front());
		else if (dir == NavigateDirection_LastChild && !n->children.empty()) target = g_m.get(n->children.back());
		else {
			Node *par = g_m.get(n->parent);
			if (par) {
				auto it = std::find(par->children.begin(), par->children.end(), m_id);
				if (it != par->children.end()) {
					if (dir == NavigateDirection_NextSibling && (it + 1) != par->children.end()) target = g_m.get(*(it + 1));
					else if (dir == NavigateDirection_PreviousSibling && it != par->children.begin()) target = g_m.get(*(it - 1));
				}
			}
		}
		if (target && target->prov) {
			*p = static_cast<IRawElementProviderFragment *>(target->prov);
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
		int v0 = UiaAppendRuntimeId, v1 = 200 + m_id;
		SafeArrayPutElement(sa, &i0, &v0);
		SafeArrayPutElement(sa, &i1, &v1);
		*p = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_BoundingRectangle(struct UiaRect *p) override {
		if (!p) return E_POINTER;
		Node *n = node();
		if (n && n->role == NodeRole::Edit && g_m.notes_hwnd) {
			RECT rc{};
			GetWindowRect(g_m.notes_hwnd, &rc);
			p->left = static_cast<double>(rc.left);
			p->top = static_cast<double>(rc.top);
			p->width = static_cast<double>(rc.right - rc.left);
			p->height = static_cast<double>(rc.bottom - rc.top);
			return S_OK;
		}
		POINT pt{16, 16 + m_id * 26};
		ClientToScreen(g_m.hwnd, &pt);
		p->left = static_cast<double>(pt.x);
		p->top = static_cast<double>(pt.y);
		p->width = 400.0;
		p->height = 24.0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetEmbeddedFragmentRoots(SAFEARRAY **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE SetFocus() override {
		Node *n = node();
		if (!n || !n->focusable) return E_INVALIDARG;
		g_m.focused_id = m_id;
		if (n->role == NodeRole::Edit && g_m.notes_hwnd) {
			::SetFocus(g_m.notes_hwnd);
		}
		UiaRaiseAutomationEvent(static_cast<IRawElementProviderSimple *>(this), UIA_AutomationFocusChangedEventId);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_FragmentRoot(IRawElementProviderFragmentRoot **p) override {
		if (!p) return E_POINTER;
		*p = static_cast<IRawElementProviderFragmentRoot *>(g_m.get(0)->prov);
		(*p)->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE ElementProviderFromPoint(double, double, IRawElementProviderFragment **p) override {
		if (!p) return E_POINTER;
		*p = static_cast<IRawElementProviderFragment *>(this);
		AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetFocus(IRawElementProviderFragment **p) override {
		if (!p) return E_POINTER;
		int fid = (::GetFocus() == g_m.notes_hwnd) ? 3 : g_m.focused_id;
		Node *n = g_m.get(fid);
		*p = (n && n->prov) ? static_cast<IRawElementProviderFragment *>(n->prov) : nullptr;
		if (*p) (*p)->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetSelection(SAFEARRAY **p) override {
		if (!p) return E_POINTER;
		SAFEARRAY *sa = SafeArrayCreateVector(VT_UNKNOWN, 0, 1);
		LONG idx = 0;
		ITextRangeProvider *r = new DocRange(0, 0);
		SafeArrayPutElement(sa, &idx, r);
		r->Release();
		*p = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetVisibleRanges(SAFEARRAY **p) override {
		if (!p) return E_POINTER;
		SAFEARRAY *sa = SafeArrayCreateVector(VT_UNKNOWN, 0, 1);
		LONG idx = 0;
		ITextRangeProvider *r = new DocRange(0, static_cast<int>(g_m.buf.size()));
		SafeArrayPutElement(sa, &idx, r);
		r->Release();
		*p = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE RangeFromChild(IRawElementProviderSimple *ch, ITextRangeProvider **p) override {
		if (!p) return E_POINTER;
		for (const auto &n : g_m.nodes) {
			if (static_cast<IRawElementProviderSimple *>(n->prov) == ch) {
				*p = new DocRange(n->start, n->end);
				return S_OK;
			}
		}
		*p = new DocRange(0, static_cast<int>(g_m.buf.size()));
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE RangeFromPoint(struct UiaPoint, ITextRangeProvider **p) override {
		if (!p) return E_POINTER;
		*p = new DocRange(0, 0);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_DocumentRange(ITextRangeProvider **p) override {
		if (!p) return E_POINTER;
		*p = new DocRange(0, static_cast<int>(g_m.buf.size()));
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_SupportedTextSelection(enum SupportedTextSelection *p) override {
		if (!p) return E_POINTER;
		*p = SupportedTextSelection_Single;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE SetValue(LPCWSTR val) override {
		if (g_m.notes_hwnd) SetWindowTextW(g_m.notes_hwnd, val ? val : L"");
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_Value(BSTR *p) override {
		if (!p) return E_POINTER;
		wchar_t buf[512] = {};
		if (g_m.notes_hwnd) GetWindowTextW(g_m.notes_hwnd, buf, 511);
		*p = SysAllocString(buf);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_IsReadOnly(WINBOOL *p) override {
		if (!p) return E_POINTER;
		*p = FALSE;
		return S_OK;
	}
private:
	std::atomic<LONG> m_ref;
	int m_id;
};

HRESULT STDMETHODCALLTYPE DocRange::GetEnclosingElement(IRawElementProviderSimple **p) {
	if (!p) return E_POINTER;
	for (const auto &n : g_m.nodes) {
		if (n->id != 0 && m_s >= n->start && m_s <= n->end) {
			*p = static_cast<IRawElementProviderSimple *>(n->prov);
			(*p)->AddRef();
			return S_OK;
		}
	}
	*p = static_cast<IRawElementProviderSimple *>(g_m.get(0)->prov);
	(*p)->AddRef();
	return S_OK;
}

static int add_node(int parent, NodeRole role, long ct, const std::wstring &name, const std::wstring &txt, bool focusable) {
	auto n = std::make_unique<Node>();
	int id = static_cast<int>(g_m.nodes.size());
	n->id = id; n->role = role; n->control_type = ct; n->name = name; n->focusable = focusable; n->parent = parent;
	n->start = static_cast<int>(g_m.buf.size());
	if (!txt.empty()) g_m.buf += txt;
	n->end = static_cast<int>(g_m.buf.size());
	if (!txt.empty()) g_m.buf.push_back(L'\n');
	n->prov = new DocProv(id);
	if (parent >= 0) g_m.nodes[static_cast<size_t>(parent)]->children.push_back(id);
	g_m.nodes.push_back(std::move(n));
	return id;
}

static const std::string &on_cmd(const std::string &line, bool &quit, void *) {
	static std::string r;
	std::string cmd, arg;
	e2e::split_command(line, cmd, arg);
	if (cmd == "ping") r = "OK";
	else if (cmd == "is_foreground") r = (GetForegroundWindow() == g_m.hwnd) ? "OK 1" : "OK 0";
	else if (cmd == "quit") { quit = true; r = "OK"; }
	else r = "ERR unknown";
	return r;
}

static LRESULT CALLBACK main_wp(HWND h, UINT m, WPARAM w, LPARAM l) {
	if (m == WM_CREATE) {
		g_m.notes_hwnd = CreateWindowExW(
			WS_EX_CLIENTEDGE, L"EDIT", L"",
			WS_CHILD | WS_VISIBLE | WS_TABSTOP | ES_MULTILINE | ES_AUTOVSCROLL | ES_WANTRETURN,
			16, 120, 420, 120, h, (HMENU)10, GetModuleHandleW(nullptr), nullptr
		);
		return 0;
	}
	if (m == WM_GETOBJECT && static_cast<long>(l) == UiaRootObjectId) {
		return UiaReturnRawElementProvider(h, w, l, static_cast<IRawElementProviderSimple *>(g_m.get(0)->prov));
	}
	if (m == E2E_WM_APP_CMD) { e2e::StdinHarness::handle_wm_cmd(l, on_cmd, nullptr); return 0; }
	if (m == WM_DESTROY) { PostQuitMessage(0); return 0; }
	return DefWindowProcW(h, m, w, l);
}

int wmain() {
	e2e::init_stdio();
	CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
	add_node(-1, NodeRole::Doc, UIA_DocumentControlTypeId, L"Document With Notes", L"", true);
	add_node(0, NodeRole::Heading, UIA_TextControlTypeId, L"Overview", L"Overview", false);
	add_node(0, NodeRole::Paragraph, UIA_TextControlTypeId, L"Notes section", L"Notes section", false);
	add_node(0, NodeRole::Edit, UIA_EditControlTypeId, L"Notes", L"", true);
	add_node(0, NodeRole::Paragraph, UIA_TextControlTypeId, L"Notes footer", L"Notes footer", false);
	g_m.nodes[0]->end = static_cast<int>(g_m.buf.size());

	HINSTANCE hi = GetModuleHandleW(nullptr);
	WNDCLASSEXW wc{};
	wc.cbSize = sizeof(wc);
	wc.lpfnWndProc = main_wp;
	wc.hInstance = hi;
	wc.lpszClassName = L"E2E_DOC_NOTES";
	RegisterClassExW(&wc);
	g_m.hwnd = CreateWindowExW(
		0, L"E2E_DOC_NOTES", L"Document Notes App", WS_OVERLAPPEDWINDOW,
		CW_USEDEFAULT, CW_USEDEFAULT, 520, 320, nullptr, nullptr, hi, nullptr
	);
	ShowWindow(g_m.hwnd, SW_SHOW);
	UpdateWindow(g_m.hwnd);
	e2e::StdinHarness harness(g_m.hwnd);
	harness.start();
	e2e::emit_ready(g_m.hwnd);
	MSG msg;
	while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	return 0;
}
"""
	exe = _compile_cxx_pe(
		wine_desktop.toolchain,
		tmp_path,
		"doc_textarea_64",
		src,
		("-lole32", "-loleaut32", "-luuid", "-luiautomationcore", "-luser32", "-lgdi32"),
	)
	app = wine_desktop.start_app(exe, prefix=wine_prefix, title="Document Notes App")
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(webSession.BROWSE_CONFIG)
	_wait_fragments(wine_desktop, "Document With Notes", "Overview", since=0, timeout=STARTUP_TIMEOUT)

	wine_desktop.press("control+Home")
	_step_fragment(wine_desktop, "Insert+control+f", "Find dialog", "Type the text you wish to find")
	wine_desktop.type_text("Notes")
	time.sleep(0.5)
	_step_fragment(wine_desktop, "Return", "Notes section")

	_step_fragment(wine_desktop, "e", "Notes", "edit")
	_step_fragment(wine_desktop, "Return", "Focus mode")
	wine_desktop.type_text("Line one")
	wine_desktop.press("Return")
	wine_desktop.type_text("Line two")
	_step(wine_desktop, "Up", "Line one")
	_step(wine_desktop, "Down", "Line two")
	_step_fragment(wine_desktop, "shift+Left", "o", "selected")
	_step_fragment(wine_desktop, "Escape", "Browse mode")
	_step_fragment(wine_desktop, "Insert+F3", "Notes footer")

	_close_and_check(wine_desktop, launch, ignoring=("stderr",))


# T3-15
def test_32BitAppCrashDoesNotBreak64BitBridgeOrNext32BitLaunch(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""F1+F6+F8: SIGKILL on focused 32-bit app leaves 64-bit app and new 32-bit launch working."""
	app32_a = wine_desktop.start_app(
		wine_bins.win32_msaa_32,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	app64 = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app32_a)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	sw64 = wine_desktop.mark()
	app32_a.process.kill()
	app32_a.process.wait(timeout=5.0)
	time.sleep(SETTLE)

	_activate_foreground(app64)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", since=sw64)
	_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")

	app32_b = wine_desktop.start_app(
		wine_bins.win32_msaa_32,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	sw32b = _switch_to_wine(wine_desktop, app32_b, use_alt_tab_on_x11=False)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=sw32b)
	_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")
	assert FREEZE_RECORD not in launch.text("nvda.log")

	_close_and_check(wine_desktop, launch)


# T3-16
def test_wineDocumentAndLinuxFirefoxSideBySide(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""F13+Firefox: WineBuffer and Linux Firefox AtSpiBuffer operate side by side without corruption."""
	_require_browse_libs_no_skip()

	wine_doc = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	ff = webSession.startFirefox(wine_desktop.session, "usable.html")
	webSession.waitForDocument("Usable page")

	launch = wine_desktop.start_nvda(webSession.BROWSE_CONFIG)
	launch.waitForLog("Buffer rendered", timeout=STARTUP_TIMEOUT)
	_wait_fragments(wine_desktop, "Usable page", "Welcome", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(wine_desktop, "control+Home", "heading level 1", "Welcome")
	_step_fragment(wine_desktop, "k", "the news", "link")
	_step_fragment(wine_desktop, "h", "News", "heading level 2")
	_step_fragment(wine_desktop, "Insert+space", "Focus mode")
	_step_fragment(wine_desktop, "Insert+space", "Browse mode")

	sw_wine = _switch_to_wine(wine_desktop, wine_doc)
	_wait_fragments(wine_desktop, "Sample Accessible Document", since=sw_wine)
	_step_fragment(wine_desktop, "control+Home", "Welcome Document")
	_step_fragment(wine_desktop, "h", "Polish", "Unicode Section", "heading level 2")
	_step_fragment(wine_desktop, "shift+k", "Visited Guide", "visited link")
	_step_fragment(wine_desktop, "Insert+space", "Focus mode")
	_step_fragment(wine_desktop, "Insert+space", "Browse mode")

	assert ff.window is not None
	sw_ff = _switch_to_native(wine_desktop, ff.window)
	_wait_fragments(wine_desktop, "Usable page", since=sw_ff)
	_step_fragment(wine_desktop, "control+Home", "heading level 1", "Welcome")
	_step_fragment(wine_desktop, "h", "News", "heading level 2")

	_close_and_check(wine_desktop, launch)
