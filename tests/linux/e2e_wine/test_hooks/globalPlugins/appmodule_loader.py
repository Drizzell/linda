"""Test globalPlugin that adds test appModules directories to appModules.__path__."""

import importlib
import importlib.abc
import importlib.machinery
import os
import sys
from collections.abc import Sequence
from importlib.machinery import ModuleSpec
from pathlib import Path
from types import ModuleType

import appModuleHandler
import globalPluginHandler


class _AppModuleHookFinder(importlib.abc.MetaPathFinder):
	"""Keeps the test appModules directory on appModules.__path__ across reloads."""

	def __init__(self, directory: str) -> None:
		self.directory = directory

	def find_spec(
		self,
		fullname: str,
		path: Sequence[str] | None,
		target: ModuleType | None = None,
	) -> ModuleSpec | None:
		if fullname != "appModules":
			return None
		spec = importlib.machinery.PathFinder.find_spec(fullname, path)
		if (
			spec is not None
			and spec.submodule_search_locations is not None
			and self.directory not in spec.submodule_search_locations
		):
			spec.submodule_search_locations.insert(0, self.directory)
		return spec


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	def __init__(self) -> None:
		super().__init__()
		self._added: str | None = None
		self._finder: _AppModuleHookFinder | None = None
		candidate = os.environ.get("LINDA_TEST_APP_MODULES_DIR")
		if not candidate:
			hooksDir = os.environ.get("LINDA_TEST_HOOKS_DIR")
			if hooksDir:
				defaultDir = Path(hooksDir) / "appModules"
				if defaultDir.is_dir():
					candidate = str(defaultDir)
		if candidate and os.path.isdir(candidate):
			resolved = os.path.abspath(candidate)
			appModulesPkg = sys.modules.get("appModules")
			if appModulesPkg is None:
				appModulesPkg = importlib.import_module("appModules")
			if resolved not in appModulesPkg.__path__:
				appModulesPkg.__path__.insert(0, resolved)
				self._added = resolved
			finder = _AppModuleHookFinder(resolved)
			position = sys.meta_path.index(importlib.machinery.PathFinder)
			sys.meta_path.insert(position, finder)
			self._finder = finder
			if self._added is not None and appModuleHandler.runningTable:
				appModuleHandler.reloadAppModules()

	def terminate(self) -> None:
		if self._finder is not None and self._finder in sys.meta_path:
			sys.meta_path.remove(self._finder)
			self._finder = None
		appModulesPkg = sys.modules.get("appModules")
		if (
			self._added is not None
			and appModulesPkg is not None
			and hasattr(appModulesPkg, "__path__")
			and self._added in appModulesPkg.__path__
		):
			appModulesPkg.__path__.remove(self._added)
		self._added = None
		super().terminate()
