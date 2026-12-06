"""What a Wine edit control says for Backspace that Wine handled before NVDA's script ran, with stand-ins
for the control's text, so that no Wine program is needed."""

from pathlib import Path

import harness

#: A character typed into the field, then Backspace, which Wine has already handled when the script
#: runs: the selection is no longer where it was after the character was typed.
BACKSPACE_CHILD = """
import types

# First, which settles the import cycle that speech's own imports enter.
import eventHandler  # noqa: F401
import speech
import textInfos
from NVDAObjects.Wine import controls

said = []
speech.speakSpelling = lambda text, *args, **kwargs: said.append(text)
speech.speakMessage = lambda text, *args, **kwargs: said.append(text)


class Range:
	def __init__(self, at):
		self.at = at
		self.isCollapsed = True

	@property
	def bookmark(self):
		return self.at

	def compareEndPoints(self, other, which):
		return self.at - other.at

	def copy(self):
		return Range(self.at)


class Edit(controls.WineEditableText):
	def makeTextInfo(self, position):
		return Range(self.caret)

	def _caretScriptPostMovedHelper(self, speakUnit, gesture, info=None):
		pass


gesture = types.SimpleNamespace(_linuxKeyEvent=types.SimpleNamespace(reachedApplication=True))
result = {}
for protected in (False, True):
	said.clear()
	# Made without NVDAObject's construction, which would look for its program's app module.
	edit = object.__new__(Edit)
	edit.caret = 1
	edit.isProtected = protected
	edit._recordWineEditState(typedChar="s")
	edit.caret = 0
	edit._backspaceScriptHelper(textInfos.UNIT_CHARACTER, gesture)
	result["password" if protected else "plain"] = {"said": list(said), "kept": edit._wineLastCharBefore}
"""


def test_backspaceInAPasswordFieldSaysNoCharacter(tmp_path: Path):
	"""The character Backspace removed from a Wine password field is spoken as the protected character,
	and the one typed is never kept; a plain field's is spoken as it was."""
	done = harness.runChild(tmp_path, BACKSPACE_CHILD, prepare="config", timeout=120)
	done.assertClean()
	assert done.value == {
		"plain": {"said": ["s"], "kept": "s"},
		"password": {"said": ["*"], "kept": "*"},
	}, done.value
