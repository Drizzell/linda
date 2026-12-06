"""NVDA's buffer storage on Linux (engine/vbuf), its binding (linuxPlatform.vbufLib) and the thread
that applies the engine's updates to it (linuxPlatform.vbufUpdates), on render streams the tests
write. No document and no engine take part.

	nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_vbufStorage.py

The library is the one LINDA_VBUF_LIB names when it names a file, and is otherwise built here
with engine/vbuf/build.sh; the sanitizer build is always built here.
"""

import ctypes
import importlib.util
import inspect
import json
import os
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import harness
import pytest

BUILD = harness.ROOT / "engine" / "vbuf" / "build.sh"
BINDING = harness.SOURCE / "linuxPlatform" / "vbufLib.py"
#: Seconds for a build of the library, which the sanitizer slows.
BUILD_BOUND = 600


# The stream writers and the binding loader below are also sent, as source, to the processes the
# concurrency and sanitizer tests start, so they use nothing but the standard library.


def units(text: str) -> int:
	return len(text.encode("utf-16-le", "surrogatepass")) // 2


def string(text: str) -> str:
	return f"{units(text)}:{text}"


def attributes(attrs: dict | None) -> str:
	attrs = attrs or {}
	return f"{len(attrs)};" + "".join(string(name) + string(value) for name, value in attrs.items())


def control(
	ID: int, *children: str, block: bool = False, hidden: bool = False, attrs: dict | None = None
) -> str:
	flags = (1 if block else 0) | (2 if hidden else 0)
	return f"C1,{ID},{flags},{attributes(attrs)}" + "".join(children) + "E"


def text(value: str, attrs: dict | None = None) -> str:
	return f"T{string(value)}{attributes(attrs)}"


def replace(ID: int, subtree: str) -> str:
	return f"S1,{ID};{subtree}"


def reuse(ID: int) -> str:
	return f"R1,{ID};"


class Stream:
	"""A render stream in memory this object keeps, as vbufLib takes the engine's."""

	def __init__(self, value: str) -> None:
		data = value.encode("utf-16-le", "surrogatepass")
		self.length = len(data) // 2
		self._array = (ctypes.c_uint16 * max(self.length, 1)).from_buffer_copy(data or b"\0\0")
		self.pointer = ctypes.addressof(self._array)


def loadBinding(binding: str, library: str):
	"""linuxPlatform.vbufLib bound to library, loaded from its file so that nothing else of NVDA's is."""
	spec = importlib.util.spec_from_file_location("vbufLibUnderTest", binding)
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	dll = ctypes.CDLL(library)
	module._bind(dll)
	module._lib = dll
	return module


def textOf(vbuf, handle) -> str:
	return vbuf.VBuf_getTextInRange(handle, 0, vbuf.lib().VBuf_getTextLength(handle), False) or ""


def caretOf(vbuf, handle) -> int:
	start, end = ctypes.c_int(), ctypes.c_int()
	vbuf.lib().VBuf_getSelectionOffsets(handle, ctypes.byref(start), ctypes.byref(end))
	return start.value


def nodeOf(vbuf, handle, ID: int) -> int:
	node = ctypes.c_uint64()
	vbuf.lib().VBuf_getControlFieldNodeWithIdentifier(handle, 1, ID, ctypes.byref(node))
	return node.value


def offsetsOf(vbuf, handle, node: int) -> tuple[int, int] | None:
	start, end = ctypes.c_int(), ctypes.c_int()
	if not vbuf.lib().VBuf_getFieldNodeOffsets(handle, node, ctypes.byref(start), ctypes.byref(end)):
		return None
	return start.value, end.value


def lineAt(vbuf, handle, offset: int, maxLength: int = 100) -> tuple[int, int] | None:
	start, end = ctypes.c_int(), ctypes.c_int()
	# NVDA's default, useScreenLayout, which lets a line run across inline fields.
	if not vbuf.lib().VBuf_getLineOffsets(
		handle, offset, maxLength, 1, ctypes.byref(start), ctypes.byref(end)
	):
		return None
	return start.value, end.value


def findSpec(attribs: dict[str, list[str | None]]) -> tuple[str, str]:
	"""What virtualBuffers._prepareForFindByAttributes makes of one option of exact values, where None
	means the attribute is absent."""
	regexp = []
	for name, values in attribs.items():
		alternatives = "|".join(f"{value};" if value is not None else ";" for value in values)
		regexp.append(f"{name}:(?:{alternatives})")
	return " ".join(attribs), "".join(regexp)


def find(vbuf, handle, offset: int, direction: int, attribs: dict) -> tuple[int, int, int] | None:
	"""The node, start and end findNodeByAttributes gives; direction 0 is forward and 1 back."""
	names, regexp = findSpec(attribs)
	start, end, node = ctypes.c_int(), ctypes.c_int(), ctypes.c_uint64()
	vbuf.VBuf_findNodeByAttributes(
		handle,
		offset,
		direction,
		names,
		regexp,
		ctypes.byref(start),
		ctypes.byref(end),
		ctypes.byref(node),
	)
	if not node.value:
		return None
	return node.value, start.value, end.value


def document(first: str = "First paragraph.") -> str:
	"""A heading between two paragraphs, all blocks, the caret's usual company in the update tests."""
	return control(
		1,
		control(2, text(first), block=True),
		control(3, text("Heading"), block=True, attrs={"role": "40", "level": "1"}),
		control(4, text("Last."), block=True),
		block=True,
	)


def _workload(binding: str, library: str, iterations: int) -> dict:
	"""Malformed batches, bad handles, then a reader and an updater on one buffer at the same time,
	iterations times each. Returns counts; a fault ends the process instead."""
	import random
	import threading

	vbuf = loadBinding(binding, library)
	lib = vbuf.lib()
	paragraphs = 20

	def page(generation: int) -> str:
		return control(
			1,
			*(
				control(10 + i, text(f"Paragraph {i} of generation {generation}. " * (1 + i % 3)), block=True)
				for i in range(paragraphs)
			),
			block=True,
		)

	handle = vbuf.create()
	vbuf.build(handle, Stream(page(0)))
	refused = 0
	for bad in (
		"X",
		"S1,10;",
		"S1,10;C1,10,1,0;T3:ab",
		"S1,10;T1:x0;",
		replace(10, control(10)) + replace(1, control(1)),
		replace(10, control(10)) + replace(10, control(10)),
		replace(10, control(10, reuse(11))),
		replace(1, control(1, reuse(10), reuse(10))),
		"S1,1;R1,10;",
		replace(10, control(10)) + "S",
	):
		refused += not vbuf.update(handle, Stream(bad))
	other = vbuf.create()
	vbuf.build(other, Stream(page(1)))
	foreign = nodeOf(vbuf, other, 10)
	vbuf.destroy(other)
	bad = 0
	bad += not offsetsOf(vbuf, handle, foreign)
	bad += not lib.VBuf_getTextLength(other)
	bad += not vbuf.update(other, Stream(replace(10, control(10))))
	bad += not lineAt(vbuf, handle, -1)
	vbuf.destroy(other)

	applied = [0]
	reads = [0]
	stop = threading.Event()

	def updater() -> None:
		for i in range(iterations):
			if i % 2:
				kept = [reuse(10 + j) for j in range(paragraphs) if j != i % paragraphs]
				fresh = control(10 + i % paragraphs, text(f"Fresh {i}. " * (1 + i % 4)), block=True)
				batch = replace(
					1, control(1, *kept[: i % paragraphs], fresh, *kept[i % paragraphs :], block=True)
				)
			else:
				j = i % paragraphs
				batch = replace(10 + j, control(10 + j, text(f"Changed {i}. " * (1 + i % 5)), block=True))
			applied[0] += vbuf.update(handle, Stream(batch))
		stop.set()

	def reader() -> None:
		rng = random.Random(1)
		start, end, docHandle, ID = ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
		node = ctypes.c_uint64()
		count = 0
		while count < iterations or not stop.is_set():
			length = lib.VBuf_getTextLength(handle)
			offset = rng.randrange(max(length, 1))
			lineAt(vbuf, handle, offset)
			vbuf.VBuf_getTextInRange(handle, offset, min(offset + 40, length), True)
			lib.VBuf_locateControlFieldNodeAtOffset(
				handle,
				offset,
				ctypes.byref(start),
				ctypes.byref(end),
				ctypes.byref(docHandle),
				ctypes.byref(ID),
				ctypes.byref(node),
			)
			# Often a field the updater has freed since.
			lib.VBuf_getFieldNodeOffsets(handle, node, ctypes.byref(start), ctypes.byref(end))
			lib.VBuf_getIdentifierFromControlFieldNode(
				handle, node, ctypes.byref(docHandle), ctypes.byref(ID)
			)
			find(vbuf, handle, offset, count % 2, {"role": ["40"]})
			lib.VBuf_setSelectionOffsets(handle, offset, offset)
			count += 1
		reads[0] = count

	threads = [threading.Thread(target=updater), threading.Thread(target=reader)]
	for thread in threads:
		thread.start()
	for thread in threads:
		thread.join()
	length = lib.VBuf_getTextLength(handle)
	vbuf.destroy(handle)
	return {"refused": refused, "bad": bad, "applied": applied[0], "reads": reads[0], "length": length}


def workloadScript(iterations: int) -> str:
	"""A program that runs _workload on the library its first argument names and prints its counts."""
	parts = [
		"import ctypes",
		"import importlib.util",
		"import json",
		"import sys",
		*(
			inspect.getsource(f)
			for f in (
				units,
				string,
				attributes,
				control,
				text,
				replace,
				reuse,
				Stream,
				loadBinding,
				nodeOf,
				offsetsOf,
				lineAt,
				findSpec,
				find,
				_workload,
			)
		),
		f"print(json.dumps(_workload({str(BINDING)!r}, sys.argv[1], {iterations})))",
	]
	return "\n\n".join(parts)


def buildLibrary(out: Path, mode: str = "release") -> Path:
	done = subprocess.run(
		["bash", str(BUILD), str(out), mode],
		capture_output=True,
		text=True,
		timeout=BUILD_BOUND,
		check=False,
	)
	assert done.returncode == 0, f"build.sh {mode} failed:\n{done.stderr[-4000:]}"
	return out


@pytest.fixture(scope="module")
def library(tmp_path_factory: pytest.TempPathFactory) -> Path:
	named = os.environ.get("LINDA_VBUF_LIB", "")
	if os.path.isfile(named):
		return Path(named)
	return buildLibrary(tmp_path_factory.mktemp("vbuf") / "libnvdaVbuf.so")


@pytest.fixture(scope="module")
def vbuf(library: Path) -> ModuleType:
	return loadBinding(str(BINDING), str(library))


@pytest.fixture
def buffers(vbuf: ModuleType) -> Iterator:
	"""buffers(stream) is a new buffer built from stream; each is destroyed after the test."""
	made = []

	def make(value: str) -> int:
		handle = vbuf.create()
		made.append(handle)
		vbuf.build(handle, Stream(value))
		return handle

	yield make
	for handle in made:
		vbuf.destroy(handle)


def test_astralCharacterIsTwoUnits(tmp_path: Path, library: Path):
	stream = control(1, control(2, text("a\U0001f600b"), block=True), block=True)
	done = harness.runChild(
		tmp_path,
		f"""
		import ctypes
		from NVDAHelper import localLib
		from linuxPlatform import vbufLib
		import XMLFormatting
		data = {stream!r}.encode("utf-16-le", "surrogatepass")
		array = (ctypes.c_uint16 * (len(data) // 2)).from_buffer_copy(data)

		class Stream:
			pointer = ctypes.addressof(array)
			length = len(data) // 2

		handle = ctypes.c_void_p(vbufLib.create())
		vbufLib.build(handle.value, Stream)
		length = localLib.VBuf_getTextLength(handle)
		markup = localLib.VBuf_getTextInRange(handle, 0, length, True)
		commands = XMLFormatting.XMLTextParser().parse(markup)
		result = {{
			"length": length,
			"plain": localLib.VBuf_getTextInRange(handle, 0, length, False),
			"second": localLib.VBuf_getTextInRange(handle, 1, 3, False),
			"markup": markup,
			"parsed": "".join(c for c in commands if isinstance(c, str)),
		}}
		localLib.VBuf_destroyBuffer(ctypes.byref(handle))
		result["cleared"] = handle.value is None
		""",
		env={"LINDA_VBUF_LIB": str(library)},
	)
	done.assertClean()
	value = done.value
	assert value["length"] == 4
	assert value["plain"] == "a\U0001f600b"
	assert value["second"] == "\U0001f600"
	# xml.h writes each half of the pair on its own; NVDA's parser joins them.
	assert '<unich value="55357" /><unich value="56832" />' in value["markup"]
	assert value["parsed"] == "a\U0001f600b"
	assert value["cleared"]


def test_linesBreakAtBlocksAndWrapAt100(vbuf: ModuleType, buffers):
	words = " ".join(f"word{i:02d}" for i in range(22))
	assert 150 <= len(words) < 160
	handle = buffers(
		control(
			1,
			control(2, text("Short line."), block=True),
			control(3, text("Lead "), control(4, text(words)), block=True),
			block=True,
		),
	)
	full = textOf(vbuf, handle)
	assert lineAt(vbuf, handle, 3) == (0, len("Short line."))
	paragraph = offsetsOf(vbuf, handle, nodeOf(vbuf, handle, 3))
	start, end = lineAt(vbuf, handle, paragraph[0])
	assert start == paragraph[0]
	assert end - start <= 100
	assert full[end - 1] == " "
	assert lineAt(vbuf, handle, end) == (end, paragraph[1])
	# The same text inline in one block with no limit is one line.
	assert lineAt(vbuf, handle, paragraph[0], 0) == paragraph


def test_quickNavigationSearches(vbuf: ModuleType, buffers):
	link = "19"
	handle = buffers(
		control(
			1,
			control(2, text("Title"), block=True, attrs={"role": "40", "level": "1"}),
			control(
				3,
				text("See "),
				control(4, text("old"), attrs={"role": link, "state_99": "1"}),
				text(" and "),
				control(5, text("new"), attrs={"role": link}),
				block=True,
			),
			control(6, text("Section"), block=True, attrs={"role": "40", "level": "2"}),
			control(7, text("Body."), block=True),
			control(8, text("End"), block=True, attrs={"role": "40", "level": "2"}),
			block=True,
		),
	)
	heading = {"role": ["40"]}
	starts = {ID: offsetsOf(vbuf, handle, nodeOf(vbuf, handle, ID))[0] for ID in (2, 4, 5, 6, 8)}
	assert find(vbuf, handle, -1, 0, heading)[1] == starts[2]
	assert find(vbuf, handle, 0, 0, heading)[1] == starts[6]
	assert find(vbuf, handle, starts[6], 0, heading)[1] == starts[8]
	assert find(vbuf, handle, starts[8], 0, heading) is None
	assert find(vbuf, handle, starts[8], 1, heading)[1] == starts[6]
	assert find(vbuf, handle, starts[6], 1, heading)[1] == starts[2]
	assert find(vbuf, handle, starts[2], 1, heading) is None
	assert find(vbuf, handle, 0, 0, {"role": ["40"], "level": ["2"]})[1] == starts[6]
	unvisited = {"role": [link], "state_99": [None]}
	assert find(vbuf, handle, 0, 0, unvisited)[1] == starts[5]
	assert find(vbuf, handle, starts[8], 1, unvisited)[1] == starts[5]
	assert find(vbuf, handle, 0, 0, {"role": [link], "state_99": ["1"]})[1] == starts[4]


def test_replacementBeforeTheCaretKeepsIt(vbuf: ModuleType, buffers):
	handle = buffers(document())
	heading = offsetsOf(vbuf, handle, nodeOf(vbuf, handle, 3))
	vbuf.lib().VBuf_setSelectionOffsets(handle, heading[0] + 2, heading[0] + 2)
	longer = "A much longer first paragraph than before."
	assert vbuf.update(handle, Stream(replace(2, control(2, text(longer), block=True))))
	assert textOf(vbuf, handle) == f"{longer}HeadingLast."
	caret = caretOf(vbuf, handle)
	assert caret == len(longer) + 2
	assert textOf(vbuf, handle)[caret] == "a"


def test_replacingTheRootKeepsTheCaret(vbuf: ModuleType, buffers):
	handle = buffers(document())
	heading = offsetsOf(vbuf, handle, nodeOf(vbuf, handle, 3))
	vbuf.lib().VBuf_setSelectionOffsets(handle, heading[0] + 4, heading[0] + 4)
	assert vbuf.update(handle, Stream(replace(1, document("Changed."))))
	assert textOf(vbuf, handle) == "Changed.HeadingLast."
	assert caretOf(vbuf, handle) == len("Changed.") + 4


def test_reuseKeepsTheField(vbuf: ModuleType, buffers):
	handle = buffers(document())
	heading = nodeOf(vbuf, handle, 3)
	last = nodeOf(vbuf, handle, 4)
	batch = replace(
		1,
		control(
			1,
			control(9, text("Inserted. "), block=True),
			control(2, text("New first."), block=True),
			reuse(3),
			reuse(4),
			block=True,
		),
	)
	assert vbuf.update(handle, Stream(batch))
	assert textOf(vbuf, handle) == "Inserted. New first.HeadingLast."
	assert nodeOf(vbuf, handle, 3) == heading
	assert nodeOf(vbuf, handle, 4) == last
	start = len("Inserted. New first.")
	assert offsetsOf(vbuf, handle, heading) == (start, start + len("Heading"))
	docHandle, ID = ctypes.c_int(), ctypes.c_int()
	assert vbuf.lib().VBuf_getIdentifierFromControlFieldNode(
		handle, heading, ctypes.byref(docHandle), ctypes.byref(ID)
	)
	assert (docHandle.value, ID.value) == (1, 3)
	# A reused field that is gone from the page later is replaced like any other.
	assert vbuf.update(handle, Stream(replace(1, control(1, reuse(3), block=True))))
	assert textOf(vbuf, handle) == "Heading"
	assert offsetsOf(vbuf, handle, last) is None


def test_appendingToALongListKeepsEachItemInLinearTime(vbuf: ModuleType, buffers):
	"""One item appended to a list of thousands deep in a page, which the engine sends as the list
	with an R for every item it keeps, is applied in time that grows with the items, not their square:
	each R was checked against every one before it, on NVDA's main thread."""
	items = 10000
	depth = 30

	def nested(level: int, inner: str) -> str:
		return inner if level == depth else control(level, nested(level + 1, inner))

	listID = depth
	first = control(listID, *(control(1000 + i, text("x")) for i in range(items)))
	handle = buffers(nested(1, first))
	update = replace(
		listID, control(listID, *(reuse(1000 + i) for i in range(items)), control(999, text("y")))
	)
	started = time.monotonic()
	assert vbuf.update(handle, Stream(update))
	took = time.monotonic() - started
	assert textOf(vbuf, handle) == "x" * items + "y"
	assert took < 1.0, f"{took:.2f} s to apply the update"


@pytest.mark.parametrize(
	"batch",
	[
		"X",
		"S1,2;",
		"S1,2;C1,2,1,0;T5:abc",
		"S1,2;T1:x0;",
		"S1,2;C1,2,1,0;T1:x0;ES",
		"S1,2;C1,2,1,0;T1:x0;EC1,5,0,0;E",
		replace(2, control(2)) + replace(1, control(1)),
		replace(2, control(2)) + replace(2, control(2)),
		replace(2, control(2, reuse(3))),
		replace(1, control(1, reuse(3), reuse(3))),
		replace(1, control(1, reuse(1))),
		"S1,1;R1,3;",
		replace(1, control(1, reuse(77))),
		"S1,2;C1,2,1,-1;E",
		"S1,2;C1,2,1,0;T-1:E",
		replace(2, control(2, text("x"), control(1, text("y")))),
		replace(3, control(1, text("y"))),
	],
)
def test_badBatchChangesNothing(vbuf: ModuleType, buffers, batch: str):
	handle = buffers(document())
	vbuf.lib().VBuf_setSelectionOffsets(handle, 20, 20)
	before = textOf(vbuf, handle), caretOf(vbuf, handle), [nodeOf(vbuf, handle, ID) for ID in (1, 2, 3, 4)]
	assert not vbuf.update(handle, Stream(batch))
	assert (
		textOf(vbuf, handle),
		caretOf(vbuf, handle),
		[nodeOf(vbuf, handle, ID) for ID in (1, 2, 3, 4)],
	) == before


def test_batchForAGoneFieldAppliesTheRest(vbuf: ModuleType, buffers):
	handle = buffers(document())
	batch = replace(99, control(99, text("Gone."), reuse(3))) + replace(
		2, control(2, text("Kept."), block=True)
	)
	assert not vbuf.update(handle, Stream(batch))
	assert textOf(vbuf, handle) == "Kept.HeadingLast."


def test_buildRefusesMalformedAndUpdateOps(vbuf: ModuleType):
	for stream in (document()[:-1], replace(1, document()), control(1, reuse(2)), "", control(1) + "X"):
		handle = vbuf.create()
		try:
			with pytest.raises(ValueError, match="malformed"):
				vbuf.build(handle, Stream(stream))
			assert vbuf.lib().VBuf_getTextLength(handle) == 0
		finally:
			vbuf.destroy(handle)


#: Fields nested deeper than vbufLinux.cpp allows, and deep enough that storage.cpp, which recurses
#: once a level, would overflow the stack reading them.
TOO_DEEP = 200_000
#: As deep as vbufLinux.cpp allows.
MAX_NESTING = 4096


def nested(depth: int, firstID: int = 1) -> str:
	"""Fields nested depth deep, with text at the bottom; built without recursing."""
	return "".join(f"C1,{ID},0,0;" for ID in range(firstID, firstID + depth)) + text("Bottom.") + "E" * depth


def runScript(
	tmp_path: Path,
	library: Path,
	body: str,
	*,
	env: dict | None = None,
	timeout: int = 60,
) -> dict:
	"""Run body in a process of its own, where vbuf is the binding, the stream writers are defined and
	result is printed at the end, so that a crash or a hang fails the test rather than ending it.

	:return: result.
	"""
	script = tmp_path / "script.py"
	writers = (
		units,
		string,
		attributes,
		control,
		text,
		replace,
		reuse,
		nested,
		Stream,
		loadBinding,
		textOf,
		lineAt,
		findSpec,
		find,
		document,
		largeDocument,
	)
	script.write_text(
		"\n\n".join(inspect.getsource(f) for f in writers)
		+ "\n\nimport ctypes, importlib.util, json, sys\n"
		+ f"vbuf = loadBinding({str(BINDING)!r}, sys.argv[1])\n"
		+ "result = {}\n"
		+ textwrap.dedent(body)
		+ "\nprint(json.dumps(result))\n",
		encoding="utf-8",
	)
	done = subprocess.run(
		[sys.executable, "-I", str(script), str(library)],
		capture_output=True,
		text=True,
		timeout=timeout,
		env={**os.environ, **(env or {})},
		check=False,
	)
	assert done.returncode == 0, f"{harness.describeExit(done.returncode)}:\n{done.stderr[-4000:]}"
	assert "Sanitizer" not in done.stderr and "runtime error" not in done.stderr, done.stderr[-6000:]
	return json.loads(done.stdout.strip().splitlines()[-1])


def test_nestingTooDeepForTheStackIsRefused(tmp_path: Path, library: Path):
	result = runScript(
		tmp_path,
		library,
		f"""
for name, depth in (("tooDeep", {TOO_DEEP}), ("deepest", {MAX_NESTING}), ("deeper", {MAX_NESTING + 1})):
	handle = vbuf.create()
	try:
		vbuf.build(handle, Stream(nested(depth)))
	except ValueError:
		result[name] = None
	else:
		length = vbuf.lib().VBuf_getTextLength(handle)
		result[name] = len(vbuf.VBuf_getTextInRange(handle, 0, length, True))
	if name == "deepest":
		# A replacement deep in the buffer may not nest past the limit either.
		result["shallowUpdate"] = vbuf.update(handle, Stream(replace({MAX_NESTING}, nested(1, {MAX_NESTING}))))
		result["deepUpdate"] = vbuf.update(handle, Stream(replace({MAX_NESTING}, nested(2, {MAX_NESTING}))))
	vbuf.destroy(handle)
""",
	)
	assert result["tooDeep"] is None
	assert result["deeper"] is None
	assert result["deepest"] > MAX_NESTING
	assert result["shallowUpdate"] is True
	assert result["deepUpdate"] is False


def test_aFieldWithTheRootsIdentifierLeavesLaterUpdatesWhole(tmp_path: Path, library: Path):
	# Each batch carrying the root's identifier below the root once broke the storage's identifier
	# map: the next replacement of the root never returned, and replacing the fields that carried it
	# freed memory that was never allocated.
	result = runScript(
		tmp_path,
		library,
		f"""
		def textOf(handle):
			return vbuf.VBuf_getTextInRange(handle, 0, vbuf.lib().VBuf_getTextLength(handle), False)
		page = {control(1, control(2, text("a")), control(3, text("b")))!r}
		handle = vbuf.create()
		vbuf.build(handle, Stream(page))
		result["clash"] = vbuf.update(handle, Stream({replace(2, control(2, text("a"), control(1, text("x"))))!r}))
		result["root"] = vbuf.update(handle, Stream({replace(1, control(1, control(2, text("c"))))!r}))
		result["afterRoot"] = textOf(handle)
		vbuf.destroy(handle)
		handle = vbuf.create()
		vbuf.build(handle, Stream(page))
		for ID, value in ((2, "x"), (3, "y")):
			vbuf.update(handle, Stream(replace(ID, control(ID, control(1, text(value))))))
		result["fields"] = [vbuf.update(handle, Stream(replace(ID, control(ID, text(value))))) for ID, value in ((2, "c"), (3, "d"))]
		result["afterFields"] = textOf(handle)
		vbuf.destroy(handle)
		""",
	)
	assert result == {
		"clash": False,
		"root": True,
		"afterRoot": "c",
		"fields": [True, True],
		"afterFields": "cd",
	}


def test_badHandlesGetZero(vbuf: ModuleType, buffers):
	lib = vbuf.lib()
	handle = buffers(document())
	other = buffers(document("Other."))
	start, end, docHandle, ID = ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
	node = ctypes.c_uint64()
	foreign = nodeOf(vbuf, other, 3)
	assert not lib.VBuf_getFieldNodeOffsets(handle, foreign, ctypes.byref(start), ctypes.byref(end))
	assert not lib.VBuf_isFieldNodeAtOffset(handle, foreign, 0)
	assert not lib.VBuf_getIdentifierFromControlFieldNode(
		handle, foreign, ctypes.byref(docHandle), ctypes.byref(ID)
	)
	assert not lib.VBuf_getFieldNodeOffsets(handle, 0x12345678, ctypes.byref(start), ctypes.byref(end))
	# A text field is no control field, though its handle is good.
	assert lib.VBuf_locateTextFieldNodeAtOffset(
		handle, 0, ctypes.byref(start), ctypes.byref(end), ctypes.byref(node)
	)
	assert not lib.VBuf_getIdentifierFromControlFieldNode(
		handle, node, ctypes.byref(docHandle), ctypes.byref(ID)
	)
	assert lineAt(vbuf, handle, -1) is None
	assert not lib.VBuf_locateTextFieldNodeAtOffset(
		handle, -1, ctypes.byref(start), ctypes.byref(end), ctypes.byref(node)
	)
	assert vbuf.VBuf_getTextInRange(handle, -1, 3, False) is None
	assert find(vbuf, handle, -2, 0, {"role": ["40"]}) is None
	gone = vbuf.create()
	vbuf.build(gone, Stream(document()))
	vbuf.destroy(gone)
	assert lib.VBuf_getTextLength(gone) == 0
	assert vbuf.VBuf_getTextInRange(gone, 0, 3, False) is None
	assert lineAt(vbuf, gone, 0) is None
	assert not lib.VBuf_getControlFieldNodeWithIdentifier(gone, 1, 3, ctypes.byref(node))
	assert not node.value
	assert not vbuf.update(gone, Stream(replace(2, control(2))))
	with pytest.raises(ValueError, match="malformed"):
		vbuf.build(gone, Stream(document()))
	vbuf.destroy(gone)
	assert lib.VBuf_getTextLength(None) == 0
	assert textOf(vbuf, handle) == "First paragraph.HeadingLast."


def runWorkload(tmp_path: Path, library: Path, iterations: int, env: dict | None = None) -> dict:
	script = tmp_path / "workload.py"
	script.write_text(workloadScript(iterations), encoding="utf-8")
	done = subprocess.run(
		[sys.executable, "-I", str(script), str(library)],
		capture_output=True,
		text=True,
		timeout=600,
		env={**os.environ, **(env or {})},
		check=False,
	)
	assert done.returncode == 0, (
		f"the workload ended with {harness.describeExit(done.returncode)}:\n{done.stderr[-6000:]}"
	)
	assert "Sanitizer" not in done.stderr and "runtime error" not in done.stderr, done.stderr[-6000:]
	counts = json.loads(done.stdout.strip().splitlines()[-1])
	assert counts["refused"] == 10
	assert counts["bad"] == 4
	assert counts["applied"] == iterations
	assert counts["reads"] >= iterations
	return counts


def test_readerAndUpdaterConcurrently(tmp_path: Path, library: Path):
	runWorkload(tmp_path, library, 10_000)


def _destroyAndAdoptWorkload(
	binding: str,
	library: str,
	destroyRounds: int,
	adoptSwapIterations: int,
	adoptDestroyRounds: int,
) -> dict:
	"""Exercises concurrent read+update+double-destroy on one handle, opposite-order adopt(A, B) /
	adopt(B, A) deadlock freedom, and concurrent adopt + destroy races."""
	import threading
	import time

	vbuf = loadBinding(binding, library)
	lib = vbuf.lib()
	errors: list[str] = []
	oldHook = threading.excepthook

	def onThreadError(args) -> None:
		errors.append(f"{args.exc_type.__name__}: {args.exc_value}")

	threading.excepthook = onThreadError
	try:
		if destroyRounds > 0:
			paragraphs = 20
			page = control(
				1,
				*(
					control(
						10 + i,
						text(f"Paragraph {i} body. " * (1 + i % 3)),
						block=True,
						attrs={"role": "40"} if i % 5 == 0 else None,
					)
					for i in range(paragraphs)
				),
				block=True,
			)
			updateStream = Stream(replace(10, control(10, text("Updated paragraph. " * 3), block=True)))

			def runDestroyRound(roundIndex: int) -> None:
				handle = vbuf.create()
				vbuf.build(handle, Stream(page))
				barrier = threading.Barrier(4)

				def reader() -> None:
					start, end, docHandle, ID = ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
					node = ctypes.c_uint64()
					barrier.wait()
					for j in range(30):
						length = lib.VBuf_getTextLength(handle)
						vbuf.VBuf_getTextInRange(handle, 0, min(length, 40), False)
						lineAt(vbuf, handle, 0)
						lib.VBuf_locateControlFieldNodeAtOffset(
							handle,
							0,
							ctypes.byref(start),
							ctypes.byref(end),
							ctypes.byref(docHandle),
							ctypes.byref(ID),
							ctypes.byref(node),
						)
						find(vbuf, handle, 0, j % 2, {"role": ["40"]})
						lib.VBuf_setSelectionOffsets(handle, 0, 0)

				def updater() -> None:
					barrier.wait()
					for _ in range(10):
						vbuf.update(handle, updateStream)

				def destroyer(spins: int) -> None:
					barrier.wait()
					for _ in range(spins):
						time.sleep(0)
					vbuf.destroy(handle)

				threads = [
					threading.Thread(target=reader),
					threading.Thread(target=updater),
					threading.Thread(target=destroyer, args=(roundIndex % 5,)),
					threading.Thread(target=destroyer, args=((roundIndex + 2) % 5,)),
				]
				for thread in threads:
					thread.start()
				for thread in threads:
					thread.join()
				assert lib.VBuf_getTextLength(handle) == 0
				assert vbuf.VBuf_getTextInRange(handle, 0, 5, False) is None
				assert not vbuf.update(handle, updateStream)
				vbuf.destroy(handle)

			for roundIndex in range(destroyRounds):
				runDestroyRound(roundIndex)

		adoptSwaps = 0
		if adoptSwapIterations > 0:
			first = vbuf.create()
			second = vbuf.create()
			vbuf.build(first, Stream(document("Alpha.")))
			vbuf.build(second, Stream(document("Beta.")))
			barrier = threading.Barrier(2)
			counts = [0, 0]

			def swapper(slot: int, target: int, replacement: int) -> None:
				barrier.wait()
				ok = 0
				for _ in range(adoptSwapIterations):
					ok += lib.VBufLinux_adopt(target, replacement, 1, 1)
				counts[slot] = ok

			threads = [
				threading.Thread(target=swapper, args=(0, first, second)),
				threading.Thread(target=swapper, args=(1, second, first)),
			]
			for thread in threads:
				thread.start()
			for thread in threads:
				thread.join()
			adoptSwaps = counts[0] + counts[1]
			assert {textOf(vbuf, first), textOf(vbuf, second)} == {"Alpha.HeadingLast.", "Beta.HeadingLast."}
			vbuf.destroy(first)
			vbuf.destroy(second)

		if adoptDestroyRounds > 0:

			def runAdoptDestroyRound(roundIndex: int) -> None:
				target = vbuf.create()
				replacement = vbuf.create()
				vbuf.build(target, Stream(document("Target.")))
				vbuf.build(replacement, Stream(document("Replacement.")))
				destroyTarget = (roundIndex % 2) == 1
				barrier = threading.Barrier(2)
				adoptOutcome = [-1]

				def adopter() -> None:
					barrier.wait()
					adoptOutcome[0] = lib.VBufLinux_adopt(target, replacement, 1, 1)

				def killer() -> None:
					barrier.wait()
					vbuf.destroy(target if destroyTarget else replacement)

				threads = [
					threading.Thread(target=adopter),
					threading.Thread(target=killer),
				]
				for thread in threads:
					thread.start()
				for thread in threads:
					thread.join()
				assert adoptOutcome[0] in (0, 1)
				destroyed = target if destroyTarget else replacement
				survivor = replacement if destroyTarget else target
				assert lib.VBuf_getTextLength(destroyed) == 0
				assert textOf(vbuf, survivor) in ("Target.HeadingLast.", "Replacement.HeadingLast.")
				vbuf.destroy(survivor)

			for roundIndex in range(adoptDestroyRounds):
				runAdoptDestroyRound(roundIndex)
	finally:
		threading.excepthook = oldHook

	return {
		"destroyRounds": destroyRounds,
		"adoptSwaps": adoptSwaps,
		"adoptDestroyRounds": adoptDestroyRounds,
		"errors": errors,
	}


def runDestroyAndAdoptWorkload(
	tmp_path: Path,
	library: Path,
	*,
	destroyRounds: int,
	adoptSwapIterations: int,
	adoptDestroyRounds: int,
	env: dict | None = None,
	timeout: int = 120,
) -> dict:
	script = tmp_path / "destroy_adopt_workload.py"
	parts = [
		"import ctypes",
		"import importlib.util",
		"import json",
		"import sys",
		*(
			inspect.getsource(f)
			for f in (
				units,
				string,
				attributes,
				control,
				text,
				replace,
				reuse,
				Stream,
				loadBinding,
				textOf,
				lineAt,
				findSpec,
				find,
				document,
				_destroyAndAdoptWorkload,
			)
		),
		(
			f"print(json.dumps(_destroyAndAdoptWorkload("
			f"{str(BINDING)!r}, sys.argv[1], {destroyRounds}, {adoptSwapIterations}, {adoptDestroyRounds})))"
		),
	]
	script.write_text("\n\n".join(parts), encoding="utf-8")
	done = subprocess.run(
		[sys.executable, "-I", str(script), str(library)],
		capture_output=True,
		text=True,
		timeout=timeout,
		env={**os.environ, **(env or {})},
		check=False,
	)
	assert done.returncode == 0, (
		f"destroy/adopt workload ended with {harness.describeExit(done.returncode)}:\n{done.stderr[-6000:]}"
	)
	assert "Sanitizer" not in done.stderr and "runtime error" not in done.stderr, done.stderr[-6000:]
	counts = json.loads(done.stdout.strip().splitlines()[-1])
	assert counts["errors"] == []
	assert counts["destroyRounds"] == destroyRounds
	assert counts["adoptSwaps"] == adoptSwapIterations * 2
	assert counts["adoptDestroyRounds"] == adoptDestroyRounds
	return counts


def _selectionAndDirectionWorkload(binding: str, library: str, concurrentIterations: int) -> dict:
	"""Verifies selection bounds (C1/C2), concurrent adopt+setSelection invariant, and invalid
	findNodeByAttributes directions (C3)."""
	import threading

	vbuf = loadBinding(binding, library)
	lib = vbuf.lib()
	errors: list[str] = []
	oldHook = threading.excepthook

	def onThreadError(args) -> None:
		errors.append(f"{args.exc_type.__name__}: {args.exc_value}")

	def selOf(handle: int) -> tuple[int, int]:
		start, end = ctypes.c_int(), ctypes.c_int()
		assert lib.VBuf_getSelectionOffsets(handle, ctypes.byref(start), ctypes.byref(end)) == 1
		return start.value, end.value

	def shortDoc(aText: str = "12345", bText: str = "67890") -> str:
		return control(
			1,
			control(2, text(aText), block=True),
			control(3, text(bText), block=True),
			block=True,
		)

	threading.excepthook = onThreadError
	try:
		# 1. Invalid setSelectionOffsets rejected; out-of-range clamped cleanly; adopt/update at end.
		a = vbuf.create()
		b = vbuf.create()
		vbuf.build(a, Stream(shortDoc()))
		vbuf.build(b, Stream(shortDoc("AB", "CD")))
		assert lib.VBuf_setSelectionOffsets(a, -1, 0) == 0
		assert lib.VBuf_setSelectionOffsets(a, 0, -1) == 0
		assert lib.VBuf_setSelectionOffsets(a, 5, 2) == 0
		assert lib.VBuf_setSelectionOffsets(a, 100, 105) == 1
		s, e = selOf(a)
		length = lib.VBuf_getTextLength(a)
		assert length == 10 and (s, e) == (10, 10)
		# C1: adopt when selectionStart == getTextLength() (>= length) must not read uninitialized stack.
		assert lib.VBufLinux_adopt(a, b, 1, 1) == 1
		sA, eA = selOf(a)
		lenA = lib.VBuf_getTextLength(a)
		assert lenA == 4 and 0 <= sA <= eA <= lenA
		sB, eB = selOf(b)
		lenB = lib.VBuf_getTextLength(b)
		assert lenB == 10 and 0 <= sB <= eB <= lenB
		# Also update when selectionStart == getTextLength().
		assert lib.VBuf_setSelectionOffsets(a, 100, 105) == 1
		assert selOf(a) == (4, 4)
		assert vbuf.update(a, Stream(replace(1, shortDoc("12345", "67890"))))
		sU, eU = selOf(a)
		lenU = lib.VBuf_getTextLength(a)
		assert lenU == 10 and 0 <= sU <= eU <= lenU
		vbuf.destroy(a)
		vbuf.destroy(b)

		# 2. C2 (B1): (1, INT_MAX) selection followed by shifting and shrinking VBufLinux_adopt.
		a = vbuf.create()
		b = vbuf.create()
		c = vbuf.create()
		vbuf.build(a, Stream(shortDoc()))
		shifted = control(
			1,
			control(9, text("PREFX"), block=True),
			control(2, text("12345"), block=True),
			control(3, text("67890"), block=True),
			block=True,
		)
		vbuf.build(b, Stream(shifted))
		vbuf.build(c, Stream(shortDoc("X", "Y")))
		assert lib.VBuf_setSelectionOffsets(a, 1, 2_147_483_647) == 1
		assert selOf(a) == (1, 10)
		assert lib.VBufLinux_adopt(a, b, 1, 1) == 1
		sShift, eShift = selOf(a)
		lenShift = lib.VBuf_getTextLength(a)
		assert lenShift == 15 and 0 <= sShift <= eShift <= lenShift
		assert (sShift, eShift) == (6, 15)
		sOld, eOld = selOf(b)
		assert 0 <= sOld <= eOld <= lib.VBuf_getTextLength(b)
		assert lib.VBuf_setSelectionOffsets(a, 1, 2_147_483_647) == 1
		assert lib.VBufLinux_adopt(a, c, 1, 1) == 1
		sShrink, eShrink = selOf(a)
		lenShrink = lib.VBuf_getTextLength(a)
		assert lenShrink == 2 and 0 <= sShrink <= eShrink <= lenShrink
		vbuf.destroy(a)
		vbuf.destroy(b)
		vbuf.destroy(c)

		# 3. C2 (B2): (1, INT_MAX) selection followed by shifting and shrinking VBufLinux_update.
		a = vbuf.create()
		vbuf.build(a, Stream(shortDoc()))
		assert lib.VBuf_setSelectionOffsets(a, 1, 2_147_483_647) == 1
		assert selOf(a) == (1, 10)
		shiftedUpd = control(
			1,
			control(9, text("PREF"), block=True),
			control(2, text("12345"), block=True),
			control(3, text("67890"), block=True),
			block=True,
		)
		assert vbuf.update(a, Stream(replace(1, shiftedUpd)))
		sUpd, eUpd = selOf(a)
		lenUpd = lib.VBuf_getTextLength(a)
		assert lenUpd == 14 and 0 <= sUpd <= eUpd <= lenUpd
		assert (sUpd, eUpd) == (5, 14)
		assert lib.VBuf_setSelectionOffsets(a, 1, 2_147_483_647) == 1
		assert vbuf.update(a, Stream(replace(1, shortDoc("A", "B"))))
		sUpdShrink, eUpdShrink = selOf(a)
		assert 0 <= sUpdShrink <= eUpdShrink <= lib.VBuf_getTextLength(a)
		vbuf.destroy(a)

		# 4. C2 (Probe 2b): Concurrent len-1 setSelectionOffsets racing shrinking VBufLinux_adopt.
		longDoc = control(1, control(2, text("Long text " * 43), block=True), block=True)
		smallDoc = control(1, control(2, text("Short text" * 4), block=True), block=True)
		a = vbuf.create()
		b = vbuf.create()
		vbuf.build(a, Stream(longDoc))
		vbuf.build(b, Stream(smallDoc))
		maxLen = max(lib.VBuf_getTextLength(a), lib.VBuf_getTextLength(b))
		barrier = threading.Barrier(3)
		stop = threading.Event()
		stats = {"checks": 0, "inverted": 0, "outOfBounds": 0, "adopts": 0}

		def adopter() -> None:
			barrier.wait()
			ok = 0
			for _ in range(concurrentIterations):
				ok += lib.VBufLinux_adopt(a, b, 1, 1)
			stats["adopts"] = ok
			stop.set()

		def setter() -> None:
			barrier.wait()
			step = 0
			while not stop.is_set():
				curLen = lib.VBuf_getTextLength(a)
				if step % 8 == 0:
					lib.VBuf_setSelectionOffsets(a, 1, 2_147_483_647)
				else:
					last = max(curLen - 1, 0)
					lib.VBuf_setSelectionOffsets(a, last, last)
				step += 1

		def checker() -> None:
			start, end = ctypes.c_int(), ctypes.c_int()
			barrier.wait()
			count = 0
			inverted = 0
			outOfBounds = 0
			while count < concurrentIterations or not stop.is_set():
				if lib.VBuf_getSelectionOffsets(a, ctypes.byref(start), ctypes.byref(end)) == 1:
					if start.value > end.value:
						inverted += 1
					if start.value < 0 or end.value < 0 or end.value > maxLen:
						outOfBounds += 1
				count += 1
			stats["checks"] = count
			stats["inverted"] = inverted
			stats["outOfBounds"] = outOfBounds

		threads = [
			threading.Thread(target=adopter),
			threading.Thread(target=setter),
			threading.Thread(target=checker),
		]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join()
		vbuf.destroy(a)
		vbuf.destroy(b)

		# 5. C3: Invalid direction values in VBuf_findNodeByAttributes return 0 and zero *foundNode.
		a = vbuf.create()
		vbuf.build(a, Stream(document()))
		names, regexp = findSpec({"role": ["40"]})
		namesBuf = (ctypes.c_uint16 * len(names)).from_buffer_copy(names.encode("utf-16-le"))
		regexpBuf = (ctypes.c_uint16 * len(regexp)).from_buffer_copy(regexp.encode("utf-16-le"))
		start, end = ctypes.c_int(), ctypes.c_int()
		badDirectionsRejected = 0
		for badDir in (-2_147_483_648, -1, 3, 99, 2_147_483_647):
			for off in (-1, 0):
				node = ctypes.c_uint64(0xDEAD)
				ret = lib.VBuf_findNodeByAttributes(
					a,
					off,
					badDir,
					namesBuf,
					len(names),
					regexpBuf,
					len(regexp),
					ctypes.byref(start),
					ctypes.byref(end),
					ctypes.byref(node),
				)
				assert ret == 0 and node.value == 0, (badDir, off, ret, node.value)
				badDirectionsRejected += 1
		# Sanity-check valid directions 0 (forward), 1 (back), and 2 (up).
		fwd = find(vbuf, a, -1, 0, {"role": ["40"]})
		assert fwd is not None
		back = find(vbuf, a, lib.VBuf_getTextLength(a) - 1, 1, {"role": ["40"]})
		assert back is not None and back[0] == fwd[0]
		up = find(vbuf, a, fwd[1], 2, {"role": ["40"]})
		assert up is not None and up[0] == fwd[0]
		vbuf.destroy(a)
	finally:
		threading.excepthook = oldHook

	return {
		"errors": errors,
		"adopts": stats["adopts"],
		"checks": stats["checks"],
		"inverted": stats["inverted"],
		"outOfBounds": stats["outOfBounds"],
		"badDirectionsRejected": badDirectionsRejected,
	}


def runSelectionAndDirectionWorkload(
	tmp_path: Path,
	library: Path,
	*,
	concurrentIterations: int,
	env: dict | None = None,
	timeout: int = 120,
) -> dict:
	script = tmp_path / "selection_direction_workload.py"
	parts = [
		"import ctypes",
		"import importlib.util",
		"import json",
		"import sys",
		*(
			inspect.getsource(f)
			for f in (
				units,
				string,
				attributes,
				control,
				text,
				replace,
				reuse,
				Stream,
				loadBinding,
				findSpec,
				find,
				document,
				_selectionAndDirectionWorkload,
			)
		),
		(
			f"print(json.dumps(_selectionAndDirectionWorkload("
			f"{str(BINDING)!r}, sys.argv[1], {concurrentIterations})))"
		),
	]
	script.write_text("\n\n".join(parts), encoding="utf-8")
	done = subprocess.run(
		[sys.executable, "-I", str(script), str(library)],
		capture_output=True,
		text=True,
		timeout=timeout,
		env={**os.environ, **(env or {})},
		check=False,
	)
	assert done.returncode == 0, (
		f"selection/direction workload ended with {harness.describeExit(done.returncode)}:\n"
		f"{done.stderr[-6000:]}"
	)
	assert "Sanitizer" not in done.stderr and "runtime error" not in done.stderr, done.stderr[-6000:]
	counts = json.loads(done.stdout.strip().splitlines()[-1])
	assert counts["errors"] == []
	assert counts["adopts"] == concurrentIterations
	assert counts["checks"] >= concurrentIterations
	assert counts["inverted"] == 0
	assert counts["outOfBounds"] == 0
	assert counts["badDirectionsRejected"] == 10
	return counts


def test_selectionClampingAndFindDirectionBounds(tmp_path: Path, library: Path):
	runSelectionAndDirectionWorkload(tmp_path, library, concurrentIterations=400)


def test_sanitizerBuild(tmp_path: Path):
	library = buildLibrary(tmp_path / "libnvdaVbuf-asan.so", "asan")
	runtime = subprocess.run(
		["g++", "-print-file-name=libasan.so"], capture_output=True, text=True, check=True
	)
	preload = runtime.stdout.strip()
	assert os.path.isabs(preload), f"g++ does not know where libasan is: {preload!r}"
	asanEnv = {
		"LD_PRELOAD": preload,
		# CPython frees little at exit by design; its leaks are not ours to report.
		"ASAN_OPTIONS": "detect_leaks=0:abort_on_error=0:halt_on_error=1",
		"UBSAN_OPTIONS": "print_stacktrace=1:halt_on_error=1",
	}
	runWorkload(tmp_path, library, 2_000, env=asanEnv)
	runDestroyAndAdoptWorkload(
		tmp_path,
		library,
		destroyRounds=60,
		adoptSwapIterations=100,
		adoptDestroyRounds=50,
		env=asanEnv,
		timeout=300,
	)
	runSelectionAndDirectionWorkload(
		tmp_path,
		library,
		concurrentIterations=150,
		env=asanEnv,
		timeout=300,
	)


def test_updateThreadAppliesThenTellsTheBuffer(tmp_path: Path, library: Path):
	update = replace(2, control(2, text("Updated."), block=True))
	done = harness.runChild(
		tmp_path,
		f"""
		import ctypes
		import queue
		import threading
		import time
		import queueHandler
		from linuxPlatform import vbufEngine, vbufLib, vbufUpdates

		class FakeStream:
			def __init__(self, value):
				data = value.encode("utf-16-le", "surrogatepass")
				self.array = (ctypes.c_uint16 * (len(data) // 2)).from_buffer_copy(data)
				self.pointer = ctypes.addressof(self.array)
				self.length = len(data) // 2
				self.freed = False

			def free(self):
				self.freed = True

		class Batch:
			def __init__(self, stream, busName, docPath, events, info):
				self.stream = stream
				self.busName = busName
				self.docPath = docPath
				self.events = events
				self.info = info

		def textOf(handle):
			length = vbufLib.lib().VBuf_getTextLength(handle)
			return vbufLib.VBuf_getTextInRange(handle, 0, length, False)

		class FakeBuffer:
			busName = ":1.5"
			docPath = "/org/a11y/atspi/accessible/7"

			def __init__(self):
				self.VBufHandle = ctypes.c_void_p(vbufLib.create())
				vbufLib.build(self.VBufHandle.value, FakeStream({document()!r}))
				self.seen = []

			def onEngineEvents(self, events, info):
				self.seen.append({{
					"mainThread": threading.current_thread() is threading.main_thread(),
					"events": list(events),
					"info": info,
					"text": textOf(self.VBufHandle),
				}})

		result = {{}}
		vars(vbufEngine).pop("next", None)
		buffer = FakeBuffer()
		vbufUpdates.register(buffer)
		result["withoutNext"] = vbufUpdates._thread is None
		vbufUpdates.unregister(buffer)

		streams = [FakeStream({update!r}), FakeStream({update!r})]
		batches = [
			Batch(streams[0], ":1.5", "/org/a11y/atspi/accessible/7", ("complete",), {{"complete": True}}),
			Batch(None, ":1.5", "/org/a11y/atspi/accessible/7", ("loadComplete",), {{}}),
			Batch(streams[1], ":1.9", "/org/a11y/atspi/accessible/7", ("gone",), {{}}),
		]
		waits = []
		shutdowns = []

		def fakeNext(timeoutMs):
			waits.append(timeoutMs)
			if batches:
				return batches.pop(0)
			time.sleep(0.01)
			return None

		vbufEngine.next = fakeNext
		vbufEngine.shutdown = lambda: shutdowns.append(True)
		vbufUpdates.register(buffer)
		deadline = time.monotonic() + 10
		while len(buffer.seen) < 2 and time.monotonic() < deadline:
			try:
				function, args, kwargs = queueHandler.eventQueue.get(timeout=0.1)
			except queue.Empty:
				continue
			function(*args, **kwargs)
		while batches and time.monotonic() < deadline:
			time.sleep(0.01)
		time.sleep(0.1)
		vbufUpdates.terminate()
		result.update(
			seen=buffer.seen,
			leftOver=queueHandler.eventQueue.qsize(),
			freed=[stream.freed for stream in streams],
			waits=sorted(set(waits)),
			shutdowns=len(shutdowns),
			stopped=vbufUpdates._thread is None,
		)
		vbufUpdates.unregister(buffer)
		vbufLib.destroy(buffer.VBufHandle.value)
		""",
		env={"LINDA_VBUF_LIB": str(library)},
	)
	done.assertClean()
	value = done.value
	assert value["withoutNext"]
	assert value["seen"] == [
		{
			"mainThread": True,
			"events": ["complete"],
			"info": {"complete": True},
			"text": "Updated.HeadingLast.",
		},
		{"mainThread": True, "events": ["loadComplete"], "info": {}, "text": "Updated.HeadingLast."},
	]
	# The batch for a document no buffer holds is dropped, and its stream freed all the same.
	assert value["leftOver"] == 0
	assert value["freed"] == [True, True]
	assert value["waits"] == [500]
	assert value["shutdowns"] == 1
	assert value["stopped"]


#: Paragraphs in the large page whose rest replaces the whole document.
LARGE_PARAGRAPHS = 20_000


def largeDocument(paragraphs: int, words: str) -> str:
	return control(
		1,
		*(control(i + 2, text(f"Paragraph {i} {words}. "), block=True) for i in range(paragraphs)),
		block=True,
	)


def test_theRestOfALargePageIsBuiltOffTheMainThread(tmp_path: Path, library: Path):
	top = largeDocument(3, "of the top")
	rest = replace(1, largeDocument(LARGE_PARAGRAPHS, "of the whole page"))
	caretAt = len("Paragraph 0 of the top. Paragraph 1 of ")
	done = harness.runChild(
		tmp_path,
		f"""
		import ctypes
		import queue
		import threading
		import time
		import queueHandler
		from linuxPlatform import vbufEngine, vbufLib, vbufUpdates

		class FakeStream:
			def __init__(self, value):
				data = value.encode("utf-16-le", "surrogatepass")
				self.array = (ctypes.c_uint16 * (len(data) // 2)).from_buffer_copy(data)
				self.pointer = ctypes.addressof(self.array)
				self.length = len(data) // 2

			def free(self):
				pass

		class Batch:
			busName = ":1.5"
			docPath = "/org/a11y/atspi/accessible/7"
			events = ("complete",)
			info = {{"complete": True}}

			def __init__(self, stream):
				self.stream = stream

		calls = []
		lib = vbufLib.lib()
		for name in ("VBufLinux_update", "VBufLinux_buildReplacement", "VBufLinux_adopt", "VBufLinux_destroy"):
			def record(*args, _name=name, _function=getattr(lib, name)):
				calls.append((_name, threading.current_thread() is threading.main_thread()))
				return _function(*args)
			setattr(lib, name, record)

		def state(handle):
			start, end = ctypes.c_int(), ctypes.c_int()
			lib.VBuf_getSelectionOffsets(handle, ctypes.byref(start), ctypes.byref(end))
			length = lib.VBuf_getTextLength(handle)
			return vbufLib.VBuf_getTextInRange(handle, 0, length, False), start.value

		class FakeBuffer:
			busName = Batch.busName
			docPath = Batch.docPath

			def __init__(self):
				self.VBufHandle = ctypes.c_void_p(vbufLib.create())
				vbufLib.build(self.VBufHandle.value, FakeStream({top!r}))
				lib.VBuf_setSelectionOffsets(self.VBufHandle, {caretAt}, {caretAt})
				self.done = False

			def onEngineEvents(self, events, info):
				self.done = True

		# The same batch applied on this thread, as it was before, for what the buffer should hold.
		reference = FakeBuffer()
		vbufLib.update(reference.VBufHandle.value, FakeStream({rest!r}))
		expected = state(reference.VBufHandle)
		vbufLib.destroy(reference.VBufHandle.value)

		buffer = FakeBuffer()
		batches = [Batch(FakeStream({rest!r}))]

		def fakeNext(timeoutMs):
			if batches:
				return batches.pop(0)
			time.sleep(0.01)
			return None

		vbufEngine.next = fakeNext
		vbufEngine.shutdown = lambda: None
		del calls[:]
		vbufUpdates.register(buffer)
		deadline = time.monotonic() + 30
		while not buffer.done and time.monotonic() < deadline:
			try:
				function, args, kwargs = queueHandler.eventQueue.get(timeout=0.1)
			except queue.Empty:
				continue
			function(*args, **kwargs)
		# The old fields are freed on the update thread once it next wakes.
		while not any(name == "VBufLinux_destroy" for name, _main in calls) and time.monotonic() < deadline:
			time.sleep(0.05)
		vbufUpdates.terminate()
		vbufUpdates.unregister(buffer)
		result = {{"calls": calls[:], "state": state(buffer.VBufHandle), "expected": expected}}
		vbufLib.destroy(buffer.VBufHandle.value)
		""",
		env={"LINDA_VBUF_LIB": str(library)},
	)
	done.assertClean()
	value = done.value
	# Built on the update thread, swapped in on the main thread, and the old fields freed on the update
	# thread: the main thread neither builds nor frees a document.
	assert value["calls"] == [
		["VBufLinux_buildReplacement", False],
		["VBufLinux_adopt", True],
		["VBufLinux_destroy", False],
	]
	assert value["state"] == value["expected"]
	text, caret = value["state"]
	assert text.startswith("Paragraph 0 of the whole page. Paragraph 1 of the whole page.")
	assert len(text) > LARGE_PARAGRAPHS * 20
	# The caret stays as far into its paragraph as it was.
	assert caret == len("Paragraph 0 of the whole page. Paragraph 1 of ")


def test_heavyReplacementBuildDoesNotStallOtherBufferReadsOrLifecycle(tmp_path: Path, library: Path):
	result = runScript(
		tmp_path,
		library,
		"""
		import threading
		import time

		lib = vbuf.lib()
		paragraphs = 30_000
		while True:
			batchText = replace(1, largeDocument(paragraphs, "of the whole page"))
			largeStream = Stream(batchText)
			probe = vbuf.create()
			docHandle, ID = ctypes.c_int(), ctypes.c_int()
			t0 = time.perf_counter()
			ok = lib.VBufLinux_buildReplacement(
				probe, largeStream.pointer, largeStream.length, ctypes.byref(docHandle), ctypes.byref(ID)
			)
			calibration = time.perf_counter() - t0
			vbuf.destroy(probe)
			assert ok == 1
			if calibration >= 0.08 or paragraphs >= 120_000:
				break
			paragraphs *= 2

		bufferA = vbuf.create()
		vbuf.build(bufferA, Stream(document()))
		bufferB = vbuf.create()

		buildStarted = threading.Event()
		buildDone = threading.Event()
		buildInfo = {}
		lifecycleStats = {"ops": 0, "maxLatency": 0.0}
		readStats = {"ops": 0, "maxLatency": 0.0}
		errors = []

		def heavyBuilder() -> None:
			try:
				docHandle, ID = ctypes.c_int(), ctypes.c_int()
				buildStarted.set()
				t0 = time.perf_counter()
				res = lib.VBufLinux_buildReplacement(
					bufferB,
					largeStream.pointer,
					largeStream.length,
					ctypes.byref(docHandle),
					ctypes.byref(ID),
				)
				buildInfo["duration"] = time.perf_counter() - t0
				buildInfo["result"] = res
				buildInfo["docHandle"] = docHandle.value
				buildInfo["ID"] = ID.value
			except Exception as exc:
				errors.append(f"builder: {exc}")
			finally:
				buildDone.set()

		def lifecycleChurn() -> None:
			try:
				buildStarted.wait()
				time.sleep(0.005)
				while not buildDone.is_set():
					t0 = time.perf_counter()
					handle = vbuf.create()
					vbuf.destroy(handle)
					dt = time.perf_counter() - t0
					lifecycleStats["ops"] += 1
					if dt > lifecycleStats["maxLatency"]:
						lifecycleStats["maxLatency"] = dt
			except Exception as exc:
				errors.append(f"lifecycle: {exc}")

		def reader() -> None:
			try:
				buildStarted.wait()
				time.sleep(0.005)
				while not buildDone.is_set():
					t0 = time.perf_counter()
					length = lib.VBuf_getTextLength(bufferA)
					textVal = vbuf.VBuf_getTextInRange(bufferA, 0, length, False)
					lineAt(vbuf, bufferA, 0)
					dt = time.perf_counter() - t0
					assert textVal == "First paragraph.HeadingLast."
					readStats["ops"] += 1
					if dt > readStats["maxLatency"]:
						readStats["maxLatency"] = dt
			except Exception as exc:
				errors.append(f"reader: {exc}")

		threads = [
			threading.Thread(target=heavyBuilder),
			threading.Thread(target=lifecycleChurn),
			threading.Thread(target=reader),
		]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join()

		# Also prove freeing a huge buffer runs outside the registry lock and does not stall reads on A.
		readerReady = threading.Event()
		measureDestroy = threading.Event()
		destroyDone = threading.Event()
		destroyReadStats = {"ops": 0, "maxLatency": 0.0}

		def destroyReader() -> None:
			try:
				warm = 0
				while not destroyDone.is_set():
					t0 = time.perf_counter()
					length = lib.VBuf_getTextLength(bufferA)
					textVal = vbuf.VBuf_getTextInRange(bufferA, 0, length, False)
					dt = time.perf_counter() - t0
					assert textVal == "First paragraph.HeadingLast."
					warm += 1
					if warm == 10:
						readerReady.set()
					if measureDestroy.is_set():
						destroyReadStats["ops"] += 1
						if dt > destroyReadStats["maxLatency"]:
							destroyReadStats["maxLatency"] = dt
			except Exception as exc:
				errors.append(f"destroyReader: {exc}")

		readerThread = threading.Thread(target=destroyReader)
		readerThread.start()
		readerReady.wait(5.0)
		measureDestroy.set()
		t0 = time.perf_counter()
		vbuf.destroy(bufferB)
		destroyDuration = time.perf_counter() - t0
		destroyDone.set()
		readerThread.join()

		destroyedEmpty = lib.VBuf_getTextLength(bufferB) == 0
		vbuf.destroy(bufferA)
		result.update(
			errors=errors,
			paragraphs=paragraphs,
			buildResult=buildInfo["result"],
			docHandle=buildInfo["docHandle"],
			ID=buildInfo["ID"],
			buildDuration=buildInfo["duration"],
			lifecycleOpsDuringBuild=lifecycleStats["ops"],
			maxLifecycleLatency=lifecycleStats["maxLatency"],
			readsDuringBuild=readStats["ops"],
			maxReadLatency=readStats["maxLatency"],
			destroyDuration=destroyDuration,
			readsDuringDestroy=destroyReadStats["ops"],
			maxDestroyReadLatency=destroyReadStats["maxLatency"],
			destroyedEmpty=destroyedEmpty,
		)
		""",
		timeout=120,
	)
	assert result["errors"] == []
	assert result["buildResult"] == 1
	assert (result["docHandle"], result["ID"]) == (1, 1)
	assert result["lifecycleOpsDuringBuild"] >= 5
	assert result["readsDuringBuild"] >= 50
	assert result["maxReadLatency"] < result["buildDuration"] * 0.5
	assert result["maxLifecycleLatency"] < result["buildDuration"] * 0.5
	assert result["destroyedEmpty"] is True
	assert result["readsDuringDestroy"] >= 1
	assert result["maxDestroyReadLatency"] < max(result["destroyDuration"] * 0.8, 0.02)


def test_concurrentReadUpdateAndDestroySameBuffer(tmp_path: Path, library: Path):
	runDestroyAndAdoptWorkload(
		tmp_path,
		library,
		destroyRounds=200,
		adoptSwapIterations=0,
		adoptDestroyRounds=0,
	)


def test_adoptAndRegistryEdgeCases(tmp_path: Path, library: Path, vbuf: ModuleType, buffers):
	lib = vbuf.lib()
	first = buffers(document("Alpha."))
	second = buffers(document("Beta."))
	gone = vbuf.create()
	vbuf.build(gone, Stream(document("Gone.")))
	vbuf.destroy(gone)

	# Self-swap, null, invalid, and destroyed handles are refused without deadlock or mutation.
	assert lib.VBufLinux_adopt(first, first, 1, 1) == 0
	assert textOf(vbuf, first) == "Alpha.HeadingLast."
	assert lib.VBufLinux_adopt(first, None, 1, 1) == 0
	assert lib.VBufLinux_adopt(None, second, 1, 1) == 0
	assert lib.VBufLinux_adopt(None, None, 1, 1) == 0
	assert lib.VBufLinux_adopt(first, 0x12345678, 1, 1) == 0
	assert lib.VBufLinux_adopt(0x12345678, second, 1, 1) == 0
	assert lib.VBufLinux_adopt(first, gone, 1, 1) == 0
	assert lib.VBufLinux_adopt(gone, second, 1, 1) == 0

	# Destroy edge cases are safe no-ops.
	lib.VBufLinux_destroy(None)
	lib.VBufLinux_destroy(0)
	lib.VBufLinux_destroy(0x12345678)
	lib.VBufLinux_destroy(gone)

	# Null pointer with non-zero length is rejected cleanly by update and findNodeByAttributes.
	assert lib.VBufLinux_update(first, None, 10) == 0
	assert textOf(vbuf, first) == "Alpha.HeadingLast."
	assert lib.VBufLinux_update(first, None, 0) == 1
	start, end, node = ctypes.c_int(), ctypes.c_int(), ctypes.c_uint64(99)
	assert (
		lib.VBuf_findNodeByAttributes(
			first, -1, 0, None, 5, None, 0, ctypes.byref(start), ctypes.byref(end), ctypes.byref(node)
		)
		== 0
	)
	assert node.value == 0
	node.value = 99
	assert (
		lib.VBuf_findNodeByAttributes(
			first, -1, 0, None, 0, None, 5, ctypes.byref(start), ctypes.byref(end), ctypes.byref(node)
		)
		== 0
	)
	assert node.value == 0
	assert lib.VBuf_findNodeByAttributes(first, -1, 0, None, 0, None, 0, None, None, None) == 0

	# buildReplacement rejects null out-pointers, non-empty/destroyed targets, multi-S, and R batches.
	docHandle, ID = ctypes.c_int(), ctypes.c_int()
	oneReplace = Stream(replace(1, document("Fresh.")))
	empty = vbuf.create()
	assert empty != gone
	try:
		assert (
			lib.VBufLinux_buildReplacement(
				empty, oneReplace.pointer, oneReplace.length, None, ctypes.byref(ID)
			)
			== 0
		)
		assert (
			lib.VBufLinux_buildReplacement(
				empty, oneReplace.pointer, oneReplace.length, ctypes.byref(docHandle), None
			)
			== 0
		)
		assert (
			lib.VBufLinux_buildReplacement(
				first, oneReplace.pointer, oneReplace.length, ctypes.byref(docHandle), ctypes.byref(ID)
			)
			== 0
		)
		assert textOf(vbuf, first) == "Alpha.HeadingLast."
		assert (
			lib.VBufLinux_buildReplacement(
				gone, oneReplace.pointer, oneReplace.length, ctypes.byref(docHandle), ctypes.byref(ID)
			)
			== 0
		)
		multi = Stream(replace(2, control(2, text("A"))) + replace(4, control(4, text("B"))))
		assert (
			lib.VBufLinux_buildReplacement(
				empty, multi.pointer, multi.length, ctypes.byref(docHandle), ctypes.byref(ID)
			)
			== 0
		)
		assert lib.VBuf_getTextLength(empty) == 0
		withReuse = Stream(replace(1, control(1, reuse(2), block=True)))
		assert (
			lib.VBufLinux_buildReplacement(
				empty, withReuse.pointer, withReuse.length, ctypes.byref(docHandle), ctypes.byref(ID)
			)
			== 0
		)
		assert lib.VBuf_getTextLength(empty) == 0
	finally:
		vbuf.destroy(empty)

	# Concurrent opposite-order adopt(A, B) / adopt(B, A) and racing adopt + destroy.
	runDestroyAndAdoptWorkload(
		tmp_path,
		library,
		destroyRounds=0,
		adoptSwapIterations=500,
		adoptDestroyRounds=100,
	)


def test_vbufLibConcurrentFirstLoadInitializesOnce(tmp_path: Path, library: Path):
	done = harness.runChild(
		tmp_path,
		"""
		import ctypes
		import threading
		import time
		from linuxPlatform import vbufLib

		assert vbufLib._lib is None
		origCDLL = ctypes.CDLL
		origBind = vbufLib._bind
		counts = {"cdll": 0, "bind": 0}
		countLock = threading.Lock()

		def slowCDLL(*args, **kwargs):
			with countLock:
				counts["cdll"] += 1
			time.sleep(0.05)
			return origCDLL(*args, **kwargs)

		def slowBind(dll):
			with countLock:
				counts["bind"] += 1
			time.sleep(0.02)
			origBind(dll)

		ctypes.CDLL = slowCDLL
		vbufLib._bind = slowBind

		workers = 16
		barrier = threading.Barrier(workers)
		seen = [None] * workers
		errors = []

		def caller(slot: int) -> None:
			try:
				barrier.wait()
				dll = vbufLib.lib()
				handle = vbufLib.create()
				assert handle
				vbufLib.destroy(handle)
				seen[slot] = {
					"id": id(dll),
					"createRestype": dll.VBufLinux_create.restype is ctypes.c_void_p,
					"createArgtypes": dll.VBufLinux_create.argtypes == (),
					"rangeRestype": dll.VBuf_getTextInRange.restype is ctypes.c_void_p,
				}
			except Exception as exc:
				errors.append(f"{type(exc).__name__}: {exc}")

		threads = [threading.Thread(target=caller, args=(i,)) for i in range(workers)]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join()

		result = {
			"cdllCalls": counts["cdll"],
			"bindCalls": counts["bind"],
			"uniqueIds": len({entry["id"] for entry in seen if entry is not None}),
			"allBound": all(
				entry is not None
				and entry["createRestype"]
				and entry["createArgtypes"]
				and entry["rangeRestype"]
				for entry in seen
			),
			"errors": errors,
		}
		""",
		env={"LINDA_VBUF_LIB": str(library)},
	)
	done.assertClean()
	assert done.value == {
		"cdllCalls": 1,
		"bindCalls": 1,
		"uniqueIds": 1,
		"allBound": True,
		"errors": [],
	}


def test_vbufLibFailedFirstLoadIsRetryable(tmp_path: Path, library: Path):
	done = harness.runChild(
		tmp_path,
		f"""
		import os
		from linuxPlatform import vbufLib

		failed = False
		try:
			vbufLib.lib()
		except FileNotFoundError:
			failed = True
		libAfterFailure = vbufLib._lib
		lockHeld = vbufLib._loadLock.locked()

		os.environ["LINDA_VBUF_LIB"] = {str(library)!r}
		dll = vbufLib.lib()
		handle = vbufLib.create()
		length = dll.VBuf_getTextLength(handle)
		vbufLib.destroy(handle)
		result = {{
			"failed": failed,
			"libAfterFailure": libAfterFailure is None,
			"lockHeld": lockHeld,
			"loaded": dll is vbufLib._lib and bool(handle) and length == 0,
		}}
		""",
		env={"LINDA_VBUF_LIB": None},
	)
	done.assertClean()
	assert done.value == {
		"failed": True,
		"libAfterFailure": True,
		"lockHeld": False,
		"loaded": True,
	}


def test_vbufUpdatesTerminateLifecycleAndBoundedJoin(tmp_path: Path, library: Path):
	doc = document()
	fullReplace = replace(1, document("Replaced."))
	done = harness.runChild(
		tmp_path,
		f"""
		import ctypes
		import queue
		import threading
		import time
		import queueHandler
		from linuxPlatform import vbufEngine, vbufLib, vbufUpdates

		class FakeStream:
			def __init__(self, value: str, replacement=None):
				data = value.encode("utf-16-le", "surrogatepass")
				self.array = (ctypes.c_uint16 * (len(data) // 2)).from_buffer_copy(data)
				self.pointer = ctypes.addressof(self.array)
				self.length = len(data) // 2
				self.replacement = replacement
				self.freedCount = 0

			def free(self):
				self.freedCount += 1

		class Batch:
			def __init__(self, stream, busName, docPath, events, info=None):
				self.stream = stream
				self.busName = busName
				self.docPath = docPath
				self.events = events
				self.info = info or {{}}

		class FakeBuffer:
			def __init__(self, busName: str, docPath: str):
				self.busName = busName
				self.docPath = docPath
				self.VBufHandle = ctypes.c_void_p(vbufLib.create())
				vbufLib.build(self.VBufHandle.value, FakeStream({doc!r}))
				self.touched = False
				self.events = []

			def applyUpdate(self, stream):
				self.touched = True
				return vbufLib.update(self.VBufHandle.value, stream)

			def onEngineEvents(self, events, info):
				self.touched = True
				self.events.append(list(events))

		# 1. Never-started & double-terminate: zero dlopen, clean no-op.
		vbufUpdates.terminate()
		vbufUpdates.terminate()
		neverStarted = {{
			"vbufLibLoaded": vbufLib._lib is not None,
			"vbufEngineLoaded": vbufEngine._lib is not None,
			"thread": vbufUpdates._thread is not None,
		}}

		# 2. Drain _held, _ready, _spent and clear _buffers; second terminate is idempotent.
		shutdownCalls = []
		vbufEngine.shutdown = lambda: shutdownCalls.append(True)
		lib = vbufLib.lib()

		def builtHandle():
			h = vbufLib.create()
			vbufLib.build(h, FakeStream({doc!r}))
			assert lib.VBuf_getTextLength(h) > 0
			return h

		heldHandle = builtHandle()
		readyHandle = builtHandle()
		spentHandle = builtHandle()
		heldStream = FakeStream({fullReplace!r}, replacement=(heldHandle, 1, 1))
		readyStream = FakeStream({fullReplace!r}, replacement=(readyHandle, 1, 1))
		buf0 = FakeBuffer(":1.1", "/doc/0")
		with vbufUpdates._lock:
			vbufUpdates._buffers[(buf0.busName, buf0.docPath)] = buf0
			vbufUpdates._held[(":1.2", "/doc/held")] = [(time.monotonic(), Batch(heldStream, ":1.2", "/doc/held", ("complete",)))]
			vbufUpdates._ready.append(Batch(readyStream, ":1.3", "/doc/ready", ("complete",)))
			vbufUpdates._spent.append(spentHandle)

		vbufUpdates.terminate()
		vbufUpdates.terminate()
		drained = {{
			"freed": [heldStream.freedCount, readyStream.freedCount],
			"handlesDead": [
				lib.VBuf_getTextLength(heldHandle) == 0,
				lib.VBuf_getTextLength(readyHandle) == 0,
				lib.VBuf_getTextLength(spentHandle) == 0,
			],
			"empty": (
				not vbufUpdates._buffers
				and not vbufUpdates._held
				and not vbufUpdates._ready
				and not vbufUpdates._spent
			),
		}}

		# 3. Stale post-terminate _applyToBuffer does not touch buffer and destroys replacement immediately.
		staleHandle = builtHandle()
		staleStream = FakeStream({fullReplace!r}, replacement=(staleHandle, 1, 1))
		vbufUpdates._applyToBuffer(buf0, Batch(staleStream, buf0.busName, buf0.docPath, ("complete",)))
		staleAfter = {{
			"touched": buf0.touched,
			"freed": staleStream.freedCount,
			"handleDead": lib.VBuf_getTextLength(staleHandle) == 0,
			"spentEmpty": not vbufUpdates._spent,
		}}
		vbufLib.destroy(buf0.VBufHandle.value)

		# 4. Mid-buildReplacement shutdown cancellation: no queueFunction, replacement destroyed immediately.
		origBuildReplacement = vbufLib.buildReplacement
		enteredBuild = threading.Event()
		proceedBuild = threading.Event()
		builtHandles = []

		def pausingBuildReplacement(stream):
			res = origBuildReplacement(stream)
			builtHandles.append(res[0])
			enteredBuild.set()
			proceedBuild.wait(5.0)
			return res

		vbufLib.buildReplacement = pausingBuildReplacement
		midStream = FakeStream({fullReplace!r})
		midBatches = [Batch(midStream, ":1.4", "/doc/mid", ("complete",))]

		def midNext(timeoutMs):
			if midBatches:
				return midBatches.pop(0)
			time.sleep(0.01)
			return None

		vbufEngine.next = midNext
		bufMid = FakeBuffer(":1.4", "/doc/mid")
		vbufUpdates.register(bufMid)
		assert enteredBuild.wait(5.0)
		termThread = threading.Thread(target=lambda: vbufUpdates.terminate(timeout=2.0))
		termThread.start()
		deadline = time.monotonic() + 5.0
		while not vbufUpdates._stop.is_set() and time.monotonic() < deadline:
			time.sleep(0.005)
		proceedBuild.set()
		termThread.join(5.0)
		vbufLib.buildReplacement = origBuildReplacement
		midCancel = {{
			"queueEmpty": queueHandler.eventQueue.qsize() == 0,
			"streamFreed": midStream.freedCount == 1,
			"replacementDead": len(builtHandles) == 1 and lib.VBuf_getTextLength(builtHandles[0]) == 0,
			"stopped": vbufUpdates._thread is None,
		}}
		vbufLib.destroy(bufMid.VBufHandle.value)

		# 5. Bounded join timeout on hung nextBatch + isolated restart generation.
		enteredGen1 = threading.Event()
		unblockGen1 = threading.Event()
		lateStream = FakeStream({fullReplace!r})

		def hungNext(timeoutMs):
			enteredGen1.set()
			unblockGen1.wait(10.0)
			return Batch(lateStream, ":1.5", "/doc/gen2", ("complete",))

		vbufEngine.next = hungNext
		buf1 = FakeBuffer(":1.5", "/doc/gen1")
		vbufUpdates.register(buf1)
		assert enteredGen1.wait(5.0)
		oldThread = vbufUpdates._thread
		t0 = time.monotonic()
		vbufUpdates.terminate(timeout=0.2)
		joinElapsed = time.monotonic() - t0
		oldStillAlive = oldThread.is_alive()
		clearedAfterTimeout = vbufUpdates._thread is None

		gen2Stream = FakeStream({fullReplace!r})
		gen2Batches = [Batch(gen2Stream, ":1.5", "/doc/gen2", ("complete",))]

		def gen2Next(timeoutMs):
			if gen2Batches:
				return gen2Batches.pop(0)
			time.sleep(0.01)
			return None

		vbufEngine.next = gen2Next
		buf2 = FakeBuffer(":1.5", "/doc/gen2")
		vbufUpdates.register(buf2)
		newThread = vbufUpdates._thread
		unblockGen1.set()
		oldThread.join(5.0)

		deadline = time.monotonic() + 10.0
		while not buf2.events and time.monotonic() < deadline:
			try:
				fn, args, kwargs = queueHandler.eventQueue.get(timeout=0.1)
			except queue.Empty:
				continue
			fn(*args, **kwargs)

		vbufUpdates.terminate()
		gen2Text = vbufLib.VBuf_getTextInRange(
			buf2.VBufHandle.value, 0, lib.VBuf_getTextLength(buf2.VBufHandle.value), False
		)
		vbufLib.destroy(buf1.VBufHandle.value)
		vbufLib.destroy(buf2.VBufHandle.value)

		result = {{
			"neverStarted": neverStarted,
			"drained": drained,
			"staleAfter": staleAfter,
			"midCancel": midCancel,
			"boundedJoin": {{
				"elapsedOk": 0.15 <= joinElapsed < 1.0,
				"oldStillAlive": oldStillAlive,
				"clearedAfterTimeout": clearedAfterTimeout,
				"oldExited": not oldThread.is_alive(),
				"lateStreamFreed": lateStream.freedCount == 1,
				"distinctThread": newThread is not None and newThread is not oldThread,
				"gen2Events": buf2.events,
				"gen2Text": gen2Text,
				"finalStopped": vbufUpdates._thread is None,
			}},
		}}
		""",
		env={"LINDA_VBUF_LIB": str(library)},
	)
	done.assertClean()
	assert done.value == {
		"neverStarted": {"vbufLibLoaded": False, "vbufEngineLoaded": False, "thread": False},
		"drained": {"freed": [1, 1], "handlesDead": [True, True, True], "empty": True},
		"staleAfter": {"touched": False, "freed": 1, "handleDead": True, "spentEmpty": True},
		"midCancel": {"queueEmpty": True, "streamFreed": True, "replacementDead": True, "stopped": True},
		"boundedJoin": {
			"elapsedOk": True,
			"oldStillAlive": True,
			"clearedAfterTimeout": True,
			"oldExited": True,
			"lateStreamFreed": True,
			"distinctThread": True,
			"gen2Events": [["complete"]],
			"gen2Text": "Replaced.HeadingLast.",
			"finalStopped": True,
		},
	}


def test_vbufUpdatesFreeSpentIsolationAndUnregisterResilience(tmp_path: Path, library: Path):
	docTop = document("Gen2TopOnly.")
	docComplete = replace(1, document("Gen2Complete."))
	docUpdate1 = replace(2, control(2, text("FirstBadInfo."), block=True))
	docUpdate2 = replace(2, control(2, text("SecondGoodInfo."), block=True))

	# Part 1 (P1): Timed-out Gen 1 finishing _freeSpent() must not steal or destroy Gen 2's _ready batch.
	doneIso = harness.runChild(
		tmp_path,
		f"""
		import ctypes
		import queue
		import threading
		import time
		import queueHandler
		from linuxPlatform import vbufEngine, vbufLib, vbufUpdates

		class FakeStream:
			def __init__(self, value: str, replacement=None):
				data = value.encode("utf-16-le", "surrogatepass")
				self.array = (ctypes.c_uint16 * (len(data) // 2)).from_buffer_copy(data)
				self.pointer = ctypes.addressof(self.array)
				self.length = len(data) // 2
				self.replacement = replacement
				self.freedCount = 0

			def free(self):
				self.freedCount += 1

		class Batch:
			def __init__(self, stream, busName, docPath, events, info=None):
				self.stream = stream
				self.busName = busName
				self.docPath = docPath
				self.events = events
				self.info = info if info is not None else {{}}

		class FakeBuffer:
			def __init__(self, busName: str, docPath: str, doc: str):
				self.busName = busName
				self.docPath = docPath
				self.VBufHandle = ctypes.c_void_p(vbufLib.create())
				vbufLib.build(self.VBufHandle.value, FakeStream(doc))
				self.events = []

			def applyUpdate(self, stream):
				return vbufLib.update(self.VBufHandle.value, stream)

			def onEngineEvents(self, events, info):
				self.events.append(list(events))

		lib = vbufLib.lib()

		def builtHandle():
			h = vbufLib.create()
			vbufLib.build(h, FakeStream({docTop!r}))
			assert lib.VBuf_getTextLength(h) > 0
			return h

		gen1SpentHandle = builtHandle()
		gen2PauseHandle = builtHandle()
		gen1InFreeSpent = threading.Event()
		unblockGen1FreeSpent = threading.Event()
		gen2InFreeSpent = threading.Event()
		unblockGen2FreeSpent = threading.Event()
		origDestroy = vbufLib.destroy

		def hookedDestroy(handle):
			if handle == gen1SpentHandle:
				gen1InFreeSpent.set()
				unblockGen1FreeSpent.wait(5.0)
			elif handle == gen2PauseHandle:
				gen2InFreeSpent.set()
				unblockGen2FreeSpent.wait(5.0)
			origDestroy(handle)

		vbufLib.destroy = hookedDestroy
		vbufEngine.shutdown = lambda: None
		vbufEngine.next = lambda timeoutMs: (time.sleep(0.01), None)[1]

		with vbufUpdates._lock:
			vbufUpdates._spent.append(gen1SpentHandle)
		buf1 = FakeBuffer(":1.20", "/doc/gen1", {docTop!r})
		vbufUpdates.register(buf1)
		assert gen1InFreeSpent.wait(5.0)
		gen1Thread = vbufUpdates._thread
		vbufUpdates.terminate(timeout=0.05)
		gen1StillAliveAtTimeout = gen1Thread.is_alive()
		clearedAfterTimeout = vbufUpdates._thread is None

		# Start Gen 2 while Gen 1 is still paused inside _freeSpent(); Gen 2 pauses before _ready
		# so Gen 1 is guaranteed to reach `with _lock:` while Gen 2's promoted batch sits in _ready.
		buf2 = FakeBuffer(":1.20", "/doc/gen2", {docTop!r})
		gen2Stream = FakeStream({docComplete!r})
		with vbufUpdates._lock:
			vbufUpdates._held[(buf2.busName, buf2.docPath)] = [
				(time.monotonic(), Batch(gen2Stream, buf2.busName, buf2.docPath, ("complete",), {{"gen": 2}}))
			]
			vbufUpdates._spent.append(gen2PauseHandle)
		vbufUpdates.register(buf2)
		assert gen2InFreeSpent.wait(5.0)
		readyBeforeGen1Exit = len(vbufUpdates._ready)

		unblockGen1FreeSpent.set()
		gen1Thread.join(5.0)
		gen1Exited = not gen1Thread.is_alive()
		readyAfterGen1Exit = len(vbufUpdates._ready)
		gen2FreedAfterGen1Exit = gen2Stream.freedCount

		unblockGen2FreeSpent.set()
		deadline = time.monotonic() + 10.0
		while not buf2.events and time.monotonic() < deadline:
			try:
				fn, args, kwargs = queueHandler.eventQueue.get(timeout=0.1)
			except queue.Empty:
				continue
			fn(*args, **kwargs)

		vbufUpdates.terminate()
		vbufLib.destroy = origDestroy
		gen2Text = vbufLib.VBuf_getTextInRange(
			buf2.VBufHandle.value, 0, lib.VBuf_getTextLength(buf2.VBufHandle.value), False
		)
		vbufLib.destroy(buf1.VBufHandle.value)
		vbufLib.destroy(buf2.VBufHandle.value)

		result = {{
			"gen1StillAliveAtTimeout": gen1StillAliveAtTimeout,
			"clearedAfterTimeout": clearedAfterTimeout,
			"readyBeforeGen1Exit": readyBeforeGen1Exit,
			"gen1Exited": gen1Exited,
			"readyAfterGen1Exit": readyAfterGen1Exit,
			"gen2FreedAfterGen1Exit": gen2FreedAfterGen1Exit,
			"gen2Text": gen2Text,
			"gen2Events": buf2.events,
			"gen2StreamFreed": gen2Stream.freedCount,
			"spentHandlesDead": [
				lib.VBuf_getTextLength(gen1SpentHandle) == 0,
				lib.VBuf_getTextLength(gen2PauseHandle) == 0,
			],
		}}
		""",
		env={"LINDA_VBUF_LIB": str(library)},
	)
	doneIso.assertClean()
	assert doneIso.value == {
		"gen1StillAliveAtTimeout": True,
		"clearedAfterTimeout": True,
		"readyBeforeGen1Exit": 1,
		"gen1Exited": True,
		"readyAfterGen1Exit": 1,
		"gen2FreedAfterGen1Exit": 0,
		"gen2Text": "Gen2Complete.HeadingLast.",
		"gen2Events": [["complete"]],
		"gen2StreamFreed": 1,
		"spentHandlesDead": [True, True],
	}

	# Part 2 (P2 & P3): unregister() continues freeing all held batches when one stream.free() raises,
	# and malformed batch.info in logTransport does not kill _run() or leak streams.
	doneRes = harness.runChild(
		tmp_path,
		f"""
		import ctypes
		import queue
		import time
		import queueHandler
		from linuxPlatform import vbufEngine, vbufLib, vbufUpdates

		class FakeStream:
			def __init__(self, value: str, replacement=None, failFree: bool = False):
				data = value.encode("utf-16-le", "surrogatepass")
				self.array = (ctypes.c_uint16 * (len(data) // 2)).from_buffer_copy(data)
				self.pointer = ctypes.addressof(self.array)
				self.length = len(data) // 2
				self.replacement = replacement
				self.failFree = failFree
				self.freedCount = 0

			def free(self):
				self.freedCount += 1
				if self.failFree:
					raise RuntimeError("injected stream.free() failure")

		class Batch:
			def __init__(self, stream, busName, docPath, events, info):
				self.stream = stream
				self.busName = busName
				self.docPath = docPath
				self.events = events
				self.info = info

		class FakeBuffer:
			def __init__(self, busName: str, docPath: str):
				self.busName = busName
				self.docPath = docPath
				self.VBufHandle = ctypes.c_void_p(vbufLib.create())
				vbufLib.build(self.VBufHandle.value, FakeStream({docTop!r}))
				self.events = []

			def onEngineEvents(self, events, info):
				self.events.append(list(events))

		lib = vbufLib.lib()

		def builtHandle():
			h = vbufLib.create()
			vbufLib.build(h, FakeStream({docTop!r}))
			assert lib.VBuf_getTextLength(h) > 0
			return h

		# P2: Two held batches; first raises in stream.free().
		bufU = FakeBuffer(":1.21", "/doc/unreg")
		h1 = builtHandle()
		h2 = builtHandle()
		s1 = FakeStream({docComplete!r}, replacement=(h1, 1, 1), failFree=True)
		s2 = FakeStream({docComplete!r}, replacement=(h2, 1, 1), failFree=False)
		keyU = (bufU.busName, bufU.docPath)
		with vbufUpdates._lock:
			vbufUpdates._buffers[keyU] = bufU
			vbufUpdates._held[keyU] = [
				(time.monotonic(), Batch(s1, bufU.busName, bufU.docPath, ("complete",), {{}})),
				(time.monotonic(), Batch(s2, bufU.busName, bufU.docPath, ("loadComplete",), {{}})),
			]
		vbufUpdates.unregister(bufU)
		p2 = {{
			"keyCleared": keyU not in vbufUpdates._buffers and keyU not in vbufUpdates._held,
			"s1Freed": s1.freedCount,
			"s2Freed": s2.freedCount,
			"h1Dead": lib.VBuf_getTextLength(h1) == 0,
			"h2Dead": lib.VBuf_getTextLength(h2) == 0,
		}}
		vbufLib.destroy(bufU.VBufHandle.value)

		# P3: Malformed batch.info causes logTransport to raise, yet worker stays alive and applies both.
		buf3 = FakeBuffer(":1.22", "/doc/info")
		stBad = FakeStream({docUpdate1!r})
		stGood = FakeStream({docUpdate2!r})
		batches = [
			Batch(stBad, buf3.busName, buf3.docPath, ("changed",), "malformed-info"),
			Batch(stGood, buf3.busName, buf3.docPath, ("changed",), {{}}),
		]

		def nextForP3(timeoutMs):
			if batches:
				return batches.pop(0)
			time.sleep(0.01)
			return None

		vbufEngine.next = nextForP3
		vbufEngine.shutdown = lambda: None
		vbufUpdates.register(buf3)
		deadline = time.monotonic() + 10.0
		while len(buf3.events) < 2 and time.monotonic() < deadline:
			try:
				fn, args, kwargs = queueHandler.eventQueue.get(timeout=0.1)
			except queue.Empty:
				continue
			fn(*args, **kwargs)
		workerAliveAfterBadInfo = vbufUpdates._thread is not None and vbufUpdates._thread.is_alive()
		vbufUpdates.terminate()
		p3Text = vbufLib.VBuf_getTextInRange(
			buf3.VBufHandle.value, 0, lib.VBuf_getTextLength(buf3.VBufHandle.value), False
		)
		vbufLib.destroy(buf3.VBufHandle.value)

		result = {{
			"p2": p2,
			"p3": {{
				"workerAlive": workerAliveAfterBadInfo,
				"events": buf3.events,
				"freed": [stBad.freedCount, stGood.freedCount],
				"text": p3Text,
			}},
		}}
		""",
		env={"LINDA_VBUF_LIB": str(library)},
	)
	doneRes.assertClean(ignoring=("logErrors",))
	assert doneRes.value == {
		"p2": {"keyCleared": True, "s1Freed": 1, "s2Freed": 1, "h1Dead": True, "h2Dead": True},
		"p3": {
			"workerAlive": True,
			"events": [["changed"], ["changed"]],
			"freed": [1, 1],
			"text": "SecondGoodInfo.HeadingLast.",
		},
	}
	assert len(doneRes.logErrors) == 2, doneRes.logErrors
	assert any("Could not free a held update stream" in entry for entry in doneRes.logErrors), (
		doneRes.logErrors
	)
	assert any("Could not log engine transport info" in entry for entry in doneRes.logErrors), (
		doneRes.logErrors
	)


def test_coreMainShutdownTerminatesVbufUpdates(tmp_path: Path, library: Path, launches):
	bootIni = (harness.HERE / "fixtures" / "bootConfig" / "nvda.ini").read_text(encoding="utf-8")
	bootIni = bootIni.replace("[general]\n", "[general]\n\tshowWelcomeDialogAtStartup = False\n", 1)

	def makeHooks(name: str, pluginSource: str) -> tuple[Path, Path, Path]:
		hooks = tmp_path / f"{name}Hooks"
		(hooks / "globalPlugins").mkdir(parents=True)
		(hooks / "synthDrivers").symlink_to(harness.HERE / "synthDrivers")
		(hooks / "globalPlugins" / "vbufShutdownProbe.py").write_text(
			textwrap.dedent(pluginSource), encoding="utf-8"
		)
		configDir = tmp_path / f"{name}Config"
		configDir.mkdir()
		(configDir / "nvda.ini").write_text(bootIni, encoding="utf-8")
		launchDir = tmp_path / "launches" / name
		launchDir.mkdir(parents=True, exist_ok=True)
		return hooks, configDir, launchDir / "nvda.log"

	# Sub-case A: Active vbufUpdates worker is terminated explicitly during core.main() shutdown.
	activeHooks, activeConfig, activeLog = makeHooks(
		"active",
		"""
		import threading
		import core
		import globalPluginHandler
		from logHandler import log
		from linuxPlatform import vbufEngine, vbufUpdates

		class GlobalPlugin(globalPluginHandler.GlobalPlugin):
			def __init__(self):
				super().__init__()
				core.postNvdaStartup.register(self._onStart)

			def _onStart(self):
				stop = threading.Event()
				shutdowns = []

				def fakeNext(timeoutMs):
					stop.wait(0.05)
					return None

				def fakeShutdown():
					shutdowns.append(True)
					stop.set()

				class FakeBuffer:
					busName = ":1.99"
					docPath = "/org/a11y/atspi/accessible/99"
					VBufHandle = None

				vbufEngine.next = fakeNext
				vbufEngine.shutdown = fakeShutdown
				vbufUpdates.register(FakeBuffer())
				worker = vbufUpdates._thread
				log.info(f"vbufShutdownProbe: started alive={worker is not None and worker.is_alive()}")

				origTerminate = vbufUpdates.terminate
				calls = [0]

				def wrappedTerminate(*args, **kwargs):
					origTerminate(*args, **kwargs)
					calls[0] += 1
					if calls[0] == 1:
						log.info(
							f"vbufShutdownProbe: terminate done "
							f"threadAlive={worker is not None and worker.is_alive()} "
							f"shutdowns={len(shutdowns)}"
						)

				vbufUpdates.terminate = wrappedTerminate
				core.triggerNVDAExit()
		""",
	)
	active = launches(
		"active",
		"-c",
		str(activeConfig),
		"-f",
		str(activeLog),
		"--debug-logging",
		env={"LINDA_TEST_HOOKS_DIR": str(activeHooks), "LINDA_VBUF_LIB": str(library)},
	)
	assert active.waitForExit(30) == 0, active.describe()
	active.assertClean(logNames=("nvda.log",))
	activeText = active.text("nvda.log")
	assert "vbufShutdownProbe: started alive=True" in activeText
	markers = (
		"Terminating treeInterceptorHandler",
		"Terminating linuxPlatform.vbufUpdates",
		"vbufShutdownProbe: terminate done threadAlive=False shutdowns=1",
		"Terminating Linux accessibility support",
		"core done",
	)
	positions = [activeText.find(m) for m in markers]
	assert all(pos >= 0 for pos in positions), (
		f"missing markers: {list(zip(markers, positions))}\n{activeText[-4000:]}"
	)
	assert positions == sorted(positions), f"wrong shutdown order: {list(zip(markers, positions))}"

	# Sub-case B: Idle session (no browse mode) terminates cleanly without dlopen'ing either .so.
	idleHooks, idleConfig, idleLog = makeHooks(
		"idle",
		"""
		import core
		import globalPluginHandler
		from logHandler import log
		from linuxPlatform import vbufEngine, vbufLib, vbufUpdates

		class GlobalPlugin(globalPluginHandler.GlobalPlugin):
			def __init__(self):
				super().__init__()
				core.postNvdaStartup.register(self._onStart)

			def _onStart(self):
				origTerminate = vbufUpdates.terminate
				calls = [0]

				def wrappedTerminate(*args, **kwargs):
					origTerminate(*args, **kwargs)
					calls[0] += 1
					if calls[0] == 1:
						log.info(
							f"vbufShutdownProbe: idle terminate done "
							f"vbufLibLoaded={vbufLib._lib is not None} "
							f"vbufEngineLoaded={vbufEngine._lib is not None} "
							f"thread={vbufUpdates._thread is not None}"
						)

				vbufUpdates.terminate = wrappedTerminate
				core.triggerNVDAExit()
		""",
	)
	idle = launches(
		"idle",
		"-c",
		str(idleConfig),
		"-f",
		str(idleLog),
		"--debug-logging",
		env={"LINDA_TEST_HOOKS_DIR": str(idleHooks), "LINDA_VBUF_LIB": str(library)},
	)
	assert idle.waitForExit(30) == 0, idle.describe()
	idle.assertClean(logNames=("nvda.log",))
	idleText = idle.text("nvda.log")
	idleMarkers = (
		"Terminating treeInterceptorHandler",
		"Terminating linuxPlatform.vbufUpdates",
		"vbufShutdownProbe: idle terminate done vbufLibLoaded=False vbufEngineLoaded=False thread=False",
		"Terminating Linux accessibility support",
		"core done",
	)
	idlePositions = [idleText.find(m) for m in idleMarkers]
	assert all(pos >= 0 for pos in idlePositions), (
		f"missing idle markers: {list(zip(idleMarkers, idlePositions))}\n{idleText[-4000:]}"
	)
	assert idlePositions == sorted(idlePositions), (
		f"wrong idle order: {list(zip(idleMarkers, idlePositions))}"
	)
	dlopens = [entry for entry in idle.result().reached if entry.startswith("ctypes.dlopen ")]
	assert not any("libnvdaVbuf" in entry or "libbre_vbuf" in entry for entry in dlopens), dlopens


def test_unappliedUpdateRequestsRateLimitedResync(tmp_path: Path, library: Path):
	"""When an incremental update fails to apply cleanly, vbufUpdates requests a rate-limited resync
	from the engine, builds resync replacement streams off the main thread, and never loops if a
	resync batch itself returns False."""
	doc = control(1, control(2, text("Hello world.")))
	resyncStream = replace(1, control(1, control(2, text("Resynced."))))
	res = harness.runChild(
		tmp_path,
		f"""
		import ctypes
		import queue
		import time
		import queueHandler
		from linuxPlatform import vbufEngine, vbufLib, vbufUpdates

		class FakeStream:
			replacement = None
			def __init__(self, value):
				data = value.encode("utf-16-le", "surrogatepass")
				self.length = len(data) // 2
				self._array = (ctypes.c_uint16 * max(self.length, 1)).from_buffer_copy(data or b"\\0\\0")
				self.pointer = ctypes.addressof(self._array)
				self.freed = 0
			def free(self):
				self.freed += 1

		class FakeBuffer:
			def __init__(self, applyResult):
				self.busName = ":1.55"
				self.docPath = "/org/a11y/atspi/accessible/55"
				self.VBufHandle = ctypes.c_void_p(vbufLib.create())
				vbufLib.build(self.VBufHandle.value, FakeStream({doc!r}))
				self.applyResult = applyResult
				self.events = []
			def applyUpdate(self, stream):
				return self.applyResult
			def onEngineEvents(self, events, info):
				self.events.append(list(events))

		resyncCalls = []
		vbufEngine.resync = lambda bus, docPath: resyncCalls.append((bus, docPath))
		buf = FakeBuffer(applyResult=False)
		key = (buf.busName, buf.docPath)
		vbufUpdates._buffers[key] = buf
		try:
			# 1. Incremental batch returns False -> triggers resync once; immediate repeat is rate-limited.
			s1 = FakeStream({resyncStream!r})
			s2 = FakeStream({resyncStream!r})
			b1 = vbufEngine.Batch(s1, buf.busName, buf.docPath, (), {{}})
			b2 = vbufEngine.Batch(s2, buf.busName, buf.docPath, (), {{}})
			vbufUpdates._applyToBuffer(buf, b1)
			vbufUpdates._applyToBuffer(buf, b2)
			firstCount = len(resyncCalls)

			# 2. A batch already carrying "resync" never triggers another resync even if applyUpdate is False.
			vbufUpdates._lastResync.clear()
			s3 = FakeStream({resyncStream!r})
			b3 = vbufEngine.Batch(s3, buf.busName, buf.docPath, ("resync",), {{}})
			vbufUpdates._applyToBuffer(buf, b3)
			afterResyncBatchCount = len(resyncCalls)

			# 3. _apply builds a replacement storage off the main thread for "resync" batches.
			s4 = FakeStream({resyncStream!r})
			b4 = vbufEngine.Batch(s4, buf.busName, buf.docPath, ("resync",), {{}})
			vbufUpdates._apply(b4)
			fn, args, kwargs = queueHandler.eventQueue.get(timeout=2.0)
			hadReplacement = b4.stream.replacement is not None
			fn(*args, **kwargs)
		finally:
			vbufUpdates._buffers.pop(key, None)
			vbufUpdates._lastResync.pop(key, None)
			vbufLib.destroy(buf.VBufHandle.value)

		result = {{
			"firstCount": firstCount,
			"afterResyncBatchCount": afterResyncBatchCount,
			"resyncCalls": resyncCalls,
			"hadReplacement": hadReplacement,
			"freed": [s1.freed, s2.freed, s3.freed, s4.freed],
			"events": buf.events,
		}}
		""",
		env={"LINDA_VBUF_LIB": str(library)},
	)
	res.assertClean()
	assert res.value == {
		"firstCount": 1,
		"afterResyncBatchCount": 1,
		"resyncCalls": [[":1.55", "/org/a11y/atspi/accessible/55"]],
		"hadReplacement": True,
		"freed": [1, 1, 1, 1],
		"events": [[], [], ["resync"], ["resync"]],
	}


def test_droppedPreRegisterBatchTriggersResyncAndHeldBatchesApplyInOrder(tmp_path: Path, library: Path):
	"""An incremental stream dropped before register() triggers resync once the buffer registers,
	and held batches promoted to _ready always apply strictly before newer incoming batches."""
	doc = control(1, control(2, text("Initial.")))
	heldFull = replace(1, control(1, control(2, text("First."))))
	newerInc = replace(2, control(2, text("Second.")))
	res = harness.runChild(
		tmp_path,
		f"""
		import ctypes
		import queueHandler
		from linuxPlatform import vbufEngine, vbufLib, vbufUpdates

		class FakeStream:
			replacement = None
			def __init__(self, value):
				data = value.encode("utf-16-le", "surrogatepass")
				self.length = len(data) // 2
				self._array = (ctypes.c_uint16 * max(self.length, 1)).from_buffer_copy(data or b"\\0\\0")
				self.pointer = ctypes.addressof(self._array)
				self.freed = 0
			def free(self):
				self.freed += 1

		class FakeBuffer:
			def __init__(self, docPath):
				self.busName = ":1.66"
				self.docPath = docPath
				self.VBufHandle = ctypes.c_void_p(vbufLib.create())
				vbufLib.build(self.VBufHandle.value, FakeStream({doc!r}))
				self.events = []
			def onEngineEvents(self, events, info):
				self.events.append(list(events))

		resyncCalls = []
		vbufEngine.resync = lambda bus, docPath: resyncCalls.append((bus, docPath))
		# Prevent background _run thread from racing with direct _apply() calls in this unit test.
		vbufUpdates._engineNext = lambda: None

		# Case 1: incremental batch arrives before register() -> dropped -> register() triggers resync.
		buf1 = FakeBuffer("/org/a11y/atspi/accessible/661")
		preStream = FakeStream({newerInc!r})
		vbufUpdates._apply(vbufEngine.Batch(preStream, buf1.busName, buf1.docPath, (), {{}}))
		vbufUpdates.register(buf1)
		case1Resync = list(resyncCalls)
		vbufUpdates.unregister(buf1)
		vbufLib.destroy(buf1.VBufHandle.value)

		# Case 2: held "complete" batch promoted by register() must apply BEFORE a newer batch that
		# enters _apply() directly (simulating register() racing with nextBatch()).
		resyncCalls.clear()
		buf2 = FakeBuffer("/org/a11y/atspi/accessible/662")
		heldStream = FakeStream({heldFull!r})
		newerStream = FakeStream({newerInc!r})
		vbufUpdates._apply(vbufEngine.Batch(heldStream, buf2.busName, buf2.docPath, ("complete",), {{}}))
		vbufUpdates.register(buf2)
		vbufUpdates._apply(vbufEngine.Batch(newerStream, buf2.busName, buf2.docPath, (), {{}}))
		while not queueHandler.eventQueue.empty():
			fn, args, kwargs = queueHandler.eventQueue.get_nowait()
			fn(*args, **kwargs)
		lib = vbufLib.lib()
		finalText = vbufLib.VBuf_getTextInRange(
			buf2.VBufHandle.value, 0, lib.VBuf_getTextLength(buf2.VBufHandle.value), False
		)
		vbufUpdates.unregister(buf2)
		vbufLib.destroy(buf2.VBufHandle.value)

		case2Resync = list(resyncCalls)

		# Case 3: the held "complete" came first and an incremental batch after it was dropped: the
		# replacement is older than what was lost, so register() still asks for a resync.
		resyncCalls.clear()
		buf3 = FakeBuffer("/org/a11y/atspi/accessible/663")
		vbufUpdates._apply(vbufEngine.Batch(FakeStream({heldFull!r}), buf3.busName, buf3.docPath, ("complete",), {{}}))
		vbufUpdates._apply(vbufEngine.Batch(FakeStream({newerInc!r}), buf3.busName, buf3.docPath, (), {{}}))
		vbufUpdates.register(buf3)
		case3Resync = list(resyncCalls)
		vbufUpdates.unregister(buf3)
		while not queueHandler.eventQueue.empty():
			fn, args, kwargs = queueHandler.eventQueue.get_nowait()
		vbufLib.destroy(buf3.VBufHandle.value)

		result = {{
			"preFreed": preStream.freed,
			"case1Resync": case1Resync,
			"case2Resync": case2Resync,
			"case2Events": buf2.events,
			"case2Text": finalText,
			"case3Resync": case3Resync,
		}}
		""",
		env={"LINDA_VBUF_LIB": str(library)},
	)
	res.assertClean()
	assert res.value == {
		"preFreed": 1,
		"case1Resync": [[":1.66", "/org/a11y/atspi/accessible/661"]],
		"case2Resync": [],
		"case2Events": [["complete"], []],
		"case2Text": "Second.",
		"case3Resync": [[":1.66", "/org/a11y/atspi/accessible/663"]],
	}


def test_activateDeadAtSpiObjectResyncsAndRetriesWithoutClickingDesktop(tmp_path: Path):
	"""Activating a dead AT-SPI object in browse mode distinguishes NodeGone from AppHung, never
	climbs onto the Desktop object or reports 'cannot click here', requests a resync, and retries
	once when the resync delivers the live replacement object."""
	res = harness.runChild(
		tmp_path,
		"""
		import types
		import api
		import browseMode
		from linuxPlatform import pointer, vbufEngine
		from linuxPlatform.atspi.client import AppHung, Node, NodeGone
		from virtualBuffers.atspi import AtSpiBuffer

		cannotClickCalls = []
		browseMode._sayCannotClick = lambda: cannotClickCalls.append(True)
		pointer.isAvailable = lambda: False

		resyncCalls = []
		reconcileCalls = []
		vbufEngine.resync = lambda bus, doc: resyncCalls.append((bus, doc))
		vbufEngine.reconcile = lambda bus, doc: reconcileCalls.append((bus, doc))

		desktop = types.SimpleNamespace(
			name="Desktop",
			hasIrrelevantLocation=False,
			location=types.SimpleNamespace(width=1920, height=1080, center=(960, 540)),
			parent=None,
			doAction=lambda: (_ for _ in ()).throw(NotImplementedError()),
		)
		api.getDesktopObject = lambda: desktop

		rootObj = types.SimpleNamespace(node=Node(":1.77", "/doc", None), parent=desktop)

		def makeBuf():
			buf = AtSpiBuffer.__new__(AtSpiBuffer)
			buf.busName = ":1.77"
			buf.docPath = "/doc"
			buf.rootNVDAObject = rootObj
			buf._terminated = False
			buf._gone = False
			buf._tables = {}
			buf._loadHold = None
			buf._unplacedFocus = None
			buf._pendingActivateRetry = None
			buf.VBufHandle = 1
			buf._handleUpdate = lambda: None
			buf._adoptFocus = lambda: None
			return buf

		def raiseCause(cause):
			def _do():
				raise NotImplementedError from cause
			return _do

		# 1. Dead node (NodeGone) whose parent falls back to desktop -> resyncs, retries once on resync.
		buf = makeBuf()
		deadObj = types.SimpleNamespace(
			node=Node(":1.77", "/dead", None),
			parent=desktop,
			hasIrrelevantLocation=True,
			doAction=raiseCause(NodeGone("UnknownObject")),
		)
		activatedLive = []
		liveObj = types.SimpleNamespace(
			node=Node(":1.77", "/live", None),
			parent=rootObj,
			hasIrrelevantLocation=False,
			doAction=lambda: activatedLive.append("live"),
		)
		buf._current = liveObj
		type(buf).currentNVDAObject = property(lambda self: self._current)
		buf._activateNVDAObject(deadObj)
		afterFirstTry = (list(cannotClickCalls), list(resyncCalls), list(activatedLive))
		buf.onEngineEvents(("resync",), {})
		afterResync = (list(cannotClickCalls), list(activatedLive), list(reconcileCalls))

		# 2. Hung app (AppHung) -> stops quietly, no resync, no cannot-click.
		resyncCalls.clear()
		cannotClickCalls.clear()
		hungObj = types.SimpleNamespace(
			node=Node(":1.77", "/hung", None),
			parent=desktop,
			hasIrrelevantLocation=True,
			doAction=raiseCause(AppHung(":1.77")),
		)
		buf._activateNVDAObject(hungObj)
		afterHung = (list(cannotClickCalls), list(resyncCalls))

		# 3. Detached live node whose parent is desktop -> never inspects desktop.location (cannotClick=1
		#    only from reaching end of walk on Wayland, never clicking desktop on X11).
		pointer.isAvailable = lambda: True
		clickedDesktop = []
		import mouseHandler
		mouseHandler.doPrimaryClick = lambda: clickedDesktop.append(True)
		detachedObj = types.SimpleNamespace(
			node=Node(":1.77", "/detached", None),
			parent=desktop,
			hasIrrelevantLocation=True,
			doAction=lambda: (_ for _ in ()).throw(NotImplementedError()),
		)
		buf._activateNVDAObject(detachedObj)

		result = {
			"afterFirstTry": afterFirstTry,
			"afterResync": afterResync,
			"afterHung": afterHung,
			"clickedDesktop": clickedDesktop,
		}
		""",
	)
	res.assertClean()
	assert res.value == {
		"afterFirstTry": [[], [[":1.77", "/doc"]], []],
		"afterResync": [[], ["live"], [[":1.77", "/doc"]]],
		"afterHung": [[], []],
		"clickedDesktop": [],
	}
