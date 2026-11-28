"""Test globalPlugin that records braille cell output to LINDA_BRAILLE_FILE (JSONL)."""

import json
import os
import threading
import time
from pathlib import Path

import braille
import braille.extensions
import globalPluginHandler
from braille.display import DisplayDimensions


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	def __init__(self) -> None:
		super().__init__()
		path = os.environ.get("LINDA_BRAILLE_FILE")
		self._path: Path | None = Path(path) if path else None
		self._cols = int(os.environ.get("LINDA_BRAILLE_COLS", "40"))
		self._lock = threading.Lock()
		self._registered = False
		if self._path is None:
			return
		self._path.parent.mkdir(parents=True, exist_ok=True)
		braille.extensions.filter_displayDimensions.register(self._filterDisplayDimensions)
		braille.extensions.pre_writeCells.register(self._onPreWriteCells)
		self._registered = True
		if braille.handler is not None:
			braille.handler.invalidateCache()

	def _filterDisplayDimensions(self, dimensions: DisplayDimensions) -> DisplayDimensions:
		if dimensions.displaySize > 0:
			return dimensions
		return DisplayDimensions(numRows=1, numCols=self._cols)

	def _onPreWriteCells(
		self,
		cells: list[int],
		rawText: str,
		currentCellCount: int,
	) -> None:
		if self._path is None:
			return
		record = {
			"t": time.monotonic(),
			"cells": list(cells),
			"rawText": rawText,
			"currentCellCount": currentCellCount,
		}
		line = json.dumps(record, ensure_ascii=False) + "\n"
		with self._lock, self._path.open("a", encoding="utf-8") as handle:
			handle.write(line)
			handle.flush()

	def terminate(self) -> None:
		if self._registered:
			braille.extensions.filter_displayDimensions.unregister(self._filterDisplayDimensions)
			braille.extensions.pre_writeCells.unregister(self._onPreWriteCells)
			self._registered = False
			if braille.handler is not None:
				braille.handler.invalidateCache()
		super().terminate()
