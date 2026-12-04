"""An unnamed GTK 4 list item is named by the first names inside it, deep enough to reach the title of a
row that holds another row, as pwvucontrol's playback and output rows do: before, the walk stopped a
level above the labels and named the row by its icon buttons' tooltips alone.

Run under the rig:

	nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_descendantText.py
"""

from pathlib import Path

import harness

SCRIPT = """
import NVDAHelper  # noqa: F401
import languageHandler

languageHandler.setLanguage("en")
import api  # noqa: F401
import NVDAObjects.AtSpi as atspiObjects
from linuxPlatform.atspi.client import Node

roles = {}
names = {}
children = {}


def make(path, role, name="", kids=()):
	node = Node(":1.80", path, None)
	roles[node] = role
	names[node] = name
	children[node] = list(kids)
	return node


# pwvucontrol 0.5.3, volumebox.blp inside streambox.blp: a ListBoxRow holding a ListBoxRow.
title = make("/title", "label", "Firefox")
subtitle = make("/subtitle", "label", "AudioStream")
labels = make("/labels", "panel", kids=[title, subtitle])
icon = make("/icon", "image")
extra = make("/extra", "panel")
mute = make("/mute", "toggle button", "Mute audio")
lock = make("/lock", "toggle button", "Lock channels together")
header = make("/header", "panel", kids=[icon, labels, extra, mute, lock])
body = make("/body", "panel", kids=[header])
inner = make("/inner", "list item", kids=[body])
row = make("/row", "list item", kids=[inner])

# A shallow GTK 4 row: the label right inside the row.
plain = make("/plain", "list item", kids=[make("/plainLabel", "label", "Documents")])


class FakeClient:
	def name(self, node):
		return names[node]

	def role(self, node):
		return roles[node]


fake = FakeClient()
atspiObjects._client = lambda: fake
atspiObjects.childNodes = lambda node, states=None, limit=40: children[node][:limit]

result = {
	"nested": atspiObjects._descendantText(row),
	"plain": atspiObjects._descendantText(plain),
}
"""


def test_nestedRowIsNamedByItsTitle(tmp_path: Path):
	done = harness.runChild(tmp_path, SCRIPT, timeout=60)
	assert done.error is None, f"{done.error}\n{done.stderr[-4000:]}"
	assert done.value == {
		"nested": "Firefox AudioStream Mute audio Lock channels together",
		"plain": "Documents",
	}, done.value
