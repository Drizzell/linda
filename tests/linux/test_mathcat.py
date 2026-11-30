"""Exercise Linda's packaged MathCAT provider with the Linux runtime."""

from pathlib import Path

import harness
import pytest


def test_mathcatRegistersAndPresentsMath(tmp_path: Path):
	done = harness.runChild(
		tmp_path,
		"""
		from importlib.util import find_spec

		if find_spec("libmathcat_py") is None:
			result = {"bindingMissing": True}
		else:
			import NVDAHelper
			import gui
			import mathPres
			import libmathcat_py
			from mathPres._navNodeMapping import prepareMathMlForNavigation
			from mathPres.MathCAT import localization

			mathPres.initialize()
			assert mathPres.speechProvider
			assert mathPres.brailleProvider
			assert mathPres.interactionProvider
			assert localization.getSpeechStyles("en")
			math = "<math><mn>2</mn><mo>+</mo><mn>3</mn></math>"
			assert prepareMathMlForNavigation(math, object()) == (math, {})
			braille = mathPres.brailleProvider.getBrailleForMathMl(math)
			libmathcat_py.SetPreference("TTS", "None")
			libmathcat_py.SetMathML(math)
			result = {"speech": libmathcat_py.GetSpokenText(), "braille": braille}
		""",
	)
	done.assertClean()
	if done.value.get("bindingMissing"):
		pytest.skip("MathCAT's Python binding is not installed")
	assert "2 plus 3" in done.value["speech"]
	assert done.value["braille"].strip()
