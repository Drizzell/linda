"""Notifying systemd when Linda is ready, alive and stopping, when systemd started it.

Units such as Orca 51.1's orca.service use Type=notify-reload and WatchdogSec=10. When Linda is
started in place of Orca by such a unit, systemd sets NOTIFY_SOCKET (and WATCHDOG_USEC /
WATCHDOG_PID) in the environment and kills the process with SIGABRT if it does not send READY=1 and
periodic WATCHDOG=1 datagrams.

The environment variables are removed as Linda starts (like sessionClient.takeStartupId) so child
processes started by Linda never inherit systemd's notification socket.
"""

import os
import socket
import threading

from logHandler import log

NOTIFY_SOCKET_VARIABLE = "NOTIFY_SOCKET"
WATCHDOG_USEC_VARIABLE = "WATCHDOG_USEC"
WATCHDOG_PID_VARIABLE = "WATCHDOG_PID"
#: Lower bound in seconds for the watchdog ping interval, preventing busy loops on tiny values.
MIN_WATCHDOG_INTERVAL = 0.05
#: Seconds stop() waits for the watchdog thread to exit.
STOP_TIMEOUT = 1.0

_socketPath: str | None = None
_watchdogInterval: float | None = None
_started = False
_stopEvent: threading.Event | None = None
_watchdogThread: threading.Thread | None = None


def _socketAddress(path: str) -> str | bytes:
	"""Convert a NOTIFY_SOCKET value to the address socket.sendto expects.

	A leading '@' denotes a Linux abstract Unix domain socket (replaced by a leading NUL byte).
	"""
	if path.startswith("@"):
		return b"\0" + path[1:].encode("utf-8", "surrogateescape")
	return path


def takeEnvironment() -> None:
	"""Capture and unset systemd's notification variables before Linda starts any child process."""
	global _socketPath, _watchdogInterval
	rawSocket = os.environ.pop(NOTIFY_SOCKET_VARIABLE, "")
	rawUsec = os.environ.pop(WATCHDOG_USEC_VARIABLE, "")
	rawPid = os.environ.pop(WATCHDOG_PID_VARIABLE, "")

	_socketPath = None
	_watchdogInterval = None
	if len(rawSocket) < 2 or rawSocket[0] not in ("/", "@"):
		return
	_socketPath = rawSocket

	if rawUsec:
		if rawPid and rawPid != str(os.getpid()):
			return
		try:
			usec = int(rawUsec)
		except ValueError:
			return
		if usec > 0:
			_watchdogInterval = max(usec / 1_000_000 / 2, MIN_WATCHDOG_INTERVAL)


def notify(state: str, socketPath: str | None = None) -> bool:
	"""Send a single sd_notify state message; returns True if the datagram was sent."""
	path = _socketPath if socketPath is None else socketPath
	if not path:
		return False
	sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC)
	try:
		sock.setblocking(False)
		sock.sendto(state.encode("utf-8"), _socketAddress(path))
		return True
	except OSError as e:
		log.debugWarning(f"systemd notification {state!r} failed: {e}")
		return False
	finally:
		sock.close()


def _feedWatchdog(path: str, interval: float, stopEvent: threading.Event) -> None:
	while not stopEvent.wait(interval):
		notify("WATCHDOG=1", path)


def start() -> None:
	"""Send READY=1 and start feeding the systemd watchdog if configured."""
	global _started, _stopEvent, _watchdogThread
	if not _socketPath or _started:
		return
	_started = True
	notify("READY=1", _socketPath)
	if _watchdogInterval is not None:
		stopEvent = threading.Event()
		thread = threading.Thread(
			target=_feedWatchdog,
			args=(_socketPath, _watchdogInterval, stopEvent),
			name="lindaSystemdWatchdog",
			daemon=True,
		)
		_stopEvent = stopEvent
		_watchdogThread = thread
		thread.start()


def stop() -> None:
	"""Stop the watchdog thread and send STOPPING=1 if READY=1 was sent."""
	global _started, _stopEvent, _watchdogThread
	stopEvent, _stopEvent = _stopEvent, None
	thread, _watchdogThread = _watchdogThread, None
	if stopEvent is not None:
		stopEvent.set()
	if thread is not None:
		thread.join(STOP_TIMEOUT)
	if _started and _socketPath:
		notify("STOPPING=1", _socketPath)
	_started = False
