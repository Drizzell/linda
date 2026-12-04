"""tools/cldrDictionaries.py: NVDA's CLDR symbol dictionaries generated from the CLDR data a distribution
packages, as nvaccess/nvda-cldr's build.py generates NVDA's own (issue 88).

The dev shell names Nixpkgs' cldr-annotations, a later CLDR release than the one NVDA pins, as
LINDA_CLDR_ANNOTATIONS_DIR, and nvda-cldr's generated tree as LINDA_NVDA_CLDR_DIR.

	nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_cldrDictionaries.py
"""

import importlib.util
import os
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

import harness
import pytest

#: Of the symbols a pinned dictionary names, how many one generated from another CLDR release must
#: also name: a release adds emoji and seldom drops one.
SHARED_SYMBOLS = 0.99


def _generator():
	spec = importlib.util.spec_from_file_location(
		"cldrDictionaries", harness.ROOT / "tools" / "cldrDictionaries.py"
	)
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	return module


cldrDictionaries = _generator()


def _write(common: Path, directory: str, locale: str, *annotations: tuple[str, str, str | None]) -> None:
	"""A CLDR annotations file: each annotation its code point, its text, and its type, if any."""
	elements = "".join(
		f"<annotation cp={quoteattr(cp)}{'' if kind is None else f' type={quoteattr(kind)}'}>"
		f"{escape(text)}</annotation>"
		for cp, text, kind in annotations
	)
	path = common / directory / f"{locale}.xml"
	path.parent.mkdir(parents=True, exist_ok=True)
	path.write_text(
		f'<?xml version="1.0" encoding="UTF-8" ?>\n<ldml><annotations>{elements}</annotations></ldml>\n',
		encoding="utf-8",
	)


def _englishOnly(common: Path) -> None:
	_write(common, "annotations", "en_001", ("→", "rightwards arrow", "tts"))
	_write(
		common,
		"annotations",
		"en",
		("😀", "face | grin", None),
		("😀", "grinning face", "tts"),
		("→", "arrow: right", "tts"),
	)
	_write(common, "annotationsDerived", "en_001")
	_write(common, "annotationsDerived", "en", ("👋🏽", "waving hand: medium skin tone", "tts"))


def _symbols(path: Path) -> dict[str, tuple[str, str]]:
	lines = path.read_bytes().decode("utf-8-sig").split("\r\n")
	assert lines[0] == "symbols:" and lines[-1] == "", lines[:2]
	return {symbol: (name, level) for symbol, name, level in (line.split("\t") for line in lines[1:-1])}


def test_dictionaryIsWrittenAsUpstreamWritesIt(tmp_path: Path):
	"""Byte for byte as build.py writes it: a byte order mark, Windows line ends, the text-to-speech names
	alone without their colons, each symbol where it was first named, named as it was last, the
	annotations before the derived ones, and English's at level none."""
	common = tmp_path / "common"
	_englishOnly(common)
	out = tmp_path / "locale"
	written, missing = cldrDictionaries.generate(common, out)
	assert written == ["en"]
	assert "pl" in missing
	assert (out / "en" / "cldr.dic").read_bytes() == (
		"﻿symbols:\r\n"
		"→\tarrow right\tnone\r\n"
		"😀\tgrinning face\tnone\r\n"
		"👋🏽\twaving hand medium skin tone\tnone\r\n"
	).encode()


def test_otherLocalesTakeTheirLevelFromEnglish(tmp_path: Path):
	common = tmp_path / "common"
	_englishOnly(common)
	for locale, name in (("pt", "seta para a direita"), ("pt_PT", "seta à direita")):
		_write(common, "annotations", locale, ("→", name, "tts"))
		_write(common, "annotationsDerived", locale)
	out = tmp_path / "locale"
	written, _missing = cldrDictionaries.generate(common, out)
	assert written == ["en", "pt_BR", "pt_pt"]
	assert _symbols(out / "pt_BR" / "cldr.dic") == {"→": ("seta para a direita", "-")}
	# European Portuguese is Brazilian Portuguese's with its own on top.
	assert _symbols(out / "pt_pt" / "cldr.dic") == {"→": ("seta à direita", "-")}


def test_noEnglishIsAnError(tmp_path: Path):
	common = tmp_path / "common"
	_write(common, "annotations", "pl", ("→", "strzałka w prawo", "tts"))
	_write(common, "annotationsDerived", "pl")
	with pytest.raises(cldrDictionaries.CldrError, match="en_001, en"):
		cldrDictionaries.generate(common, tmp_path / "locale")
	with pytest.raises(cldrDictionaries.CldrError, match="holds no annotations"):
		cldrDictionaries.generate(tmp_path / "nothing", tmp_path / "locale")


def test_packagedCldrGivesEveryDictionaryNvdaPins(tmp_path: Path):
	"""From the dev shell's packaged CLDR, a later release than NVDA's, every locale nvda-cldr has a
	dictionary for gets one, naming nearly every symbol NVDA's names, at the same level."""
	out = tmp_path / "locale"
	written, missing = cldrDictionaries.generate(Path(os.environ["LINDA_CLDR_ANNOTATIONS_DIR"]), out)
	assert missing == []
	pinned = Path(os.environ["LINDA_NVDA_CLDR_DIR"]) / "locale"
	assert sorted(written) == sorted(path.name for path in pinned.iterdir())
	short = {}
	for locale in written:
		generated = _symbols(out / locale / "cldr.dic")
		expected = _symbols(pinned / locale / "cldr.dic")
		shared = expected.keys() & generated.keys()
		if len(shared) < SHARED_SYMBOLS * len(expected):
			short[locale] = (len(shared), len(expected))
		assert {level for _name, level in generated.values()} == {"none" if locale == "en" else "-"}
	assert not short, short
