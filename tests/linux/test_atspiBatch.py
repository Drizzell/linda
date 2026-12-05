"""linuxPlatform.atspi.batch, against a GTK fixture that stops answering.

A first-letter search reads a list's items through it within the time it has left. batch.run waited for
a reply or a call's own one-second timeout before it looked at its deadline again, and sent calls with
no time left at all; and a call that went unanswered was given as one that failed, which the search kept
as an item with no text (#139, points 3 and 7).

	nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_atspiBatch.py
"""

from pathlib import Path

import desktopSession
import harness
from desktopSession import DesktopSession

TITLE = "Fixture window"
#: Accessibles of the fixture read in one batch.
TARGETS = 40
#: Seconds a batch may take past its time limit, in a loaded rig.
SLACK = 0.25

CHILD = r"""
import time

from linuxPlatform.atspi import batch

def timed(timeout):
	start = time.monotonic()
	replies = batch.names(TARGETS, timeout)
	return time.monotonic() - start, [repr(reply) if reply is batch.UNANSWERED else type(reply).__name__ for reply in replies]

os.kill(PID, signal.SIGSTOP)
try:
	stopped = timed(0.3)
	noTime = timed(0.0)
finally:
	os.kill(PID, signal.SIGCONT)
answered = timed(5.0)
result = {"stopped": stopped, "noTime": noTime, "answered": answered}
"""


def _targets(pid: int) -> list[tuple[str, str]]:
	"""Bus name and path of the fixture's first TARGETS accessibles, read before it is stopped."""
	Atspi = desktopSession._atspi()
	desktop = Atspi.get_desktop(0)
	app = next(
		desktop.get_child_at_index(index)
		for index in range(desktop.get_child_count())
		if desktop.get_child_at_index(index).get_process_id() == pid
	)
	found = []
	pending = [app]
	while pending and len(found) < TARGETS:
		node = pending.pop(0)
		found.append((node.app.bus_name, node.path))
		pending.extend(node.get_child_at_index(index) for index in range(node.get_child_count()))
	return found


def test_aBatchKeepsItsTimeLimitAndTellsWhatWentUnanswered(tmp_path: Path):
	with DesktopSession(tmp_path / "desktop") as desktop:
		app = desktop.startApp(desktop.fixture("gtkFixture"), title=TITLE)
		assert app.stdout.readline() == "ready\n"
		targets = _targets(app.pid)
		assert len(targets) == TARGETS, targets
		code = f"import os, signal\nPID = {app.pid}\nTARGETS = {targets!r}\n" + CHILD
		done = harness.runChild(tmp_path, code, prepare="bootstrap", timeout=60)
		done.assertClean()
	elapsed, replies = done.value["stopped"]
	assert elapsed < 0.3 + SLACK, elapsed
	assert set(replies) == {"UNANSWERED"}, replies
	elapsed, replies = done.value["noTime"]
	assert elapsed < SLACK, elapsed
	assert set(replies) == {"UNANSWERED"}, replies
	_elapsed, replies = done.value["answered"]
	assert set(replies) == {"str"}, replies
