"""Developer Scratchpad directory and Advanced settings panel on Linux.

In wxGTK, disabling a container before its window is shown and later enabling it left every
wx.StaticBox inside it out of the Tab focus chain, making every grouped setting on NVDA's Advanced
panel unreachable from the keyboard, including Developer Scratchpad. Once reachable, enabling
scratchpad, opening its directory, reloading plugins and loading custom global plugins, app modules,
synthesizer drivers and braille tables from ~/.config/linda/scratchpad all work end-to-end.

LINDA_RIG_WM=marco nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_scratchpad.py
"""

import os
import stat
import time
from collections.abc import Iterator
from pathlib import Path

import harness
import pytest
from desktopSession import DesktopSession
from test_ownGui import (
	AT_START,
	EXIT_BOUND,
	STARTUP_BOUND,
	assertExitedCleanly,
	savedConfig,
	sessionConfig,
	start,
	step,
	waitForLog,
)

SCRATCHPAD_SUBDIRS = (
	"appModules",
	"brailleDisplayDrivers",
	"brailleTables",
	"globalPlugins",
	"synthDrivers",
	"visionEnhancementProviders",
)

SCRATCHPAD_GLOBAL_PLUGIN = """\
import globalPluginHandler
import ui
from scriptHandler import script


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	@script(gesture="kb:NVDA+shift+f12")
	def script_announceScratchpadGlobal(self, gesture):
		ui.message("scratchpad global plugin ok")
"""

SCRATCHPAD_APP_MODULE = """\
import appModuleHandler
import ui
from scriptHandler import script


class AppModule(appModuleHandler.AppModule):
	@script(gesture="kb:NVDA+shift+f11")
	def script_announceScratchpadApp(self, gesture):
		ui.message("scratchpad app module ok")
"""

SCRATCHPAD_CHILD = """\
import importlib
import os
import pkgutil
from pathlib import Path

import brailleTables
import config
import louisHelper
import NVDAState
import synthDrivers
from addonHandler.packaging import initializeModulePackagePaths

configDir = Path(config.getUserDefaultConfigPath())
NVDAState.WritePaths.configDir = str(configDir)
config.initConfigPath()
config.initialize()
config.conf["development"]["enableScratchpadDir"] = True
scratchpadDir = Path(config.getScratchpadDir(ensureExists=True))

(scratchpadDir / "synthDrivers" / "scratchSynth.py").write_text(
	"class SynthDriver:\\n"
	"\\tname = 'scratchSynth'\\n"
	"\\tdescription = 'Scratchpad test synth'\\n"
	"\\t@classmethod\\n"
	"\\tdef check(cls):\\n"
	"\\t\\treturn True\\n",
	encoding="utf-8",
)
(scratchpadDir / "brailleTables" / "scratch-test.ctb").write_text(
	"letter a 1\\nletter b 12\\n",
	encoding="utf-8",
)
(scratchpadDir / "manifest.ini").write_text(
	"[brailleTables]\\n"
	"\\t[[scratch-test.ctb]]\\n"
	"\\t\\tdisplayName = Scratchpad test table\\n"
	"\\t\\tcontracted = False\\n"
	"\\t\\tinput = True\\n"
	"\\t\\toutput = True\\n",
	encoding="utf-8",
)

initializeModulePackagePaths()
synthNames = {name for _loader, name, _isPkg in pkgutil.iter_modules(synthDrivers.__path__)}
synthCls = importlib.import_module("synthDrivers.scratchSynth").SynthDriver
brailleTables.initialize()
louisHelper.initialize()
try:
	table = brailleTables.getTable("scratch-test.ctb")
	cells, _b2r, _r2b, _cursor = louisHelper.translate(["scratch-test.ctb"], "ab")
finally:
	louisHelper.terminate()
	brailleTables.terminate()

result = {
	"scratchpadDir": str(scratchpadDir),
	"expectedDir": str(Path(os.environ["XDG_CONFIG_HOME"]) / "linda" / "scratchpad"),
	"subdirsExist": sorted(p.name for p in scratchpadDir.iterdir() if p.is_dir()),
	"synthDiscovered": "scratchSynth" in synthNames,
	"synthFound": synthCls.description,
	"tableSource": str(table.source),
	"tableDisplayName": table.displayName,
	"cells": cells,
}
"""


@pytest.fixture
def desktop(tmp_path: Path) -> Iterator[DesktopSession]:
	with DesktopSession(tmp_path / "desktop") as session:
		yield session


def _installStubXdgOpen(binDir: Path, recordFile: Path) -> None:
	binDir.mkdir(parents=True, exist_ok=True)
	script = binDir / "xdg-open"
	script.write_text(f'#!/bin/sh\nprintf "%s\\n" "$1" >> "{recordFile}"\n', encoding="utf-8")
	script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def test_advancedPanelEnablesOpensAndLoadsScratchpad(desktop: DesktopSession, tmp_path: Path):
	binDir = tmp_path / "bin"
	openedRecord = tmp_path / "opened.txt"
	_installStubXdgOpen(binDir, openedRecord)
	env = {"PATH": f"{binDir}:{os.environ['PATH']}"}

	nvda = start(desktop, sessionConfig(tmp_path / "config"), env=env)
	desktop.expect(*AT_START, since=0, timeout=STARTUP_BOUND)

	# Open Settings -> Advanced from the keyboard.
	step(desktop, "Insert+n", "Preferences sub Menu P 1 of 9")
	step(desktop, "Return", "Settings... S 1 of 4")
	step(
		desktop,
		"Return",
		"Linda Settings: General (normal configuration) dialog",
		"Categories: list",
		"General 1 of 19",
	)
	step(desktop, "End", "Advanced 19 of 19")

	# Acknowledge the warning and Tab directly into the Linda Development static box.
	step(desktop, "Tab", "I understand…")
	step(desktop, "space", "checked")
	step(desktop, "Tab", "Restore defaults button")
	step(
		desktop,
		"Tab",
		"Linda Development grouping",
		"Enable loading custom code from Developer Scratchpad directory check box not checked",
	)
	step(desktop, "space", "checked")
	step(desktop, "Tab", "Open developer scratchpad directory button")
	# Confirm the next StaticBox group is reachable by Tab as well, then return to the button.
	step(desktop, "Tab", "Annotations grouping")
	step(desktop, "shift+Tab", "Open developer scratchpad directory button")

	# Activate "Open developer scratchpad directory" and verify it creates and opens scratchpad/.
	desktop.press("space")
	scratchpadDir = nvda.directory / "config" / "scratchpad"
	deadline = time.monotonic() + 5
	while not openedRecord.is_file() or str(scratchpadDir) not in openedRecord.read_text(encoding="utf-8"):
		assert time.monotonic() < deadline, f"xdg-open was never invoked with {scratchpadDir}"
		time.sleep(0.05)
	for subdir in SCRATCHPAD_SUBDIRS:
		assert (scratchpadDir / subdir).is_dir(), f"missing scratchpad subdir {subdir}"

	# Dismiss Settings with OK and save configuration.
	step(desktop, "Return", *AT_START)
	step(desktop, "Insert+control+c", "Configuration saved")
	assert "enableScratchpadDir = True" in savedConfig(nvda), savedConfig(nvda)

	# Place a custom globalPlugin and appModule in scratchpad and reload plugins live.
	(scratchpadDir / "globalPlugins" / "scratchProbe.py").write_text(
		SCRATCHPAD_GLOBAL_PLUGIN,
		encoding="utf-8",
	)
	(scratchpadDir / "appModules" / "gtkfixture.py").write_text(
		SCRATCHPAD_APP_MODULE,
		encoding="utf-8",
	)
	step(desktop, "Insert+n", "Preferences sub Menu P 1 of 9")
	step(desktop, "Down", "Tools sub Menu T 2 of 9")
	step(desktop, "Right", "View log L 1 of 6")
	step(desktop, "End", "Reload plugins 6 of 6")
	desktop.press("Return")
	time.sleep(1.0)
	step(desktop, "Insert+shift+F12", "scratchpad global plugin ok")
	step(desktop, "Insert+shift+F11", "scratchpad app module ok")

	# Exit cleanly and verify scratchpad loads automatically on a fresh startup too.
	desktop.press("Insert+q")
	desktop.expect("Exit Linda…", since=0, timeout=5)
	desktop.press("Return")
	nvda.waitForExit(EXIT_BOUND)
	assertExitedCleanly(nvda)

	again = desktop.startNVDA(nvda.directory / "config", env=env)
	waitForLog(again, "Developer Scratchpad mode enabled", timeout=STARTUP_BOUND)
	desktop.expect(*AT_START, since=0, timeout=STARTUP_BOUND)
	step(desktop, "Insert+shift+F12", "scratchpad global plugin ok")
	step(desktop, "Insert+shift+F11", "scratchpad app module ok")
	desktop.close()
	assertExitedCleanly(again)


def test_scratchpadDefaultPathSynthDriverAndBrailleTable(tmp_path: Path):
	xdgConfig = tmp_path / "xdg-config"
	res = harness.runChild(
		tmp_path,
		SCRATCHPAD_CHILD,
		prepare="appDir",
		env={"XDG_CONFIG_HOME": str(xdgConfig)},
	)
	res.assertClean()
	data = res.value
	assert data["scratchpadDir"] == data["expectedDir"]
	assert data["subdirsExist"] == sorted(SCRATCHPAD_SUBDIRS)
	assert data["synthDiscovered"] is True
	assert data["synthFound"] == "Scratchpad test synth"
	assert data["tableSource"] == "scratchpad"
	assert data["tableDisplayName"] == "Scratchpad test table"
	assert data["cells"] == [1, 3]


SCRATCHPAD_DISPLAY_CHILD = """\
import importlib
from pathlib import Path

import config
import NVDAState
from addonHandler.packaging import initializeModulePackagePaths
from linuxPlatform import displayDrivers

configDir = Path(config.getUserDefaultConfigPath())
NVDAState.WritePaths.configDir = str(configDir)
config.initConfigPath()
config.initialize()
config.conf["development"]["enableScratchpadDir"] = True
scratchpadDir = Path(config.getScratchpadDir(ensureExists=True))
(scratchpadDir / "brailleDisplayDrivers" / "scratchBraille.py").write_text(
	"import braille\\n"
	"class BrailleDisplayDriver(braille.BrailleDisplayDriver):\\n"
	"\\tname = 'scratchBraille'\\n"
	"\\tdescription = 'Scratchpad test display'\\n"
	"\\t@classmethod\\n"
	"\\tdef check(cls):\\n"
	"\\t\\treturn True\\n",
	encoding="utf-8",
)
initializeModulePackagePaths()
import bdDetect
import braille.display

bdDetect.initialize()
try:
	found = [name for name, _description in braille.display.getDisplayList()]
finally:
	bdDetect.terminate()
# one of Linda's own that needs a port of its own, imported so that where it comes from is known
importlib.import_module("brailleDisplayDrivers.baum")
result = {
	"found": found,
	"offered": [name for name in found if displayDrivers.isOffered(name)],
	"baumOffered": displayDrivers.isOffered("baum"),
}
"""


def test_scratchpadBrailleDisplayDriverIsOffered(tmp_path: Path):
	"""A braille display driver in the scratchpad, or an add-on, is offered in the display dialog.

	The dialog offered only BRLTTY and no braille, to leave out NVDA's own drivers, which open ports of
	their own as Windows does; that left out every add-on's driver too, though it was found and its
	check passed.
	"""
	res = harness.runChild(
		tmp_path,
		SCRATCHPAD_DISPLAY_CHILD,
		prepare="appDir",
		env={"XDG_CONFIG_HOME": str(tmp_path / "xdg-config")},
	)
	res.assertClean()
	data = res.value
	assert "scratchBraille" in data["found"]
	assert "scratchBraille" in data["offered"]
	assert set(data["offered"]) <= {"scratchBraille", "brltty", "noBraille"}
	assert data["baumOffered"] is False
