"""First-letter navigation in the lists, trees and icon views of applications, as Windows has it.

On Windows, a character typed on an item of a list view or a tree view moves the focus to the next item
whose text it begins, and the same character typed again goes on to the next such item; characters
typed in quick succession make a prefix that narrows the search. GTK 3 does otherwise: its tree view
opens an editable search box on the first character, into which every character after it is typed, its
icon view and list box do nothing at all, and Caja's icon view opens a search box as the tree view does.

Linda searches those lists itself. linuxPlatform.inputHook captures the keys that type characters while
the focus is on an item of one of them (list mode), so that the application never sees them, and the
item's class here finds the next item the typed text begins and moves the focus to it through AT-SPI.
A character typed where no item begins with the prefix is taken all the same, as a Windows list view
takes it, and starts the next search afresh.

Qt's, Java's and LibreOffice's lists search by first letter as Windows' do already, a page's lists are
the browser's, and an Evolution list searches its own way; NVDA leaves their keys to them. GTK 4 is left
to the application too: it moves no focus asked through AT-SPI, and its list views hold an accessible
only for the items they show.
"""

import time
from collections.abc import Callable
from typing import Protocol

import watchdog
from linuxPlatform.atspi import batch
from linuxPlatform.atspi import client as atspiClient
from linuxPlatform.atspi.client import Node, NodeGone
from logHandler import log

from NVDAObjects import NVDAObject

#: Seconds after a character within which the next one adds to the prefix rather than starting a new
#: search, as Windows' list view and NVDA's own lists (gui.nvdaControls.ListCtrlTypeAheadMixin) have it.
TIMEOUT = 1.0
#: Seconds the text read of each item is kept for the searches after it: reading every item of a big
#: list once is what takes the time, and the same few letters are often typed several times in a row.
CACHE_SECONDS = 5.0
#: Items read at most in one search, and the seconds it may take: Caja's big folders have thousands.
SCAN_LIMIT = 20000
SCAN_SECONDS = 3.0
#: Items whose text is read together, linuxPlatform.atspi.batch sending the calls for all of them at
#: once: few at first, as the item searched for is often near, and twice as many each time after, up to
#: the most. NVDA tells the watchdog it is alive after each block, so that keys typed during a long search
#: stay NVDA's rather than going to the application as if NVDA had frozen.
FIRST_BLOCK = 16
MOST_BLOCK = 512
#: Children of an unnamed item whose names are read for its text, as Caja's list view keeps a file's name
#: in a cell inside the cell of its name column.
CHILDREN_READ = 8
#: The role of GTK 3's list box rows, which its filter hides by unmapping them.
HIDING_ROLE = "list item"


def _client() -> atspiClient.Client:
	return atspiClient.client


def _pattern(prefix: str) -> str:
	"""What the items a prefix finds begin with: the character alone when it is one typed again and
	again, which goes from one item it begins to the next."""
	folded = prefix.casefold()
	if len(folded) > 1 and len(set(folded)) == 1:
		return folded[0]
	return folded


def nextMatch(
	prefix: str,
	count: int,
	focused: int,
	lastMatch: int | None,
	textAt: Callable[[int], str | None],
	deadline: float | None = None,
) -> int | None:
	"""The index of the item the search for prefix lands on, among count items, or None: also when an
	item on the way could not be read in time, which is not passed over as one that says nothing, as the
	item searched for may be it.

	:param focused: The index of the item that has the focus, or -1 when none has.
	:param lastMatch: Where the search's previous character landed, while the prefix grows; the focus
		may not have reached it yet when the next character is typed.
	:param textAt: The text of the item at an index, read only as the search reaches it; None when it
		could not be read.
	:param deadline: time.monotonic() after which the search gives up.
	"""
	pattern = _pattern(prefix)
	if not pattern or count <= 0:
		return None
	here = lastMatch if lastMatch is not None else focused
	if len(prefix) > 1 and len(pattern) == 1:
		# The same character typed again goes on to the next item it begins.
		start = here + 1
	elif len(prefix) > 1:
		# A longer prefix narrows the search, and the item it is on stays while it begins with it.
		start = max(here, 0)
	else:
		# A new search starts after the focused item, and comes back to it only when it is the only one.
		start = focused + 1
	for offset in range(min(count, SCAN_LIMIT)):
		if deadline is not None and time.monotonic() > deadline:
			log.debugWarning(f"First-letter navigation gave up after {offset} of {count} items")
			return None
		index = (start + offset) % count
		text = textAt(index)
		if text is None:
			log.debugWarning(
				f"First-letter navigation gave up at an item it could not read, {offset} of {count}"
			)
			return None
		if text.casefold().startswith(pattern):
			return index
	return None


class Items(Protocol):
	"""The items of one list, read through AT-SPI as a search needs them."""

	#: What tells the list from another: its container's node key.
	key: tuple

	def count(self) -> int: ...

	def focusedIndex(self) -> int:
		"""The index of the item NVDA has the focus on."""

	def text(self, index: int) -> str:
		"""The text a search matches at the start of the item at index; "" for none."""

	def texts(self, indices: list[int], timeout: float) -> dict[int, str | None]:
		"""text for each of many items at once; None for one that could not be read in time."""

	def focus(self, index: int) -> bool:
		"""Move the focus to the item at index, and select it as the arrow keys would."""


def itemText(node: Node) -> str:
	"""What an item says: its name, its text where GTK's icon view keeps it, or the text inside it, as in
	Caja's list view, whose name column holds a cell for the icon and one for the name."""
	c = _client()
	name = c.name(node).strip()
	if name:
		return name
	if "Text" in c.interfaces(node):
		text = c.text(node).strip()
		if text:
			return text
	if c.childCount(node):
		from NVDAObjects.AtSpi import _descendantText

		return _descendantText(node).strip()
	return ""


def batchedTexts(targets: list, timeout: float) -> list[str | None]:
	"""itemText for many items at once, by bus name and path, each step's calls for every item together;
	"" for an item that is None or says nothing, and None for one that is batch.UNANSWERED or any of
	whose calls got no answer in time."""
	deadline = time.monotonic() + timeout
	result: list[str | None] = [""] * len(targets)

	def left() -> float:
		return max(deadline - time.monotonic(), 0.0)

	present = []
	for index, target in enumerate(targets):
		if target is batch.UNANSWERED:
			result[index] = None
		elif target is not None:
			present.append(index)
	unnamed = []
	for index, name in zip(present, batch.names([targets[index] for index in present], left())):
		if name is batch.UNANSWERED:
			result[index] = None
		elif name and name.strip():
			result[index] = name.strip()
		else:
			unnamed.append(index)
	if not unnamed:
		return result
	empty = []
	for index, text in zip(unnamed, batch.texts([targets[index] for index in unnamed], left())):
		if text is batch.UNANSWERED:
			result[index] = None
		elif text and text.strip():
			result[index] = text.strip()
		else:
			empty.append(index)
	if not empty:
		return result
	inside = []
	for index, found in zip(empty, batch.children([targets[index] for index in empty], left())):
		if found is batch.UNANSWERED:
			result[index] = None
			continue
		inside.extend((index, child) for child in (found or [])[:CHILDREN_READ])
	collected: dict[int, list[str]] = {}
	unknown = set()
	for (index, _child), name in zip(inside, batch.names([child for _index, child in inside], left())):
		if name is batch.UNANSWERED:
			unknown.add(index)
			continue
		name = (name or "").strip()
		said = collected.setdefault(index, [])
		# Caja's side pane repeats a place's name in two cells of its row.
		if name and (not said or said[-1] != name):
			said.append(name)
	for index in unknown:
		result[index] = None
	for index, said in collected.items():
		if index not in unknown:
			result[index] = " ".join(said)
	return result


class TableRows:
	"""The rows of a GTK 3 tree view: each searched by the text of the column the focus is in, or of the
	first column with text where that one has none, as a column of check boxes has none."""

	def __init__(self, table: Node, row: int, column: int, columns: int) -> None:
		self._table = table
		self._row = row
		self._column = max(column, 0)
		self._columns = columns
		# Per column, whose texts a search matches: those kept of another column would find nothing.
		self.key = (*table.key, self._column)

	def count(self) -> int:
		return _client().tableSize(self._table)[0]

	def focusedIndex(self) -> int:
		return self._row

	def text(self, index: int) -> str:
		c = _client()
		cell = c.cellAt(self._table, index, self._column)
		text = itemText(cell) if cell is not None else ""
		if text:
			return text
		from NVDAObjects.AtSpi import ROW_COLUMN_LIMIT

		for column in range(min(self._columns, ROW_COLUMN_LIMIT)):
			if column == self._column:
				continue
			cell = c.cellAt(self._table, index, column)
			text = itemText(cell) if cell is not None else ""
			if text:
				return text
		return ""

	def texts(self, indices: list[int], timeout: float) -> dict[int, str | None]:
		if not batch.available():
			return {index: self.text(index) for index in indices}
		from NVDAObjects.AtSpi import ROW_COLUMN_LIMIT

		deadline = time.monotonic() + timeout
		found = self._columnTexts(indices, self._column, timeout)
		# A column of check boxes: the row's text is in another column, read for every such row at once,
		# in the time left.
		for column in range(min(self._columns, ROW_COLUMN_LIMIT)):
			empty = [index for index, text in found.items() if text == ""]
			if not empty:
				break
			if column == self._column:
				continue
			found.update(self._columnTexts(empty, column, max(deadline - time.monotonic(), 0.0)))
		return found

	def _columnTexts(self, indices: list[int], column: int, timeout: float) -> dict[int, str | None]:
		deadline = time.monotonic() + timeout
		cells = batch.cells(self._table.key, [(index, column) for index in indices], timeout)
		return dict(zip(indices, batchedTexts(cells, max(deadline - time.monotonic(), 0.0))))

	def focus(self, index: int) -> bool:
		# GTK moves the cursor to the cell's row, selects it alone, and scrolls to it.
		cell = _client().cellAt(self._table, index, self._column)
		return cell is not None and _client().grabFocus(cell)


class ChildItems:
	"""The children of a container of one role, such as the icons of GTK's and Caja's icon views or the
	rows of GTK 3's list box: each item is focused, and then selected alone, as GTK moves the keyboard's
	cursor without selecting when an item is focused for it. Any child of another role, as the field
	Caja leaves in its icon view after a file is renamed, is no item, nor is a list box's row that is
	not showing, which its filter hides: GTK would put the keyboard's cursor on it all the same."""

	def __init__(self, container: Node, role: str, index: int) -> None:
		self.key = container.key
		self._container = container
		self._role = role
		self._index = index
		#: The container's children, read once a search; batch.UNANSWERED when that went unanswered.
		self._children: list | object | None = None

	def count(self) -> int:
		return _client().childCount(self._container)

	def focusedIndex(self) -> int:
		return self._index

	def text(self, index: int) -> str:
		c = _client()
		child = c.childAt(self._container, index)
		if child is None or c.role(child) != self._role:
			return ""
		if self._role == HIDING_ROLE and "showing" not in c.states(child):
			return ""
		return itemText(child)

	def texts(self, indices: list[int], timeout: float) -> dict[int, str | None]:
		if not batch.available():
			return {index: self.text(index) for index in indices}
		deadline = time.monotonic() + timeout
		if self._children is None:
			(found,) = batch.children([self.key], timeout)
			if found is batch.UNANSWERED:
				# Not asked again in this search, which a busy Caja would answer late for every block: the
				# search gives up, and the next character asks again.
				self._children = batch.UNANSWERED
			elif found is None:
				return {index: self.text(index) for index in indices}
			else:
				self._children = found
		children = self._children
		if children is batch.UNANSWERED:
			return dict.fromkeys(indices)
		targets = [children[index] if index < len(children) else None for index in indices]
		asked = [target for target in targets if target is not None]
		wanted = _roleNumber(self._role)
		roleOf = dict(zip(asked, batch.roles(asked, max(deadline - time.monotonic(), 0.0))))
		targets = [
			batch.UNANSWERED
			if target is not None and roleOf.get(target) is batch.UNANSWERED
			else target
			if target is not None and roleOf.get(target) == wanted
			else None
			for target in targets
		]
		if self._role == HIDING_ROLE:
			asked = [target for target in targets if target is not None and target is not batch.UNANSWERED]
			stateOf = dict(zip(asked, batch.states(asked, max(deadline - time.monotonic(), 0.0))))
			showing = 1 << _stateNumber("showing")
			targets = [
				target
				if target is None or target is batch.UNANSWERED
				else batch.UNANSWERED
				if stateOf.get(target) is batch.UNANSWERED
				else target
				if isinstance(stateOf.get(target), int) and stateOf[target] & showing
				else None
				for target in targets
			]
		return dict(zip(indices, batchedTexts(targets, max(deadline - time.monotonic(), 0.0))))

	def focus(self, index: int) -> bool:
		c = _client()
		child = c.childAt(self._container, index)
		if child is None or not c.grabFocus(child):
			return False
		if "Selection" in c.interfaces(self._container):
			# Enter acts on the selection: left on the item the focus came from, it would open that one.
			c.clearSelection(self._container)
			c.selectChild(self._container, index)
		return True


def _stateNumber(state: str) -> int:
	"""AT-SPI's number for a state named as libatspi names it, "showing" for SHOWING."""
	from gi.repository import Atspi

	return int(getattr(Atspi.StateType, state.upper().replace(" ", "_")))


def _roleNumber(role: str) -> int | None:
	"""AT-SPI's number for a role named as libatspi names it, "list item" for LIST_ITEM."""
	from gi.repository import Atspi

	found = getattr(Atspi.Role, role.upper().replace(" ", "_"), None)
	return int(found) if found is not None else None


class _Search:
	"""The prefix typed so far, and what was read of the list it is typed in."""

	def __init__(self) -> None:
		self.key: tuple | None = None
		self.prefix = ""
		self.lastInput = 0.0
		self.lastMatch: int | None = None
		self.texts: dict[int, str] = {}
		self.textsCount = -1
		self.textsUsed = 0.0
		self.block = FIRST_BLOCK
		self.deadline = 0.0
		#: The item the search moved the keyboard to last, while it goes on: NVDA's focus follows it only
		#: once the application has said so, which a quick character comes before. Trusted while NVDA's
		#: focus is on one of passed, the items the search went from and through; anywhere else, the
		#: keyboard was moved some other way, as by an arrow key, and NVDA's focus is where it is.
		self.keyboard: int | None = None
		self.passed: set[int] = set()
		#: The item the last character's search started from, the one the keyboard was on.
		self.origin = -1

	def textAt(self, items: Items, index: int) -> str | None:
		"""The item's text, read with the items the search goes on to after it, as many as the block; None
		when it could not be read in time, which is not kept, so that the next search reads it again."""
		text = self.texts.get(index)
		if text is not None:
			return text
		count = self.textsCount
		block = [
			following
			for following in ((index + offset) % count for offset in range(min(self.block, count)))
			if following not in self.texts
		]
		read = items.texts(block, max(self.deadline - time.monotonic(), 0.0))
		self.texts.update((following, text) for following, text in read.items() if text is not None)
		self.block = min(self.block * 2, MOST_BLOCK)
		watchdog.alive()
		return self.texts.get(index)

	def isGoingOn(self, items: Items, now: float) -> bool:
		"""Whether a character typed now adds to the search last typed in these items."""
		return items.key == self.key and now - self.lastInput <= TIMEOUT

	def find(self, items: Items, character: str, now: float) -> int | None:
		focused = items.focusedIndex()
		if items.key != self.key or now - self.lastInput > TIMEOUT:
			self._restart()
		elif self.keyboard is not None:
			if focused in self.passed:
				focused = self.keyboard
			else:
				# The keyboard was moved some other way, as by an arrow key: a new search goes on from there.
				self._restart()
		count = items.count()
		if items.key != self.key or count != self.textsCount or now - self.textsUsed > CACHE_SECONDS:
			self.texts = {}
		self.key = items.key
		self.textsCount = count
		self.textsUsed = now
		self.prefix += character
		self.lastInput = now
		self.block = FIRST_BLOCK
		deadline = self.deadline = time.monotonic() + SCAN_SECONDS
		self.origin = focused
		match = nextMatch(
			self.prefix,
			count,
			focused,
			self.lastMatch,
			lambda index: self.textAt(items, index),
			deadline,
		)
		if match is not None and not items.text(match).casefold().startswith(_pattern(self.prefix)):
			# The list changed under the texts kept of it, as a folder does when a file comes or goes:
			# read again.
			self.texts = {}
			match = nextMatch(
				self.prefix,
				count,
				focused,
				self.lastMatch,
				lambda index: self.textAt(items, index),
				deadline,
			)
		if match is None:
			# Nothing begins with the prefix: the next character starts a new search, as on Windows.
			self.prefix = ""
			self.lastMatch = None
			return None
		self.lastMatch = match
		return match

	def _restart(self) -> None:
		self.prefix = ""
		self.lastMatch = None
		self.keyboard = None
		self.passed = set()

	def movedTo(self, index: int) -> None:
		"""The search has moved the keyboard to the item at index, from the one it started from."""
		self.passed.update((self.origin, index))
		self.keyboard = index


_search = _Search()


def typedCharacter(gesture) -> str | None:
	"""The character a key typed, when NVDA took the key from the application for first-letter
	navigation: a captured press of a key that types a character with no Control, Alt, Super or NVDA key
	held, and not Space. None for any other gesture, as one the application also had."""
	event = getattr(gesture, "_linuxKeyEvent", None)
	if event is None or event.isUp or not event.captured or event.reachedApplication:
		return None
	if not event.typing or event.nvdaKeyGrab:
		return None
	text = event.text
	if not text or not text.isprintable() or text.isspace():
		return None
	return text


class FirstLetterNavigation(NVDAObject):
	"""An item of a list that NVDA searches by first letter, or such a list itself while none of its items
	has the focus: see this module's documentation."""

	#: Read by linuxPlatform.inputHook, off the main thread, to capture the keys that type characters
	#: while the focus is on such an item.
	searchesByFirstLetter = True

	def _firstLetterItems(self) -> Items | None:
		"""The list this item is one of; None when it cannot be read."""
		raise NotImplementedError

	def getScript(self, gesture):
		script = super().getScript(gesture)
		if script is None and typedCharacter(gesture) is not None:
			return self.script_firstLetterNavigation
		return script

	def event_gainFocus(self) -> None:
		# The keys that type characters are captured from the next one on, not from the watcher's next look.
		from linuxPlatform import inputHook

		inputHook.notifyCaptureChanged()
		super().event_gainFocus()

	def script_firstLetterNavigation(self, gesture) -> None:
		character = typedCharacter(gesture)
		if character is None:
			return
		# When the key went down rather than when NVDA came to it: the keys typed while a search took a
		# second or more wait for it, and add to its prefix all the same.
		now = gesture._linuxKeyEvent.time
		try:
			items = self._firstLetterItems()
			if items is None:
				gesture.send()
				return
			if not _search.isGoingOn(items, now) and "focused" not in _client().states(self.node):
				# The keyboard has gone elsewhere before NVDA's focus followed: the key is for it. While
				# characters come quickly, it is the item the last one moved to that has the keyboard.
				gesture.send()
				return
			match = _search.find(items, character, now)
			if match is None or match == _search.origin:
				return
			if items.focus(match):
				_search.movedTo(match)
			else:
				log.debugWarning(f"First-letter navigation could not focus item {match}")
		except NodeGone:
			return


class FirstLetterRows(FirstLetterNavigation):
	"""A cell of a GTK 3 tree view that has the focus for its row: TableRowItem."""

	def _firstLetterItems(self) -> Items | None:
		rowTable = self._rowTable
		if rowTable is None:
			return None
		table, _role, columns = rowTable
		row, column = _client().cellPosition(self.node)
		if row < 0:
			return None
		return TableRows(table, row, column, columns)


class FirstLetterTable(FirstLetterNavigation):
	"""A GTK 3 tree view that has the focus itself, no row having it, as Caja's list view has as a
	folder opens: the search starts from the first row."""

	def _firstLetterItems(self) -> Items | None:
		_rows, columns = _client().tableSize(self.node)
		return TableRows(self.node, -1, 0, columns)


class FirstLetterIconView(FirstLetterNavigation):
	"""GTK's or Caja's icon view that has the focus itself, no icon having it, as Caja's has as a folder
	opens: the search starts from the first icon."""

	def _firstLetterItems(self) -> Items | None:
		return ChildItems(self.node, "icon", -1)


class FirstLetterChildren(FirstLetterNavigation):
	"""An icon of GTK's or Caja's icon view, or a row of GTK 3's list box."""

	def _firstLetterItems(self) -> Items | None:
		container = self.atspiParentNode
		if container is None:
			return None
		c = _client()
		index = c.indexInParent(self.node)
		if index < 0:
			return None
		return ChildItems(container, c.role(self.node), index)
