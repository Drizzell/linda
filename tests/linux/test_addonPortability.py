"""Store add-ons whose code depends on Windows not at all or only in part are listed as possibly compatible.

nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_addonPortability.py

linuxPlatform.addonPortability reads an add-on package without running it. These tests build small
packages and check what it finds, and that a store add-on it found portable gets the status between
available and incompatible, which the "may work on Linux" filter keeps.
"""

import textwrap
import zipfile
from pathlib import Path

import harness

STARTUP = """
import config
from NVDAState import WritePaths

WritePaths.configDir = config.getUserDefaultConfigPath()
config.initConfigPath()
config.initialize()
import languageHandler

languageHandler.setLanguage("en")
"""

MANIFEST = 'name = "{name}"\nsummary = "{name}"\nauthor = "A test"\nversion = "1.0"\n'


def makeBundle(path: Path, name: str, files: dict[str, str | bytes], platforms: str | None = None) -> None:
	manifest = MANIFEST.format(name=name)
	if platforms is not None:
		manifest += f'platforms = "{platforms}"\n'
	with zipfile.ZipFile(path, "w") as archive:
		archive.writestr("manifest.ini", manifest)
		for fileName, content in files.items():
			archive.writestr(fileName, content)


def runStarted(tmp_path: Path, body: str) -> harness.ChildResult:
	return harness.runChild(
		tmp_path,
		STARTUP + textwrap.dedent(body),
		prepare="appDir",
		env={
			"XDG_CONFIG_HOME": str(tmp_path / "xdgConfig"),
			"XDG_CACHE_HOME": str(tmp_path / "xdgCache"),
			"XDG_STATE_HOME": str(tmp_path / "xdgState"),
		},
	)


PORTABLE_PLUGIN = """
import globalPluginHandler
import ui
from scriptHandler import script
from . import helper

class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	@script(gesture="kb:NVDA+shift+t")
	def script_time(self, gesture):
		ui.message(helper.now())
"""

GUARDED_PLUGIN = """
import globalPluginHandler
try:
	import winUser
except ImportError:
	winUser = None

class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	pass
"""

WINDOWS_PLUGIN = """
import ctypes
import globalPluginHandler
import winUser
from NVDAObjects.IAccessible import IAccessible

user32 = ctypes.windll.user32

class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	pass
"""

PARTIAL_APPMODULE = """
import appModuleHandler
from comtypes.client import CreateObject

class AppModule(appModuleHandler.AppModule):
	pass
"""


def test_packagesAreSortedByHowMuchTheyDependOnWindows(tmp_path: Path):
	bundles = tmp_path / "bundles"
	bundles.mkdir()
	makeBundle(
		bundles / "portable.nvda-addon",
		"portable",
		{
			"globalPlugins/clock/__init__.py": PORTABLE_PLUGIN,
			"globalPlugins/clock/helper.py": "import time\ndef now():\n\treturn time.ctime()\n",
			"doc/en/readme.html": "<p>readme</p>",
		},
	)
	makeBundle(bundles / "guarded.nvda-addon", "guarded", {"globalPlugins/guarded.py": GUARDED_PLUGIN})
	makeBundle(
		bundles / "partial.nvda-addon",
		"partial",
		{
			"globalPlugins/clock.py": PORTABLE_PLUGIN.replace("from . import helper", "import time"),
			"appModules/word.py": PARTIAL_APPMODULE,
		},
	)
	makeBundle(bundles / "windows.nvda-addon", "windows", {"globalPlugins/win.py": WINDOWS_PLUGIN})
	makeBundle(
		bundles / "synth.nvda-addon",
		"synth",
		{"synthDrivers/voice.dll": b"MZ\x90\x00", "synthDrivers/__init__.py": '"""docstring only"""\n'},
	)
	makeBundle(
		bundles / "python2.nvda-addon",
		"python2",
		{"globalPlugins/old.py": "print 'hello'\n"},
	)
	makeBundle(
		bundles / "forLinux.nvda-addon",
		"forLinux",
		{"globalPlugins/win.py": WINDOWS_PLUGIN},
		platforms="windows, linux",
	)
	done = runStarted(
		tmp_path,
		f"""
		from pathlib import Path
		from linuxPlatform import addonPortability

		result = {{}}
		for bundle in sorted(Path({str(bundles)!r}).iterdir()):
			report = addonPortability.analyseBundle(bundle)
			result[bundle.stem] = {{
				**report.toJson(),
				"mayWork": report.mayWork,
				"text": addonPortability.describe(report),
			}}
		""",
	)
	done.assertClean()
	found = done.value
	assert found["portable"]["portability"] == "portable"
	assert found["portable"]["windowsDependencies"] == []
	assert found["portable"]["codeFiles"] == 2
	assert found["portable"]["text"] == "No dependency on Windows found. It may work on Linux"

	assert found["guarded"]["portability"] == "portable"
	assert found["guarded"]["optionalDependencies"] == ["winUser"]
	assert found["guarded"]["text"].endswith("Uses if available: winUser")

	assert found["partial"]["portability"] == "partial"
	assert found["partial"]["windowsDependencies"] == ["comtypes.client"]
	assert (found["partial"]["affectedFiles"], found["partial"]["codeFiles"]) == (1, 2)
	assert found["partial"]["text"].startswith(
		"Partly depends on Windows (1 of 2 code files use comtypes.client)"
	)

	assert found["windows"]["portability"] == "windowsOnly"
	assert found["windows"]["windowsDependencies"] == ["NVDAObjects.IAccessible", "ctypes.windll", "winUser"]
	assert found["windows"]["mayWork"] is False

	assert found["synth"]["portability"] == "windowsOnly"
	assert found["synth"]["nativeFiles"] == ["synthDrivers/voice.dll"]
	assert found["python2"]["portability"] == "windowsOnly"

	assert found["forLinux"]["portability"] == "supported"
	assert found["forLinux"]["platforms"] == ["windows", "linux"]


STORE_ENTRY = {
	"addonId": "{id}",
	"displayName": "{id}",
	"description": "A store add-on",
	"publisher": "A test",
	"channel": "stable",
	"addonVersionName": "1.0.0",
	"addonVersionNumber": {"major": 1, "minor": 0, "patch": 0},
	"homepage": None,
	"license": "GPL v2",
	"licenseURL": None,
	"sourceURL": "http://127.0.0.1/source",
	"URL": "http://127.0.0.1/{id}.nvda-addon",
	"sha256": "{sha}",
	"minNVDAVersion": {"major": 2024, "minor": 1, "patch": 0},
	"lastTestedVersion": {"major": 2026, "minor": 3, "patch": 0},
	"legacy": False,
}


def test_storeAddOnsThatMayWorkGetTheirOwnStatus(tmp_path: Path):
	done = runStarted(
		tmp_path,
		f"""
		import json
		from types import SimpleNamespace
		import addonHandler
		from addonStore import dataManager
		from addonStore.models.addon import _createStoreModelFromData
		from addonStore.models.status import AvailableAddonStatus, _StatusFilterKey, _statusFilters, getStatus
		from linuxPlatform import addonPortability
		from linuxPlatform.addonPortability import Portability, PortabilityReport

		dataManager.initialize()
		addonHandler.initialize()
		template = json.dumps({STORE_ENTRY!r})
		reports = {{
			"a" * 64: PortabilityReport(Portability.PORTABLE, ("windows",), codeFiles=1),
			"b" * 64: PortabilityReport(
				Portability.PARTIAL, ("windows",), ("winUser",), affectedFiles=1, codeFiles=2
			),
			"c" * 64: PortabilityReport(
				Portability.WINDOWS_ONLY, ("windows",), ("winUser",), affectedFiles=1, codeFiles=1
			),
			"d" * 64: PortabilityReport(Portability.SUPPORTED, ("windows", "linux"), codeFiles=1),
		}}
		for sha, report in reports.items():
			addonPortability._cache.put(sha, report)
		addonPortability._cache.clear()  # read back from the file

		result = {{}}
		for name, sha in (
			("portable", "a"),
			("partial", "b"),
			("windows", "c"),
			("supported", "d"),
			("unread", "e"),
		):
			data = json.loads(template.replace("{{id}}", name).replace("{{sha}}", sha * 64))
			model = _createStoreModelFromData(data)
			status = getStatus(model, _StatusFilterKey.AVAILABLE)
			result[name] = {{
				"status": status.name,
				"label": status.displayString,
				"compatible": model.isCompatible,
				"canOverride": model.canOverrideCompatibility,
				"listed": status in _statusFilters[_StatusFilterKey.AVAILABLE],
			}}
			result[name]["checkable"] = addonPortability.canCheck(SimpleNamespace(model=model, status=status))
		""",
	)
	done.assertClean()
	found = done.value
	assert found["portable"]["status"] == found["partial"]["status"] == "MAY_WORK"
	assert found["portable"]["label"] == "May work on Linux"
	assert found["portable"]["canOverride"] is True
	assert found["portable"]["listed"] is True
	assert found["windows"]["status"] == found["unread"]["status"] == "INCOMPATIBLE"
	assert found["supported"]["status"] == "AVAILABLE"
	assert found["supported"]["compatible"] is True
	# The context menu offers the check for every add-on not installed that does not say it supports Linux.
	assert {name: addon["checkable"] for name, addon in found.items()} == {
		"portable": True,
		"partial": True,
		"windows": True,
		"supported": False,
		"unread": True,
	}


def test_checkingOneStoreAddOnDownloadsAndKeepsItsFinding(tmp_path: Path):
	"""The context menu's check downloads only the chosen package, verifies its checksum, and keeps the
	finding, so that the add-on is then listed as possibly compatible without another download."""
	bundle = tmp_path / "clock.nvda-addon"
	makeBundle(
		bundle,
		"clock",
		{
			"globalPlugins/clock/__init__.py": PORTABLE_PLUGIN,
			"globalPlugins/clock/helper.py": "import time\ndef now():\n\treturn time.ctime()\n",
		},
	)
	done = runStarted(
		tmp_path,
		f"""
		import hashlib
		import json
		import threading
		from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
		import addonHandler
		from addonStore import dataManager
		from addonStore.models.addon import _createStoreModelFromData
		from addonStore.models.status import _StatusFilterKey, getStatus
		from linuxPlatform import addonPortability

		data = open({str(bundle)!r}, "rb").read()
		requests = []

		class Handler(BaseHTTPRequestHandler):
			def do_GET(self):
				requests.append(self.path)
				self.send_response(200)
				self.send_header("Content-Length", str(len(data)))
				self.end_headers()
				self.wfile.write(data)

			def log_message(self, *args):
				pass

		server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
		threading.Thread(target=server.serve_forever, daemon=True).start()
		dataManager.initialize()
		addonHandler.initialize()

		def model(sha):
			entry = json.loads(json.dumps({STORE_ENTRY!r}).replace("{{id}}", "clock").replace("{{sha}}", sha))
			entry["URL"] = f"http://127.0.0.1:{{server.server_address[1]}}/clock.nvda-addon"
			return _createStoreModelFromData(entry)

		wrong = model("f" * 64)
		result = {{"wrongChecksum": addonPortability.readStoreAddon(wrong) is None}}
		right = model(hashlib.sha256(data).hexdigest())
		result["before"] = getStatus(right, _StatusFilterKey.AVAILABLE).name
		result["portability"] = addonPortability.readStoreAddon(right).portability.value
		result["again"] = addonPortability.readStoreAddon(right).portability.value
		addonPortability._cache.clear()
		result["fromFile"] = addonPortability.getReport(right).portability.value
		result["after"] = getStatus(right, _StatusFilterKey.AVAILABLE).name
		result["requests"] = len(requests)
		server.shutdown()
		""",
	)
	done.assertClean()
	found = done.value
	assert found["wrongChecksum"] is True
	assert found["before"] == "INCOMPATIBLE"
	assert found["portability"] == found["again"] == found["fromFile"] == "portable"
	assert found["after"] == "MAY_WORK"
	# One download for the wrong checksum, one for the right one, none for the second check.
	assert found["requests"] == 2


HINTED_PLUGIN = r"""
import importlib
import subprocess
import globalPluginHandler
import api

CONFIG = r"%APPDATA%\clock\settings.ini"
HOME = "https://example.com"


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	def run(self, name):
		module = importlib.import_module(name)
		if api.getForegroundObject().windowClassName == "Clock":
			subprocess.run(["cmd.exe", "/c", "start"])
		return module
"""

NATIVE_LOADER = """
import ctypes
import globalPluginHandler

speech = ctypes.CDLL("speech.dll")


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	pass
"""


def test_hiddenDifficultiesAreHintedAndWindowsProgramsCount(tmp_path: Path):
	bundles = tmp_path / "bundles"
	bundles.mkdir()
	makeBundle(bundles / "hinted.nvda-addon", "hinted", {"globalPlugins/hinted.py": HINTED_PLUGIN})
	makeBundle(
		bundles / "office.nvda-addon",
		"office",
		{
			"globalPlugins/clock.py": PORTABLE_PLUGIN.replace("from . import helper", "import time"),
			"appModules/winword.py": "import appModuleHandler\nclass AppModule(appModuleHandler.AppModule):\n\tpass\n",
			"appModules/firefox.py": "import appModuleHandler\nclass AppModule(appModuleHandler.AppModule):\n\tpass\n",
		},
	)
	makeBundle(bundles / "loader.nvda-addon", "loader", {"globalPlugins/loader.py": NATIVE_LOADER})
	makeBundle(
		bundles / "named.nvda-addon",
		"named",
		{"globalPlugins/named.py": 'import importlib\nimportlib.import_module("UIAHandler")\n'},
	)
	done = runStarted(
		tmp_path,
		f"""
		from pathlib import Path
		from linuxPlatform import addonPortability

		result = {{}}
		for bundle in sorted(Path({str(bundles)!r}).iterdir()):
			report = addonPortability.analyseBundle(bundle)
			result[bundle.stem] = {{**report.toJson(), "text": addonPortability.describe(report)}}
		""",
	)
	done.assertClean()
	found = done.value
	hinted = found["hinted"]
	assert hinted["portability"] == "portable"
	assert hinted["windowsDependencies"] == []
	assert hinted["hints"] == ["windowsPaths", "windowsPrograms", "dynamicImports", "windowClasses"]
	assert hinted["text"] == (
		"No dependency on Windows found. It may work on Linux. Possible difficulties: uses Windows paths,"
		" starts Windows programs, loads modules the check cannot see, relies on Windows window classes"
	)

	# An app module for a program only Windows has does nothing on Linux; one for Firefox may work.
	assert found["office"]["portability"] == "partial"
	assert found["office"]["windowsDependencies"] == ["appModules.winword"]
	assert (found["office"]["affectedFiles"], found["office"]["codeFiles"]) == (1, 3)

	assert found["loader"]["portability"] == "windowsOnly"
	assert found["loader"]["windowsDependencies"] == ["speech.dll"]

	# A module imported by a fixed name is checked like any import.
	assert found["named"]["portability"] == "windowsOnly"
	assert found["named"]["windowsDependencies"] == ["UIAHandler"]
	assert found["named"]["hints"] == []


#: The context menu's "Check for Linux compatibility" on a store add-on whose package BUNDLE is served
#: over HTTP, what PREPARE sets up done first: what it said, and what it offered once its thread ended.
CHECK_IN_BACKGROUND = """
import hashlib
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import addonHandler
import ui
import wx
from addonStore import dataManager
from addonStore.models.addon import _createStoreModelFromData
from linuxPlatform import addonPortability

data = open(BUNDLE, "rb").read()


class Handler(BaseHTTPRequestHandler):
	def do_GET(self):
		self.send_response(200)
		self.send_header("Content-Length", str(len(data)))
		self.end_headers()
		self.wfile.write(data)

	def log_message(self, *args):
		pass


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
dataManager.initialize()
addonHandler.initialize()
entry = json.loads(json.dumps(ENTRY).replace("{id}", NAME).replace("{sha}", hashlib.sha256(data).hexdigest()))
entry["URL"] = f"http://127.0.0.1:{server.server_address[1]}/{NAME}.nvda-addon"
model = _createStoreModelFromData(entry)
said = []
offered = []
ui.message = said.append
# What the check shows, on the main thread: its finding, None for a package it could not read.
wx.CallAfter = lambda show, storeVM, listItemVM, report: offered.append(
	None if report is None else report.portability.value
)
PREPARE
addonPortability.checkAndOfferInstall(None, SimpleNamespace(model=model))
for thread in threading.enumerate():
	if thread.name == "addonPortabilityCheck":
		thread.join(30)
server.shutdown()
result = {"said": said, "offered": offered}
"""


def checkInBackground(tmp_path: Path, bundle: Path, name: str, prepare: str = "") -> harness.ChildResult:
	return runStarted(
		tmp_path,
		f"BUNDLE = {str(bundle)!r}\nNAME = {name!r}\nENTRY = {STORE_ENTRY!r}\n"
		+ CHECK_IN_BACKGROUND.replace("PREPARE", prepare),
	)


def test_aFindingThatCannotBeKeptOnDiskIsStillOffered(tmp_path: Path):
	"""The file the findings are kept in cannot be written, as on a full disk: the check still offers
	what it found, rather than saying nothing after "Checking"."""
	bundle = tmp_path / "clock.nvda-addon"
	makeBundle(
		bundle,
		"clock",
		{
			"globalPlugins/clock/__init__.py": PORTABLE_PLUGIN,
			"globalPlugins/clock/helper.py": "import time\ndef now():\n\treturn time.ctime()\n",
		},
	)
	# A directory where the file goes, which the file cannot replace.
	cacheTaken = "os.makedirs(os.path.join(WritePaths.addonStoreDir, addonPortability.CACHE_FILE_NAME))"
	done = checkInBackground(tmp_path, bundle, "clock", cacheTaken)
	assert done.value == {"said": ["Checking clock for Linux compatibility..."], "offered": ["portable"]}
	done.assertClean()


def test_aPackageTheCheckFailsToReadIsToldAsUnread(tmp_path: Path):
	"""Reading the package fails in a way the check does not foresee, here on a file whose thousand elif
	branches nest deeper than Python's recursion limit lets the reader follow: the check says the package
	could not be read, rather than saying nothing after "Checking"."""
	branches = "x = 0\nif x == 0:\n\tpass\n" + "".join(f"elif x == {i}:\n\tpass\n" for i in range(1, 1000))
	bundle = tmp_path / "deep.nvda-addon"
	makeBundle(bundle, "deep", {"globalPlugins/deep.py": "import globalPluginHandler\n" + branches})
	done = checkInBackground(tmp_path, bundle, "deep")
	assert done.value == {"said": ["Checking deep for Linux compatibility..."], "offered": [None]}
	assert [error for error in done.logErrors if "Unable to check deep for Linux" in error]
	done.assertClean(ignoring=("logErrors",))
