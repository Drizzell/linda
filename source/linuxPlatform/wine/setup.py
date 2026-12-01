"""Single-step Wine/Proton prefix setup, container wrapper (--wine-exec), and bridge-info mirroring."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import secrets
import shlex
import shutil
import struct
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NoReturn

from linuxPlatform import branding, xdg

from . import paths

SERVICES_VERSION = 2
SETUP_MARKER_NAME = ".linda-setup.json"
REGISTRY_FILENAME = "wine-prefixes.json"
BRIDGE_INFO_FILENAME = "wine-bridge.json"

WINE_SETUP_OPTION = "--setup-wine"
WINE_UNSETUP_OPTION = "--unsetup-wine"
WINE_PREFIX_OPTION = "--wine-prefix"
WINE_LOADER_OPTION = "--wine-loader"
WINE_EXEC_OPTION = "--wine-exec"

_SAFE_BOOT_ENV_KEYS = (
	"PATH",
	"HOME",
	"USER",
	"LOGNAME",
	"LANG",
	"LC_ALL",
	"LC_CTYPE",
	"TMPDIR",
	"DISPLAY",
	"WAYLAND_DISPLAY",
	"XAUTHORITY",
	"XDG_RUNTIME_DIR",
	"DBUS_SESSION_BUS_ADDRESS",
	"WINEARCH",
	"WINEESYNC",
	"WINEFSYNC",
	"STEAM_COMPAT_DATA_PATH",
	"STEAM_COMPAT_CLIENT_INSTALL_PATH",
	"STEAM_COMPAT_TOOL_PATHS",
)


@dataclass(frozen=True)
class WineRunner:
	"""Resolved Wine/Proton executable and matching wineserver."""

	wine: str
	wineserver: str | None
	ldLibraryPath: str | None = None
	isProton: bool = False


def addOptions(parser: argparse.ArgumentParser) -> None:
	"""Register Wine setup and wrapper options in ``linda --help`` (handled early in ``linda.py``)."""
	group = parser.add_argument_group(
		"Wine and Proton support",
		f"Configure Wine or Steam Proton prefixes for {branding.NAME} without starting the screen reader.",
	)
	group.add_argument(
		WINE_SETUP_OPTION,
		action="store_true",
		help=f"Configure a Wine or Proton prefix for {branding.NAME} (stages DLLs and auto-start services)",
	)
	group.add_argument(
		WINE_UNSETUP_OPTION,
		action="store_true",
		help=f"Remove {branding.NAME}'s services and controller shims from a Wine or Proton prefix",
	)
	group.add_argument(
		WINE_PREFIX_OPTION,
		metavar="PATH",
		help="Target Wine prefix directory (defaults to STEAM_COMPAT_DATA_PATH/pfx, WINEPREFIX, or ~/.wine)",
	)
	group.add_argument(
		WINE_LOADER_OPTION,
		metavar="PATH",
		help="Wine or Proton wine binary to use when configuring or running the prefix",
	)
	group.add_argument(
		WINE_EXEC_OPTION,
		nargs=argparse.REMAINDER,
		metavar="COMMAND ...",
		help=f"Run a Wine or Proton command (such as Steam's %%command%%) with {branding.NAME} bridge environment",
	)


def resolvePrefix(prefix: str | Path | None = None) -> Path:
	"""Resolve the target Wine prefix path."""
	if prefix is not None:
		raw = str(prefix).strip()
		if not raw:
			raise ValueError("Wine prefix path must not be empty")
	elif compatData := os.environ.get("STEAM_COMPAT_DATA_PATH", "").strip():
		return Path(os.path.abspath(os.path.expanduser(compatData))) / "pfx"
	elif winePrefix := os.environ.get("WINEPREFIX", "").strip():
		raw = winePrefix
	else:
		raw = str(Path.home() / ".wine")
	return Path(os.path.abspath(os.path.expanduser(raw)))


def findCaseInsensitivePath(base: Path, *parts: str) -> Path:
	"""Resolve *parts* below *base* case-insensitively, falling back to exact names."""
	cur = base
	for part in parts:
		target = cur / part
		if target.exists():
			cur = target
			continue
		matched: Path | None = None
		if cur.is_dir():
			low = part.lower()
			try:
				for entry in cur.iterdir():
					if entry.name.lower() == low:
						matched = entry
						break
			except OSError:
				matched = None
		cur = matched if matched is not None else target
	return cur


def _isExecutableFile(path: Path) -> bool:
	try:
		return path.is_file() and os.access(path, os.X_OK)
	except OSError:
		return False


def _wineserverForWine(winePath: str) -> str | None:
	envServer = os.environ.get("WINESERVER", "").strip()
	if envServer:
		expanded = Path(os.path.expanduser(envServer))
		if _isExecutableFile(expanded):
			return str(expanded)
	p = Path(winePath)
	sibling = p.parent / "wineserver"
	if _isExecutableFile(sibling):
		return str(sibling)
	if p.name.endswith("-preloader") and len(p.parents) >= 3:
		cand = p.parents[2] / "bin" / "wineserver"
		if _isExecutableFile(cand):
			return str(cand)
	return shutil.which("wineserver")


def _protonLibPath(toolRoot: Path) -> str | None:
	dirs = [
		str(d)
		for d in (
			toolRoot / "lib64",
			toolRoot / "lib",
			toolRoot / "lib" / "x86_64-linux-gnu",
			toolRoot / "lib" / "i386-linux-gnu",
		)
		if d.is_dir()
	]
	return ":".join(dirs) if dirs else None


def _findProtonRunner(prefix: Path) -> WineRunner | None:
	toolRoots: list[Path] = []
	compatTools = os.environ.get("STEAM_COMPAT_TOOL_PATHS", "").strip()
	if compatTools:
		for entry in compatTools.split(":"):
			if entry:
				toolRoots.append(Path(os.path.expanduser(entry)))

	configInfo = prefix.parent / "config_info"
	if configInfo.is_file():
		try:
			for line in configInfo.read_text(encoding="utf-8", errors="replace").splitlines():
				line = line.strip()
				if not line or not line.startswith("/"):
					continue
				p = Path(line)
				if p.is_dir():
					# Proton config_info often points to .../files/share/fonts or .../files/
					for cand in (p, p.parent, p.parent.parent):
						if (cand / "bin" / "wine").is_file():
							toolRoots.append(cand.parent if cand.name in ("files", "dist") else cand)
							break
		except OSError:
			pass

	for root in toolRoots:
		for sub in ("files", "dist", "."):
			base = root / sub if sub != "." else root
			for binName in ("wine", "wine64"):
				wineBin = base / "bin" / binName
				if _isExecutableFile(wineBin):
					ws = base / "bin" / "wineserver"
					return WineRunner(
						wine=str(wineBin),
						wineserver=str(ws) if _isExecutableFile(ws) else _wineserverForWine(str(wineBin)),
						ldLibraryPath=_protonLibPath(base),
						isProton=True,
					)
	return None


def resolveRunner(prefix: Path, wineLoader: str | Path | None = None) -> WineRunner:
	"""Resolve the Wine or Proton binary and matching wineserver for *prefix*."""
	if wineLoader is not None and str(wineLoader).strip():
		raw = str(wineLoader).strip()
		expanded = os.path.expanduser(raw)
		resolved = expanded if os.path.isabs(expanded) else (shutil.which(expanded) or expanded)
		winePath = Path(resolved)
		if not _isExecutableFile(winePath):
			raise FileNotFoundError(f"Wine loader is not an executable file: {raw}")
		isProton = "proton" in str(winePath).lower()
		libPath = _protonLibPath(winePath.parent.parent) if isProton else None
		return WineRunner(
			wine=str(winePath),
			wineserver=_wineserverForWine(str(winePath)),
			ldLibraryPath=libPath,
			isProton=isProton,
		)

	if (proton := _findProtonRunner(prefix)) is not None:
		return proton

	if envLoader := os.environ.get("WINELOADER", "").strip():
		expanded = os.path.expanduser(envLoader)
		resolved = expanded if os.path.isabs(expanded) else (shutil.which(expanded) or "")
		if resolved and not Path(resolved).name.endswith("-preloader") and _isExecutableFile(Path(resolved)):
			return WineRunner(
				wine=resolved,
				wineserver=_wineserverForWine(resolved),
				isProton="proton" in resolved.lower(),
			)

	for cand in ("wine", "wine64"):
		if found := shutil.which(cand):
			return WineRunner(wine=found, wineserver=_wineserverForWine(found), isProton=False)

	raise FileNotFoundError("Could not find a wine executable on PATH or via WINELOADER")


def _runnerSubprocessEnv(prefix: Path, runner: WineRunner) -> dict[str, str]:
	env: dict[str, str] = {}
	for key in _SAFE_BOOT_ENV_KEYS:
		if key in os.environ:
			env[key] = os.environ[key]
	env["WINEPREFIX"] = str(prefix)
	env["WINELOADER"] = runner.wine
	if runner.wineserver:
		env["WINESERVER"] = runner.wineserver
	env.setdefault("WINEDLLOVERRIDES", "mscoree,mshtml=")
	env.setdefault("WINEDEBUG", "-all")
	if runner.ldLibraryPath:
		existing = env.get("LD_LIBRARY_PATH", "")
		env["LD_LIBRARY_PATH"] = f"{runner.ldLibraryPath}:{existing}" if existing else runner.ldLibraryPath
	return env


def _prefixHasLiveWineserver(prefix: Path) -> bool:
	"""Return whether *prefix* currently has a live ``wineserver`` holding its server lock."""
	try:
		st = os.stat(prefix)
	except OSError:
		return False
	uid = os.getuid()
	serverDirName = f"server-{st.st_dev:x}-{st.st_ino:x}"
	tmpRoots: list[Path] = [Path("/tmp")]
	tmpdir = os.environ.get("TMPDIR", "").strip()
	if tmpdir and os.path.isabs(tmpdir):
		p = Path(tmpdir)
		if p not in tmpRoots:
			tmpRoots.append(p)
	flockReq = struct.pack("hhlli", fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0)
	for root in tmpRoots:
		lockPath = root / f".wine-{uid}" / serverDirName / "lock"
		if not lockPath.is_file():
			continue
		try:
			with open(lockPath, "rb") as f:
				res = fcntl.fcntl(f.fileno(), fcntl.F_GETLK, flockReq)
			lType = struct.unpack("h", res[:2])[0]
			if lType != fcntl.F_UNLCK:
				return True
		except OSError:
			continue
	return False


def _waitOrStopWineserver(
	runner: WineRunner,
	env: dict[str, str],
	*,
	hadLiveServer: bool,
	waitTimeout: float = 15.0,
) -> None:
	"""Wait for *runner*'s ``wineserver`` to exit cleanly; stop it if we started it and it lingers."""
	if not runner.wineserver:
		return
	try:
		subprocess.run(
			[runner.wineserver, "-w"],
			env=env,
			stdin=subprocess.DEVNULL,
			stdout=subprocess.DEVNULL,
			stderr=subprocess.DEVNULL,
			start_new_session=True,
			timeout=waitTimeout,
			check=False,
		)
	except subprocess.TimeoutExpired:
		if not hadLiveServer:
			try:
				subprocess.run(
					[runner.wineserver, "-k"],
					env=env,
					stdin=subprocess.DEVNULL,
					stdout=subprocess.DEVNULL,
					stderr=subprocess.DEVNULL,
					start_new_session=True,
					timeout=5.0,
					check=False,
				)
			except (subprocess.TimeoutExpired, OSError):
				pass
			try:
				subprocess.run(
					[runner.wineserver, "-w"],
					env=env,
					stdin=subprocess.DEVNULL,
					stdout=subprocess.DEVNULL,
					stderr=subprocess.DEVNULL,
					start_new_session=True,
					timeout=5.0,
					check=False,
				)
			except (subprocess.TimeoutExpired, OSError):
				pass


def ensurePrefixInitialized(
	prefix: Path,
	runner: WineRunner,
	*,
	hadLiveServer: bool = False,
) -> bool:
	"""Initialize *prefix* with ``wineboot --init`` if not already initialized.

	Returns ``True`` if initialization was performed, ``False`` if already initialized.
	"""
	systemReg = prefix / "system.reg"
	sys32 = findCaseInsensitivePath(prefix, "drive_c", "windows", "system32")
	if systemReg.is_file() and sys32.is_dir():
		return False

	prefix.mkdir(parents=True, exist_ok=True)
	env = _runnerSubprocessEnv(prefix, runner)
	subprocess.run(
		[runner.wine, "wineboot", "--init"],
		env=env,
		stdin=subprocess.DEVNULL,
		stdout=subprocess.DEVNULL,
		stderr=subprocess.DEVNULL,
		start_new_session=True,
		timeout=90.0,
		check=True,
	)
	_waitOrStopWineserver(runner, env, hadLiveServer=hadLiveServer, waitTimeout=15.0)
	return True


def isElf32Binary(path: str | Path | None) -> bool:
	"""Return whether *path* is a 32-bit ELF executable (e.g. pure 32-bit Wine)."""
	if not path:
		return False
	try:
		with open(path, "rb") as f:
			header = f.read(5)
		return len(header) == 5 and header[:4] == b"\x7fELF" and header[4] == 1
	except OSError:
		return False


def _peMachineArch(path: Path) -> Literal["win64", "win32"] | None:
	"""Return ``"win32"`` or ``"win64"`` from a PE file's COFF machine header, or ``None``."""
	try:
		with open(path, "rb") as f:
			dos = f.read(0x40)
			if len(dos) < 0x40 or dos[:2] != b"MZ":
				return None
			peOffset = int.from_bytes(dos[0x3C:0x40], "little")
			if peOffset < 0x40 or peOffset > 1024 * 1024:
				return None
			f.seek(peOffset)
			hdr = f.read(6)
			if len(hdr) < 6 or hdr[:4] != b"PE\0\0":
				return None
			machine = int.from_bytes(hdr[4:6], "little")
	except OSError:
		return None
	if machine == 0x014C:
		return "win32"
	if machine in (0x8664, 0xAA64):
		return "win64"
	return None


def _system32PeArch(prefix: Path) -> Literal["win64", "win32"] | None:
	"""Infer prefix architecture from ``system32/ntdll.dll`` or ``system32/kernel32.dll``."""
	sys32 = findCaseInsensitivePath(prefix, "drive_c", "windows", "system32")
	if not sys32.is_dir():
		return None
	for dllName in ("ntdll.dll", "kernel32.dll"):
		dllPath = findCaseInsensitivePath(sys32, dllName)
		if dllPath.is_file():
			arch = _peMachineArch(dllPath)
			if arch is not None:
				return arch
	return None


def detectPrefixArch(
	prefix: Path,
	*,
	env: Mapping[str, str] | None = None,
	runnerBin: str | Path | None = None,
) -> Literal["win64", "win32"]:
	"""Detect whether *prefix* is a 64-bit/WoW64 prefix or pure 32-bit prefix."""
	systemReg = prefix / "system.reg"
	if systemReg.is_file():
		try:
			with open(systemReg, encoding="utf-8", errors="replace") as f:
				for _ in range(25):
					line = f.readline()
					if not line:
						break
					stripped = line.strip().lower()
					if stripped == "#arch=win32":
						return "win32"
					if stripped == "#arch=win64":
						return "win64"
		except OSError:
			pass
	if (peArch := _system32PeArch(prefix)) is not None:
		return peArch
	if isElf32Binary(runnerBin):
		return "win32"
	envMap = os.environ if env is None else env
	wineArch = envMap.get("WINEARCH", "").strip().lower()
	if wineArch == "win32":
		return "win32"
	if wineArch == "win64":
		return "win64"
	syswow64 = findCaseInsensitivePath(prefix, "drive_c", "windows", "syswow64")
	if syswow64.is_dir():
		return "win64"
	return "win64"


def fileSha256(path: Path) -> str:
	"""Return lowercase hex SHA-256 digest of *path*."""
	h = hashlib.sha256()
	with open(path, "rb") as f:
		while chunk := f.read(65536):
			h.update(chunk)
	return h.hexdigest()


def atomicStageFile(
	src: Path,
	dest: Path,
	*,
	expectedPreviousHash: str | None = None,
	knownHashes: set[str] | None = None,
	overwriteExisting: bool = True,
) -> tuple[bool, str, bool]:
	"""Atomically stage *src* to *dest* using SHA-256 idempotency.

	Returns ``(changed, digest, skippedThirdParty)``.
	"""
	srcHash = fileSha256(src)
	if dest.is_file():
		destHash = fileSha256(dest)
		if destHash == srcHash:
			return False, srcHash, False
		if not overwriteExisting:
			isManaged = (expectedPreviousHash is not None and destHash == expectedPreviousHash) or (
				knownHashes is not None and destHash in knownHashes
			)
			if not isManaged:
				return False, destHash, True

	dest.parent.mkdir(parents=True, exist_ok=True)
	tmp = dest.parent / f".{dest.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
	try:
		shutil.copyfile(src, tmp)
		os.chmod(tmp, 0o755)
		os.replace(tmp, dest)
	except BaseException:
		try:
			tmp.unlink()
		except OSError:
			pass
		raise
	return True, srcHash, False


def _atomicWriteJson(path: Path, data: object, mode: int = 0o600) -> None:
	path.parent.mkdir(parents=True, exist_ok=True)
	payload = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
	tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
	flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
	if hasattr(os, "O_NOFOLLOW"):
		flags |= os.O_NOFOLLOW
	fd = os.open(tmp, flags, mode)
	try:
		try:
			os.fchmod(fd, mode)
			view = memoryview(payload)
			written = 0
			while written < len(payload):
				written += os.write(fd, view[written:])
		finally:
			os.close(fd)
		os.replace(tmp, path)
	except BaseException:
		try:
			tmp.unlink()
		except OSError:
			pass
		raise


def setupMarkerPath(prefix: Path) -> Path:
	"""Return the path to Linda's per-prefix setup marker JSON."""
	return findCaseInsensitivePath(prefix, "drive_c", "Program Files", "Linda") / SETUP_MARKER_NAME


def readSetupMarker(prefix: Path) -> dict[str, object] | None:
	"""Read the per-prefix setup marker if present and valid."""
	marker = setupMarkerPath(prefix)
	if not marker.is_file():
		return None
	try:
		data = json.loads(marker.read_text(encoding="utf-8"))
		return data if isinstance(data, dict) else None
	except (OSError, ValueError):
		return None


def _writeSetupMarker(prefix: Path, markerData: dict[str, object]) -> None:
	marker = setupMarkerPath(prefix)
	_atomicWriteJson(marker, markerData, mode=0o600)


def installPrefixFiles(
	prefix: Path,
	assets: paths.WineAssetPaths,
	arch: str,
	*,
	installShims: bool = True,
) -> list[Path]:
	"""Idempotently stage bridge/host PE files and controller shims into *prefix*."""
	programFilesLinda = findCaseInsensitivePath(prefix, "drive_c", "Program Files", "Linda")
	programFilesLinda.mkdir(parents=True, exist_ok=True)

	marker = readSetupMarker(prefix) or {}
	prevShims = marker.get("stagedShims")
	prevShimsMap = prevShims if isinstance(prevShims, dict) else {}

	changedFiles: list[Path] = []
	bridgeFiles = (
		assets.bridgeExe,
		assets.helper32Exe,
		assets.hook64Dll,
		assets.hook32Dll,
		assets.browse64Dll,
		assets.browse32Dll,
		assets.ncalrpcHost64Exe,
		assets.ncalrpcHost32Exe,
	)
	for src in bridgeFiles:
		dest = programFilesLinda / src.name
		changed, _digest, _skipped = atomicStageFile(src, dest, overwriteExisting=True)
		if changed:
			changedFiles.append(dest)

	stagedShims: dict[str, str] = dict(prevShimsMap)
	if installShims:
		sys32 = findCaseInsensitivePath(prefix, "drive_c", "windows", "system32")
		shimTargets: list[tuple[Path, Path]] = []
		if arch != "win32":
			syswow64 = findCaseInsensitivePath(prefix, "drive_c", "windows", "syswow64")
			shimTargets.extend(
				[
					(assets.controllerDll64, sys32 / "nvdaControllerClient64.dll"),
					(assets.unsuffixedControllerDll64, sys32 / "nvdaControllerClient.dll"),
					(assets.controllerDll32, syswow64 / "nvdaControllerClient32.dll"),
					(assets.unsuffixedControllerDll32, syswow64 / "nvdaControllerClient.dll"),
				]
			)
		else:
			shimTargets.extend(
				[
					(assets.controllerDll32, sys32 / "nvdaControllerClient32.dll"),
					(assets.unsuffixedControllerDll32, sys32 / "nvdaControllerClient.dll"),
				]
			)
		knownAssetHashes = {
			fileSha256(p)
			for p in (
				assets.controllerDll64,
				assets.controllerDll32,
				assets.unsuffixedControllerDll64,
				assets.unsuffixedControllerDll32,
			)
		}
		for src, dest in shimTargets:
			prevHash = prevShimsMap.get(str(dest))
			changed, digest, skipped = atomicStageFile(
				src,
				dest,
				expectedPreviousHash=prevHash if isinstance(prevHash, str) else None,
				knownHashes=knownAssetHashes,
				overwriteExisting=False,
			)
			if not skipped:
				stagedShims[str(dest)] = digest
			if changed:
				changedFiles.append(dest)

	programDataLinda = findCaseInsensitivePath(prefix, "drive_c", "ProgramData", "Linda")
	programDataLinda.mkdir(parents=True, exist_ok=True)
	try:
		os.chmod(programDataLinda, 0o700)
	except OSError:
		pass

	marker["version"] = SERVICES_VERSION
	marker["arch"] = arch
	marker["stagedShims"] = stagedShims
	_writeSetupMarker(prefix, marker)
	return changedFiles


def _regEscape(value: str) -> str:
	return value.replace("\\", "\\\\").replace('"', '\\"')


def _servicesNeedRegUpdate(prefix: Path, arch: str) -> bool:
	marker = readSetupMarker(prefix)
	if not marker:
		return True
	if marker.get("servicesVersion") != SERVICES_VERSION or not marker.get("servicesRegistered"):
		return True
	if marker.get("servicesArch") != arch:
		return True
	systemReg = prefix / "system.reg"
	if not systemReg.is_file():
		return True
	try:
		text = systemReg.read_text(encoding="utf-8", errors="replace")
	except OSError:
		return True
	if "Services\\\\LindaNcalrpcHost" not in text:
		return True
	return arch != "win32" and "Services\\\\LindaWineBridge" not in text


def _runRegedit(
	prefix: Path,
	runner: WineRunner,
	regText: str,
	*,
	hadLiveServer: bool = False,
) -> None:
	import tempfile

	fd, tmpReg = tempfile.mkstemp(prefix="linda-wine-", suffix=".reg", dir="/tmp")
	try:
		with os.fdopen(fd, "w", encoding="ascii", newline="\r\n") as f:
			f.write(regText)
		env = _runnerSubprocessEnv(prefix, runner)
		subprocess.run(
			[runner.wine, "regedit", "/S", tmpReg],
			env=env,
			stdin=subprocess.DEVNULL,
			stdout=subprocess.DEVNULL,
			stderr=subprocess.DEVNULL,
			start_new_session=True,
			timeout=60.0,
			check=True,
		)
		_waitOrStopWineserver(runner, env, hadLiveServer=hadLiveServer, waitTimeout=15.0)
	finally:
		try:
			os.unlink(tmpReg)
		except OSError:
			pass


def registerPrefixServices(
	prefix: Path,
	runner: WineRunner,
	arch: str,
	*,
	hadLiveServer: bool = False,
) -> bool:
	"""Register ``SERVICE_AUTO_START`` Wine services in *prefix* via a single ``regedit /S`` call."""
	ncalrpcExe = (
		"C:\\Program Files\\Linda\\linda_ncalrpc_host32.exe"
		if arch == "win32"
		else "C:\\Program Files\\Linda\\linda_ncalrpc_host64.exe"
	)

	if not _servicesNeedRegUpdate(prefix, arch):
		return False

	ncalrpcCmd = f'"{ncalrpcExe}" --service'
	lines = [
		"REGEDIT4",
		"",
		"[HKEY_LOCAL_MACHINE\\System\\CurrentControlSet\\Services\\LindaNcalrpcHost]",
		'"Type"=dword:00000110',
		'"Start"=dword:00000002',
		'"ErrorControl"=dword:00000000',
		'"ObjectName"="LocalSystem"',
		'"DisplayName"="Linda NVDA Controller Host"',
		f'"ImagePath"="{_regEscape(ncalrpcCmd)}"',
		"",
	]
	if arch != "win32":
		bridgeCmd = '"C:\\Program Files\\Linda\\linda_wine_bridge64.exe" --service'
		lines.extend(
			[
				"[HKEY_LOCAL_MACHINE\\System\\CurrentControlSet\\Services\\LindaWineBridge]",
				'"Type"=dword:00000110',
				'"Start"=dword:00000002',
				'"ErrorControl"=dword:00000000',
				'"ObjectName"="LocalSystem"',
				'"DisplayName"="Linda Wine Accessibility Bridge"',
				f'"ImagePath"="{_regEscape(bridgeCmd)}"',
				"",
			]
		)
	else:
		lines.extend(
			[
				"[-HKEY_LOCAL_MACHINE\\System\\CurrentControlSet\\Services\\LindaWineBridge]",
				"",
			]
		)

	_runRegedit(prefix, runner, "\n".join(lines), hadLiveServer=hadLiveServer)

	marker = readSetupMarker(prefix) or {}
	marker["version"] = SERVICES_VERSION
	marker["servicesVersion"] = SERVICES_VERSION
	marker["servicesRegistered"] = True
	marker["servicesArch"] = arch
	_writeSetupMarker(prefix, marker)
	return True


def _prefixRegistryPath() -> Path:
	return Path(xdg.userStateDir()) / REGISTRY_FILENAME


def _loadRegisteredPrefixes() -> list[str]:
	regPath = _prefixRegistryPath()
	if not regPath.is_file():
		return []
	try:
		data = json.loads(regPath.read_text(encoding="utf-8"))
		if isinstance(data, dict) and isinstance(data.get("prefixes"), list):
			return [str(p) for p in data["prefixes"] if isinstance(p, str) and p]
	except (OSError, ValueError):
		pass
	return []


def _saveRegisteredPrefixes(prefixes: list[str]) -> None:
	deduped: list[str] = []
	seen: set[str] = set()
	for p in prefixes:
		real = os.path.realpath(p)
		if real not in seen:
			seen.add(real)
			deduped.append(os.path.abspath(p))
	_atomicWriteJson(_prefixRegistryPath(), {"version": 1, "prefixes": deduped}, mode=0o600)


def registerKnownPrefix(prefix: Path) -> None:
	"""Record *prefix* in ``$XDG_STATE_HOME/linda/wine-prefixes.json``."""
	absPrefix = os.path.abspath(prefix)
	realPrefix = os.path.realpath(absPrefix)
	existing = _loadRegisteredPrefixes()
	if any(os.path.realpath(p) == realPrefix for p in existing):
		return
	existing.append(absPrefix)
	_saveRegisteredPrefixes(existing)


def unregisterKnownPrefix(prefix: Path) -> None:
	"""Remove *prefix* from ``$XDG_STATE_HOME/linda/wine-prefixes.json``."""
	realPrefix = os.path.realpath(prefix)
	existing = _loadRegisteredPrefixes()
	filtered = [p for p in existing if os.path.realpath(p) != realPrefix]
	if len(filtered) != len(existing):
		_saveRegisteredPrefixes(filtered)


def mirrorBridgeInfoToPrefix(prefix: Path, infoPath: str | Path) -> bool:
	"""Copy active ``wine-bridge.json`` into ``drive_c/ProgramData/Linda/wine-bridge.json`` (0600)."""
	src = Path(infoPath)
	if not src.is_file():
		return False
	driveC = findCaseInsensitivePath(prefix, "drive_c")
	if not driveC.is_dir():
		return False
	programDataLinda = findCaseInsensitivePath(prefix, "drive_c", "ProgramData", "Linda")
	programDataLinda.mkdir(parents=True, exist_ok=True)
	try:
		os.chmod(programDataLinda, 0o700)
	except OSError:
		pass
	dest = programDataLinda / BRIDGE_INFO_FILENAME
	try:
		payload = src.read_bytes()
	except OSError:
		return False
	tmp = programDataLinda / f".{BRIDGE_INFO_FILENAME}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
	flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
	if hasattr(os, "O_NOFOLLOW"):
		flags |= os.O_NOFOLLOW
	fd = os.open(tmp, flags, 0o600)
	try:
		try:
			os.fchmod(fd, 0o600)
			view = memoryview(payload)
			written = 0
			while written < len(payload):
				written += os.write(fd, view[written:])
		finally:
			os.close(fd)
		os.replace(tmp, dest)
	except BaseException:
		try:
			tmp.unlink()
		except OSError:
			pass
		raise
	return True


def _hostBridgeInfoPath() -> Path | None:
	override = os.environ.get("LINDA_WINE_BRIDGE_INFO", "").strip()
	if override:
		p = Path(override)
		return p if p.is_file() else None
	for envName in ("XDG_RUNTIME_DIR", "WINE_HOST_XDG_RUNTIME_DIR"):
		runtimeDir = os.environ.get(envName, "").strip()
		if runtimeDir and os.path.isabs(runtimeDir):
			p = Path(runtimeDir) / "linda" / BRIDGE_INFO_FILENAME
			if p.is_file():
				return p
	return None


def syncRegisteredPrefixes(infoPath: str | Path) -> None:
	"""Mirror active bridge discovery info to all registered Wine/Proton prefixes."""
	for prefixStr in _loadRegisteredPrefixes():
		prefix = Path(prefixStr)
		if prefix.is_dir():
			try:
				mirrorBridgeInfoToPrefix(prefix, infoPath)
			except OSError:
				pass


def cleanupMirroredBridgeInfo(expectedPid: int | None = None) -> None:
	"""Remove mirrored ``wine-bridge.json`` from registered prefixes when owned by this process."""
	pidToMatch = os.getpid() if expectedPid is None else expectedPid
	for prefixStr in _loadRegisteredPrefixes():
		prefix = Path(prefixStr)
		dest = findCaseInsensitivePath(prefix, "drive_c", "ProgramData", "Linda", BRIDGE_INFO_FILENAME)
		if not dest.is_file():
			continue
		try:
			data = json.loads(dest.read_text(encoding="utf-8"))
			if isinstance(data, dict) and data.get("pid") == pidToMatch:
				dest.unlink()
		except (OSError, ValueError):
			pass


def setupPrefix(
	prefix: str | Path | None = None,
	*,
	wineLoader: str | Path | None = None,
	installShims: bool = True,
	registerServices: bool = True,
) -> dict[str, object]:
	"""Perform complete, idempotent single-step setup of a Wine/Proton prefix."""
	assets = paths.resolveWineAssets()
	if assets is None:
		raise FileNotFoundError(
			"Linda Wine PE binaries were not found. Build them with 'make -C wine all' or set LINDA_WINE_DIR."
		)
	resolvedPrefix = resolvePrefix(prefix)
	runner = resolveRunner(resolvedPrefix, wineLoader)
	hadLiveServer = _prefixHasLiveWineserver(resolvedPrefix)
	initialized = ensurePrefixInitialized(resolvedPrefix, runner, hadLiveServer=hadLiveServer)
	arch = detectPrefixArch(resolvedPrefix, runnerBin=runner.wineserver or runner.wine)
	changedFiles = installPrefixFiles(resolvedPrefix, assets, arch, installShims=installShims)
	servicesUpdated = False
	if registerServices:
		servicesUpdated = registerPrefixServices(resolvedPrefix, runner, arch, hadLiveServer=hadLiveServer)
	else:
		marker = readSetupMarker(resolvedPrefix) or {}
		marker.setdefault("version", SERVICES_VERSION)
		_writeSetupMarker(resolvedPrefix, marker)
	registerKnownPrefix(resolvedPrefix)
	if (activeInfo := _hostBridgeInfoPath()) is not None:
		mirrorBridgeInfoToPrefix(resolvedPrefix, activeInfo)

	return {
		"prefix": str(resolvedPrefix),
		"arch": arch,
		"wine": runner.wine,
		"wineserver": runner.wineserver,
		"isProton": runner.isProton,
		"initializedPrefix": initialized,
		"changedFiles": [str(p) for p in changedFiles],
		"servicesUpdated": servicesUpdated,
	}


def unsetupPrefix(
	prefix: str | Path | None = None,
	*,
	wineLoader: str | Path | None = None,
) -> dict[str, object]:
	"""Remove Linda's services, staged binaries, and Linda-owned DLL shims from *prefix*."""
	resolvedPrefix = resolvePrefix(prefix)
	marker = readSetupMarker(resolvedPrefix) or {}
	removedFiles: list[str] = []
	removedServices = False

	if (resolvedPrefix / "system.reg").is_file():
		try:
			hadLiveServer = _prefixHasLiveWineserver(resolvedPrefix)
			runner = resolveRunner(resolvedPrefix, wineLoader)
			_runRegedit(
				resolvedPrefix,
				runner,
				"REGEDIT4\n\n"
				"[-HKEY_LOCAL_MACHINE\\System\\CurrentControlSet\\Services\\LindaWineBridge]\n\n"
				"[-HKEY_LOCAL_MACHINE\\System\\CurrentControlSet\\Services\\LindaNcalrpcHost]\n",
				hadLiveServer=hadLiveServer,
			)
			removedServices = True
		except (FileNotFoundError, subprocess.SubprocessError, OSError):
			pass

	knownHashes: set[str] = set()
	if (assets := paths.resolveWineAssets()) is not None:
		for p in (
			assets.controllerDll64,
			assets.controllerDll32,
			assets.unsuffixedControllerDll64,
			assets.unsuffixedControllerDll32,
		):
			if p.is_file():
				knownHashes.add(fileSha256(p))

	stagedShims = marker.get("stagedShims")
	if isinstance(stagedShims, dict):
		for destStr, expectedHash in stagedShims.items():
			dest = Path(destStr)
			if not dest.is_file():
				continue
			try:
				actual = fileSha256(dest)
				if actual == expectedHash or actual in knownHashes:
					dest.unlink()
					removedFiles.append(str(dest))
			except OSError:
				pass

	programFilesLinda = findCaseInsensitivePath(resolvedPrefix, "drive_c", "Program Files", "Linda")
	if programFilesLinda.is_dir():
		shutil.rmtree(programFilesLinda, ignore_errors=True)
		removedFiles.append(str(programFilesLinda))

	programDataLinda = findCaseInsensitivePath(resolvedPrefix, "drive_c", "ProgramData", "Linda")
	if programDataLinda.is_dir():
		shutil.rmtree(programDataLinda, ignore_errors=True)
		removedFiles.append(str(programDataLinda))

	unregisterKnownPrefix(resolvedPrefix)
	return {
		"prefix": str(resolvedPrefix),
		"removedServices": removedServices,
		"removedPaths": removedFiles,
	}


def _hostLindaRuntimeDir() -> Path:
	xdgRuntime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
	if xdgRuntime and os.path.isabs(xdgRuntime):
		runtimeDir = Path(xdgRuntime) / "linda"
	else:
		runtimeDir = Path(xdg.cacheHome()) / "linda-runtime" / "linda"
	try:
		runtimeDir.mkdir(parents=True, exist_ok=True)
		os.chmod(runtimeDir, 0o700)
	except OSError:
		pass
	return runtimeDir


def _appendColonPath(existing: str, item: str) -> str:
	parts = [p for p in existing.split(":") if p]
	if item not in parts:
		parts.append(item)
	return ":".join(parts)


def _prependWinePath(existing: str, winDir: str) -> str:
	parts = [p for p in existing.split(";") if p]
	if winDir not in parts:
		parts.insert(0, winDir)
	return ";".join(parts)


_PV_RESERVED_ROOTS = ("/usr/", "/lib/", "/lib64/", "/bin/", "/sbin/", "/etc/", "/var/")


def _stageBinariesToDir(destDir: Path, assets: paths.WineAssetPaths) -> Path | None:
	"""Copy Linda's Wine PE binaries idempotently into *destDir*, returning *destDir* on success."""
	try:
		destDir.mkdir(parents=True, exist_ok=True)
		for src in (
			assets.bridgeExe,
			assets.helper32Exe,
			assets.hook64Dll,
			assets.hook32Dll,
			assets.browse64Dll,
			assets.browse32Dll,
			assets.ncalrpcHost64Exe,
			assets.ncalrpcHost32Exe,
		):
			atomicStageFile(src, destDir / src.name, overwriteExisting=True)
		return destDir
	except OSError:
		return None


def wrapWineCommand(
	argv: list[str],
	*,
	prefix: str | Path | None = None,
	wineLoader: str | Path | None = None,
) -> NoReturn:
	"""Prepare container/Proton environment and exec *argv* via ``os.execvp``."""
	if not argv:
		print("linda: --wine-exec requires a command to run", file=sys.stderr, flush=True)
		sys.exit(2)

	if wineLoader is not None:
		loaderStr = str(wineLoader).strip()
		if not loaderStr:
			print(f"linda: {WINE_LOADER_OPTION} must not be empty", file=sys.stderr, flush=True)
			sys.exit(2)
		os.environ["WINELOADER"] = os.path.expanduser(loaderStr)

	try:
		resolvedPrefix = resolvePrefix(prefix)
	except ValueError as exc:
		print(f"linda: {exc}", file=sys.stderr, flush=True)
		sys.exit(2)

	assets = paths.resolveWineAssets()
	hostXdgRuntime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
	presetHostXdg = os.environ.get("WINE_HOST_XDG_RUNTIME_DIR", "").strip()
	if hostXdgRuntime and os.path.isabs(hostXdgRuntime):
		runtimeDir = _hostLindaRuntimeDir()
		os.environ["WINE_HOST_XDG_RUNTIME_DIR"] = str(runtimeDir.parent)
	elif presetHostXdg and os.path.isabs(presetHostXdg):
		runtimeDir = Path(presetHostXdg) / "linda"
		try:
			runtimeDir.mkdir(parents=True, exist_ok=True)
			os.chmod(runtimeDir, 0o700)
		except OSError:
			pass
	else:
		runtimeDir = _hostLindaRuntimeDir()
		os.environ["WINE_HOST_XDG_RUNTIME_DIR"] = str(runtimeDir.parent)

	os.environ["PRESSURE_VESSEL_FILESYSTEMS_RO"] = _appendColonPath(
		os.environ.get("PRESSURE_VESSEL_FILESYSTEMS_RO", ""),
		str(runtimeDir),
	)
	if assets is not None:
		winBinDir = f"Z:{assets.binDir}"
		os.environ["WINEPATH"] = _prependWinePath(os.environ.get("WINEPATH", ""), winBinDir)

	os.environ["WINEPREFIX"] = str(resolvedPrefix)
	if prefix is not None:
		os.environ.pop("STEAM_COMPAT_DATA_PATH", None)

	programDataLinda = findCaseInsensitivePath(resolvedPrefix, "drive_c", "ProgramData", "Linda")
	driveC = findCaseInsensitivePath(resolvedPrefix, "drive_c")
	if assets is not None:
		arch = detectPrefixArch(resolvedPrefix)
		stagedBinDir: Path | None = None
		if driveC.is_dir():
			hasSys32 = findCaseInsensitivePath(resolvedPrefix, "drive_c", "windows", "system32").is_dir()
			try:
				installPrefixFiles(resolvedPrefix, assets, arch, installShims=hasSys32)
				stagedBinDir = findCaseInsensitivePath(resolvedPrefix, "drive_c", "Program Files", "Linda")
			except OSError:
				stagedBinDir = None
			if hasSys32:
				try:
					registerKnownPrefix(resolvedPrefix)
				except OSError:
					pass
			if stagedBinDir is not None and stagedBinDir.is_dir():
				os.environ["WINEPATH"] = _prependWinePath(
					os.environ.get("WINEPATH", ""),
					"C:\\Program Files\\Linda",
				)
		if stagedBinDir is None:
			cacheBinDir = Path(xdg.cacheHome()) / "linda" / "wine-bin"
			stagedBinDir = _stageBinariesToDir(cacheBinDir, assets)
			if stagedBinDir is not None:
				os.environ["PRESSURE_VESSEL_FILESYSTEMS_RO"] = _appendColonPath(
					os.environ.get("PRESSURE_VESSEL_FILESYSTEMS_RO", ""),
					str(stagedBinDir),
				)
			else:
				stagedBinDir = assets.binDir
				binStr = str(assets.binDir)
				if not binStr.startswith(_PV_RESERVED_ROOTS):
					os.environ["PRESSURE_VESSEL_FILESYSTEMS_RO"] = _appendColonPath(
						os.environ.get("PRESSURE_VESSEL_FILESYSTEMS_RO", ""),
						binStr,
					)
		# Proton starts PROTON_REMOTE_DEBUG_CMD inside pressure-vessel via its own wine binary and
		# stops it when the game exits; running our bridge with --system --with-ncalrpc activates both
		# UI accessibility and NVDA Controller Client without requiring --setup-wine (issue #107).
		if arch == "win32":
			helperExe = stagedBinDir / "linda_ncalrpc_host32.exe"
			debugArgs = [str(helperExe), "--system"]
		else:
			helperExe = stagedBinDir / "linda_wine_bridge64.exe"
			debugArgs = [str(helperExe), "--system", "--with-ncalrpc"]
		if helperExe.is_file():
			os.environ.setdefault("PROTON_REMOTE_DEBUG_CMD", shlex.join(debugArgs))

	if (activeInfo := _hostBridgeInfoPath()) is not None and (
		programDataLinda.is_dir() or readSetupMarker(resolvedPrefix) is not None or driveC.is_dir()
	):
		try:
			mirrorBridgeInfoToPrefix(resolvedPrefix, activeInfo)
		except OSError:
			pass

	try:
		os.execvp(argv[0], argv)
	except OSError as exc:
		print(f"linda: failed to execute {argv[0]!r}: {exc}", file=sys.stderr, flush=True)
		sys.exit(127)


def cliMain(argv: list[str]) -> NoReturn:
	"""CLI entry point for ``linda --setup-wine`` and ``linda --unsetup-wine``."""
	parser = argparse.ArgumentParser(prog="linda", add_help=False)
	modeGroup = parser.add_mutually_exclusive_group()
	modeGroup.add_argument(WINE_SETUP_OPTION, action="store_true")
	modeGroup.add_argument(WINE_UNSETUP_OPTION, action="store_true")
	parser.add_argument(WINE_PREFIX_OPTION, dest="winePrefix", default=None)
	parser.add_argument(WINE_LOADER_OPTION, dest="wineLoader", default=None)
	parser.add_argument("--no-shims", action="store_true")
	parser.add_argument("--no-services", action="store_true")
	parser.add_argument("--json", action="store_true", dest="jsonOut")
	parser.add_argument("positionalPrefix", nargs="?", default=None)

	try:
		args = parser.parse_args(argv)
	except SystemExit as e:
		sys.exit(e.code if isinstance(e.code, int) else 2)

	if args.positionalPrefix is not None and args.winePrefix is not None:
		print(
			"linda: specify the prefix either positionally or with --wine-prefix, not both",
			file=sys.stderr,
			flush=True,
		)
		sys.exit(2)
	if args.winePrefix is not None and not args.winePrefix.strip():
		print(f"linda: {WINE_PREFIX_OPTION} must not be empty", file=sys.stderr, flush=True)
		sys.exit(2)
	if args.positionalPrefix is not None and not args.positionalPrefix.strip():
		print("linda: prefix path must not be empty", file=sys.stderr, flush=True)
		sys.exit(2)
	if args.wineLoader is not None and not args.wineLoader.strip():
		print(f"linda: {WINE_LOADER_OPTION} must not be empty", file=sys.stderr, flush=True)
		sys.exit(2)

	targetPrefix = args.winePrefix if args.winePrefix is not None else args.positionalPrefix
	try:
		if getattr(args, "unsetup_wine", False):
			result = unsetupPrefix(targetPrefix, wineLoader=args.wineLoader)
		else:
			result = setupPrefix(
				targetPrefix,
				wineLoader=args.wineLoader,
				installShims=not args.no_shims,
				registerServices=not args.no_services,
			)
	except Exception as e:  # noqa: BLE001
		if args.jsonOut:
			print(json.dumps({"ok": False, "error": str(e)}), flush=True)
		else:
			print(f"linda: {e}", file=sys.stderr, flush=True)
		sys.exit(1)

	if args.jsonOut:
		print(json.dumps({"ok": True, **result}), flush=True)
	else:
		if getattr(args, "unsetup_wine", False):
			print(f"Removed Linda Wine setup from {result['prefix']}.", flush=True)
		else:
			print(
				f"Configured Wine prefix {result['prefix']} ({result['arch']}) using {result['wine']}.",
				flush=True,
			)
	sys.exit(0)


def execMain(argv: list[str]) -> NoReturn:
	"""CLI entry point for ``linda --wine-exec``."""
	prefix: str | None = None
	wineLoader: str | None = None
	idx = 0
	while idx < len(argv):
		arg = argv[idx]
		if arg == "--":
			idx += 1
			break
		if arg == WINE_EXEC_OPTION:
			idx += 1
			continue
		if arg == WINE_PREFIX_OPTION:
			if idx + 1 >= len(argv):
				print(f"linda: {WINE_PREFIX_OPTION} requires a path argument", file=sys.stderr, flush=True)
				sys.exit(2)
			prefix = argv[idx + 1]
			if not prefix.strip():
				print(f"linda: {WINE_PREFIX_OPTION} must not be empty", file=sys.stderr, flush=True)
				sys.exit(2)
			idx += 2
			continue
		if arg.startswith(f"{WINE_PREFIX_OPTION}="):
			prefix = arg.split("=", 1)[1]
			if not prefix.strip():
				print(f"linda: {WINE_PREFIX_OPTION} must not be empty", file=sys.stderr, flush=True)
				sys.exit(2)
			idx += 1
			continue
		if arg == WINE_LOADER_OPTION:
			if idx + 1 >= len(argv):
				print(f"linda: {WINE_LOADER_OPTION} requires a path argument", file=sys.stderr, flush=True)
				sys.exit(2)
			wineLoader = argv[idx + 1]
			if not wineLoader.strip():
				print(f"linda: {WINE_LOADER_OPTION} must not be empty", file=sys.stderr, flush=True)
				sys.exit(2)
			idx += 2
			continue
		if arg.startswith(f"{WINE_LOADER_OPTION}="):
			wineLoader = arg.split("=", 1)[1]
			if not wineLoader.strip():
				print(f"linda: {WINE_LOADER_OPTION} must not be empty", file=sys.stderr, flush=True)
				sys.exit(2)
			idx += 1
			continue
		break

	wrapWineCommand(argv[idx:], prefix=prefix, wineLoader=wineLoader)
