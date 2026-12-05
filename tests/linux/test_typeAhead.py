"""First-letter navigation's search (NVDAObjects.AtSpi.typeAhead) without an application: its script run
as a key the capture took would run it, on lists made up here, whose focus NVDA does not follow until
told. What it does in GTK's own lists is tests/linux/test_firstLetterNavigation.py's."""

import textwrap
from pathlib import Path

import harness

SETUP = """
# NVDAObjects needs api imported first, as NVDA imports it, or the two import each other half made.
import api  # noqa: F401
import types
from NVDAObjects.AtSpi import typeAhead

#: What time.monotonic() says in typeAhead: when NVDA comes to a key, not when it went down.
clock = [0.0]
typeAhead.time = types.SimpleNamespace(monotonic=lambda: clock[0])


class Client:
	def states(self, node):
		# The item NVDA's focus is on, focused while the keyboard is on it.
		if node.items.keyboard == node.index:
			return frozenset(("focused",))
		return frozenset()


typeAhead._client = Client


class Items:
	def __init__(self, texts, focused=0):
		self.key = ("list",)
		self._texts = texts
		#: Where NVDA's focus is, and where the keyboard is.
		self.focused = focused
		self.keyboard = focused
		self.moves = []

	def count(self):
		return len(self._texts)

	def focusedIndex(self):
		return self.focused

	def text(self, index):
		return self._texts[index]

	def texts(self, indices, timeout):
		return {index: self._texts[index] for index in indices}

	def focus(self, index):
		self.moves.append(index)
		self.keyboard = index
		return True


def press(items, character, downAt, late=0.0):
	# The script for a key that went down at downAt, NVDA coming to it late seconds after: the characters
	# it sent on to the application.
	clock[0] = max(clock[0], downAt + late)
	event = types.SimpleNamespace(
		isUp=False,
		captured=True,
		reachedApplication=False,
		typing=True,
		nvdaKeyGrab=False,
		text=character,
		time=downAt,
	)
	sent = []
	gesture = types.SimpleNamespace(_linuxKeyEvent=event, send=lambda: sent.append(character))
	node = types.SimpleNamespace(items=items, index=items.focused)
	item = types.SimpleNamespace(node=node, _firstLetterItems=lambda: items)
	typeAhead.FirstLetterNavigation.script_firstLetterNavigation(item, gesture)
	return sent
"""


def _result(tmpPath: Path, code: str):
	done = harness.runChild(tmpPath, SETUP + textwrap.dedent(code))
	done.assertClean()
	return done.value


def test_charactersTypedDuringALongSearchAddToItsPrefix(tmp_path: Path):
	"""The second character went down 100 ms after the first, and NVDA comes to it two seconds later, the
	search for the first having taken that long: it adds to the prefix, as its key's time says, and
	NVDA's focus following the search's move by then, "zoo" is found rather than nothing."""
	code = """
	items = Items(["apple", "zebra", "zoo"])
	press(items, "z", 10.0)
	items.focused = 1
	sent = press(items, "o", 10.1, late=2.0)
	result = [items.moves, sent]
	"""
	assert _result(tmp_path, code) == [[1, 2], []]


def test_anItemThatWasNotReadInTimeIsReadAgainRatherThanPassedOver(tmp_path: Path):
	"""The application did not answer for "banana" in time: the search gives up rather than going on to
	"berry", and keeps nothing for "banana", so that the next "b" reads it again and lands on it (#139,
	point 3)."""
	code = """
	class Busy(Items):
		def __init__(self, texts):
			super().__init__(texts)
			self.unanswered = {1}

		def texts(self, indices, timeout):
			found = super().texts(indices, timeout)
			for index in self.unanswered & set(found):
				found[index] = None
			self.unanswered = set()
			return found

	items = Busy(["apple", "banana", "berry"])
	press(items, "b", 10.0)
	first = list(items.moves)
	press(items, "b", 12.0)
	result = [first, items.moves]
	"""
	assert _result(tmp_path, code) == [[], [1]]


def test_aQuickCharacterGoesOnFromWhereTheSearchMovedTheKeyboard(tmp_path: Path):
	"""NVDA's focus follows a move only once the application says so, and a quick character comes first
	(#139, point 1). "s" again goes from "sea", where the keyboard is, back round to "sun", which NVDA's
	focus is still on, and moves the keyboard there; after "b", a miss and "c", "c" goes on from
	"banana" to "cup", not to "cow" before it."""
	code = """
	again = Items(["sun", "sea", "apple"])
	press(again, "s", 10.0)
	press(again, "s", 10.2)
	missed = Items(["cat", "cow", "banana", "cup"])
	press(missed, "b", 20.0)
	press(missed, "x", 20.2)
	press(missed, "c", 20.4)
	result = [again.moves, missed.moves]
	"""
	assert _result(tmp_path, code) == [[1, 0], [2, 3]]


def test_anArrowKeyBetweenCharactersIsFollowed(tmp_path: Path):
	"""The keyboard moved by an arrow key to "cup" between two characters: NVDA's focus, on an item the
	search neither started from nor went through, is where the next character goes on from."""
	code = """
	items = Items(["cat", "banana", "cow", "cup", "car"])
	press(items, "b", 10.0)
	items.focused = items.keyboard = 3
	press(items, "c", 10.3)
	result = items.moves
	"""
	assert _result(tmp_path, code) == [1, 4]


def test_eachColumnOfATreeIsSearchedByItsOwnTexts(tmp_path: Path):
	"""The texts kept of a tree view are its column's: moving to another column, a letter typed within
	the texts' five seconds found nothing by the first column's (#139, point 5)."""
	code = """
	from linuxPlatform.atspi.client import Node

	table = Node(":1.5", "/table", None)
	result = typeAhead.TableRows(table, 0, 0, 2).key != typeAhead.TableRows(table, 0, 1, 2).key
	"""
	assert _result(tmp_path, code) is True
