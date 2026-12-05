"""The X server's own windows, for a window that says nothing of itself through AT-SPI.

mpv, games, SDL and other programs that draw their windows themselves register no accessible, so no
window:activate comes as one of them becomes active, and Linda said "Desktop" for want of a window.
On Windows NVDA still gives the focus to such a window, and says its title. Here the X server's
_NET_ACTIVE_WINDOW says which window is active, and the title, process and type are the window's
own properties. A thread of this module's own, on an X connection of its own, follows that property,
and the title of the window it names, and asks for a pump when either changes; the reads made from
NVDA's main thread go on another connection, under a lock.

Only in an X session: a Wayland compositor tells no client which window is active.
"""

import os
import select
import threading

from logHandler import log

from . import displayServer

#: The window types that are no window of an application's own: the desktop, and its panels.
_NOT_APPLICATION_TYPES = frozenset({"_NET_WM_WINDOW_TYPE_DESKTOP", "_NET_WM_WINDOW_TYPE_DOCK"})
#: Seconds the watcher's thread is waited for as it stops.
STOP_TIMEOUT = 2.0
#: Seconds the watcher waits, once the X server has sent it something, before it reads it: it is woken
#: by the same change of the active window as the key thread, which has to move the NVDA keys' grabs at
#: once. Linda looks for the active window 0.2 s after a change at the soonest.
READ_AFTER_SECONDS = 0.1

_lock = threading.RLock()
_display = None


def _connection():
	"""The connection reads from NVDA's main thread are made on, under _lock; None outside an X session."""
	global _display
	if displayServer.kind() != "x11":
		return None
	if _display is None:
		try:
			from Xlib import display

			_display = display.Display()
		except Exception:  # noqa: BLE001
			log.debugWarning("X11 windows: no connection to the X server", exc_info=True)
			return None
	return _display


def _closeConnection() -> None:
	global _display
	with _lock:
		connection, _display = _display, None
	if connection is not None:
		try:
			connection.close()
		except Exception:  # noqa: BLE001
			log.debugWarning("X11 windows: closing the X connection failed", exc_info=True)


def _activeWindowOn(connection) -> int | None:
	from Xlib import Xatom

	root = connection.screen().root
	prop = root.get_full_property(connection.intern_atom("_NET_ACTIVE_WINDOW"), Xatom.WINDOW)
	if prop is None or not len(prop.value):
		return None
	return int(prop.value[0])


def activeWindow() -> int | None:
	"""The window _NET_ACTIVE_WINDOW names: 0 when it names none, None when it is not known, as outside an
	X session or under a window manager that does not keep it."""
	with _lock:
		connection = _connection()
		if connection is None:
			return None
		try:
			return _activeWindowOn(connection)
		except Exception:  # noqa: BLE001
			log.debugWarning("X11 windows: reading the active window failed", exc_info=True)
			return None


def _window(connection, windowId: int):
	return connection.create_resource_object("window", windowId)


def _title(connection, windowId: int) -> str:
	window = _window(connection, windowId)
	name = window.get_full_property(
		connection.intern_atom("_NET_WM_NAME"), connection.intern_atom("UTF8_STRING")
	)
	if name is not None and name.value:
		value = name.value
		return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)
	legacy = window.get_wm_name()
	if isinstance(legacy, bytes):
		return legacy.decode("latin-1", "replace")
	return legacy or ""


def title(windowId: int) -> str:
	"""The window's title, as its window manager shows it; empty when it has none or has gone."""
	with _lock:
		connection = _connection()
		if connection is None:
			return ""
		try:
			return _title(connection, windowId)
		except Exception:  # noqa: BLE001
			return ""


def processID(windowId: int) -> int | None:
	"""The process the window says it belongs to, by _NET_WM_PID."""
	from Xlib import Xatom

	with _lock:
		connection = _connection()
		if connection is None:
			return None
		try:
			prop = _window(connection, windowId).get_full_property(
				connection.intern_atom("_NET_WM_PID"), Xatom.CARDINAL
			)
		except Exception:  # noqa: BLE001
			return None
	return int(prop.value[0]) if prop is not None and len(prop.value) else None


def windowClass(windowId: int) -> tuple[str, ...]:
	"""The window's WM_CLASS: its instance and class names."""
	with _lock:
		connection = _connection()
		if connection is None:
			return ()
		try:
			return tuple(str(name) for name in _window(connection, windowId).get_wm_class() or ())
		except Exception:  # noqa: BLE001
			return ()


def isApplicationWindow(windowId: int) -> bool:
	"""Whether the window is one of an application's own, and not the desktop or one of its panels, and is
	on the screen: marco leaves _NET_ACTIVE_WINDOW naming the last window after it has closed."""
	from Xlib import X, Xatom

	with _lock:
		connection = _connection()
		if connection is None:
			return False
		try:
			window = _window(connection, windowId)
			if window.get_attributes().map_state != X.IsViewable:
				return False
			prop = window.get_full_property(connection.intern_atom("_NET_WM_WINDOW_TYPE"), Xatom.ATOM)
			types = {connection.get_atom_name(atom) for atom in prop.value} if prop is not None else set()
		except Exception:  # noqa: BLE001
			return False
	return not types & _NOT_APPLICATION_TYPES


def location(windowId: int) -> tuple[int, int, int, int] | None:
	"""Where the window is on the screen: left, top, width and height."""
	with _lock:
		connection = _connection()
		if connection is None:
			return None
		try:
			window = _window(connection, windowId)
			geometry = window.get_geometry()
			origin = window.translate_coords(connection.screen().root, 0, 0)
		except Exception:  # noqa: BLE001
			return None
	# translate_coords gives where the root's origin is in the window.
	return -origin.x, -origin.y, geometry.width, geometry.height


class ActiveWindowWatcher:
	"""Follows _NET_ACTIVE_WINDOW, and the title of the window it names, on a thread of its own. That
	window going from the screen counts as another being active, as marco says nothing more when the last
	window closes."""

	def __init__(self, onChange) -> None:
		""":param onChange: Called on the watcher's thread with "active" as the active window changes, and
		with "title" as its title does."""
		self._onChange = onChange
		self._display = None
		self._thread: threading.Thread | None = None
		self._stopping = False
		self._watched = None
		self._wakeRead, self._wakeWrite = -1, -1

	def start(self) -> None:
		from Xlib import X, display

		connection = display.Display()
		try:
			connection.screen().root.change_attributes(event_mask=X.PropertyChangeMask)
			self._activeAtom = connection.intern_atom("_NET_ACTIVE_WINDOW")
			self._titleAtoms = {connection.intern_atom("_NET_WM_NAME"), connection.intern_atom("WM_NAME")}
			self._display = connection
			self._watch(_activeWindowOn(connection))
			connection.flush()
		except BaseException:
			self._display = None
			connection.close()
			raise
		self._wakeRead, self._wakeWrite = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
		self._thread = threading.Thread(target=self._run, name="lindaActiveWindow", daemon=True)
		self._thread.start()

	def stop(self) -> None:
		self._stopping = True
		thread = self._thread
		if thread is not None:
			try:
				os.write(self._wakeWrite, b"\0")
			except OSError:
				pass
			if thread is not threading.current_thread():
				thread.join(STOP_TIMEOUT)
				if thread.is_alive():
					log.debugWarning("X11 windows: the watcher's thread did not end in time")
					return
			self._thread = None
		connection, self._display = self._display, None
		if connection is not None:
			try:
				connection.close()
			except Exception:  # noqa: BLE001
				log.debugWarning("X11 windows: closing the watcher's connection failed", exc_info=True)
		for fd in (self._wakeRead, self._wakeWrite):
			if fd >= 0:
				os.close(fd)
		self._wakeRead, self._wakeWrite = -1, -1

	def _watch(self, windowId: int | None) -> None:
		"""Hear the title of windowId change, and it going, and no longer the window watched before."""
		from Xlib import X, error

		watched = self._watched
		if watched is not None and (windowId is None or watched.id != windowId):
			watched.change_attributes(event_mask=X.NoEventMask, onerror=error.CatchError(error.BadWindow))
			self._watched = None
		if windowId and self._watched is None:
			window = self._display.create_resource_object("window", windowId)
			window.change_attributes(
				event_mask=X.PropertyChangeMask | X.StructureNotifyMask,
				onerror=error.CatchError(error.BadWindow),
			)
			self._watched = window

	def _run(self) -> None:
		from Xlib import X, error

		connection = self._display
		try:
			while not self._stopping:
				# Events Xlib already holds first: reading a reply may have queued some, and select would
				# not see them.
				activeChanged = titleChanged = False
				while connection.pending_events():
					event = connection.next_event()
					watched = self._watched
					if event.type in (X.UnmapNotify, X.DestroyNotify):
						if watched is not None and event.window.id == watched.id:
							activeChanged = True
						continue
					if event.type != X.PropertyNotify:
						continue
					if event.atom == self._activeAtom:
						activeChanged = True
					elif (
						event.atom in self._titleAtoms
						and watched is not None
						and event.window.id == watched.id
					):
						titleChanged = True
				if activeChanged:
					self._watch(_activeWindowOn(connection))
					connection.flush()
					self._onChange("active")
				elif titleChanged:
					self._onChange("title")
				if activeChanged or titleChanged:
					continue
				readable, _w, _x = select.select([connection.fileno(), self._wakeRead], [], [])
				if connection.fileno() in readable:
					# The key thread hears the same change, and moves the NVDA keys' grabs to the window
					# that has the focus within a few milliseconds of it, while a chord typed meanwhile
					# reaches the application: python-xlib reads events in Python, and read at once
					# here they would hold that thread up. Nothing waits on what is read here sooner.
					select.select([self._wakeRead], [], [], READ_AFTER_SECONDS)
		except (error.ConnectionClosedError, OSError):
			if not self._stopping:
				log.debugWarning("X11 windows: the X server closed the watcher's connection")
		except Exception:
			log.exception("X11 windows: following the active window failed")


_watcher: ActiveWindowWatcher | None = None


def startWatching(onChange) -> bool:
	"""Follow the active window, in an X session; whether it is followed."""
	global _watcher
	if _watcher is not None or displayServer.kind() != "x11":
		return _watcher is not None
	watcher = ActiveWindowWatcher(onChange)
	try:
		watcher.start()
	except Exception:  # noqa: BLE001
		log.debugWarning("X11 windows: the active window cannot be followed", exc_info=True)
		return False
	_watcher = watcher
	return True


def stopWatching() -> None:
	global _watcher
	watcher, _watcher = _watcher, None
	if watcher is not None:
		watcher.stop()
	_closeConnection()
