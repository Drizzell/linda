"""systemd sd_notify integration (READY=1, WATCHDOG=1, STOPPING=1) for units such as Orca 51.1's
orca.service (Type=notify-reload, WatchdogSec=10).

Run under the rig:

	nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_systemdNotify.py
"""

import tempfile
from pathlib import Path

import harness

UNIT_CHILD = r"""
import os, socket, threading, time
from linuxPlatform import systemdNotify

def recvAll(sock, count, timeout=3.0):
	got = []
	sock.settimeout(timeout)
	deadline = time.monotonic() + timeout
	while len(got) < count:
		remaining = deadline - time.monotonic()
		if remaining <= 0:
			break
		sock.settimeout(remaining)
		try:
			got.append(sock.recv(256).decode("utf-8"))
		except TimeoutError:
			break
	return got

# 1. Filesystem socket + watchdog pings.
fsSocket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
fsSocket.bind(FS_PATH)
os.environ["NOTIFY_SOCKET"] = FS_PATH
os.environ["WATCHDOG_USEC"] = "200000"
os.environ["WATCHDOG_PID"] = str(os.getpid())
systemdNotify.takeEnvironment()
envCleared = not any(
	name in os.environ for name in ("NOTIFY_SOCKET", "WATCHDOG_USEC", "WATCHDOG_PID")
)
systemdNotify.start()
fsMessages = recvAll(fsSocket, 3, timeout=3.0)
systemdNotify.stop()
fsMessages.extend(recvAll(fsSocket, 1, timeout=1.0))
fsSocket.close()
threadsLeft = [t.name for t in threading.enumerate() if t.name == "lindaSystemdWatchdog"]

# 2. Abstract socket without watchdog.
absName = f"linda-notify-test-{os.getpid()}"
absSocket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
absSocket.bind(b"\0" + absName.encode("utf-8"))
os.environ["NOTIFY_SOCKET"] = f"@{absName}"
systemdNotify.takeEnvironment()
systemdNotify.start()
systemdNotify.stop()
absMessages = recvAll(absSocket, 2, timeout=1.0)
absSocket.close()

# 3. Mismatched WATCHDOG_PID sends READY=1 and STOPPING=1 but no WATCHDOG=1.
mismatchSocket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
mismatchSocket.bind(MISMATCH_PATH)
os.environ["NOTIFY_SOCKET"] = MISMATCH_PATH
os.environ["WATCHDOG_USEC"] = "100000"
os.environ["WATCHDOG_PID"] = str(os.getpid() + 99999)
systemdNotify.takeEnvironment()
systemdNotify.start()
time.sleep(0.25)
systemdNotify.stop()
mismatchMessages = recvAll(mismatchSocket, 4, timeout=0.3)
mismatchSocket.close()

# 4. Unset NOTIFY_SOCKET is a clean no-op.
systemdNotify.takeEnvironment()
systemdNotify.start()
systemdNotify.stop()

result = {
	"envCleared": envCleared,
	"fsMessages": fsMessages,
	"threadsLeft": threadsLeft,
	"absMessages": absMessages,
	"mismatchMessages": mismatchMessages,
}
"""


def test_systemdNotifySendsReadyWatchdogAndStopping(tmp_path: Path):
	sockDir = Path(tempfile.mkdtemp(prefix="sdnotify", dir="/tmp"))
	try:
		fsPath = str(sockDir / "notify.sock")
		mismatchPath = str(sockDir / "mismatch.sock")
		done = harness.runChild(
			tmp_path,
			f"FS_PATH = {fsPath!r}\nMISMATCH_PATH = {mismatchPath!r}\n" + UNIT_CHILD,
			timeout=60,
		)
		done.assertClean()
		value = done.value
		assert value["envCleared"] is True
		assert value["fsMessages"][0] == "READY=1"
		assert "WATCHDOG=1" in value["fsMessages"]
		assert value["fsMessages"][-1] == "STOPPING=1"
		assert value["threadsLeft"] == []
		assert value["absMessages"] == ["READY=1", "STOPPING=1"]
		assert value["mismatchMessages"] == ["READY=1", "STOPPING=1"]
	finally:
		for child in sockDir.iterdir():
			child.unlink(missing_ok=True)
		sockDir.rmdir()


#: A restart of a copy systemd started: the copy that replaces it is started with the notification socket
#: and the watchdog, and systemd is told it is the service's main process now, after which this copy
#: stops without saying STOPPING=1, which would stop the service, and the new copy with it.
RESTART_CHILD = r"""
import os, socket, types
from linuxPlatform import singleInstance, systemdNotify

server = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
server.bind(PATH)
server.settimeout(1.0)
os.environ["NOTIFY_SOCKET"] = PATH
os.environ["WATCHDOG_USEC"] = "10000000"
os.environ["WATCHDOG_PID"] = str(os.getpid())
systemdNotify.takeEnvironment()
systemdNotify.start()
said = [server.recv(256).decode()]
started = []


def popen(command, **kwargs):
	started.append(kwargs.get("env"))
	return types.SimpleNamespace(pid=4242)


singleInstance.subprocess.Popen = popen
singleInstance.startNewInstance("/usr/bin/linda", "", None)
said.append(server.recv(256).decode())
systemdNotify.stop()
try:
	said.append(server.recv(256).decode())
except TimeoutError:
	pass
env = started[0] or {}
result = {
	"said": said,
	"childSocket": env.get("NOTIFY_SOCKET"),
	"childWatchdog": [env.get("WATCHDOG_USEC"), env.get("WATCHDOG_PID")],
	"ownEnvironment": os.environ.get("NOTIFY_SOCKET"),
}
server.close()
"""


def test_aRestartHandsTheServiceToTheNewCopy(tmp_path: Path):
	sockDir = Path(tempfile.mkdtemp(prefix="sdnotify", dir="/tmp"))
	try:
		path = str(sockDir / "notify.sock")
		done = harness.runChild(tmp_path, f"PATH = {path!r}\n" + RESTART_CHILD, timeout=60)
		done.assertClean()
		assert done.value == {
			"said": ["READY=1", "MAINPID=4242"],
			"childSocket": path,
			"childWatchdog": ["10000000", None],
			"ownEnvironment": None,
		}, done.value
	finally:
		for child in sockDir.iterdir():
			child.unlink(missing_ok=True)
		sockDir.rmdir()
