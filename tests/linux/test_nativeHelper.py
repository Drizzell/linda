"""The Linux side of NVDA's native helper: beeps, text boundaries, ICU and liblouis.

Text offsets are UTF-16 code units throughout, so every text case puts an astral character
somewhere it changes the count.

	nix develop . -c tests/linux/rig python3 -m pytest -p no:cacheprovider tests/linux/test_nativeHelper.py
"""

import logging
import random
from itertools import pairwise
from pathlib import Path

import harness

ROOT = Path(__file__).resolve().parent.parent.parent
#: logHandler.Logger.DEBUGWARNING, the level NVDA logs its expected failures at.
DEBUGWARNING = 15

FAMILY = "\U0001f469\U0001f3fb\u200d\U0001f467\U0001f3fb\u200d\U0001f466\U0001f3fb"
"""Woman, girl and boy, each with a skin tone, joined by zero width joiners: 14 UTF-16 units."""


def utf16Length(text: str) -> int:
	return len(text.encode("utf_16_le", errors="surrogatepass")) // 2


def test_offsetConversionAcrossAstralCharacters(tmp_path: Path):
	text = "a\U0001f600b\U0001d11ec"
	done = harness.runChild(
		tmp_path,
		f"""
		import textUtils
		converter = textUtils.WideStringOffsetConverter({text!r})
		result = {{
			"length": converter.encodedStringLength,
			"toEncoded": [list(converter.strToEncodedOffsets(i, i + 1)) for i in range(len({text!r}))],
			"toStr": [list(converter.encodedToStrOffsets(i, i + 1)) for i in range(converter.encodedStringLength)],
			"wholeToEncoded": list(converter.strToEncodedOffsets(0, len({text!r}))),
			"wholeToStr": list(converter.encodedToStrOffsets(0, converter.encodedStringLength)),
		}}
		""",
	)
	done.assertClean()
	starts = [utf16Length(text[:i]) for i in range(len(text) + 1)]
	assert done.value["length"] == utf16Length(text) == 7
	assert done.value["toEncoded"] == [[starts[i], starts[i + 1]] for i in range(len(text))]
	# A code unit in either half of a surrogate pair belongs to the one character.
	owner = [i for i in range(len(text)) for _ in range(starts[i + 1] - starts[i])]
	assert done.value["toStr"] == [[c, c + 1] for c in owner]
	assert done.value["wholeToEncoded"] == [0, 7]
	assert done.value["wholeToStr"] == [0, len(text)]


def test_graphemeBoundaries(tmp_path: Path):
	cases = {
		"family": FAMILY,
		"flag": "\U0001f1f5\U0001f1f1",
		"keycap": "1\ufe0f\u20e3",
		"warning": "\u26a0\ufe0f",
		"combiningAcute": "e\u0301",
		"hebrewWithPoints": "\u05d1\u05b0\u05bc",
		"plain": "x",
	}
	text = "".join(cases.values())
	done = harness.runChild(
		tmp_path,
		f"""
		import ctypes
		import NVDAHelper
		from NVDAHelper import localLib
		from textUtils import uniscribe
		text = {text!r}
		length = len(text.encode("utf_16_le")) // 2
		offsets = (ctypes.c_int * (length + 1))()
		count = ctypes.c_int()
		ok = localLib.calculateCharacterBoundaries(text, length, offsets, ctypes.byref(count))
		def characterAt(offset):
			bounds = ctypes.c_int(), ctypes.c_int()
			localLib.calculateCharacterOffsets(text, length, offset, *map(ctypes.byref, bounds))
			return [bound.value for bound in bounds]
		pastEnd = ctypes.c_int(), ctypes.c_int()
		localLib.calculateCharacterOffsets(text, length, length + 3, *map(ctypes.byref, pastEnd))
		result = {{
			"ok": ok,
			"boundaries": offsets[: count.value],
			"split": list(uniscribe.splitAtCharacterBoundaries(text)),
			"characters": [characterAt(offset) for offset in range(length)],
			"pastEnd": [v.value for v in pastEnd],
			"empty": localLib.calculateCharacterBoundaries("", 0, offsets, ctypes.byref(count)),
		}}
		""",
	)
	done.assertClean()
	expected = [0]
	for cluster in cases.values():
		expected.append(expected[-1] + utf16Length(cluster))
	assert done.value["ok"] is True
	assert done.value["boundaries"] == expected
	assert done.value["split"] == list(cases.values())
	length = utf16Length(text)
	# Every code unit, either half of a surrogate pair included, belongs to its whole cluster.
	assert done.value["characters"] == [
		[start, end] for start, end in pairwise(expected) for _ in range(end - start)
	]
	assert done.value["pastEnd"] == [length + 3, length + 4]
	assert done.value["empty"] is False


def test_windowsLineEndingIsTwoCharacters(tmp_path: Path):
	"""Uniscribe stops on the carriage return and on the line feed, where ICU sees one cluster."""
	characters = ["a", "\r", "\n", "\U0001f600", "\r", "\n", "\n", "\r", "é", "\r", "\n"]
	text = "".join(characters)
	done = harness.runChild(
		tmp_path,
		f"""
		import ctypes
		import NVDAHelper
		from NVDAHelper import localLib
		from textUtils import uniscribe
		text = {text!r}
		length = len(text.encode("utf_16_le")) // 2
		offsets = (ctypes.c_int * (length + 1))()
		count = ctypes.c_int()
		localLib.calculateCharacterBoundaries(text, length, offsets, ctypes.byref(count))
		def characterAt(offset):
			bounds = ctypes.c_int(), ctypes.c_int()
			localLib.calculateCharacterOffsets(text, length, offset, *map(ctypes.byref, bounds))
			return [bound.value for bound in bounds]
		result = {{
			"boundaries": offsets[: count.value],
			"split": list(uniscribe.splitAtCharacterBoundaries(text)),
			"characters": [characterAt(offset) for offset in range(length)],
		}}
		""",
	)
	done.assertClean()
	expected = [0]
	for character in characters:
		expected.append(expected[-1] + utf16Length(character))
	assert done.value["boundaries"] == expected
	assert done.value["split"] == characters
	assert done.value["characters"] == [
		[start, end] for start, end in pairwise(expected) for _ in range(end - start)
	]


def test_everyFormOfTextCountsUtf16Units(tmp_path: Path):
	"""Upstream's callers pass a str, but its argtypes also take a c_wchar buffer or pointer, which
	on Linux hold UTF-32 and are converted."""
	text = "a\U0001f600 b\r\nc\U0001d11e"
	done = harness.runChild(
		tmp_path,
		f"""
		import ctypes
		import NVDAHelper
		from NVDAHelper import localLib
		from linuxPlatform.utf16 import Utf16Buffer
		text = {text!r}
		length = len(text.encode("utf_16_le")) // 2
		forms = {{
			"str": lambda: text,
			"wcharBuffer": lambda: ctypes.create_unicode_buffer(text),
			"wcharPointer": lambda: ctypes.c_wchar_p(text),
			"utf16Buffer": lambda: Utf16Buffer(text),
		}}

		def analyse(form):
			offsets = (ctypes.c_int * (length + 1))()
			count = ctypes.c_int()
			localLib.calculateCharacterBoundaries(form(), length, offsets, ctypes.byref(count))
			words = []
			for offset in range(length):
				start, end = ctypes.c_int(), ctypes.c_int()
				localLib.calculateWordOffsets(form(), length, offset, ctypes.byref(start), ctypes.byref(end))
				words.append([start.value, end.value])
			# A length past the end of the text reads no further than the text.
			overlong = ctypes.c_int(), ctypes.c_int()
			localLib.calculateCharacterOffsets(form(), length + 5, length - 1, *map(ctypes.byref, overlong))
			return {{
				"boundaries": offsets[: count.value],
				"words": words,
				"overlong": [bound.value for bound in overlong],
			}}

		result = {{name: analyse(form) for name, form in forms.items()}}
		result["noText"] = localLib.calculateCharacterOffsets(
			ctypes.c_wchar_p(None), 3, 0, ctypes.byref(ctypes.c_int()), ctypes.byref(ctypes.c_int())
		)
		result["value"] = Utf16Buffer("x\U0001f600\\0y").value
		""",
	)
	done.assertClean()
	expected = {
		"boundaries": [0, 1, 3, 4, 5, 6, 7, 8, 10],
		# A letter and an emoji are separate words, and whitespace belongs to the word before it.
		"words": [[0, 1]] + [[1, 4]] * 3 + [[4, 7]] * 3 + [[7, 8]] + [[8, 10]] * 2,
		"overlong": [8, 10],
	}
	assert done.value.pop("noText") is False
	assert done.value.pop("value") == "x\U0001f600"
	assert done.value == {form: expected for form in ("str", "wcharBuffer", "wcharPointer", "utf16Buffer")}


def test_sentenceOffsets(tmp_path: Path):
	text = "Ein \U0001f600 Satz. Noch einer!  Ende"
	done = harness.runChild(
		tmp_path,
		f"""
		from textUtils import icu
		text = {text!r}
		length = len(text.encode("utf_16_le")) // 2
		result = [list(icu.calculateSentenceOffsets(text, offset)) for offset in range(length + 2)]
		""",
	)
	done.assertClean()
	units = [utf16Length(text[:i]) for i in range(len(text) + 1)]
	second, third = units[text.index("Noch")], units[text.index("Ende")]
	length = utf16Length(text)
	assert second == 13
	assert done.value == (
		[[0, second]] * second
		+ [[second, third]] * (third - second)
		+ [[third, length]] * (length - third)
		+ [[length, length + 1], [length + 1, length + 2]]
	)


def test_wordOffsets(tmp_path: Path):
	english = "The quick brown fox."
	polish = "\U0001f600 Zażółć gęślą jaźń, źdźbło."
	done = harness.runChild(
		tmp_path,
		f"""
		import ctypes
		import NVDAHelper
		from NVDAHelper import localLib
		import textUtils
		from textUtils._wordSeg.wordSegmenter import WordSegmenter
		from textUtils.segFlag import WordSegFlag
		from winBindings import icu

		def helper(text, offset):
			start, end = ctypes.c_int(), ctypes.c_int()
			length = len(text.encode("utf_16_le")) // 2
			if not localLib.calculateWordOffsets(text, length, offset, ctypes.byref(start), ctypes.byref(end)):
				return None
			return [start.value, end.value]

		def segmenter(text, offset, flag):
			return list(WordSegmenter(text, textUtils.WCHAR_ENCODING, flag).getSegmentForOffset(offset))

		result = {{
			"icuAvailable": icu.ICU_AVAILABLE,
			"english": [helper({english!r}, o) for o in (0, 5, 9, 17, 19)],
			"polish": [helper({polish!r}, o) for o in (0, 1, 3, 11, 14, 17, 20, 23, 26)],
			"auto": segmenter({polish!r}, 14, WordSegFlag.AUTO),
			"uniscribe": segmenter({polish!r}, 14, WordSegFlag.UNISCRIBE),
			"punctuationIcu": segmenter("foox.", 0, WordSegFlag.ICU),
			"punctuationUniscribe": segmenter("foox.", 0, WordSegFlag.UNISCRIBE),
			"negative": helper({english!r}, -1),
			"pastEnd": helper({english!r}, 40),
		}}
		""",
	)
	done.assertClean()
	assert done.value["icuAvailable"] is True
	assert done.value["english"] == [[0, 4], [4, 10], [4, 10], [16, 19], [19, 20]]
	# The emoji takes two code units, so each word starts one unit later than its index in the str.
	units = [utf16Length(polish[:i]) for i in range(len(polish) + 1)]
	assert [units[polish.index(word)] for word in ("Zażółć", "gęślą", "jaźń", "źdźbło")] == [3, 10, 16, 22]
	assert done.value["polish"] == [
		[0, 3],
		[0, 3],
		[3, 10],
		[10, 16],
		[10, 16],
		[16, 20],
		[20, 22],
		[22, 28],
		[22, 28],
	]
	assert done.value["auto"] == done.value["uniscribe"] == [10, 16]
	# The UNISCRIBE strategy pads the line with "xx", which joins a full stop to the word before it.
	assert done.value["punctuationIcu"] == [0, 4]
	assert done.value["punctuationUniscribe"] == [0, 5]
	assert done.value["negative"] is None
	assert done.value["pastEnd"] == [40, 41]


def test_icuLoadsFromTheDevShellAndTakesUtf16(tmp_path: Path):
	done = harness.runChild(
		tmp_path,
		"""
		import ctypes
		import os
		from winBindings import icu
		status = icu.UErrorCode(0)
		try:
			icu.ubrk_open(icu.UBRK.WORD, b"", ctypes.create_unicode_buffer("ab"), 2, ctypes.byref(status))
			refused = None
		except ctypes.ArgumentError as e:
			refused = str(e)
		errorName = icu.bindFunction("u_errorName", ctypes.c_char_p, icu.UErrorCode)
		result = {
			"errorName": errorName(7).decode(),
			"available": icu.ICU_AVAILABLE,
			"path": icu.dll._name,
			"expected": os.path.join(
				os.environ["LINDA_ICU_LIB_DIR"],
				"libicuuc.so." + os.environ["LINDA_ICU_VERSION_MAJOR"],
			),
			"wideRefused": refused,
		}
		""",
	)
	done.assertClean()
	assert done.value["available"] is True
	assert done.value["errorName"] == "U_MEMORY_ALLOCATION_ERROR"
	assert done.value["path"] == done.value["expected"]
	assert done.value["wideRefused"] is not None


def test_icuAbsentIsReportedTruthfully(tmp_path: Path):
	done = harness.runChild(
		tmp_path,
		"""
		import ctypes
		import NVDAHelper
		from NVDAHelper import localLib
		from linuxPlatform import NoLinuxImplementation
		from winBindings import icu
		from textUtils._wordSeg import wordSegmenter
		try:
			localLib.calculateWordOffsets("ab", 2, 0, ctypes.byref(ctypes.c_int()), ctypes.byref(ctypes.c_int()))
			raised = None
		except NoLinuxImplementation as e:
			raised = e.what
		try:
			icu.ubrk_open
			unbound = None
		except NoLinuxImplementation as e:
			unbound = str(e)
		result = {
			"available": icu.ICU_AVAILABLE,
			"segmenterSees": wordSegmenter.ICU_AVAILABLE,
			"dll": icu.dll,
			"unbound": unbound,
			"raised": raised,
		}
		""",
		env={"LINDA_ICU_LIB_DIR": "/nonexistent"},
	)
	done.assertClean(ignoring={"noLinuxImplementation"})
	assert done.value == {
		"available": False,
		"segmenterSees": False,
		"dll": None,
		"unbound": "winBindings.icu.ubrk_open: ICU did not load from LINDA_ICU_LIB_DIR",
		"raised": "NVDAHelper.localLib.calculateWordOffsets",
	}
	assert done.noLinuxImplementation == [
		"NVDAHelper.localLib.calculateWordOffsets",
		"winBindings.icu.ubrk_open",
	]


def test_characterBoundariesReturnFalseWhenIcuFails(tmp_path: Path):
	done = harness.runChild(
		tmp_path,
		"""
		import ctypes
		import NVDAHelper
		from NVDAHelper import localLib
		from logHandler import log
		from winBindings import icu

		# A record below its logger's level is never made.
		log.setLevel(log.DEBUGWARNING)

		def failingOpen(kind, locale, text, textLength, status):
			status._obj.value = 7  # U_MEMORY_ALLOCATION_ERROR
			return None

		icu.ubrk_open = failingOpen
		offsets = (ctypes.c_int * 4)()
		bounds = ctypes.c_int(-1), ctypes.c_int(-1)
		result = {
			"boundaries": localLib.calculateCharacterBoundaries(
				"abc", 3, offsets, ctypes.byref(ctypes.c_int())
			),
			"offsets": localLib.calculateCharacterOffsets("abc", 3, 1, *map(ctypes.byref, bounds)),
			"untouched": [bound.value for bound in bounds],
		}
		""",
		recordLevel=DEBUGWARNING,
	)
	done.assertClean()
	assert done.value == {
		"boundaries": False,
		"offsets": False,
		"untouched": [-1, -1],
	}
	logged = [(event["levelno"], event["message"]) for event in done.events if event["kind"] == "log"]
	assert logged == [(DEBUGWARNING, "ICU character break iterator failed")] * 2


#: Golden (size, written, sha256[:16]) vectors captured directly from nvdaHelper/local/beeps.cpp.
GOLDEN_BEEPS: list[tuple[int, int, str]] = [
	(9200, 9200, "5c925e195bb79979"),
	(176800, 176800, "f532e558af193770"),
	(5456, 5456, "32a5bc8a6f96381f"),
	(176400, 176400, "48c32282b9f22ad5"),
	(3536, 3536, "38d3c0df31ee0149"),
	(1768, 1768, "7314b978571ffc72"),
	(1768, 1768, "0e6bba16887eaaf6"),
	(1764, 1764, "8dcfe5325e113478"),
	(531776, 531776, "79acce9eb881ccdc"),
	(44200, 44200, "5cb19b79517f5792"),
	(-1200, -1200, "e3b0c44298fc1c14"),
	(444528, 444528, "714b723de8133ada"),
	(77292, 77292, "2644b2b6077dd1f2"),
	(121720, 121720, "e5983059fc3d72b1"),
	(4608, 4608, "00ed49a263499378"),
	(188224, 188224, "61a18f3ad54101e6"),
	(131424, 131424, "60deb228fa71cab6"),
	(157884, 157884, "7ccd5c564c8c2630"),
	(255084, 255084, "7156f7ff4d50682d"),
	(145536, 145536, "64115576de847556"),
	(168320, 168320, "a0c609fca1566452"),
	(209216, 209216, "c7d4212139c06ccb"),
	(142888, 142888, "c3df9ef545893854"),
	(261792, 261792, "44bd347f0bb3648c"),
	(197928, 197928, "b3fb04b42a115ea5"),
	(59800, 59800, "72d3ddf57966649d"),
	(75708, 75708, "7b889b0300cdd945"),
	(44384, 44384, "379a697be881d092"),
	(104784, 104784, "ee41f421d40c7efa"),
	(140592, 140592, "07627210a4b4ac2a"),
	(199360, 199360, "70e44508f27f5c17"),
	(144840, 144840, "4c6c57eab7c1ba9b"),
	(176760, 176760, "b38c779f47638a4d"),
	(146200, 146200, "5855407350318245"),
	(8704, 8704, "f4fbcdc71e41b985"),
	(252264, 252264, "18ee5c94786db8cf"),
	(251200, 251200, "dfa3aed305499d79"),
	(211512, 211512, "255ed4d30796fff0"),
	(255088, 255088, "2adf7f705fcec6ea"),
	(110432, 110432, "269dcfef0e2e47bd"),
	(14120, 14120, "6e8ea3b4de1986fd"),
	(181560, 181560, "f8865166dcc18af7"),
	(152940, 152940, "cf6a7867416f5a55"),
	(151056, 151056, "d7dda104228c5892"),
	(170232, 170232, "d67a116ce90efb17"),
	(115020, 115020, "528f52d674050e3b"),
	(16940, 16940, "322a2f728c15652f"),
	(12880, 12880, "e42b7297fe8db358"),
	(168640, 168640, "af1b3d65dcbb2c3b"),
	(50100, 50100, "a126c90eb9d64cfe"),
	(248904, 248904, "6139f6ed9e5ad74f"),
	(30884, 30884, "dddd7ec064914fc6"),
]


def test_beepBufferMatchesGoldenVectorsByteForByte(tmp_path: Path):
	cases = [
		(440, 50, 50, 50),
		(441, 1000, 100, 0),
		(1000.3, 30, 20, 85),
		(1, 100, 50, 50),
		(19999.7, 20, 0, 100),
		(22050, 10, 50, 50),
		(44099.9, 10, 50, 50),
		(100, 0, 50, 50),
		(37.123456789, 3000, 33, 67),
		(880.0000001, 250, 101, -5),
		(440, -10, 50, 50),
		(50, 2500, 100, 100),
	]
	rng = random.Random(20261116)
	cases += [
		(rng.uniform(1, 22050), rng.randint(0, 1500), rng.randint(0, 100), rng.randint(0, 100))
		for _ in range(40)
	]
	done = harness.runChild(
		tmp_path,
		f"""
		import ctypes
		import hashlib
		import NVDAHelper
		from NVDAHelper.localLib import generateBeep
		result = []
		for case in {cases!r}:
			size = generateBeep(None, *case)
			if size <= 0:
				result.append([size, None, None])
				continue
			buf = ctypes.create_string_buffer(size)
			written = generateBeep(buf, *case)
			result.append([size, written, hashlib.sha256(buf.raw).hexdigest()])
		""",
	)
	done.assertClean()
	for case, (expectedSize, expectedWritten, expectedPrefix), (size, written, digest) in zip(
		cases, GOLDEN_BEEPS, done.value, strict=True
	):
		assert size == expectedSize, case
		if size <= 0:
			assert written is None and digest is None, case
			continue
		assert written == expectedWritten == size, case
		assert digest.startswith(expectedPrefix), case
	# 441 Hz is exactly 100 samples a cycle and 1000 ms exactly 441 cycles, and the formula adds a
	# whole extra cycle.
	assert done.value[1][0] == (44100 + 100) * 4


def test_beepRefusesABufferTooSmall(tmp_path: Path):
	"""The C++ writes past the end of a short buffer; this refuses before writing anything."""
	done = harness.runChild(
		tmp_path,
		"""
		import ctypes
		import NVDAHelper
		from NVDAHelper.localLib import generateBeep
		size = generateBeep(None, 440, 50)
		buf = ctypes.create_string_buffer(b"\\x7f" * (size - 1), size - 1)
		try:
			generateBeep(buf, 440, 50)
			refused = None
		except ValueError as e:
			refused = str(e)
		result = {"size": size, "refused": refused, "untouched": buf.raw == b"\\x7f" * (size - 1)}
		""",
	)
	done.assertClean()
	size = done.value["size"]
	assert done.value == {
		"size": size,
		"refused": f"generateBeep needs {size} bytes, the buffer has {size - 1}",
		"untouched": True,
	}


def test_brailleTranslationThroughLouisHelper(tmp_path: Path):
	builtTables = ROOT / "source" / "louis" / "tables"
	assert builtTables.is_dir(), "run tools/build-artifacts first"
	done = harness.runChild(
		tmp_path,
		"""
		import ctypes
		import logging
		import brailleTables
		import config
		import louis
		import louisHelper
		from logHandler import log

		# A record below its logger's level is never made.
		log.setLevel(logging.DEBUG)
		config.conf["debugLog"]["louis"] = True
		louisHelper.initialize()
		louis.setLogLevel(louis.LOG_ALL)
		try:
			english, *_ = louisHelper.translate(["en-ueb-g2.ctb"], "the quick brown fox")
			swedish, *_ = louisHelper.translate(["Se-Se.ctb"], "Hej 1")
			norwegian, *_ = louisHelper.translate(["No-No-g1.ctb"], "hei")
			result = {
				"tablesDir": brailleTables.TABLES_DIR,
				"resolved": list(louisHelper._resolveTableInner(["Se-Se.ctb"])),
				"english": louisHelper.backTranslate(["en-ueb-g2.ctb"], english),
				"englishCells": len(english),
				"swedish": louisHelper.backTranslate(["Se-Se.ctb"], swedish),
				"swedishCells": len(swedish),
				"norwegianCells": len(norwegian),
				# x86-64 Linux has no stdcall, so every callback type is cdecl; what can go wrong is louis
				# taking its Windows branch because bootstrap gave ctypes a windll.
				"louisLoader": [
					louis._loader is ctypes.cdll,
					type(louis.liblouis) is ctypes.CDLL,
					louis._functype is ctypes.CFUNCTYPE,
				],
			}
		finally:
			louisHelper.terminate()
		""",
		recordLevel=logging.DEBUG,
	)
	done.assertClean()
	louisMessages = [
		event["message"]
		for event in done.events
		if event["kind"] == "log" and "liblouis at internal log level" in (event["codepath"] or "")
	]
	# Upstream's own appDir/louis/tables, which tools/build-artifacts links to the dev shell's tables.
	assert done.value["tablesDir"] == str(builtTables)
	assert done.value["resolved"] == [str(builtTables / "Se-Se.ctb")]
	assert done.value["english"] == "the quick brown fox"
	# Grade 2 contracts "the" and "quick" to one cell or two.
	assert done.value["englishCells"] < len("the quick brown fox")
	assert done.value["swedish"] == "Hej 1"
	assert done.value["swedishCells"] == len("Hej 1")
	# NVDA names the Norwegian and Swedish tables in mixed case, which liblouis ships in lower case.
	assert done.value["norwegianCells"] == len("hei")
	assert done.value["louisLoader"] == [True, True, True]
	assert any("translat" in message.lower() for message in louisMessages), louisMessages


def test_namesUpstreamHasAndLinuxLacksRaise(tmp_path: Path):
	"""A name of upstream's module that the replacement lacks is a missing feature, reported as one,
	never a bare AttributeError that NVDA's handlers would pass over unrecorded."""
	done = harness.runChild(
		tmp_path,
		"""
		import importlib
		import NVDAHelper
		from linuxPlatform import NoLinuxImplementation
		from winBindings import icu

		def outcome(attempt):
			try:
				attempt()
			except NoLinuxImplementation as e:
				return ["NoLinuxImplementation", e.what, isinstance(e, AttributeError), getattr(e, "name", None)]
			except Exception as e:
				return [type(e).__name__]
			return ["returned"]

		result = {
			"attribute": [
				outcome(lambda: NVDAHelper._setDllFuncPointer),
				outcome(lambda: NVDAHelper.localLib.dll),
				outcome(lambda: icu.ucol_open),
			],
			"defined": outcome(NVDAHelper.getHelperLocalWin10Dll),
			"submodule": outcome(lambda: importlib.import_module("NVDAHelper.localWin10")),
			"dunders": [
				hasattr(module, "__path__")
				for module in (NVDAHelper, NVDAHelper.localLib, icu)
			],
			"present": outcome(lambda: exec("from NVDAHelper.localLib import generateBeep", {})),
		}
		""",
	)
	done.assertClean(ignoring={"noLinuxImplementation"})
	assert done.value == {
		"attribute": [
			["NoLinuxImplementation", "NVDAHelper._setDllFuncPointer", True, "_setDllFuncPointer"],
			["NoLinuxImplementation", "NVDAHelper.localLib.dll", True, "dll"],
			["NoLinuxImplementation", "winBindings.icu.ucol_open", True, "ucol_open"],
		],
		"defined": ["NoLinuxImplementation", "NVDAHelper.getHelperLocalWin10Dll", False, None],
		"submodule": ["ModuleNotFoundError"],
		"dunders": [True, False, False],
		"present": ["returned"],
	}
	assert done.noLinuxImplementation == [
		"NVDAHelper._setDllFuncPointer",
		"NVDAHelper.localLib.dll",
		"winBindings.icu.ucol_open",
		"NVDAHelper.getHelperLocalWin10Dll",
	]


def test_probingForAMissingNameKeepsPythonsRules(tmp_path: Path):
	"""hasattr, getattr with a default, mock.patch with create and ``from module import name`` treat
	a name the replacement lacks as absent, as they would on any module, and each lookup is still
	reported as a missing feature."""
	done = harness.runChild(
		tmp_path,
		"""
		from unittest import mock
		import NVDAHelper
		from winBindings import icu

		def outcome(attempt):
			try:
				return ["returned", attempt()]
			except Exception as e:
				# ImportError's message ends with the module's location in parentheses.
				return [type(e).__name__, str(e).partition(" (")[0]]

		def patchWithCreate():
			with mock.patch("NVDAHelper.localLib.newThing", create=True, new="patched"):
				return NVDAHelper.localLib.newThing

		result = {
			"hasattr": outcome(lambda: hasattr(NVDAHelper, "whatever")),
			"getattrDefault": outcome(lambda: getattr(NVDAHelper.localLib, "whatever", "default")),
			"icuGetattrDefault": outcome(lambda: getattr(icu, "ucol_open", "default")),
			"patchWithCreate": outcome(patchWithCreate),
			"fromPackage": outcome(lambda: exec("from NVDAHelper import localWin10", {})),
			"fromModule": outcome(lambda: exec("from NVDAHelper.localLib import EXCEL_CELLINFO", {})),
		}
		""",
	)
	done.assertClean(ignoring={"noLinuxImplementation"})
	assert done.value == {
		"hasattr": ["returned", False],
		"getattrDefault": ["returned", "default"],
		"icuGetattrDefault": ["returned", "default"],
		"patchWithCreate": ["returned", "patched"],
		"fromPackage": ["ImportError", "cannot import name 'localWin10' from 'NVDAHelper'"],
		"fromModule": ["ImportError", "cannot import name 'EXCEL_CELLINFO' from 'NVDAHelper.localLib'"],
	}
	# The import system looks the name up once in hasattr and again to bind it.
	assert done.noLinuxImplementation == [
		"NVDAHelper.whatever",
		"NVDAHelper.localLib.whatever",
		"winBindings.icu.ucol_open",
		"NVDAHelper.localLib.newThing",
		"NVDAHelper.localWin10",
		"NVDAHelper.localWin10",
		"NVDAHelper.localLib.EXCEL_CELLINFO",
	]


def test_virtualBufferAndDisplayModelStillRaise(tmp_path: Path):
	"""Without the buffer storage library, which the dev shell and the package name."""
	done = harness.runChild(
		tmp_path,
		"""
		import NVDAHelper
		from NVDAHelper import localLib
		from linuxPlatform import NoLinuxImplementation
		result = []
		for name in ("VBuf_getTextLength", "VBuf_createBuffer", "displayModel_getWindowTextInRect"):
			try:
				getattr(localLib, name)(None)
			except NoLinuxImplementation:
				result.append(name)
		""",
		env={"LINDA_VBUF_LIB": None},
	)
	done.assertClean(ignoring={"noLinuxImplementation"})
	expected = ["VBuf_getTextLength", "VBuf_createBuffer", "displayModel_getWindowTextInRect"]
	assert done.value == expected
	assert done.noLinuxImplementation == [f"NVDAHelper.localLib.{name}" for name in expected]
