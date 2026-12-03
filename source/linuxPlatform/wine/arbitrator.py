"""Focus and window arbitration between Wine bridge sessions and native Linux AT-SPI."""

from __future__ import annotations

import json
import os
import socket
import struct
import threading
import time
from typing import Any

from logHandler import log

from linuxPlatform import displayServer

from . import manager

_SWAY_IPC_MAGIC = b"i3-ipc"
_SWAY_GET_TREE = 4
_SWAY_CACHE_SECONDS = 0.05

_SWITCHER_OR_SHELL_EXES = frozenset(
	{
		"marco",
		"gnome-shell",
		"kwin_wayland",
		"plasmashell",
		"mate-panel",
		"waybar",
		"mate-screensaver-dialog",
	}
)
_XWAYLAND_FRAME_APP_NAMES = frozenset({"mutter-x11-frames"})
_XWAYLAND_FRAME_PATH_PREFIX = "/org/gtk/application/mutter_x11_frames/"

_lock = threading.RLock()
_initialized = False
_wineForegroundActive = False
_preOwnGuiWineActive = False
_pendingWineRefocus = False
_wineForegroundSessionId: int | None = None
_wineForegroundHwnd: int = 0
_wineFocusHwnd: int = 0
_wineForegroundAt = 0.0
_nativeFocusedAt = 0.0
_ownGuiClosedAt = 0.0
_nativeFocusPid = 0
_stateVersion = 0

_xDisplay: Any = None
_x11Lock = threading.RLock()
_swayTreeCache: tuple[float, dict[str, Any] | None] = (0.0, None)


def stateVersion() -> int:
	with _lock:
		return _stateVersion


def _procExeBasename(pid: int) -> str:
	try:
		return os.path.basename(os.readlink(f"/proc/{pid}/exe").removesuffix(" (deleted)"))
	except OSError:
		return ""


def _procArgv0(pid: int) -> str:
	try:
		with open(f"/proc/{pid}/cmdline", "rb") as f:
			raw = f.read()
		if not raw:
			return ""
		first = raw.split(b"\0", 1)[0]
		return os.fsdecode(first)
	except OSError:
		return ""


def isXWaylandFrameHelperPid(pid: int | None) -> bool:
	"""Whether *pid* is a compositor XWayland window-decoration helper such as mutter-x11-frames."""
	if not pid or pid <= 0 or pid == os.getpid():
		return False
	exe = _procExeBasename(pid).lower()
	if exe in _XWAYLAND_FRAME_APP_NAMES or "mutter-x11-frames" in exe:
		return True
	argv0 = os.path.basename(_procArgv0(pid)).lower()
	return argv0 in _XWAYLAND_FRAME_APP_NAMES or "mutter-x11-frames" in argv0


def isXWaylandFrameNode(node: Any, pid: int | None = None) -> bool:
	"""Whether AT-SPI *node* belongs to a compositor XWayland decoration frame helper (issue #108)."""
	if node is not None:
		path = getattr(node, "path", "")
		if isinstance(path, str) and path.startswith(_XWAYLAND_FRAME_PATH_PREFIX):
			return True
		try:
			from linuxPlatform.atspi import handler as atspiHandler

			busName = getattr(node, "busName", "")
			if busName:
				appName = atspiHandler._applicationNames.get(busName, "")
				if appName.lower() in _XWAYLAND_FRAME_APP_NAMES:
					return True
		except Exception:  # noqa: BLE001, S110
			pass
	if pid is None and node is not None:
		try:
			from linuxPlatform.atspi import handler as atspiHandler

			pid = atspiHandler.processIDOf(node)
		except Exception:  # noqa: BLE001
			pid = None
	return isXWaylandFrameHelperPid(pid)


def isWineLinuxPid(pid: int | None) -> bool:
	if not pid or pid <= 0 or pid == os.getpid():
		return False
	if manager.isKnownWineLinuxPid(pid):
		return True
	exe = _procExeBasename(pid).lower()
	if exe in _SWITCHER_OR_SHELL_EXES:
		return False
	if exe.startswith("wine") or exe == "wineserver":
		return True
	argv0 = os.path.basename(_procArgv0(pid)).lower()
	return argv0.endswith(".exe") and manager.hasActiveSessions()


def _isExeWmClass(classes: tuple[str, ...]) -> bool:
	for cls in classes:
		low = cls.lower()
		if low.endswith(".exe") or low == "wine":
			return True
	return False


def _getXDisplay(*, allowXWayland: bool = False) -> Any | None:
	global _xDisplay
	if displayServer.kind() != "x11" and not (
		allowXWayland and displayServer.compositor() == "sway" and os.environ.get("DISPLAY")
	):
		return None
	with _x11Lock:
		if _xDisplay is not None:
			return _xDisplay
		try:
			from Xlib import display as xdisplay

			_xDisplay = xdisplay.Display()
		except Exception:  # noqa: BLE001
			_xDisplay = None
		return _xDisplay


def _repairSwayXWaylandInputFocus(winId: int) -> None:
	if not winId or not os.environ.get("DISPLAY") or displayServer.compositor() != "sway":
		return
	with _x11Lock:
		d = _getXDisplay(allowXWayland=True)
		if d is None:
			return
		try:
			from Xlib import X, Xatom

			focus = d.get_input_focus()
			if focus.focus not in (X.PointerRoot, X.NONE):
				return
			root = d.screen().root
			atom = d.intern_atom("_NET_ACTIVE_WINDOW")
			prop = root.get_full_property(atom, Xatom.WINDOW)
			if not prop or not prop.value or int(prop.value[0]) != winId:
				return
			win = d.create_resource_object("window", winId)
			win.set_input_focus(X.RevertToParent, X.CurrentTime)
			d.flush()
		except Exception:  # noqa: BLE001, S110
			pass


def _closeXDisplay() -> None:
	global _xDisplay
	with _x11Lock:
		d = _xDisplay
		_xDisplay = None
		if d is not None:
			try:
				d.close()
			except Exception:  # noqa: BLE001, S110
				pass


def _x11WindowInfo(winId: int) -> tuple[int | None, tuple[str, ...]]:
	if not winId:
		return None, ()
	with _x11Lock:
		d = _getXDisplay()
		if d is None:
			return None, ()
		try:
			from Xlib import Xatom

			win = d.create_resource_object("window", winId)
			pidAtom = d.intern_atom("_NET_WM_PID")
			prop = win.get_full_property(pidAtom, Xatom.CARDINAL)
			pid = int(prop.value[0]) if prop and prop.value else None
			wmClass = win.get_wm_class() or ()
			return pid, tuple(str(c) for c in wmClass)
		except Exception:  # noqa: BLE001
			return None, ()


def _x11ActiveWindowInfo() -> tuple[int | None, tuple[str, ...]] | None:
	with _x11Lock:
		d = _getXDisplay()
		if d is None:
			return None
		try:
			from Xlib import Xatom

			root = d.screen().root
			atom = d.intern_atom("_NET_ACTIVE_WINDOW")
			prop = root.get_full_property(atom, Xatom.WINDOW)
			if not prop or not prop.value:
				return None
			winId = int(prop.value[0])
			if not winId:
				return 0, ()
			return _x11WindowInfo(winId)
		except Exception:  # noqa: BLE001
			return None


def _swayQueryTree() -> dict[str, Any] | None:
	global _swayTreeCache
	if not displayServer.isWayland() or displayServer.compositor() != "sway":
		return None
	now = time.monotonic()
	with _lock:
		cachedAt, cachedTree = _swayTreeCache
		if now - cachedAt < _SWAY_CACHE_SECONDS and cachedTree is not None:
			return cachedTree
	sockPath = os.environ.get("SWAYSOCK", "")
	if not sockPath:
		return None
	try:
		with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
			s.settimeout(0.25)
			s.connect(sockPath)
			s.sendall(_SWAY_IPC_MAGIC + struct.pack("<II", 0, _SWAY_GET_TREE))
			hdr = b""
			while len(hdr) < 14:
				chunk = s.recv(14 - len(hdr))
				if not chunk:
					return None
				hdr += chunk
			magic, length, _rtype = struct.unpack("<6sII", hdr)
			if magic != _SWAY_IPC_MAGIC or length > 8 * 1024 * 1024:
				return None
			payload = bytearray()
			while len(payload) < length:
				chunk = s.recv(length - len(payload))
				if not chunk:
					return None
				payload.extend(chunk)
		tree = json.loads(payload.decode("utf-8"))
	except (OSError, ValueError):
		return None
	with _lock:
		_swayTreeCache = (time.monotonic(), tree)
	return tree


def _findSwayFocusedNode(node: dict[str, Any]) -> dict[str, Any] | None:
	if node.get("focused"):
		return node
	for key in ("nodes", "floating_nodes"):
		for child in node.get(key) or ():
			found = _findSwayFocusedNode(child)
			if found is not None:
				return found
	return None


def _findSwayNodeAtPoint(node: dict[str, Any], x: int, y: int) -> dict[str, Any] | None:
	for key in ("floating_nodes", "nodes"):
		for child in reversed(node.get(key) or ()):
			if not child.get("visible", True):
				continue
			found = _findSwayNodeAtPoint(child, x, y)
			if found is not None:
				return found
	if node.get("pid"):
		rect = node.get("rect") or {}
		rx = rect.get("x", 0)
		ry = rect.get("y", 0)
		rw = rect.get("width", 0)
		rh = rect.get("height", 0)
		if rx <= x < rx + rw and ry <= y < ry + rh:
			return node
	return None


def _isSwayWineNode(node: dict[str, Any]) -> bool:
	pid = node.get("pid")
	if isinstance(pid, int) and pid == os.getpid():
		return False
	if isinstance(pid, int) and isWineLinuxPid(pid):
		return True
	winProps = node.get("window_properties") or {}
	cls = str(winProps.get("class") or "")
	if cls.lower().endswith(".exe"):
		if isinstance(pid, int) and pid > 0:
			manager.registerWineLinuxPid(pid)
		return True
	return False


def _atspiActiveOwner() -> tuple[bool, int, Any]:
	try:
		from linuxPlatform.atspi import handler as atspiHandler

		if not atspiHandler.isForegroundActive():
			return False, 0, None
		win = atspiHandler.activeWindow()
		if win is None or not atspiHandler.isForegroundActive():
			return False, 0, None
		pid = atspiHandler.processIDOf(win)
		return True, pid, win
	except Exception:  # noqa: BLE001
		return False, 0, None


def _atspiActiveOwnerPid() -> tuple[bool, int]:
	hasWin, pid, _win = _atspiActiveOwner()
	return hasWin, pid


def _isOwnGuiAtspiObject(obj: Any) -> tuple[bool, bool]:
	"""Return (is_own_gui_atspi, is_live)."""
	if obj is None:
		return False, False
	try:
		from NVDAObjects.AtSpi import AtSpi

		from linuxPlatform.atspi import handler as atspiHandler
	except Exception:  # noqa: BLE001
		return False, False
	if not isinstance(obj, AtSpi) or getattr(obj, "processID", None) != os.getpid():
		return False, False
	node = getattr(obj, "node", None)
	if node is None:
		return True, False
	try:
		states = atspiHandler.client().states(node)
		if "defunct" in states or "showing" not in states:
			return True, False
		return True, bool(states & {"focused", "selected", "active", "showing"})
	except Exception:  # noqa: BLE001
		return True, False


def _isOwnGuiOverrideActive() -> bool:
	global _nativeFocusPid, _stateVersion
	try:
		import api
		import eventHandler

		sawDeadOwnGui = False
		for cand in (eventHandler.lastQueuedFocusObject, api.getFocusObject()):
			isOwn, isLive = _isOwnGuiAtspiObject(cand)
			if isOwn:
				if isLive:
					return True
				sawDeadOwnGui = True
		if sawDeadOwnGui:
			with _lock:
				if _nativeFocusPid == os.getpid():
					_nativeFocusPid = 0
					_stateVersion += 1
			return False
	except Exception:  # noqa: BLE001, S110
		pass
	with _lock:
		return (
			not _wineForegroundActive
			and _nativeFocusPid == os.getpid()
			and _nativeFocusedAt > _wineForegroundAt
		)


def isWineForeground() -> bool:
	if not manager.hasActiveSessions():
		return False
	if _isOwnGuiOverrideActive():
		return False
	kind = displayServer.kind()
	if kind == "x11":
		info = _x11ActiveWindowInfo()
		if info is not None:
			xpid, wmClasses = info
			if xpid == os.getpid():
				with _lock:
					recentPopupClose = _wineForegroundActive and (time.monotonic() - _ownGuiClosedAt) < 0.25
				if not recentPopupClose:
					return False
			elif xpid is not None and isWineLinuxPid(xpid):
				return True
			elif _isExeWmClass(wmClasses):
				if xpid:
					manager.registerWineLinuxPid(xpid)
				return True
			elif xpid:
				# An explicit non-Wine X11 window is active.
				return False
			elif xpid == 0 and not wmClasses:
				# EWMH window manager explicitly reports no active window (_NET_ACTIVE_WINDOW == 0).
				return False
	elif kind == "wayland" and displayServer.compositor() == "sway":
		tree = _swayQueryTree()
		if tree is not None:
			focused = _findSwayFocusedNode(tree)
			if focused is not None:
				if _isSwayWineNode(focused):
					xwin = focused.get("window")
					if isinstance(xwin, int) and xwin > 0:
						_repairSwayXWaylandInputFocus(xwin)
					return True
				if focused.get("pid"):
					return False
	else:
		# Generic Wayland compositor (e.g. Mutter/KWin): active native AT-SPI window wins over Wine,
		# except compositor XWayland decoration frame helpers (mutter-x11-frames) which only wrap
		# XWayland client windows (including Wine) and never own application focus (issue #108).
		hasWin, pid, winNode = _atspiActiveOwner()
		if (
			hasWin
			and not isXWaylandFrameNode(winNode, pid=pid)
			and (pid == os.getpid() or (pid > 0 and not isWineLinuxPid(pid)))
		):
			return False

	with _lock:
		return _wineForegroundActive


def shouldSuppressAtspiNode(node: Any) -> bool:
	if not manager.hasActiveSessions():
		return False
	try:
		from linuxPlatform.atspi import handler as atspiHandler

		pid = atspiHandler.processIDOf(node)
	except Exception:  # noqa: BLE001
		pid = 0
	if isXWaylandFrameNode(node, pid=pid):
		return True
	if not pid or pid == os.getpid():
		return False
	exe = _procExeBasename(pid).lower()
	if exe in _SWITCHER_OR_SHELL_EXES:
		return False
	return isWineLinuxPid(pid)


def shouldSuppressFocusDesktop() -> bool:
	return isWineForeground()


def _scheduleRefocusWine() -> None:
	try:
		import core

		for delayMs in (10, 40, 100, 200):
			core.callLater(delayMs, refocusWineIfActive)
	except Exception:  # noqa: BLE001, S110
		pass


def onOwnGuiPopupClosed() -> None:
	global _wineForegroundActive, _preOwnGuiWineActive, _nativeFocusPid, _ownGuiClosedAt, _stateVersion
	shouldRefocus = False
	with _lock:
		if _nativeFocusPid == os.getpid():
			_nativeFocusPid = 0
		_ownGuiClosedAt = time.monotonic()
		if _preOwnGuiWineActive and manager.hasActiveSessions():
			_wineForegroundActive = True
			_preOwnGuiWineActive = False
			shouldRefocus = True
		_stateVersion += 1
	_notifyInputHookCapture()
	if shouldRefocus or isWineForeground():
		refocusWineIfActive()
		_scheduleRefocusWine()


def refocusWineIfActive() -> None:
	if not isWineForeground():
		return
	_notifyInputHookCapture()
	try:
		import api
		import eventHandler
		from NVDAObjects.Wine import WineObject

		focus = api.getFocusObject()
		if isinstance(focus, WineObject):
			return
		snap = manager.getFocusedSnapshot()
		if snap is None or snap.get("windowClassName") == "#32769":
			return
		obj = manager._getOrUpdateLiveObject(snap["sessionId"], snap["id"], snap)
		if obj is not None:
			eventHandler.queueEvent("gainFocus", obj)
	except Exception:  # noqa: BLE001
		log.debugWarning("Failed refocusing active Wine object", exc_info=True)


def recentlyClosedOwnGui(windowSec: float = 0.5) -> bool:
	with _lock:
		return _ownGuiClosedAt > 0.0 and (time.monotonic() - _ownGuiClosedAt) <= windowSec


def shouldAcceptWineFocus(sessionId: int, snapshot: dict[str, Any] | None) -> bool:
	global _pendingWineRefocus
	del sessionId, snapshot
	if isWineForeground():
		with _lock:
			_pendingWineRefocus = False
		return True
	with _lock:
		if _wineForegroundActive and not _isOwnGuiOverrideActive():
			_pendingWineRefocus = True
	return False


def shouldAcceptWineEvent(sessionId: int, kind: str, snapshot: dict[str, Any] | None) -> bool:
	if kind == "alert":
		return manager.hasActiveSessions()
	if not isWineForeground():
		return False
	if kind == "liveRegion":
		return manager.isForegroundProcessOrWindow(sessionId, snapshot)
	return True


def _notifyInputHookCapture() -> None:
	try:
		from linuxPlatform import inputHook

		inputHook.notifyCaptureChanged()
	except Exception:  # noqa: BLE001, S110
		pass


def onWineForegroundWindow(sessionId: int, params: dict[str, Any]) -> None:
	global _wineForegroundActive, _preOwnGuiWineActive, _pendingWineRefocus
	global _wineForegroundSessionId, _wineForegroundHwnd, _wineFocusHwnd
	global _wineForegroundAt, _nativeFocusPid, _stateVersion
	active = bool(params.get("active", False))
	snap = params.get("snapshot")
	if active and isinstance(snap, dict) and snap.get("windowClassName") == "#32769":
		return
	hwnd = params.get("hwnd", 0)
	linuxPid = params.get("linuxPid")
	if isinstance(linuxPid, int) and not isinstance(linuxPid, bool) and linuxPid > 0:
		manager.registerWineLinuxPid(linuxPid, sessionId=sessionId)
	with _lock:
		if active:
			_wineForegroundActive = True
			_preOwnGuiWineActive = False
			_wineForegroundSessionId = sessionId
			_wineForegroundHwnd = int(hwnd) if isinstance(hwnd, int) else 0
			_wineFocusHwnd = 0
			_wineForegroundAt = time.monotonic()
			_nativeFocusPid = 0
		elif _wineForegroundSessionId == sessionId and (
			not hwnd or hwnd in (_wineForegroundHwnd, _wineFocusHwnd)
		):
			_wineForegroundActive = False
			_preOwnGuiWineActive = False
			_pendingWineRefocus = False
			_wineForegroundHwnd = 0
			_wineFocusHwnd = 0
		_stateVersion += 1
	if active and not isWineForeground() and not _isOwnGuiOverrideActive():
		with _lock:
			_pendingWineRefocus = True
	_notifyInputHookCapture()
	if active and displayServer.isWayland() and displayServer.compositor() == "sway":
		tree = _swayQueryTree()
		if tree is not None:
			focused = _findSwayFocusedNode(tree)
			if focused is not None and _isSwayWineNode(focused):
				xwin = focused.get("window")
				if isinstance(xwin, int) and xwin > 0:
					_repairSwayXWaylandInputFocus(xwin)


def onWineFocus(sessionId: int, snapshot: dict[str, Any]) -> None:
	global _wineForegroundActive, _preOwnGuiWineActive, _wineForegroundSessionId
	global _wineForegroundHwnd, _wineFocusHwnd
	global _wineForegroundAt, _nativeFocusPid, _stateVersion
	linuxPid = snapshot.get("linuxPid")
	if isinstance(linuxPid, int) and not isinstance(linuxPid, bool) and linuxPid > 0:
		manager.registerWineLinuxPid(linuxPid, sessionId=sessionId)
	# Do not steal foreground while NVDA's own native menu/dialog owns focus.
	if _isOwnGuiOverrideActive():
		return
	with _lock:
		if _nativeFocusPid == os.getpid() and _nativeFocusedAt > _wineForegroundAt:
			return
		if _nativeFocusedAt <= _wineForegroundAt or not _wineForegroundActive:
			sameSession = _wineForegroundSessionId == sessionId
			_wineForegroundActive = True
			_preOwnGuiWineActive = False
			_wineForegroundSessionId = sessionId
			hwnd = snapshot.get("hwnd", 0)
			if isinstance(hwnd, int) and hwnd:
				_wineFocusHwnd = hwnd
				if snapshot.get("isTopLevel") or not sameSession or not _wineForegroundHwnd:
					_wineForegroundHwnd = hwnd
			elif not sameSession:
				_wineForegroundHwnd = 0
				_wineFocusHwnd = 0
			_wineForegroundAt = time.monotonic()
			_nativeFocusPid = 0
			_stateVersion += 1
	_notifyInputHookCapture()


def onWineWindowDestroyed(sessionId: int, hwnd: int) -> None:
	global _wineForegroundActive, _preOwnGuiWineActive, _pendingWineRefocus
	global _wineForegroundHwnd, _wineFocusHwnd, _stateVersion
	with _lock:
		if _wineForegroundSessionId == sessionId:
			matchedFocus = hwnd == _wineFocusHwnd
			if matchedFocus:
				_wineFocusHwnd = 0
			if hwnd == _wineForegroundHwnd or (_wineForegroundHwnd == 0 and matchedFocus):
				_wineForegroundActive = False
				_preOwnGuiWineActive = False
				_pendingWineRefocus = False
				_wineForegroundHwnd = 0
				_wineFocusHwnd = 0
		_stateVersion += 1
	_notifyInputHookCapture()


def onSessionClosed(sessionId: int) -> None:
	global _wineForegroundActive, _preOwnGuiWineActive, _pendingWineRefocus
	global _wineForegroundSessionId, _wineForegroundHwnd, _wineFocusHwnd
	global _stateVersion
	with _lock:
		if _wineForegroundSessionId == sessionId:
			_wineForegroundActive = False
			_preOwnGuiWineActive = False
			_pendingWineRefocus = False
			_wineForegroundSessionId = None
			_wineForegroundHwnd = 0
			_wineFocusHwnd = 0
		_stateVersion += 1
	_notifyInputHookCapture()


def onAtspiNativeWindowActivated(pid: int | None) -> None:
	global _wineForegroundActive, _preOwnGuiWineActive, _pendingWineRefocus
	global _nativeFocusedAt, _nativeFocusPid, _stateVersion
	if pid and (isWineLinuxPid(pid) or isXWaylandFrameHelperPid(pid)):
		return
	with _lock:
		if pid and pid == os.getpid():
			_preOwnGuiWineActive = _preOwnGuiWineActive or _wineForegroundActive
		else:
			_preOwnGuiWineActive = False
		_pendingWineRefocus = False
		_nativeFocusedAt = time.monotonic()
		_nativeFocusPid = pid or 0
		_wineForegroundActive = False
		_stateVersion += 1


def onAtspiNativeWindowDeactivated(pid: int | None) -> None:
	global _wineForegroundActive, _preOwnGuiWineActive, _pendingWineRefocus
	global _nativeFocusPid, _stateVersion
	shouldRefocus = False
	with _lock:
		if pid == os.getpid() or (not pid and _nativeFocusPid == os.getpid()):
			_nativeFocusPid = 0
			if _preOwnGuiWineActive and manager.hasActiveSessions():
				_wineForegroundActive = True
				_preOwnGuiWineActive = False
				_pendingWineRefocus = False
				shouldRefocus = True
		else:
			if not pid or pid == _nativeFocusPid:
				_nativeFocusPid = 0
			if _pendingWineRefocus and _wineForegroundActive and manager.hasActiveSessions():
				_pendingWineRefocus = False
				shouldRefocus = True
		_stateVersion += 1
	_notifyInputHookCapture()
	if shouldRefocus:
		refocusWineIfActive()
		_scheduleRefocusWine()


def onAtspiNativeFocus(pid: int | None) -> None:
	global _wineForegroundActive, _preOwnGuiWineActive, _pendingWineRefocus
	global _nativeFocusedAt, _nativeFocusPid, _stateVersion
	if pid and (isWineLinuxPid(pid) or isXWaylandFrameHelperPid(pid)):
		return
	with _lock:
		if pid and pid == os.getpid():
			_preOwnGuiWineActive = _preOwnGuiWineActive or _wineForegroundActive
		else:
			_preOwnGuiWineActive = False
		_pendingWineRefocus = False
		_nativeFocusedAt = time.monotonic()
		_nativeFocusPid = pid or 0
		_wineForegroundActive = False
		_stateVersion += 1


def wineWindowAtPoint(x: int, y: int) -> bool:
	if not manager.hasActiveSessions():
		return False
	kind = displayServer.kind()
	if kind == "x11":
		try:
			from linuxPlatform import pointer

			if pointer.isAvailable():
				pid = pointer.processAt(x, y)
				if pid == os.getpid():
					return False
				if pid:
					return isWineLinuxPid(pid)
		except Exception:  # noqa: BLE001
			log.debugWarning(f"Wine arbitrator X11 point lookup failed at ({x}, {y})", exc_info=True)
		return isWineForeground()
	if kind == "wayland" and displayServer.compositor() == "sway":
		tree = _swayQueryTree()
		if tree is not None:
			node = _findSwayNodeAtPoint(tree, x, y)
			if node is not None:
				return _isSwayWineNode(node)
			return False
	return isWineForeground()


def resolveRelation(relation: Any) -> dict[str, Any] | None:
	if relation in ("focus", "foreground"):
		if not isWineForeground():
			return None
		return manager.getRelationKwargs(relation)
	if isinstance(relation, tuple) and len(relation) == 2:
		x, y = int(relation[0]), int(relation[1])
		if not wineWindowAtPoint(x, y):
			return None
		return manager.getRelationKwargs((x, y))
	return None


def initialize() -> None:
	global _initialized
	with _lock:
		_initialized = True


def terminate() -> None:
	global _initialized, _wineForegroundActive, _preOwnGuiWineActive, _pendingWineRefocus
	global _wineForegroundSessionId, _wineForegroundHwnd, _wineFocusHwnd
	global _nativeFocusedAt, _nativeFocusPid, _stateVersion, _swayTreeCache
	_closeXDisplay()
	with _lock:
		_initialized = False
		_wineForegroundActive = False
		_preOwnGuiWineActive = False
		_pendingWineRefocus = False
		_wineForegroundSessionId = None
		_wineForegroundHwnd = 0
		_wineFocusHwnd = 0
		_nativeFocusedAt = 0.0
		_nativeFocusPid = 0
		_stateVersion += 1
		_swayTreeCache = (0.0, None)
