"""AT-SPI objects given what toolkits and pages can give, with stand-ins for the client, so that no program
is needed."""

from pathlib import Path

import harness

#: A cell of a table with no TableCell interface, as ATK's own tables and Evolution's message list have.
CELL_TABLE_CHILD = """
from linuxPlatform.atspi.client import Client, Node

table = Node(":1.5", "/table", None)
cell = Node(":1.5", "/table/cell", None)


class StandIn(Client):
	def __init__(self):
		pass

	def interfaces(self, node):
		return frozenset({"Accessible", "Table"} if node == table else {"Accessible"})

	def parent(self, node):
		return table if node == cell else None


result = StandIn().cellTable(cell) == table
"""


def test_aCellWithoutTableCellNamesItsTable(tmp_path: Path):
	"""The table of a cell with no TableCell is its parent, as cellPosition has it, so that a row of
	Evolution's message list is given its place among the rows."""
	done = harness.runChild(tmp_path, CELL_TABLE_CHILD, prepare="config", timeout=60)
	done.assertClean()
	assert done.value is True


#: The keyboard shortcut of objects whose aria-keyshortcuts is given, or is nothing but spaces.
SHORTCUT_CHILD = """
# First, which settles the import cycle that api's own imports enter.
import eventHandler  # noqa: F401
from NVDAObjects.AtSpi import AtSpi

result = {}
for name, given in (("one", "Alt+N Control+N"), ("spaces", "  ")):
	# Made without NVDAObject's construction, which would ask the bus about it.
	obj = object.__new__(AtSpi)
	obj.atspiAttributes = {"keyshortcuts": given}
	obj.atspiInterfaces = frozenset()
	result[name] = obj._get_keyboardShortcut()
"""


def test_aShortcutOfSpacesIsNoShortcut(tmp_path: Path):
	"""aria-keyshortcuts of nothing but spaces gives no shortcut, rather than raising IndexError each time
	the object is spoken; the first of several is still given."""
	done = harness.runChild(tmp_path, SHORTCUT_CHILD, prepare="config", timeout=60)
	done.assertClean()
	assert done.value["spaces"] is None, done.value
	assert done.value["one"], done.value
