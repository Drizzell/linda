"""TextInfo implementations for Wine objects (offset-based Edit/RichEdit/IA2 and UIA TextPattern)."""

from __future__ import annotations

import weakref
from typing import Any

import locationHelper
import textInfos
import textUtils
from linuxPlatform.wine import manager
from locationHelper import RectLTWH
from logHandler import log
from textInfos.offsets import OffsetsTextInfo, findEndOfLine, findStartOfLine
from textUtils.segFlag import CharSegFlag, WordSegFlag

PROTECTED_CHARACTER = "*"
PARAGRAPH_FROM_TEXT_LIMIT = 50000


def _releaseUiaRange(sessionId: int, objectId: str, rangeId: int) -> None:
	if rangeId:
		try:
			manager.textInfoOp(sessionId, objectId, "releaseRange", rangeId=rangeId)
		except Exception:  # noqa: BLE001, S110
			pass


class WineOffsetsTextInfo(OffsetsTextInfo):
	"""Offset-based TextInfo (UTF-16LE code units) for Win32 Edit, RichEdit, and IA2 objects."""

	detectFormattingAfterCursorMaybeSlow = True
	charSegFlag = CharSegFlag.NONE
	encoding = textUtils.WCHAR_ENCODING

	@property
	def wordSegFlag(self) -> WordSegFlag | None:
		flag = super().wordSegFlag
		if flag == WordSegFlag.UNISCRIBE:
			return WordSegFlag.ICU
		return flag

	def _caps(self) -> dict[str, Any]:
		caps = self.__dict__.get("capsCache")
		if caps is None:
			caps = manager.textInfoOp(self.obj.sessionId, self.obj.objectId, "getCaps") or {}
			self.capsCache = caps
		return caps

	def _shown(self, text: str) -> str:
		if not text or not self.obj.isProtected:
			return text
		return PROTECTED_CHARACTER * textUtils.WideStringOffsetConverter(text).encodedStringLength

	def _getStoryLength(self) -> int:
		res = manager.textInfoOp(self.obj.sessionId, self.obj.objectId, "getStoryLength")
		if not isinstance(res, dict):
			return 0
		val = res.get("length", 0)
		return max(0, int(val)) if isinstance(val, int) else 0

	def _storyLengthCached(self) -> int:
		length = self.__dict__.get("storyLengthCache")
		if length is None:
			length = self.storyLengthCache = self._getStoryLength()
		return length

	def _getStoryText(self) -> str:
		length = self._storyLengthCached()
		if length <= 0:
			return ""
		return self._getTextRange(0, length)

	def _getTextRange(self, start: int, end: int) -> str:
		if start >= end:
			return ""
		line = self.__dict__.get("lineCache")
		if line and line[0] <= start and end <= line[1]:
			lineStart, _lineEnd, lineText = line
			converter = textUtils.WideStringOffsetConverter(lineText)
			strStart, strEnd = converter.encodedToStrOffsets(start - lineStart, end - lineStart)
			return lineText[strStart:strEnd]
		res = manager.textInfoOp(
			self.obj.sessionId,
			self.obj.objectId,
			"getTextRange",
			start=int(start),
			end=int(end),
		)
		if not isinstance(res, dict):
			return ""
		text = res.get("text")
		if not isinstance(text, str):
			return ""
		return self._shown(text)

	def _getCaretOffset(self) -> int:
		res = manager.textInfoOp(self.obj.sessionId, self.obj.objectId, "getCaret")
		offset = res.get("offset") if isinstance(res, dict) else None
		if not isinstance(offset, int) or offset < 0:
			raise RuntimeError("no caret in this object")
		return offset

	def _setCaretOffset(self, offset: int) -> None:
		manager.textInfoOp(self.obj.sessionId, self.obj.objectId, "setCaret", offset=int(offset))

	def _getSelectionOffsets(self) -> tuple[int, int]:
		res = manager.textInfoOp(self.obj.sessionId, self.obj.objectId, "getSelection")
		if isinstance(res, dict) and isinstance(res.get("start"), int) and isinstance(res.get("end"), int):
			s, e = res["start"], res["end"]
			return (min(s, e), max(s, e))
		caret = self._getCaretOffset()
		return (caret, caret)

	def _setSelectionOffsets(self, start: int, end: int) -> None:
		manager.textInfoOp(
			self.obj.sessionId,
			self.obj.objectId,
			"setSelection",
			start=int(start),
			end=int(end),
		)

	def _getLineOffsets(self, offset: int) -> tuple[int, int]:
		storyLength = self._storyLengthCached()
		if storyLength == 0:
			return (0, 0)
		res = manager.textInfoOp(
			self.obj.sessionId,
			self.obj.objectId,
			"getLineOffsets",
			offset=int(offset),
		)
		if isinstance(res, dict) and isinstance(res.get("start"), int) and isinstance(res.get("end"), int):
			start, end = res["start"], res["end"]
			text = res.get("text")
			if isinstance(text, str):
				self.lineCache = (start, end, self._shown(text))
			if start <= offset < end or (offset == end == storyLength):
				return (start, end)
		return super()._getLineOffsets(offset)

	def _getWordOffsets(self, offset: int) -> tuple[int, int]:
		backend = self._caps().get("backend")
		if backend == "ia2":
			if offset >= self._storyLengthCached():
				return (offset, offset + 1)
			res = manager.textInfoOp(
				self.obj.sessionId,
				self.obj.objectId,
				"getUnitOffsets",
				unit="word",
				offset=int(offset),
			)
			if (
				isinstance(res, dict)
				and isinstance(res.get("start"), int)
				and isinstance(res.get("end"), int)
			):
				s, e = res["start"], res["end"]
				if s <= offset < e:
					return (s, e)
		if self._getTextRange(offset, offset + 1) in ("\r", "\n"):
			return (offset, offset + 1)
		return super()._getWordOffsets(offset)

	def _getParagraphOffsets(self, offset: int) -> tuple[int, int]:
		backend = self._caps().get("backend")
		if backend == "ia2":
			res = manager.textInfoOp(
				self.obj.sessionId,
				self.obj.objectId,
				"getUnitOffsets",
				unit="paragraph",
				offset=int(offset),
			)
			if (
				isinstance(res, dict)
				and isinstance(res.get("start"), int)
				and isinstance(res.get("end"), int)
			):
				s, e = res["start"], res["end"]
				if s <= offset <= e and e > s:
					return (s, e)
		storyLength = self._storyLengthCached()
		if not 0 < storyLength <= PARAGRAPH_FROM_TEXT_LIMIT:
			return self._getLineOffsets(offset)
		text = self._getStoryText()
		if not text:
			return self._getLineOffsets(offset)
		converter = textUtils.WideStringOffsetConverter(text)
		strOffset = converter.encodedToStrOffsets(offset, offset)[0]
		return converter.strToEncodedOffsets(findStartOfLine(text, strOffset), findEndOfLine(text, strOffset))

	def _getBoundingRectFromOffset(self, offset: int) -> RectLTWH:
		res = manager.textInfoOp(
			self.obj.sessionId,
			self.obj.objectId,
			"getBoundingRect",
			offset=int(offset),
		)
		if res is None:
			raise LookupError
		w = int(res.get("width", 0))
		h = int(res.get("height", 0))
		if w <= 0 and h <= 0:
			raise LookupError
		return RectLTWH(int(res.get("left", 0)), int(res.get("top", 0)), w, h)

	def _getOffsetFromPoint(self, x: int, y: int) -> int:
		res = manager.textInfoOp(
			self.obj.sessionId,
			self.obj.objectId,
			"getOffsetFromPoint",
			x=int(x),
			y=int(y),
		)
		off = res.get("offset", -1) if res is not None else -1
		if not isinstance(off, int) or off < 0:
			raise LookupError
		return off

	def _getFormatFieldAndOffsets(self, offset: int, formatConfig: dict, calculateOffsets: bool = True):
		if not self._caps().get("supportsFormatting"):
			return super()._getFormatFieldAndOffsets(offset, formatConfig, calculateOffsets)
		if not any(
			bool(formatConfig.get(k))
			for k in (
				"reportFontName",
				"reportFontSize",
				"fontAttributeReporting",
				"reportFontAttributes",
				"reportColor",
				"reportSuperscriptsAndSubscripts",
				"reportEmphasis",
				"reportHighlight",
			)
		):
			end = self._endOffset if calculateOffsets and self._endOffset > offset else offset + 1
			return (textInfos.FormatField(), (offset, end))
		res = manager.textInfoOp(
			self.obj.sessionId,
			self.obj.objectId,
			"getFormatField",
			offset=int(offset),
		)
		if not isinstance(res, dict):
			return super()._getFormatFieldAndOffsets(offset, formatConfig, calculateOffsets)
		field = textInfos.FormatField()
		fmt = res.get("format")
		if isinstance(fmt, dict):
			for key in ("font-name", "font-size", "bold", "italic", "underline", "strikethrough"):
				if key in fmt:
					field[key] = fmt[key]
			color = fmt.get("color")
			if isinstance(color, list) and len(color) == 3:
				from colors import RGB

				field["color"] = RGB(int(color[0]), int(color[1]), int(color[2]))
		start = res.get("start", self._startOffset)
		end = res.get("end", self._endOffset)
		if not isinstance(start, int) or not isinstance(end, int) or end <= start:
			start, end = offset, offset + 1
		return (field, (start, end))

	def activate(self) -> None:
		if getattr(self.obj, "actionCount", 0) > 0:
			raise NotImplementedError
		super().activate()


class _UIABookmark(textInfos.Bookmark):
	"""A bookmark of a remote UIA range, equal to another at the same place in the same object. Each holds
	a range of its own, whose ids never match, so equal ids alone would never find the caret unmoved."""

	def __init__(self, obj: Any, rangeId: int | None) -> None:
		super().__init__(WineUIATextInfo, rangeId)
		self._place = (obj.sessionId, obj.objectId)

	def __eq__(self, other: object) -> bool:
		if not isinstance(other, _UIABookmark) or self._place != other._place:
			return False
		if self.data == other.data:
			return True
		if not self.data or not other.data:
			return False
		sessionId, objectId = self._place
		try:
			for endpoint in ("start", "end"):
				res = manager.textInfoOp(
					sessionId,
					objectId,
					"compareEndpoints",
					rangeId=self.data,
					otherRangeId=other.data,
					endpoint=endpoint,
					otherEndpoint=endpoint,
				)
				if not isinstance(res, dict) or int(res.get("cmp", 1)) != 0:
					return False
		except Exception:  # noqa: BLE001
			log.debugWarning("Comparing UIA bookmarks failed", exc_info=True)
			return False
		return True

	def __ne__(self, other: object) -> bool:
		return not self.__eq__(other)

	__hash__ = textInfos.Bookmark.__hash__


class WineUIATextInfo(textInfos.TextInfo):
	"""TextInfo backed by remote UIA ITextRangeProvider handles."""

	def __init__(self, obj: Any, position: Any) -> None:
		super().__init__(obj, position)
		self._rangeId: int | None = None
		self._finalize: weakref.finalize | None = None

		if isinstance(position, WineUIATextInfo):
			res = manager.textInfoOp(
				obj.sessionId,
				obj.objectId,
				"cloneRange",
				rangeId=position._rangeId,
			)
		elif isinstance(position, textInfos.Bookmark):
			if not position.data:
				raise RuntimeError(f"Cannot create UIA text range for {position!r}")
			res = manager.textInfoOp(
				obj.sessionId,
				obj.objectId,
				"cloneRange",
				rangeId=position.data,
			)
		elif isinstance(position, locationHelper.Point):
			res = manager.textInfoOp(
				obj.sessionId,
				obj.objectId,
				"createRange",
				position="point",
				x=int(position.x),
				y=int(position.y),
			)
		elif isinstance(position, str):
			res = manager.textInfoOp(
				obj.sessionId,
				obj.objectId,
				"createRange",
				position=position,
			)
		else:
			raise NotImplementedError(f"Unsupported UIA position: {position!r}")

		rangeId = res.get("rangeId") if res is not None else None
		if rangeId is None:
			raise RuntimeError(f"Cannot create UIA text range for {position!r}")
		self._rangeId = int(rangeId)
		self._finalize = weakref.finalize(self, _releaseUiaRange, obj.sessionId, obj.objectId, self._rangeId)

	def _get_text(self) -> str:
		if not self._rangeId:
			return ""
		res = manager.textInfoOp(
			self.obj.sessionId,
			self.obj.objectId,
			"getRangeText",
			rangeId=self._rangeId,
			maxLength=-1,
		)
		text = res.get("text", "") if isinstance(res, dict) else ""
		if not isinstance(text, str):
			return ""
		if self.obj.isProtected and text:
			return PROTECTED_CHARACTER * len(text)
		return text

	def _get_boundingRects(self) -> list[RectLTWH]:
		if not self._rangeId:
			return []
		res = manager.textInfoOp(
			self.obj.sessionId,
			self.obj.objectId,
			"getRangeBoundingRects",
			rangeId=self._rangeId,
		)
		rects = res.get("rects") if isinstance(res, dict) else None
		if not isinstance(rects, list):
			return []
		return [
			RectLTWH(int(r[0]), int(r[1]), int(r[2]), int(r[3]))
			for r in rects
			if isinstance(r, list) and len(r) == 4
		]

	def copy(self) -> WineUIATextInfo:
		return WineUIATextInfo(self.obj, self)

	def collapse(self, end: bool = False) -> None:
		if self._rangeId:
			manager.textInfoOp(
				self.obj.sessionId,
				self.obj.objectId,
				"collapseRange",
				rangeId=self._rangeId,
				end=bool(end),
			)

	def expand(self, unit: str) -> None:
		unit = self._resolveReadingChunkUnit(unit)
		if self._rangeId:
			manager.textInfoOp(
				self.obj.sessionId,
				self.obj.objectId,
				"expandRange",
				rangeId=self._rangeId,
				unit=unit,
			)

	def move(self, unit: str, direction: int, endPoint: str | None = None) -> int:
		unit = self._resolveReadingChunkUnit(unit)
		if not self._rangeId:
			return 0
		if endPoint in ("start", "end"):
			res = manager.textInfoOp(
				self.obj.sessionId,
				self.obj.objectId,
				"moveEndpointByUnit",
				rangeId=self._rangeId,
				endpoint=endPoint,
				unit=unit,
				count=int(direction),
			)
		else:
			if direction != 0:
				self.collapse(end=False)
			res = manager.textInfoOp(
				self.obj.sessionId,
				self.obj.objectId,
				"moveRange",
				rangeId=self._rangeId,
				unit=unit,
				count=int(direction),
			)
		return int(res.get("moved", 0)) if isinstance(res, dict) else 0

	def compareEndPoints(self, other: textInfos.TextInfo, which: str) -> int:
		if not isinstance(other, WineUIATextInfo) or not self._rangeId or not other._rangeId:
			return 0
		ep1, _, ep2 = which.partition("To")
		res = manager.textInfoOp(
			self.obj.sessionId,
			self.obj.objectId,
			"compareEndpoints",
			rangeId=self._rangeId,
			otherRangeId=other._rangeId,
			endpoint=ep1.lower(),
			otherEndpoint=ep2.lower(),
		)
		return int(res.get("cmp", 0)) if isinstance(res, dict) else 0

	def setEndPoint(self, other: textInfos.TextInfo, which: str) -> None:
		if not isinstance(other, WineUIATextInfo) or not self._rangeId or not other._rangeId:
			return
		ep1, _, ep2 = which.partition("To")
		manager.textInfoOp(
			self.obj.sessionId,
			self.obj.objectId,
			"moveEndpointByRange",
			rangeId=self._rangeId,
			otherRangeId=other._rangeId,
			endpoint=ep1.lower(),
			otherEndpoint=ep2.lower(),
		)

	def updateSelection(self) -> None:
		if self._rangeId:
			manager.textInfoOp(
				self.obj.sessionId,
				self.obj.objectId,
				"selectRange",
				rangeId=self._rangeId,
			)

	def updateCaret(self) -> None:
		self.collapse()
		self.updateSelection()

	def _get_bookmark(self) -> textInfos.Bookmark:
		try:
			clone = self.copy()
		except Exception:  # noqa: BLE001
			log.debugWarning("Failed creating WineUIATextInfo bookmark", exc_info=True)
			if self._rangeId:
				try:
					res = manager.textInfoOp(
						self.obj.sessionId,
						self.obj.objectId,
						"cloneRange",
						rangeId=self._rangeId,
					)
					rid = res.get("rangeId") if isinstance(res, dict) else None
					if rid is not None:
						ridInt = int(rid)
						bm = _UIABookmark(self.obj, ridInt)
						weakref.finalize(bm, _releaseUiaRange, self.obj.sessionId, self.obj.objectId, ridInt)
						return bm
				except Exception:  # noqa: BLE001, S110
					pass
			return _UIABookmark(self.obj, None)
		rangeId = clone._rangeId
		if clone._finalize is not None:
			clone._finalize.detach()
			clone._finalize = None
		clone._rangeId = None
		bm = _UIABookmark(self.obj, rangeId)
		if rangeId:
			weakref.finalize(bm, _releaseUiaRange, self.obj.sessionId, self.obj.objectId, rangeId)
		return bm

	def activate(self) -> None:
		if getattr(self.obj, "actionCount", 0) > 0:
			raise NotImplementedError
		super().activate()


WineTextInfo = WineOffsetsTextInfo
