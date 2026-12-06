"""The AT-SPI browse mode buffer's own lifecycle, with stand-ins for the engine and NVDA, so that no
program is needed."""

from pathlib import Path

import harness

#: A buffer whose render the engine gave but whose storage could not be built from it, then one
#: terminated while it holds its first reading for a busy page.
LIFECYCLE_CHILD = """
import types

# First, which settles the import cycle that api's own imports enter.
import eventHandler  # noqa: F401
import treeInterceptorHandler
import ui
from virtualBuffers import atspi

calls = []
treeInterceptorHandler.killTreeInterceptor = lambda buffer: calls.append("killed")
ui.message = lambda text: calls.append("said")


def made():
	# Made without the tree interceptor's construction, which would render the document.
	buffer = object.__new__(atspi.AtSpiBuffer)
	buffer.busName, buffer.docPath = ":1.7", "/doc"
	buffer._terminated = False
	buffer._unwatch = lambda: calls.append("unwatched")
	buffer._loadBufferDone = lambda success=True: calls.append(f"done {success}")
	return buffer


made()._engineLoadDone(None, {})
result = {"unbuilt": list(calls)}
calls.clear()
held = made()
held._loadHold = types.SimpleNamespace(Stop=lambda: calls.append("hold stopped"))
held._loadProgressCallLater = types.SimpleNamespace(Stop=lambda: calls.append("progress stopped"))
held._pendingActivateRetry = None
held.VBufHandle = None
atspi.AtSpiBuffer.__mro__[1].terminate = lambda self: calls.append("terminated")
held.terminate()
result["heldTerminated"] = list(calls)
atspi._unrenderable.discard((":1.7", "/doc"))
"""


def test_aBufferGoesWithoutWatchingOrSpeakingAfterItsDocument(tmp_path: Path):
	"""A document whose buffer could not be built from the engine's render is no longer watched by the
	engine; and a buffer terminated while it holds its first reading stops the timer that would say
	"Loading document..." for a page already gone."""
	done = harness.runChild(tmp_path, LIFECYCLE_CHILD, prepare="config", timeout=60)
	done.assertClean()
	assert done.value == {
		"unbuilt": ["unwatched", "done False", "killed", "said"],
		"heldTerminated": ["hold stopped", "progress stopped", "terminated"],
	}, done.value
