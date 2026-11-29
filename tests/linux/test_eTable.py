"""Evolution's message list, its own e-table widget, is read as a GTK 3 tree view is.

It never carries the focused state, its cells have no TableCell interface, and it names no toolkit, so
its cursor moves were dropped as stale and its rows read as empty.

Run under the rig:

	nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_eTable.py
"""

from pathlib import Path

import harness

SCRIPT = """
from linuxPlatform import processes
from linuxPlatform.atspi import client as atspiClient
from linuxPlatform.atspi import handler
from linuxPlatform.atspi.client import Node

COLUMNS = 6
LIST = Node(":1.70", "/org/a11y/atspi/accessible/765", None)
# Row 2, column 4: a message's subject cell.
CELL = Node(":1.70", "/org/a11y/atspi/accessible/1010", None)
CELL_INDEX = COLUMNS * 2 + 4


class FakeClient:
	def __init__(self, listAttributes):
		self.listAttributes = listAttributes

	def role(self, node):
		return "tree table" if node == LIST else "table cell"

	def states(self, node):
		if node == LIST:
			return frozenset({"manages-descendants", "showing"})
		return frozenset({"focusable", "showing", "transient"})

	def attributes(self, node):
		return self.listAttributes if node == LIST else {}

	def interfaces(self, node):
		if node == LIST:
			return frozenset({"Accessible", "Component", "Selection", "Table"})
		return frozenset({"Accessible", "Action", "Component", "Text"})

	def toolkit(self, node):
		return "gtk"

	def parent(self, node):
		return LIST if node == CELL else None

	def indexInParent(self, node):
		return CELL_INDEX


def use(listAttributes, appName):
	fake = FakeClient(listAttributes)
	handler.client = lambda: fake
	handler.processIDOf = lambda node: 4242
	processes.getAppName = lambda processID: appName
	handler._eTables.clear()
	return fake


cursorMoved = ("object:active-descendant-changed", LIST, 0, 0, CELL)
result = {}

use({}, "evolution")
result["evolutionIsETable"] = handler.isETable(LIST)
result["evolutionFocus"] = handler._focusCandidate(cursorMoved) == CELL

use({}, "caja")
result["cajaIsETable"] = handler.isETable(LIST)
result["cajaFocusDropped"] = handler._focusCandidate(cursorMoved) is None

use({"toolkit": "gtk"}, "evolution")
result["treeViewIsETable"] = handler.isETable(LIST)

fake = use({}, "evolution")
Table = atspiClient.Atspi.Table


def fakeCall(node, func, *args):
	assert node == LIST
	if func is Table.get_row_at_index:
		return args[0] // COLUMNS
	if func is Table.get_column_at_index:
		return args[0] % COLUMNS
	raise AssertionError(func)


atspiClient.call = fakeCall
result["cellPosition"] = list(atspiClient.Client.cellPosition(fake, CELL))
"""


def test_evolutionsListIsReadAsATreeView(tmp_path: Path):
	done = harness.runChild(tmp_path, SCRIPT, timeout=30)
	done.assertClean()
	v = done.value
	# Its cursor moving is the focus, though it never says it has the focus.
	assert v["evolutionIsETable"] is True, v
	assert v["evolutionFocus"] is True, v
	# An unfocused list of any other program is still taken for a stale event.
	assert v["cajaIsETable"] is False, v
	assert v["cajaFocusDropped"] is True, v
	# A GTK 3 tree view names its toolkit and is no e-table.
	assert v["treeViewIsETable"] is False, v
	# A cell without TableCell finds its row and column through its table.
	assert v["cellPosition"] == [2, 4], v
