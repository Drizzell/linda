"""Check the tools, libraries, and data that a development environment supplies to the rig.

Each test checks the dependencies named for that run. The fixtures and rig
startup exercise programs that are found through the normal search paths.
"""

import os
import re
import struct
import subprocess
import tomllib
from collections.abc import Callable
from pathlib import Path
from xml.etree import ElementTree

import harness
import pytest
from pipewireFixture import pipewireLibraryDirectory

ELF_MAGIC = b"\x7fELF"
#: The three modules of openevv's NVDA driver, which the driver directory holds beside openevv_engine/.
OPENEVV_DRIVER_FILES = ("openevv.py", "_openevv.py", "_openevv_dictionaries.py")
OPENEVV_ENGINE = "openevv_engine/libeci.so.1"


def _directory(value: str) -> Path:
	path = Path(value)
	assert path.is_absolute() and path.is_dir(), f"{value} is not a directory"
	return path


def _elfFile(value: str) -> Path:
	path = Path(value)
	assert path.is_absolute() and path.is_file(), f"{value} is not a file"
	with open(path, "rb") as f:
		assert f.read(4) == ELF_MAGIC, f"{value} is not an ELF file"
	return path


def _holds(directory: Path, *names: str) -> None:
	missing = [name for name in names if not (directory / name).exists()]
	assert not missing, f"{directory} holds no {', '.join(missing)}"


def _searchPath(value: str) -> None:
	entries = [entry for entry in value.split(":") if entry]
	assert entries, "the list is empty"
	missing = [entry for entry in entries if not os.path.isdir(entry)]
	assert not missing, f"no such directories: {missing}"


def _icuLibDir(value: str) -> None:
	_elfFile(str(_directory(value) / f"libicuuc.so.{os.environ['LINDA_ICU_VERSION_MAJOR']}"))


def _icuVersionMajor(value: str) -> None:
	# The library's own name carries it, and ICU suffixes every C symbol with it.
	assert re.fullmatch(r"[1-9]\d*", value), value
	_holds(Path(os.environ["LINDA_ICU_LIB_DIR"]), f"libicuuc.so.{value}")


def _louisTablesDir(value: str) -> None:
	_holds(_directory(value), "en-us-g2.ctb", "unicode.dis", "no-no-g0.utb", "se-se.ctb")


def _liblouisVersion(value: str) -> None:
	assert re.fullmatch(r"\d+\.\d+\.\d+", value), value


def _cldrDir(value: str) -> None:
	_holds(_directory(value), "locale/en/cldr.dic", "locale/pl/cldr.dic")


def _espeakLib(value: str) -> None:
	assert _elfFile(value).name == "libespeak-ng.so.1"


def _espeakDataDir(value: str) -> None:
	directory = _directory(value)
	# eSpeak takes either the directory or its parent, and tells them apart by the name.
	assert directory.name == "espeak-ng-data", value
	_holds(directory, "phontab", "phondata", "en_dict", "pl_dict", "voices/!v", "lang")


def _openevvDriverDir(value: str) -> None:
	directory = _directory(value)
	_holds(directory, *OPENEVV_DRIVER_FILES)
	_elfFile(str(directory / OPENEVV_ENGINE))


def _pulseLib(value: str) -> None:
	assert _elfFile(value).name == "libpulse.so.0", value


def _qt6PluginPath(value: str) -> None:
	# Without the xcb platform plugin a Qt program aborts before it opens a window.
	_holds(_directory(value), "platforms/libqxcb.so")


def _xorgModulePath(value: str) -> None:
	directories = [_directory(directory) for directory in value.split(",")]
	assert any((directory / "drivers/dummy_drv.so").is_file() for directory in directories), value


def _mateDesktopSchemas(value: str) -> None:
	_holds(_directory(value), "org.mate.applications-at-visual.gschema.xml", "gschemas.compiled")


def _bash(value: str) -> None:
	path = _elfFile(value)
	assert path.name == "bash" and os.access(path, os.X_OK), value
	# Only a bash built with readline accepts emacs line editing.
	result = subprocess.run([value, "--norc", "-c", "set -o emacs"], capture_output=True, check=False)
	assert result.returncode == 0, result.stderr


def _java(value: str) -> None:
	path = Path(value)
	assert path.name == "java" and os.access(path, os.X_OK), value


def _javaAtkWrapper(value: str) -> None:
	# What a Java program needs to reach AT-SPI: the library the JVM loads and the classes that load it.
	wrapper = Path(value)
	assert (wrapper / "lib" / "libatk-wrapper.so").is_file(), value
	assert (wrapper / "share" / "java" / "java-atk-wrapper.jar").is_file(), value


def _brltty(value: str) -> None:
	path = _elfFile(value)
	assert path.name == "brltty" and os.access(path, os.X_OK), value


def _speechd(value: str) -> None:
	path = _elfFile(value)
	assert path.name == "speech-dispatcher" and os.access(path, os.X_OK), value


def _mutterSchemas(value: str) -> None:
	_holds(_directory(value), "glib-2.0/schemas/org.gnome.mutter.gschema.xml")


def _mesa(value: str) -> None:
	_holds(_directory(value), "share/glvnd/egl_vendor.d/50_mesa.json")


def _virtualKeyboardProtocol(value: str) -> None:
	path = Path(value)
	assert path.is_file() and path.name == "virtual-keyboard-unstable-v1.xml", value
	assert '<interface name="zwp_virtual_keyboard_manager_v1"' in path.read_text(encoding="utf-8"), value


def _rigFontconfigFile(value: str) -> None:
	path = Path(value)
	assert path.is_file(), value
	assert ElementTree.parse(path).getroot().tag == "fontconfig", value


def _pwsinkLib(value: str) -> None:
	assert _elfFile(value).name == "libpwsink.so", value


def _pwmon(value: str) -> None:
	path = _elfFile(value)
	assert path.name == "pwmon" and os.access(path, os.X_OK), value


def _vbufLib(value: str) -> None:
	assert _elfFile(value).name == "libnvdaVbuf.so", value


def _vbufEngine(value: str) -> None:
	assert _elfFile(value).name == "libbre_vbuf.so", value


def _cargoVendorDir(value: str) -> None:
	# Every crate the engine's lock file names, as cargo vendor lays them out, for the Meson build.
	directory = _directory(value)
	with open(harness.ROOT / "engine" / "Cargo.lock", "rb") as f:
		packages = tomllib.load(f)["package"]
	crates = {f"{p['name']}-{p['version']}" for p in packages if p.get("source", "").startswith("registry+")}
	_holds(directory, *sorted(crates))


def _pkgConfigPath(value: str) -> None:
	_searchPath(value)
	subprocess.run(
		["pkg-config", "--print-errors", "--exists", "libpipewire-0.3", "atspi-2", "icu-uc", "liblouis"],
		check=True,
	)


def _benchBin(value: str) -> None:
	path = Path(value)
	assert path.is_absolute(), value
	# The environment can name the expected path before the benchmark is built.
	if path.exists():
		assert path.is_file() and os.access(path, os.X_OK), value


def _mingwMcfgthreadLib(value: str) -> None:
	_holds(_directory(value), "libmcfgthread.a", "libmcfgthread.dll.a")


def _mingwMcfgthreadInc(value: str) -> None:
	_holds(_directory(value), "mcfgthread/gthr.h", "mcfgthread/version.h")


def _wineDir(value: str) -> None:
	directory = _directory(value)
	_holds(
		directory / "bin",
		"nvdaControllerClient64.dll",
		"nvdaControllerClient32.dll",
		"linda_ncalrpc_host64.exe",
		"linda_ncalrpc_host32.exe",
		"linda_wine_bridge64.exe",
		"linda_wine_helper32.exe",
		"linda_hook64.dll",
		"linda_hook32.dll",
		"linda_browse64.dll",
		"linda_browse32.dll",
	)
	_holds(directory / "bin64", "nvdaControllerClient.dll")
	_holds(directory / "bin32", "nvdaControllerClient.dll")


#: Rig inputs that can be checked when supplied by the development environment.
VALIDATORS: dict[str, Callable[[str], None]] = {
	"LINDA_ICU_LIB_DIR": _icuLibDir,
	"LINDA_ICU_VERSION_MAJOR": _icuVersionMajor,
	"LINDA_LOUIS_TABLES_DIR": _louisTablesDir,
	"LINDA_LIBLOUIS_VERSION": _liblouisVersion,
	"LINDA_NVDA_CLDR_DIR": _cldrDir,
	"LINDA_ESPEAK_LIB": _espeakLib,
	"LINDA_ESPEAK_DATA_DIR": _espeakDataDir,
	"LINDA_OPENEVV_DRIVER_DIR": _openevvDriverDir,
	"LINDA_RIG_AUDIO_PATH": _searchPath,
	"LINDA_PIPEWIRE_LIB_DIR": _directory,
	"LINDA_PULSE_LIB": _pulseLib,
	"LINDA_PWSINK_LIB": _pwsinkLib,
	"LINDA_PWMON": _pwmon,
	"LINDA_VBUF_LIB": _vbufLib,
	"LINDA_VBUF_ENGINE": _vbufEngine,
	"LINDA_BENCH_BIN": _benchBin,
	"LINDA_CARGO_VENDOR_DIR": _cargoVendorDir,
	"PKG_CONFIG_PATH": _pkgConfigPath,
	"LINDA_QT6_PLUGIN_PATH": _qt6PluginPath,
	"LINDA_XORG_MODULE_PATH": _xorgModulePath,
	"LINDA_MATE_DESKTOP_SCHEMAS": _mateDesktopSchemas,
	"LINDA_BASH": _bash,
	"LINDA_BRLTTY": _brltty,
	"LINDA_JAVA": _java,
	"LINDA_JAVA_ATK_WRAPPER": _javaAtkWrapper,
	"LINDA_SPEECHD": _speechd,
	"LINDA_MUTTER_SCHEMAS": _mutterSchemas,
	"LINDA_MESA": _mesa,
	"LINDA_VIRTUAL_KEYBOARD_PROTOCOL": _virtualKeyboardProtocol,
	"LINDA_RIG_PATH": _searchPath,
	"LINDA_RIG_RO_BIND_DIRS": _searchPath,
	"LINDA_RIG_XDG_DATA_DIRS": _searchPath,
	"LINDA_RIG_FONTCONFIG_FILE": _rigFontconfigFile,
	"LINDA_MINGW64_MCFGTHREAD_LIB": _mingwMcfgthreadLib,
	"LINDA_MINGW32_MCFGTHREAD_LIB": _mingwMcfgthreadLib,
	"LINDA_MINGW64_MCFGTHREAD_INC": _mingwMcfgthreadInc,
	"LINDA_MINGW32_MCFGTHREAD_INC": _mingwMcfgthreadInc,
	"LINDA_WINE_DIR": _wineDir,
}


@pytest.mark.parametrize(
	"name", [pytest.param(name, marks=pytest.mark.needsVariable(name)) for name in VALIDATORS]
)
def test_suppliedDependencyIsUsable(name: str):
	VALIDATORS[name](os.environ[name])


@pytest.mark.needsVariable("LINDA_LIBLOUIS_VERSION")
def test_liblouisVersionIsTheLibraryNvdaLoads(tmp_path: Path):
	done = harness.runChild(tmp_path, "import louis\nresult = louis.version()", prepare="none")
	done.assertClean()
	assert done.value == os.environ["LINDA_LIBLOUIS_VERSION"]


@pytest.mark.needsVariable("LINDA_VIRTUAL_KEYBOARD_PROTOCOL")
def test_virtualKeyboardProtocolLoadsInPython():
	"""PyWayland can build bindings for the Sway injector and its keyboard's seat."""
	import waylandKeyboard
	from pywayland.protocol.wayland import WlSeat

	protocol = waylandKeyboard.loadProtocol(
		os.environ["LINDA_VIRTUAL_KEYBOARD_PROTOCOL"], "virtual_keyboard_unstable_v1"
	)
	keyboard = protocol.ZwpVirtualKeyboardV1
	assert [request.name for request in keyboard.requests] == ["keymap", "key", "modifiers", "destroy"]
	(create,) = protocol.ZwpVirtualKeyboardManagerV1.requests
	assert create.arguments[0].interface is WlSeat


#: Loads the library SYNTH_LIBRARY names, and reports what that mapped that could sound, and every
#: shared object mapped, for the failure message.
LOAD_LIBRARY = """
import ctypes
import os

path = os.path.realpath(os.environ["SYNTH_LIBRARY"])
ctypes.CDLL(path)
with open("/proc/self/maps", encoding="utf-8") as maps:
	mapped = {fields[5].strip() for line in maps if len(fields := line.split(None, 5)) == 6}
result = {
	"sound": [found for found in harness.soundReached(allowLinked=False) if found != f"mapped {path}"],
	"mapped": sorted(name for name in mapped if ".so" in name),
}
"""


@pytest.mark.parametrize(
	("variable", "relative"),
	[
		pytest.param("LINDA_ESPEAK_LIB", "", marks=pytest.mark.needsVariable("LINDA_ESPEAK_LIB")),
		pytest.param(
			"LINDA_OPENEVV_DRIVER_DIR",
			OPENEVV_ENGINE,
			marks=pytest.mark.needsVariable("LINDA_OPENEVV_DRIVER_DIR"),
		),
	],
)
def test_synthesizerLibraryNeedsNoSoundLibrary(tmp_path: Path, variable: str, relative: str):
	"""Loaded alone, the library maps nothing that can reach a sound server or a sound card, through any
	library it needs: synthesizers hand their audio to NVDA's player and play nothing themselves."""
	env = {"SYNTH_LIBRARY": os.path.join(os.environ[variable], relative)}
	done = harness.runChild(tmp_path, LOAD_LIBRARY, prepare="none", env=env)
	done.assertClean()
	assert done.value["sound"] == [], "\n".join(done.value["mapped"])


PT_LOAD = 1
PT_DYNAMIC = 2
DT_NULL = 0
DT_NEEDED = 1
DT_STRTAB = 5


def _neededLibraries(path: Path) -> list[str]:
	"""The DT_NEEDED entries of a 64-bit little-endian ELF file."""
	data = path.read_bytes()
	assert data[4:6] == b"\x02\x01", f"{path} is not a 64-bit little-endian ELF file"
	(programHeaders,) = struct.unpack_from("<Q", data, 0x20)
	entrySize, count = struct.unpack_from("<HH", data, 0x36)
	# Each as p_type, p_flags, p_offset, p_vaddr, p_paddr, p_filesz, p_memsz, p_align.
	segments = [struct.unpack_from("<IIQQQQQQ", data, programHeaders + i * entrySize) for i in range(count)]
	(dynamic,) = [s for s in segments if s[0] == PT_DYNAMIC]
	entries = []
	for at in range(dynamic[2], dynamic[2] + dynamic[5], 16):
		tag, value = struct.unpack_from("<qQ", data, at)
		if tag == DT_NULL:
			break
		entries.append((tag, value))
	# The string table is named by its address once loaded, which a loaded segment maps to the file.
	address = next(value for tag, value in entries if tag == DT_STRTAB)
	(table,) = [s[2] + address - s[3] for s in segments if s[0] == PT_LOAD and s[3] <= address < s[3] + s[5]]
	needed = []
	for tag, value in entries:
		if tag == DT_NEEDED:
			start = table + value
			needed.append(data[start : data.index(b"\0", start)].decode())
	return needed


@pytest.mark.needsVariable("LINDA_PWSINK_LIB")
def test_pwsinkNeedsOnlyPipewiresClient(tmp_path: Path):
	"""The only audio library that libpwsink links and maps is the PipeWire client."""
	library = _elfFile(os.environ["LINDA_PWSINK_LIB"])
	needed = _neededLibraries(library)
	assert [name for name in needed if harness.isAudioLibrary(name)] == ["libpipewire-0.3.so.0"], needed
	done = harness.runChild(
		tmp_path,
		"""
		import ctypes
		import os

		ctypes.CDLL(os.environ["LINDA_PWSINK_LIB"])
		result = harness.soundReached(allowLinked=False)
		""",
		prepare="none",
	)
	done.assertClean(ignoring={"audio"})
	pipewireLib = pipewireLibraryDirectory()
	mapped = [what.removeprefix("mapped ") for what in done.value]
	assert len(mapped) == len(done.value) == 1, done.value
	assert Path(mapped[0]).parent == pipewireLib and Path(mapped[0]).name.startswith("libpipewire-0.3.so"), (
		mapped
	)
	assert done.audio == done.value, done.audio
