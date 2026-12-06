"""python-xlib's table of X errors as Linda has it repaired, on the rig's own X server."""

from pathlib import Path

import harness
import pytest

pytestmark = pytest.mark.rigSession("x11")

#: Two connections, then a GetProperty past the end of a short property, which the X server answers
#: with BadValue, then another request on the same connection, run on a thread that may never return.
BAD_VALUE_CHILD = """
import threading

from Xlib import X, Xatom, display, error

first = display.Display()
second = display.Display()
root = second.screen().root
name = second.intern_atom("LINDA_TEST_SHORT")
root.change_property(name, Xatom.STRING, 8, b"short")
second.sync()
outcome = {}


def ask():
	try:
		root.get_property(name, Xatom.STRING, 1000, 10)
	except Exception as e:  # noqa: BLE001
		outcome["error"] = type(e).__name__
	outcome["after"] = second.get_input_focus().revert_to is not None


asker = threading.Thread(target=ask, daemon=True)
asker.start()
asker.join(5)
result = {"outcome": outcome, "codeTwo": second.display.error_classes[2].__name__}
root.delete_property(name)
second.sync()
"""


def test_aBadValueIsReadOnEveryConnection(tmp_path: Path):
	"""A BadValue arrives as BadValue on a connection opened after another, and the connection answers
	the next request; python-xlib as it comes takes it for a RandR error it cannot read, and hangs."""
	done = harness.runChild(tmp_path, BAD_VALUE_CHILD, prepare="bootstrap", timeout=60)
	done.assertClean()
	assert done.value == {"outcome": {"error": "BadValue", "after": True}, "codeTwo": "BadValue"}, done.value
