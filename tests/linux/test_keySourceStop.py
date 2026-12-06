"""Stopping the X key source and the pointer watcher while a thread of theirs is still busy, with the
threads stood in for, so that no X server is needed."""

from pathlib import Path

import harness

#: Each stopped while its thread waits longer than stop() waits for it, then the thread let go.
STOP_CHILD = """
import os
import queue
import threading

from linuxPlatform import pointer
from linuxPlatform.keys import x11


def isOpen(fd):
	try:
		os.fstat(fd)
	except OSError:
		return False
	return True


release = threading.Event()
result = {}

# Made without their construction, which would connect to the X server.
source = object.__new__(x11.X11KeySource)
source._stopping = False
source._wakeRead, source._wakeWrite = os.pipe()
source._wakeLock = threading.Lock()
source._wakeOpen = True
source._decisions = queue.Queue()
source._thread = threading.Thread(target=lambda: release.wait(10), daemon=True)
source._thread.start()
source._decider = None
source._stopGuard = lambda: None
sourcePipe = (source._wakeRead, source._wakeWrite)
source.stop()
result["sourceWhileBusy"] = [isOpen(fd) for fd in sourcePipe]

watcher = object.__new__(pointer.Watcher)
watcher._stopping = False
watcher._wakeRead, watcher._wakeWrite = os.pipe()
watcher._thread = threading.Thread(target=lambda: release.wait(10), daemon=True)
watcher._thread.start()
watcherPipe = (watcher._wakeRead, watcher._wakeWrite)
watcher.stop()
result["watcherWhileBusy"] = [isOpen(fd) for fd in watcherPipe]
release.set()

# Stopped once their threads are done, they close the pipe; a wake after it writes nowhere.
idle = object.__new__(x11.X11KeySource)
idle._stopping = False
idle._wakeRead, idle._wakeWrite = os.pipe()
idle._wakeLock = threading.Lock()
idle._wakeOpen = True
idle._decisions = queue.Queue()
idle._thread = idle._decider = None
idle._stopGuard = lambda: None
idlePipe = (idle._wakeRead, idle._wakeWrite)
idle.stop()
idle._wake()
result["sourceWhenDone"] = [isOpen(fd) for fd in idlePipe]
"""


def test_aBusyThreadKeepsItsWakePipe(tmp_path: Path):
	"""A key source or pointer watcher stopped while its thread is busy for longer than stop() waits
	leaves the thread's wake pipe open, rather than its numbers being given to a file the thread would
	then read or write; stopped once the thread is done, the pipe is closed, and a late wake writes to
	nothing."""
	done = harness.runChild(tmp_path, STOP_CHILD, prepare="config", timeout=60)
	done.assertClean()
	assert done.value == {
		"sourceWhileBusy": [True, True],
		"watcherWhileBusy": [True, True],
		"sourceWhenDone": [False, False],
	}, done.value
