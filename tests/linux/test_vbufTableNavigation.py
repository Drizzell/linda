"""Table navigation performance and spanning-cell correctness in VirtualBuffer (issue #113).

Verifies that moving across empty rows and probing past the edge at the bottom of a large table
stays fast (avoiding full-table Python cell scans) while still resolving rowspan and colspan cells.

Run under the rig:

	nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_vbufTableNavigation.py
"""

from pathlib import Path

import harness

SCRIPT = """
import ctypes
import time

import NVDAHelper  # noqa: F401
import documentBase
import languageHandler
import nvwave  # noqa: F401
import speech  # noqa: F401
import textInfos
import virtualBuffers
from controlTypes import Role
from linuxPlatform import vbufLib

languageHandler.setLanguage("en")


def _encodeStr(s: str) -> str:
	return f"{len(s)}:{s}"


class _TestVBufTextInfo(virtualBuffers.VirtualBufferTextInfo):
	def _normalizeControlField(self, attrs):
		attrs = dict(attrs)
		if "role" in attrs:
			attrs["role"] = Role(int(attrs["role"]))
		for key in (
			"table-id",
			"table-rowcount",
			"table-columncount",
			"table-rownumber",
			"table-columnnumber",
			"table-rowsspanned",
			"table-columnsspanned",
		):
			if key in attrs:
				attrs[key] = int(attrs[key])
		return attrs


class _TestVBuf(virtualBuffers.VirtualBuffer):
	TextInfo = _TestVBufTextInfo

	def __init__(self, streamText: str):
		self._lastTableSelection = None
		self._handle = vbufLib.create()
		encoded = streamText.encode("utf-16-le")
		buf = (ctypes.c_uint16 * (len(encoded) // 2)).from_buffer_copy(encoded)
		assert vbufLib.lib().VBufLinux_build(self._handle, buf, len(encoded) // 2)
		self.VBufHandle = ctypes.c_void_p(self._handle)

	def close(self):
		if self._handle:
			vbufLib.destroy(self._handle)
			self._handle = 0
			self.VBufHandle = None

	def getNVDAObjectFromIdentifier(self, docHandle, ID):
		return None

	def getIdentifierFromNVDAObject(self, obj):
		return (0, 0)

	def _get_isAlive(self):
		return True


def buildTableStream(rows: list[list[tuple[int, int, int, int, str]]], nRows: int, nCols: int) -> str:
	parts = [
		f"C1,1,1,4;"
		+ _encodeStr("role")
		+ _encodeStr(str(int(Role.TABLE)))
		+ _encodeStr("table-id")
		+ _encodeStr("1")
		+ _encodeStr("table-rowcount")
		+ _encodeStr(str(nRows))
		+ _encodeStr("table-columncount")
		+ _encodeStr(str(nCols))
	]
	nid = 2
	for rowCells in rows:
		for r, c, rs, cs, label in rowCells:
			attrs = [
				("role", str(int(Role.TABLECELL))),
				("table-id", "1"),
				("table-rownumber", str(r)),
				("table-columnnumber", str(c)),
			]
			if rs > 1:
				attrs.append(("table-rowsspanned", str(rs)))
			if cs > 1:
				attrs.append(("table-columnsspanned", str(cs)))
			attrStream = "".join(_encodeStr(k) + _encodeStr(v) for k, v in attrs)
			parts.append(f"C1,{nid},1,{len(attrs)};{attrStream}")
			parts.append(f"T{_encodeStr(label)}0;")
			parts.append("E")
			nid += 1
	parts.append("E")
	return "".join(parts)


# 1. Large table: 1000 rows (odd rows populated, even rows empty) x 5 columns.
largeRows = []
for r in range(1, 1000, 2):
	largeRows.append([(r, c, 1, 1, f"R{r}C{c}") for c in range(1, 6)])
largeBuf = _TestVBuf(buildTableStream(largeRows, nRows=1000, nCols=5))
try:
	# Position on the bottom-right populated cell: row 999, col 5.
	bottomRight = largeBuf._getTableCellAt(1, None, 999, 5)
	bottomRight.collapse()
	cell = largeBuf._getTableCellCoords(bottomRight)

	# Moving right past the right edge must reject immediately without scanning the table.
	t0 = time.perf_counter()
	rightEdgeRaised = False
	try:
		largeBuf._getNearestTableCell(
			bottomRight, cell, documentBase._Movement.NEXT, documentBase._Axis.COLUMN
		)
	except LookupError:
		rightEdgeRaised = True
	rightEdgeMs = (time.perf_counter() - t0) * 1000

	# Moving up across empty row 998 to row 997 must stay fast (no full-table Python cell scan).
	t0 = time.perf_counter()
	prevRowInfo = largeBuf._getNearestTableCell(
		bottomRight, cell, documentBase._Movement.PREVIOUS, documentBase._Axis.ROW
	)
	prevRowMs = (time.perf_counter() - t0) * 1000
	prevRowCell = largeBuf._getTableCellCoords(prevRowInfo)

	# Edge-of-table recovery calls _getTableCellAt on the current cell itself.
	t0 = time.perf_counter()
	sameCellInfo = largeBuf._getTableCellAt(1, bottomRight, 999, 5)
	sameCellMs = (time.perf_counter() - t0) * 1000
	sameCell = largeBuf._getTableCellCoords(sameCellInfo)
finally:
	largeBuf.close()

# 2. Spanning cells table: rowspan, colspan, and combined rowspan+colspan.
spanRows = [
	[(1, 1, 1, 1, "H1"), (1, 2, 1, 1, "H2"), (1, 3, 1, 1, "H3")],
	[(2, 1, 2, 1, "SpanR"), (2, 2, 1, 2, "SpanC")],
	[(3, 2, 2, 2, "SpanRC")],
	[(4, 1, 1, 1, "BottomLeft")],
]
spanBuf = _TestVBuf(buildTableStream(spanRows, nRows=4, nCols=3))
try:
	# Moving down from (1, 3) lands on (2, 2) via colspan.
	p13 = spanBuf._getTableCellAt(1, None, 1, 3)
	p13.collapse()
	downColSpan = spanBuf._getTableCellCoords(
		spanBuf._getNearestTableCell(
			p13, spanBuf._getTableCellCoords(p13), documentBase._Movement.NEXT, documentBase._Axis.ROW
		)
	)
	# Moving up from (4, 1) lands on (2, 1) via rowspan.
	p41 = spanBuf._getTableCellAt(1, None, 4, 1)
	p41.collapse()
	upRowSpan = spanBuf._getTableCellCoords(
		spanBuf._getNearestTableCell(
			p41, spanBuf._getTableCellCoords(p41), documentBase._Movement.PREVIOUS, documentBase._Axis.ROW
		)
	)
	# Moving right from (4, 1) lands on (3, 2) via rowspan+colspan from earlier row.
	rightRowSpan = spanBuf._getTableCellCoords(
		spanBuf._getNearestTableCell(
			p41, spanBuf._getTableCellCoords(p41), documentBase._Movement.NEXT, documentBase._Axis.COLUMN
		)
	)
	# Moving left from (3, 2) lands on (2, 1) via rowspan from earlier row.
	p32 = spanBuf._getTableCellAt(1, None, 3, 2)
	p32.collapse()
	leftRowSpan = spanBuf._getTableCellCoords(
		spanBuf._getNearestTableCell(
			p32, spanBuf._getTableCellCoords(p32), documentBase._Movement.PREVIOUS, documentBase._Axis.COLUMN
		)
	)
finally:
	spanBuf.close()

result = {
	"rightEdgeRaised": rightEdgeRaised,
	"rightEdgeMs": rightEdgeMs,
	"prevRow": [prevRowCell.row, prevRowCell.col],
	"prevRowMs": prevRowMs,
	"sameCell": [sameCell.row, sameCell.col],
	"sameCellMs": sameCellMs,
	"downColSpan": [downColSpan.row, downColSpan.col],
	"upRowSpan": [upRowSpan.row, upRowSpan.col],
	"rightRowSpan": [rightRowSpan.row, rightRowSpan.col],
	"leftRowSpan": [leftRowSpan.row, leftRowSpan.col],
}
"""


def test_largeTableNavigationPerformanceAndSpans(tmp_path: Path):
	done = harness.runChild(tmp_path, SCRIPT, timeout=30)
	done.assertClean()
	v = done.value
	assert v["rightEdgeRaised"] is True, v
	assert v["prevRow"] == [997, 5], v
	assert v["sameCell"] == [999, 5], v
	# Previously >1500 ms at right edge and >500 ms across an empty row at the bottom of a large table.
	assert v["rightEdgeMs"] < 50.0, f"right-edge lookup took {v['rightEdgeMs']:.1f} ms"
	assert v["prevRowMs"] < 100.0, f"previous-row across empty row took {v['prevRowMs']:.1f} ms"
	assert v["sameCellMs"] < 50.0, f"current-cell lookup took {v['sameCellMs']:.1f} ms"
	assert v["downColSpan"] == [2, 2], v
	assert v["upRowSpan"] == [2, 1], v
	assert v["rightRowSpan"] == [3, 2], v
	assert v["leftRowSpan"] == [2, 1], v
