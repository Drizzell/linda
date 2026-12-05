"""Which add-ons in NVDA's store may work on Linux, found by reading what their code depends on.

The store's listing says nothing about platforms, so every add-on in it counts as written for NVDA
on Windows and is listed as incompatible. Many add-ons touch no Windows component at all, and others
touch one only in part of what they do. This module reads an add-on's package the way Python would
import it, without running anything: it parses each Python file, and records every import of a module
that exists only on Windows or that Linda does not have, every use of ctypes' Windows loaders, and
every native Windows binary, as well as app modules written for programs that exist only on Windows.
An import inside a try block that catches its failure is optional and is recorded without counting
against the add-on.

Some difficulties do not show in imports, so the reading also gathers hints (HINTS) that do not decide
the finding but are told with it: Windows paths, Windows programs started, Windows libraries named,
modules imported by a name worked out while running, and code that relies on Windows window classes.

The finding is one of:

- SUPPORTED: the package's own manifest lists Linux.
- PORTABLE: nothing in the package depends on Windows.
- PARTIAL: some of the package's code depends on Windows and some does not, so part of it may work.
- WINDOWS_ONLY: all of its code depends on Windows, or it is only native Windows binaries.

PORTABLE and PARTIAL add-ons are listed as possibly compatible rather than incompatible; they still
go through the same confirmation as any add-on that does not say it supports Linux.

Reading a store add-on means downloading it, so it happens only when the user picks "Check for Linux
compatibility" in the context menu of an add-on that is not installed (checkAndOfferInstall). When the
check finds that the add-on supports or may work on Linux, the user is asked whether to install it.
Each finding is kept in the store's cache under the package's sha256, so a package is read once.
"""

from __future__ import annotations

import ast
import dataclasses
import enum
import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile
import threading
import zipfile
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
	from addonStore.models.addon import _AddonGUIModel, _AddonStoreModel
	from gui.addonStoreGui.viewModels.addonList import AddonListItemVM
	from gui.addonStoreGui.viewModels.store import AddonStoreVM

#: Bumped whenever the reading changes, so that findings of an older reading are made again.
ANALYSER_VERSION = 2
CACHE_FILE_NAME = "linuxPortability.json"
DOWNLOAD_TIMEOUT = 60


class Portability(str, enum.Enum):
	SUPPORTED = "supported"
	PORTABLE = "portable"
	PARTIAL = "partial"
	WINDOWS_ONLY = "windowsOnly"


#: Modules that exist only on Windows, or that Linda keeps only as stand-ins that fail when used.
#: A module named here counts with every submodule of it.
WINDOWS_MODULES: frozenset[str] = frozenset(
	{
		# NVDA's own Windows layer
		"winUser",
		"winKernel",
		"winAPI",
		"winBindings",
		"winVersion",
		"winInputHook",
		"winConsoleHandler",
		"NVDAHelper",
		"IAccessibleHandler",
		"UIAHandler",
		"JABHandler",
		"displayModel",
		"windowUtils",
		"screenBitmap",
		"comInterfaces",
		"NVDAObjects.IAccessible",
		"NVDAObjects.UIA",
		"NVDAObjects.window",
		"NVDAObjects.JAB",
		"virtualBuffers.gecko_ia2",
		"virtualBuffers.MSHTML",
		"virtualBuffers.adobeAcrobat",
		"virtualBuffers.lotusNotes",
		"virtualBuffers.webKit",
		# Python's and pywin32's
		"comtypes",
		"pythoncom",
		"pywintypes",
		"win32api",
		"win32con",
		"win32gui",
		"win32com",
		"win32clipboard",
		"win32process",
		"win32event",
		"win32file",
		"winreg",
		"_winreg",
		"_winapi",
		"msvcrt",
		"winsound",
	},
)
#: Names in ctypes that load Windows libraries or declare Windows calls.
WINDOWS_CTYPES_NAMES: frozenset[str] = frozenset({"windll", "oledll", "WinDLL", "OleDLL", "WINFUNCTYPE"})
#: Programs that exist only on Windows, by the name of the app module NVDA loads for them. An app module
#: for one of these does nothing on Linux.
WINDOWS_PROGRAMS: frozenset[str] = frozenset(
	{
		"explorer",
		"winword",
		"excel",
		"outlook",
		"powerpnt",
		"onenote",
		"msaccess",
		"mspub",
		"visio",
		"notepad",
		"wordpad",
		"mspaint",
		"calculator",
		"calc",
		"cmd",
		"conhost",
		"powershell",
		"windowsterminal",
		"taskmgr",
		"mmc",
		"regedit",
		"iexplore",
		"msedge",
		"teams",
		"ms-teams",
		"lync",
		"searchui",
		"searchapp",
		"searchhost",
		"shellexperiencehost",
		"startmenuexperiencehost",
		"systemsettings",
		"applicationframehost",
		"textinputhost",
		"lockapp",
		"logonui",
		"mstsc",
		"sndvol",
		"devenv",
		"ssms",
		"winamp",
		"foobar2000",
		"wwahost",
		"rundll32",
		"dllhost",
	},
)
#: The hints a reading can give, in the order describe tells them.
HINTS: tuple[str, ...] = (
	"windowsPaths",
	"windowsPrograms",
	"windowsLibraries",
	"dynamicImports",
	"windowClasses",
)
_WINDOWS_PATH = re.compile(
	r"^[A-Za-z]:[\\/]|%(APPDATA|LOCALAPPDATA|PROGRAMFILES|PROGRAMFILES\(X86\)|USERPROFILE|WINDIR|SYSTEMROOT|"
	r"PROGRAMDATA|TEMP)%|\\Windows\\|\\System32\\",
	re.IGNORECASE,
)
_WINDOWS_PROGRAM = re.compile(
	r"(\.(exe|bat|cmd|msi)$)|^(cmd|powershell|rundll32|reg|wmic|taskkill)$", re.IGNORECASE
)
#: Calls that load a native library by its file name.
_LIBRARY_LOADERS = frozenset({"CDLL", "PyDLL", "LoadLibrary", "LoadLibraryEx"})
#: Calls that import a module by a name given as a value.
_DYNAMIC_IMPORTERS = frozenset({"__import__", "import_module"})
#: Attributes of NVDA objects that only Windows objects have.
_WINDOW_ATTRIBUTES = frozenset({"windowClassName", "windowControlID", "windowHandle", "windowThreadID"})
NATIVE_WINDOWS_SUFFIXES: tuple[str, ...] = (".dll", ".exe", ".pyd", ".ocx", ".sys", ".cpl")
#: The exceptions an except clause can name to make the import in its try block optional.
_IMPORT_FAILURES = frozenset({"ImportError", "ModuleNotFoundError", "Exception", "BaseException", "OSError"})


@dataclasses.dataclass(frozen=True)
class PortabilityReport:
	portability: Portability
	platforms: tuple[str, ...]
	"""What the package's manifest lists, as addonVersionCheck.getPlatformsFromManifestValue reads it."""
	windowsDependencies: tuple[str, ...] = ()
	"""The Windows-only modules, ctypes loaders and missing modules the code relies on, sorted."""
	optionalDependencies: tuple[str, ...] = ()
	"""Windows-only modules imported only inside a try block that catches the failure."""
	nativeFiles: tuple[str, ...] = ()
	affectedFiles: int = 0
	codeFiles: int = 0
	hints: tuple[str, ...] = ()
	"""Signs of difficulties that do not decide the finding, by the names in HINTS."""

	@property
	def mayWork(self) -> bool:
		return self.portability in (Portability.SUPPORTED, Portability.PORTABLE, Portability.PARTIAL)

	def toJson(self) -> dict:
		data = dataclasses.asdict(self)
		data["portability"] = self.portability.value
		return data

	@classmethod
	def fromJson(cls, data: dict) -> PortabilityReport:
		return cls(
			portability=Portability(data["portability"]),
			platforms=tuple(data["platforms"]),
			windowsDependencies=tuple(data.get("windowsDependencies", ())),
			optionalDependencies=tuple(data.get("optionalDependencies", ())),
			nativeFiles=tuple(data.get("nativeFiles", ())),
			affectedFiles=int(data.get("affectedFiles", 0)),
			codeFiles=int(data.get("codeFiles", 0)),
			hints=tuple(hint for hint in data.get("hints", ()) if hint in HINTS),
		)


def _isWindowsModule(name: str) -> bool:
	return any(name == module or name.startswith(module + ".") for module in WINDOWS_MODULES)


_moduleExistsCache: dict[str, bool] = {}
_moduleExistsLock = threading.Lock()


def _moduleExists(name: str) -> bool:
	"""True if Linda, Python or an installed library provides the module, without importing it.
	For a dotted name only the top-level module and its first submodule are looked for."""
	parts = name.split(".")
	key = ".".join(parts[:2])
	with _moduleExistsLock:
		if key in _moduleExistsCache:
			return _moduleExistsCache[key]
	top = parts[0]
	exists = top in sys.builtin_module_names or top in sys.stdlib_module_names
	if not exists:
		try:
			spec = importlib.util.find_spec(top)
		except (ImportError, ValueError):
			spec = None
		exists = spec is not None
		if exists and len(parts) > 1 and spec.submodule_search_locations:
			exists = any(
				os.path.isdir(os.path.join(location, parts[1]))
				or os.path.isfile(os.path.join(location, parts[1] + ".py"))
				for location in spec.submodule_search_locations
			) or parts[1] in getattr(sys.modules.get(top), "__dict__", {})
	with _moduleExistsLock:
		_moduleExistsCache[key] = exists
	return exists


def _catchesImportFailure(handler: ast.ExceptHandler) -> bool:
	if handler.type is None:
		return True
	types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
	return any(
		(isinstance(t, ast.Name) and t.id in _IMPORT_FAILURES)
		or (isinstance(t, ast.Attribute) and t.attr in _IMPORT_FAILURES)
		for t in types
	)


class _FileReader(ast.NodeVisitor):
	"""Collects the Windows dependencies of one Python file."""

	def __init__(self, bundledModules: frozenset[str]):
		self._bundled = bundledModules
		self._guardDepth = 0
		self.required: set[str] = set()
		self.optional: set[str] = set()
		self.hints: set[str] = set()

	def _record(self, dependency: str) -> None:
		(self.optional if self._guardDepth else self.required).add(dependency)

	def _checkModule(self, name: str) -> None:
		if not name:
			return
		# A Windows module counts even when the add-on carries its own copy, as comtypes often is.
		if _isWindowsModule(name) or name.split(".")[0] not in self._bundled and not _moduleExists(name):
			self._record(name)

	def visit_Try(self, node: ast.Try) -> None:
		guarded = any(_catchesImportFailure(handler) for handler in node.handlers)
		if guarded:
			self._guardDepth += 1
		for statement in node.body:
			self.visit(statement)
		if guarded:
			self._guardDepth -= 1
		for part in (*node.handlers, *node.orelse, *node.finalbody):
			self.visit(part)

	visit_TryStar = visit_Try

	def visit_Import(self, node: ast.Import) -> None:
		for alias in node.names:
			self._checkModule(alias.name)

	def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
		if node.level:
			return  # relative: part of the add-on itself
		module = node.module or ""
		if module == "ctypes":
			for alias in node.names:
				if alias.name in WINDOWS_CTYPES_NAMES:
					self._record(f"ctypes.{alias.name}")
			return
		self._checkModule(module)
		if _isWindowsModule(module):
			return
		for alias in node.names:
			# from NVDAObjects import IAccessible
			if alias.name != "*" and _isWindowsModule(f"{module}.{alias.name}"):
				self._record(f"{module}.{alias.name}")

	def visit_Attribute(self, node: ast.Attribute) -> None:
		if node.attr in WINDOWS_CTYPES_NAMES:
			self._record(f"ctypes.{node.attr}")
		elif node.attr in _WINDOW_ATTRIBUTES:
			self.hints.add("windowClasses")
		self.generic_visit(node)

	def visit_Call(self, node: ast.Call) -> None:
		func = node.func
		name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
		first = node.args[0] if node.args else None
		constant = first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else None
		if name in _DYNAMIC_IMPORTERS:
			if constant is not None and not constant.startswith("."):
				self._checkModule(constant)
			elif constant is None:
				self.hints.add("dynamicImports")
		elif name in _LIBRARY_LOADERS and constant is not None and constant.lower().endswith(".dll"):
			self._record(constant)
		self.generic_visit(node)

	def visit_Constant(self, node: ast.Constant) -> None:
		if not isinstance(node.value, str) or len(node.value) > 260:
			return
		value = node.value.strip()
		if _WINDOWS_PATH.search(value):
			self.hints.add("windowsPaths")
		elif _WINDOWS_PROGRAM.search(value) and " " not in value:
			self.hints.add("windowsPrograms")
		elif value.lower().endswith(".dll") and " " not in value:
			self.hints.add("windowsLibraries")


def _windowsProgramOf(path: str) -> str | None:
	"""The Windows program an app module in the package is for, if it is one of WINDOWS_PROGRAMS."""
	parts = path.replace("\\", "/").split("/")
	if "appModules" not in parts[:-1]:
		return None
	index = parts.index("appModules")
	rest = parts[index + 1 :]
	name = rest[0] if len(rest) > 1 else os.path.splitext(rest[0])[0]
	name = name.lower()
	return name if name in WINDOWS_PROGRAMS else None


def _isCode(tree: ast.Module) -> bool:
	"""False for a file that holds nothing or only a docstring, such as most package __init__ files."""
	body = tree.body
	if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
		body = body[1:]
	return bool(body)


def _bundledModuleNames(names: Iterable[str]) -> frozenset[str]:
	"""Every module and package name a package carries, at any depth, so that an add-on importing a
	library it brings along is not counted as missing that library."""
	bundled: set[str] = set()
	for name in names:
		parts = name.replace("\\", "/").split("/")
		bundled.update(part for part in parts[:-1] if part.isidentifier())
		stem, ext = os.path.splitext(parts[-1])
		if ext in (".py", ".pyc", ".so") and stem.split(".")[0].isidentifier():
			bundled.add(stem.split(".")[0])
	return frozenset(bundled)


def _readManifestPlatforms(raw: bytes | None) -> tuple[str, ...]:
	from addonHandler.addonVersionCheck import getPlatformsFromManifestValue

	if raw is None:
		return getPlatformsFromManifestValue(None)
	for line in raw.decode("utf-8", errors="replace").splitlines():
		key, sep, value = line.partition("=")
		if sep and key.strip() == "platforms":
			value = value.strip().strip('"').strip("'")
			return getPlatformsFromManifestValue(value)
	return getPlatformsFromManifestValue(None)


def analyseBundle(bundle: str | os.PathLike | BinaryIO) -> PortabilityReport:
	"""Read an .nvda-addon package and find what in it depends on Windows. Runs none of its code."""
	from addonHandler.addonVersionCheck import CURRENT_PLATFORM

	with zipfile.ZipFile(bundle) as archive:
		names = [info.filename for info in archive.infolist() if not info.is_dir()]
		manifest = archive.read("manifest.ini") if "manifest.ini" in names else None
		platforms = _readManifestPlatforms(manifest)
		bundled = _bundledModuleNames(names)
		native = sorted(name for name in names if name.lower().endswith(NATIVE_WINDOWS_SUFFIXES))
		required: set[str] = set()
		optional: set[str] = set()
		hints: set[str] = set()
		codeFiles = affectedFiles = 0
		for name in names:
			if not name.endswith(".py"):
				continue
			try:
				tree = ast.parse(archive.read(name), filename=name)
			except (SyntaxError, ValueError):
				# Python 2, or not Python at all: it cannot run here either way.
				codeFiles += 1
				affectedFiles += 1
				continue
			if not _isCode(tree):
				continue
			reader = _FileReader(bundled)
			reader.visit(tree)
			if (program := _windowsProgramOf(name)) is not None:
				reader.required.add(f"appModules.{program}")
			codeFiles += 1
			if reader.required:
				affectedFiles += 1
			required |= reader.required
			optional |= reader.optional
			hints |= reader.hints

	if CURRENT_PLATFORM in platforms:
		portability = Portability.SUPPORTED
	elif not required and not native and not affectedFiles:
		portability = Portability.PORTABLE if codeFiles else Portability.WINDOWS_ONLY
	elif codeFiles == 0 or affectedFiles >= codeFiles:
		portability = Portability.WINDOWS_ONLY
	else:
		portability = Portability.PARTIAL
	return PortabilityReport(
		portability=portability,
		platforms=platforms,
		windowsDependencies=tuple(sorted(required)),
		optionalDependencies=tuple(sorted(optional - required)),
		nativeFiles=tuple(native),
		affectedFiles=affectedFiles,
		codeFiles=codeFiles,
		hints=tuple(hint for hint in HINTS if hint in hints),
	)


class _Cache:
	"""Findings by package sha256, kept in a JSON file in the store's cache directory."""

	def __init__(self) -> None:
		self._lock = threading.Lock()
		self._reports: dict[str, PortabilityReport] | None = None
		self._path: str | None = None

	def _filePath(self) -> str:
		from NVDAState import WritePaths

		return os.path.join(WritePaths.addonStoreDir, CACHE_FILE_NAME)

	def _load(self) -> dict[str, PortabilityReport]:
		path = self._filePath()
		if self._reports is not None and self._path == path:
			return self._reports
		reports: dict[str, PortabilityReport] = {}
		try:
			with open(path, encoding="utf-8") as file:
				data = json.load(file)
			if data.get("version") == ANALYSER_VERSION:
				for sha, report in data.get("reports", {}).items():
					try:
						reports[sha] = PortabilityReport.fromJson(report)
					except (ValueError, KeyError, TypeError):
						continue  # read again when next asked for
		except FileNotFoundError:
			pass
		except (OSError, ValueError, KeyError, TypeError):
			from logHandler import log

			log.debugWarning(f"Ignoring unreadable add-on portability cache {path}", exc_info=True)
		self._reports = reports
		self._path = path
		return reports

	def get(self, sha256: str) -> PortabilityReport | None:
		with self._lock:
			return self._load().get(sha256.casefold())

	def put(self, sha256: str, report: PortabilityReport) -> None:
		import NVDAState

		with self._lock:
			reports = self._load()
			reports[sha256.casefold()] = report
			if not NVDAState.shouldWriteToDisk():
				return
			path = self._filePath()
			os.makedirs(os.path.dirname(path), exist_ok=True)
			data = {"version": ANALYSER_VERSION, "reports": {k: v.toJson() for k, v in reports.items()}}
			tmp = f"{path}.tmp"
			with open(tmp, "w", encoding="utf-8") as file:
				json.dump(data, file)
			os.replace(tmp, path)

	def clear(self) -> None:
		with self._lock:
			self._reports = None
			self._path = None


_cache = _Cache()


def getReport(model: _AddonGUIModel) -> PortabilityReport | None:
	"""The finding for a store add-on's package, if it has been read."""
	sha256 = getattr(model, "sha256", None)
	if not sha256:
		return None
	return _cache.get(sha256)


def mayWorkDespitePlatform(model: _AddonGUIModel) -> bool:
	"""True for an add-on that is incompatible only because it does not say it supports Linux, and whose
	package was found to depend on Windows not at all or only in part."""
	if model.supportsCurrentPlatform or not model._isTested or not model._hasGotRequiredSupport:
		return False
	report = getReport(model)
	return report is not None and report.portability in (Portability.PORTABLE, Portability.PARTIAL)


def _downloadAndAnalyse(model: _AddonStoreModel, isCancelled: Callable[[], bool]) -> PortabilityReport | None:
	import requests
	from logHandler import log
	from NVDAState import WritePaths

	os.makedirs(WritePaths.addonStoreDir, exist_ok=True)
	digest = hashlib.sha256()
	with tempfile.TemporaryFile(dir=WritePaths.addonStoreDir) as file:
		try:
			with requests.get(model.URL, stream=True, timeout=DOWNLOAD_TIMEOUT) as response:
				response.raise_for_status()
				for chunk in response.iter_content(chunk_size=128000):
					if isCancelled():
						return None
					digest.update(chunk)
					file.write(chunk)
		except requests.exceptions.RequestException as e:
			log.debugWarning(f"Unable to download {model.addonId} to read it: {e}")
			return None
		if digest.hexdigest().casefold() != model.sha256.casefold():
			log.debugWarning(f"Not reading {model.addonId}: checksum does not match the store's")
			return None
		file.seek(0)
		try:
			return analyseBundle(file)
		except (zipfile.BadZipFile, OSError, KeyError):
			log.debugWarning(f"Unable to read the package of {model.addonId}", exc_info=True)
			return None


def readStoreAddon(
	model: _AddonStoreModel, isCancelled: Callable[[], bool] = lambda: False
) -> PortabilityReport | None:
	"""The finding for a store add-on, downloading and reading its package if it has not been read.

	:return: None if the package could not be downloaded or read.
	"""
	report = getReport(model)
	if report is None:
		report = _downloadAndAnalyse(model, isCancelled)
		if report is not None:
			try:
				_cache.put(model.sha256, report)
			except OSError:
				from logHandler import log

				# put keeps the finding for this run before it writes the file, as on a full disk: the
				# finding is still told, and the add-on listed by it.
				log.debugWarning(f"Unable to keep the finding for {model.addonId} on disk", exc_info=True)
	return report


def _hintText(hint: str) -> str:
	return {
		# Translators: A possible difficulty of an add-on on Linux, in a list of them.
		"windowsPaths": pgettext("addonStore", "uses Windows paths"),
		# Translators: A possible difficulty of an add-on on Linux, in a list of them.
		"windowsPrograms": pgettext("addonStore", "starts Windows programs"),
		# Translators: A possible difficulty of an add-on on Linux, in a list of them.
		"windowsLibraries": pgettext("addonStore", "names Windows libraries"),
		# Translators: A possible difficulty of an add-on on Linux, in a list of them: it imports modules
		# whose names are only known when it runs, so the check cannot see them.
		"dynamicImports": pgettext("addonStore", "loads modules the check cannot see"),
		# Translators: A possible difficulty of an add-on on Linux, in a list of them.
		"windowClasses": pgettext("addonStore", "relies on Windows window classes"),
	}.get(hint, hint)


def describe(report: PortabilityReport) -> str:
	"""The finding in words, for an add-on's details."""
	if report.portability == Portability.SUPPORTED:
		return pgettext(
			"addonStore",
			# Translators: In the details of an add-on whose package says it supports Linux.
			"Its package says it supports Linux",
		)
	if report.portability == Portability.PORTABLE:
		text = pgettext(
			"addonStore",
			# Translators: In the details of an add-on whose code uses no Windows component.
			"No dependency on Windows found. It may work on Linux",
		)
	elif report.portability == Portability.PARTIAL:
		text = pgettext(
			"addonStore",
			# Translators: In the details of an add-on of which only part of the code uses Windows
			# components. {affected} and {total} are numbers of Python files, {dependencies} a list
			# of module names such as winUser, comtypes.
			"Partly depends on Windows ({affected} of {total} code files use {dependencies}). "
			"Parts of it may work on Linux",
		).format(
			affected=report.affectedFiles,
			total=report.codeFiles,
			dependencies=", ".join(report.windowsDependencies) or ", ".join(report.nativeFiles),
		)
	elif not report.windowsDependencies and not report.nativeFiles:
		text = pgettext(
			"addonStore",
			# Translators: In the details of an add-on whose code is not Python 3, such as Python 2 code,
			# which NVDA cannot run on any platform.
			"Its code cannot be read as Python 3, so it cannot run",
		)
	else:
		dependencies = list(report.windowsDependencies)
		if report.nativeFiles:
			dependencies.append(
				pgettext(
					"addonStore",
					# Translators: Part of a list of what an add-on depends on: its Windows programs and
					# libraries. {count} is how many it carries.
					"{count} Windows libraries or programs",
				).format(count=len(report.nativeFiles)),
			)
		text = pgettext(
			"addonStore",
			# Translators: In the details of an add-on all of whose code uses Windows components.
			# {dependencies} is a list such as winUser, comtypes.
			"Depends on Windows: {dependencies}",
		).format(dependencies=", ".join(dependencies))
	if report.hints and report.portability != Portability.WINDOWS_ONLY:
		text += ". " + pgettext(
			"addonStore",
			# Translators: Added to the details of an add-on whose code shows signs of difficulties on Linux
			# that do not stop it outright. {hints} is a list such as "uses Windows paths, starts Windows
			# programs".
			"Possible difficulties: {hints}",
		).format(hints=", ".join(_hintText(hint) for hint in report.hints))
	if report.optionalDependencies and report.portability != Portability.WINDOWS_ONLY:
		text += ". " + pgettext(
			"addonStore",
			# Translators: Added to the details of an add-on that tries Windows components and carries on
			# without them. {dependencies} is a list such as winUser, comtypes.
			"Uses if available: {dependencies}",
		).format(dependencies=", ".join(report.optionalDependencies))
	return text


def canCheck(listItemVM: AddonListItemVM) -> bool:
	"""True for a store add-on that is not installed and does not say it supports Linux, the ones whose
	context menu offers "Check for Linux compatibility"."""
	from addonStore.models.addon import _AddonStoreModel
	from addonStore.models.status import AvailableAddonStatus

	model = listItemVM.model
	return (
		isinstance(model, _AddonStoreModel)
		and not model.isInstalled
		and not model.supportsCurrentPlatform
		and listItemVM.status in (AvailableAddonStatus.INCOMPATIBLE, AvailableAddonStatus.MAY_WORK)
	)


def checkAndOfferInstall(storeVM: AddonStoreVM, listItemVM: AddonListItemVM[_AddonStoreModel]) -> None:
	"""Read the add-on's package in the background, then say what was found and, if the add-on supports
	or may work on Linux, ask whether to install it."""
	import ui

	model = listItemVM.model
	ui.message(
		pgettext(
			"addonStore",
			# Translators: Said when the add-on store starts checking whether an add-on may work on Linux.
			# {name} is the add-on's name.
			"Checking {name} for Linux compatibility...",
		).format(name=model.displayName),
	)

	def work() -> None:
		import wx
		from logHandler import log

		try:
			report = readStoreAddon(model)
		except Exception:
			# Told as a package that could not be read rather than not at all: the user, who asked, would
			# otherwise hear nothing after "Checking".
			log.exception(f"Unable to check {model.addonId} for Linux")
			report = None
		wx.CallAfter(_offerInstall, storeVM, listItemVM, report)

	threading.Thread(target=work, name="addonPortabilityCheck", daemon=True).start()


def _offerInstall(
	storeVM: AddonStoreVM,
	listItemVM: AddonListItemVM[_AddonStoreModel],
	report: PortabilityReport | None,
) -> None:
	import gui
	import wx
	from addonStore.models.status import getStatus

	model = listItemVM.model
	# The finding can change the add-on's status, and its platforms if its manifest lists Linux.
	listItemVM.status = getStatus(model, storeVM._filteredStatusKey)
	storeVM.detailsVM.listItem = storeVM.listVM.getSelection()
	# Translators: The title of the dialogs that tell what the add-on store's Linux check found.
	title = pgettext("addonStore", "Check for Linux compatibility")
	if report is None:
		gui.messageBox(
			pgettext(
				"addonStore",
				# Translators: Shown when an add-on could not be downloaded or read to check it for Linux.
				# {name} is the add-on's name.
				"{name} could not be checked: its package could not be downloaded or read.",
			).format(name=model.displayName),
			title,
			wx.OK | wx.ICON_ERROR,
		)
		return
	found = describe(report)
	if not report.mayWork:
		gui.messageBox(
			pgettext(
				"addonStore",
				# Translators: Shown when the add-on store's Linux check finds that an add-on depends on
				# Windows. {name} is the add-on's name, {found} what was found.
				"{name} will not work on Linux. {found}.",
			).format(name=model.displayName, found=found),
			title,
			wx.OK | wx.ICON_WARNING,
		)
		return
	if report.portability == Portability.SUPPORTED:
		question = pgettext(
			"addonStore",
			# Translators: Asked when the add-on store's Linux check finds that the add-on's package says
			# it supports Linux. {name} is the add-on's name, {found} what was found.
			"{name}: {found}.\n\nDo you want to install it?",
		)
	else:
		question = pgettext(
			"addonStore",
			# Translators: Asked when the add-on store's Linux check finds that an add-on may work on Linux.
			# {name} is the add-on's name, {found} what was found, {program} the name of the program
			# running and {command} the command that starts it without add-ons.
			"{name}: {found}.\n\n"
			"This is an estimate from its code: it has not been tested on Linux. "
			"If {program} misbehaves or does not start after installing it, start it with {command} "
			"and remove the add-on.\n\n"
			"Do you want to install it at your own risk?",
		)
	import buildVersion

	answer = gui.messageBox(
		question.format(
			name=model.displayName,
			found=found,
			program=buildVersion.name,
			command=f"{buildVersion.name.lower()} --disable-addons",
		),
		title,
		wx.YES_NO | wx.ICON_QUESTION,
	)
	if answer != wx.YES:
		return
	if listItemVM.canUseInstallAction():
		storeVM.getAddon(listItemVM)
	elif listItemVM.canUseInstallOverrideIncompatibilityAction():
		# The user has just accepted the risk in the question above.
		storeVM.installOverrideIncompatibilityForAddon(listItemVM, askConfirmation=False)
