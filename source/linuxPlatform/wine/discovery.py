"""Automatic host-side Wine/Proton prefix discovery, DLL staging, and bridge lifecycle."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from logHandler import log

from linuxPlatform import displayServer

from . import paths, setup

if TYPE_CHECKING:
	from .server import WineBridgeServer

SCAN_INTERVAL = 0.25
SETUP_SERVICE_GRACE = 2.5
IDLE_CLEANUP_GRACE = 5.0
SHORT_LIVED_HELPER_SEC = 2.0
INITIAL_BACKOFF = 2.0
MAX_BACKOFF = 60.0

_SERVER_DIR_RE = re.compile(r"^server-([0-9a-fA-F]+)-([0-9a-fA-F]+)$")

_LINDA_BRIDGE_EXES = frozenset({"linda_wine_bridge64.exe"})
_LINDA_HELPER_EXES = frozenset(
	{
		"linda_wine_bridge64.exe",
		"linda_wine_helper32.exe",
		"linda_ncalrpc_host64.exe",
		"linda_ncalrpc_host32.exe",
	}
)
_LINDA_NCALRPC_EXES = frozenset({"linda_ncalrpc_host64.exe", "linda_ncalrpc_host32.exe"})
_WINE_DAEMON_EXES = frozenset(
	{
		"services.exe",
		"winedevice.exe",
		"plugplay.exe",
		"rpcss.exe",
		"svchost.exe",
		"conhost.exe",
		"winemenubuilder.exe",
	}
)

_WINE_CLIENT_COMMS = frozenset({"wine", "wine64", "wine-preloader", "wine64-preloader"})
_WINE_WRAPPER_ENV_KEYS = (
	"WINEPREFIX",
	"WINELOADER",
	"STEAM_COMPAT_DATA_PATH",
	"PROTON_VERSION",
	"LUTRIS_GAME_UUID",
)

_COPY_ENV_KEYS = (
	"WINESERVER",
	"WINELOADER",
	"WINEARCH",
	"LD_LIBRARY_PATH",
	"WINEDLLPATH",
	"WINEDLLOVERRIDES",
	"WINEESYNC",
	"WINEFSYNC",
	"WINEDEBUG",
	"STEAM_COMPAT_DATA_PATH",
	"STEAM_COMPAT_CLIENT_INSTALL_PATH",
	"STEAM_COMPAT_TOOL_PATHS",
	"DISPLAY",
	"WAYLAND_DISPLAY",
	"XAUTHORITY",
	"DBUS_SESSION_BUS_ADDRESS",
	"XDG_RUNTIME_DIR",
	"LC_ALL",
	"LANG",
	"LC_CTYPE",
	"HOME",
	"USER",
	"PATH",
	"TMPDIR",
)


def _isTruthy(value: str | None) -> bool:
	return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _isSecureMode() -> bool:
	try:
		import globalVars

		return bool(getattr(getattr(globalVars, "appArgs", None), "secure", False))
	except Exception:  # noqa: BLE001
		return False


def shouldEnableDiscovery() -> bool:
	"""Return whether automatic host-side Wine prefix discovery should run."""
	if os.environ.get("LINDA_WINE_BRIDGE", "").strip().lower() == "off":
		return False
	if _isSecureMode():
		return False
	if _isTruthy(os.environ.get("LINDA_WINE_DISABLE_DISCOVERY")):
		return False
	return not (
		os.environ.get("LINDA_WINE_BRIDGE_INFO", "").strip()
		and not _isTruthy(os.environ.get("LINDA_WINE_FORCE_DISCOVERY"))
	)


@dataclass(frozen=True)
class _ProcEntry:
	pid: int
	comm: str
	exe: str
	cmdline: list[str]
	env: dict[str, str]
	isWineserver: bool
	lindaExe: str | None
	mntNs: str | None
	envReadable: bool = True


@dataclass
class DiscoveredPrefix:
	"""Resolved live Wine/Proton prefix and matching runner metadata."""

	prefixReal: str
	prefixRaw: str
	arch: str
	wineBin: str
	wineServerBin: str | None
	runnerEnv: dict[str, str]
	wineserverPid: int | None = None
	clientPids: list[int] = field(default_factory=list)
	hasActiveWindow: bool = False
	hasUnmanagedBridge: bool = False
	hasUnmanagedNcalrpc: bool = False
	hasNonLindaClient: bool = False
	mountIsolated: bool = False
	nsenterPrefix: list[str] = field(default_factory=list)


@dataclass
class _ManagedPrefixState:
	prefixReal: str
	firstSeenAt: float
	lastActiveClientAt: float
	bridgeProc: subprocess.Popen[bytes] | None = None
	ncalrpcProc: subprocess.Popen[bytes] | None = None
	bridgeSpawnedAt: float = 0.0
	ncalrpcSpawnedAt: float = 0.0
	failures: int = 0
	backoffUntil: float = 0.0
	warnedIsolation: bool = False
	warnedWin32: bool = False


def _readBytes(path: str) -> bytes | None:
	try:
		with open(path, "rb") as f:
			return f.read()
	except OSError:
		return None


def _readLinkSafe(path: str) -> str:
	try:
		return os.readlink(path).removesuffix(" (deleted)")
	except OSError:
		return ""


def _readStatState(pid: int) -> str | None:
	raw = _readBytes(f"/proc/{pid}/stat")
	if not raw:
		return None
	tail = raw.rpartition(b")")[2].split()
	if not tail:
		return None
	return tail[0].decode("ascii", errors="replace")


def _parseEnviron(raw: bytes | None) -> dict[str, str]:
	if not raw:
		return {}
	env: dict[str, str] = {}
	for item in raw.split(b"\0"):
		if not item or b"=" not in item:
			continue
		kBytes, vBytes = item.split(b"=", 1)
		key = kBytes.decode("utf-8", errors="surrogateescape")
		val = vBytes.decode("utf-8", errors="surrogateescape")
		env[key] = val
	return env


def _parseCmdline(raw: bytes | None) -> list[str]:
	if not raw:
		return []
	return [os.fsdecode(part) for part in raw.removesuffix(b"\0").split(b"\0") if part]


def _extractLindaExe(cmdline: list[str], comm: str) -> str | None:
	for arg in cmdline:
		base = os.path.basename(arg.replace("\\", "/")).lower()
		if base in _LINDA_HELPER_EXES:
			return base
	lowComm = comm.lower()
	for candidate in _LINDA_HELPER_EXES:
		if lowComm and candidate.startswith(lowComm):
			return candidate
	return None


def _isWineDaemonEntry(entry: _ProcEntry) -> bool:
	names = [os.path.basename(arg.replace("\\", "/")).lower() for arg in entry.cmdline]
	if entry.comm:
		names.append(entry.comm.lower())
	if any(name in _WINE_DAEMON_EXES for name in names):
		return True
	if any(name == "explorer.exe" for name in names):
		return any(arg.lower() == "/desktop" for arg in entry.cmdline)
	return False


def _isWineProcess(
	comm: str,
	exe: str,
	cmdline: list[str],
	env: dict[str, str],
	*,
	envReadable: bool = True,
) -> tuple[bool, bool]:
	"""Return ``(is_wine_process, is_wineserver)``."""
	exeBase = os.path.basename(exe).lower()
	commLow = comm.lower()
	if commLow == "wineserver" or exeBase.startswith("wineserver"):
		return True, True
	if commLow in _WINE_CLIENT_COMMS or exeBase.startswith("wine"):
		return True, False
	exeLow = exe.lower()
	if "/proton" in exeLow or "/runners/wine" in exeLow:
		return True, False
	hasExeArg = any(arg.lower().endswith(".exe") for arg in cmdline)
	hasWineEnv = any(env.get(k) for k in _WINE_WRAPPER_ENV_KEYS) or any(k.startswith("BOTTLES_") for k in env)
	hasWinDriveArg = any(len(arg) >= 3 and arg[0].isalpha() and arg[1:3] in (":\\", ":/") for arg in cmdline)
	if hasExeArg and (
		hasWineEnv
		or hasWinDriveArg
		or (not env and (commLow.endswith(".exe") or not exe))
		or (not envReadable and not exe)
	):
		return True, False
	return False, False


def _liveUnixSockets() -> set[str]:
	sockets: set[str] = set()
	raw = _readBytes("/proc/net/unix")
	if not raw:
		return sockets
	for line in raw.splitlines()[1:]:
		parts = line.split(None, 7)
		if len(parts) >= 8:
			path = os.fsdecode(parts[7]).strip()
			if path.startswith("/"):
				sockets.add(path)
	return sockets


def _wineserverFdTargets(pid: int) -> list[str]:
	targets: list[str] = []
	fdDir = f"/proc/{pid}/fd"
	try:
		names = os.listdir(fdDir)
	except OSError:
		return targets
	for name in names:
		target = _readLinkSafe(f"{fdDir}/{name}")
		if target:
			targets.append(target)
	return targets


def _liveLocksForPids(
	wineserverPids: set[int],
) -> tuple[dict[tuple[int, int, int], int], dict[int, list[tuple[int, int, int, int]]]]:
	"""Return ``({(maj, min, ino): pid}, {ino: [(maj, min, ino, pid), ...]})`` from ``/proc/locks``."""
	byDevIno: dict[tuple[int, int, int], int] = {}
	byIno: dict[int, list[tuple[int, int, int, int]]] = {}
	if not wineserverPids:
		return byDevIno, byIno
	raw = _readBytes("/proc/locks")
	if not raw:
		return byDevIno, byIno
	for line in raw.decode("ascii", errors="replace").splitlines():
		parts = line.split()
		if len(parts) < 6:
			continue
		try:
			pid = int(parts[4])
		except ValueError:
			continue
		if pid not in wineserverPids:
			continue
		devIno = parts[5].split(":")
		if len(devIno) != 3:
			continue
		try:
			maj = int(devIno[0], 16)
			minor = int(devIno[1], 16)
			ino = int(devIno[2], 10)
		except ValueError:
			continue
		byDevIno[(maj, minor, ino)] = pid
		byIno.setdefault(ino, []).append((maj, minor, ino, pid))
	return byDevIno, byIno


def _liveLockInodesByPid(wineserverPids: set[int]) -> dict[tuple[int, int, int], int]:
	"""Return ``{(major, minor, ino): pid}`` from ``/proc/locks`` for live wineserver PIDs."""
	byDevIno, _ = _liveLocksForPids(wineserverPids)
	return byDevIno


def _liveWineServerSocketStats(
	wineserverPids: list[int],
) -> tuple[set[tuple[int, int]], dict[int, tuple[int, int]]]:
	"""Return ``(live_dev_ino_set, ws_pid_to_dev_ino)`` from ``.wine-<uid>/server-*`` dirs."""
	uid = os.getuid()
	wsSet = set(wineserverPids)
	locksByDevIno, locksByIno = _liveLocksForPids(wsSet)
	liveSockets = _liveUnixSockets()
	wsFdTargets: dict[int, set[str]] = {}
	wsCwds: dict[int, str] = {}
	for wsPid in wineserverPids:
		targets = set(_wineserverFdTargets(wsPid))
		wsFdTargets[wsPid] = targets
		for target in targets:
			if target.startswith("/"):
				liveSockets.add(target)
		cwd = _readLinkSafe(f"/proc/{wsPid}/cwd")
		if cwd:
			wsCwds[wsPid] = cwd

	tmpRoots: list[Path] = [Path("/tmp")]
	tmpdir = os.environ.get("TMPDIR", "").strip()
	if tmpdir and os.path.isabs(tmpdir):
		p = Path(tmpdir)
		if p not in tmpRoots:
			tmpRoots.append(p)

	liveStats: set[tuple[int, int]] = set()
	wsToStat: dict[int, tuple[int, int]] = {}
	for root in tmpRoots:
		wineTmp = root / f".wine-{uid}"
		if not wineTmp.is_dir() or wineTmp.is_symlink():
			continue
		try:
			for entry in wineTmp.iterdir():
				if not entry.is_dir():
					continue
				match = _SERVER_DIR_RE.fullmatch(entry.name)
				if match is None:
					continue
				pair = (int(match.group(1), 16), int(match.group(2), 16))
				entryStr = str(entry)
				entryReal = os.path.realpath(entry)
				lockPath = entry / "lock"
				lockStr = str(lockPath)
				lockReal = os.path.realpath(lockPath)
				matchedPid: int | None = None
				if lockPath.is_file():
					try:
						lst = os.lstat(lockPath)
						lockKey = (os.major(lst.st_dev), os.minor(lst.st_dev), lst.st_ino)
						if (ownerPid := locksByDevIno.get(lockKey)) is not None:
							matchedPid = ownerPid
						elif lst.st_uid == uid and (inoMatches := locksByIno.get(lst.st_ino)):
							# On Btrfs subvolumes, os.lstat(lock).st_dev (anonymous bdev) differs
							# from /proc/locks s_dev, so match on lock inode + wineserver PID.
							for _maj, _min, _ino, candPid in inoMatches:
								candCwd = wsCwds.get(candPid, "")
								if candCwd and candCwd not in (entryStr, entryReal):
									continue
								candFds = wsFdTargets.get(candPid, set())
								hasServerLockFd = any(
									t.endswith("/lock") and "/server-" in t for t in candFds
								)
								if hasServerLockFd and lockStr not in candFds and lockReal not in candFds:
									continue
								matchedPid = candPid
								break
					except OSError:
						pass
				if matchedPid is not None:
					liveStats.add(pair)
					wsToStat[matchedPid] = pair
					continue

				for wsPid in wineserverPids:
					candCwd = wsCwds.get(wsPid, "")
					candFds = wsFdTargets.get(wsPid, set())
					if (
						candCwd in (entryStr, entryReal)
						or lockStr in candFds
						or lockReal in candFds
						or entryStr in candFds
						or entryReal in candFds
					):
						liveStats.add(pair)
						wsToStat[wsPid] = pair
						matchedPid = wsPid
						break
				if matchedPid is not None:
					continue

				sockPath = entry / "socket"
				sockStr = str(sockPath)
				sockReal = os.path.realpath(sockPath)
				if sockStr in liveSockets or sockReal in liveSockets:
					liveStats.add(pair)
		except OSError:
			continue
	return liveStats, wsToStat


def _findPrefixesBySocketStats(
	liveSocketStats: set[tuple[int, int]],
	cache: dict[tuple[int, int], str],
) -> dict[tuple[int, int], str]:
	"""Locate prefix directories matching live ``(st_dev, st_ino)`` when ``/proc/pid/environ`` is restricted."""
	if not liveSocketStats:
		return {}
	uid = os.getuid()
	matched: dict[tuple[int, int], str] = {}
	missing: set[tuple[int, int]] = set()
	for key in liveSocketStats:
		cached = cache.get(key)
		if cached and Path(cached).is_dir():
			try:
				st = os.stat(cached)
				if (st.st_dev, st.st_ino) == key:
					matched[key] = cached
					continue
			except OSError:
				pass
		missing.add(key)

	if not missing:
		return matched

	def _checkCandidate(path: Path) -> None:
		if not missing:
			return
		try:
			st = os.stat(path)
		except OSError:
			return
		pair = (st.st_dev, st.st_ino)
		if pair in missing:
			resolved = str(path)
			matched[pair] = resolved
			cache[pair] = resolved
			missing.discard(pair)

	candidates: list[Path] = [Path.home() / ".wine"]
	if envPrefix := os.environ.get("WINEPREFIX", "").strip():
		candidates.append(Path(os.path.expanduser(envPrefix)))
	if compat := os.environ.get("STEAM_COMPAT_DATA_PATH", "").strip():
		candidates.append(Path(os.path.expanduser(compat)) / "pfx")
	for regPrefix in setup._loadRegisteredPrefixes():
		candidates.append(Path(regPrefix))
	for cand in candidates:
		_checkCandidate(cand)
		if not missing:
			return matched

	# Shallow scan of /tmp and $TMPDIR (max depth 4) for uid-owned prefix directories
	scanRoots: list[Path] = [Path("/tmp")]
	tmpdir = os.environ.get("TMPDIR", "").strip()
	if tmpdir and os.path.isabs(tmpdir):
		p = Path(tmpdir)
		if p not in scanRoots:
			scanRoots.append(p)

	def _walkShallow(directory: Path, depth: int) -> None:
		if not missing or depth > 4:
			return
		try:
			with os.scandir(directory) as it:
				for item in it:
					if not missing:
						return
					if item.name.startswith(".wine-") or item.name in ("drive_c", "dosdevices"):
						continue
					try:
						if item.is_symlink() or not item.is_dir(follow_symlinks=False):
							continue
						st = item.stat(follow_symlinks=False)
						if st.st_uid != uid:
							continue
					except OSError:
						continue
					pair = (st.st_dev, st.st_ino)
					if pair in missing:
						matched[pair] = item.path
						cache[pair] = item.path
						missing.discard(pair)
						continue
					_walkShallow(Path(item.path), depth + 1)
		except OSError:
			return

	for root in scanRoots:
		_walkShallow(root, 1)
		if not missing:
			break
	return matched


def _activeWindowPid() -> int | None:
	try:
		from . import arbitrator

		kind = displayServer.kind()
		if kind == "x11":
			info = arbitrator._x11ActiveWindowInfo()
			if info is not None and info[0]:
				return int(info[0])
		elif kind == "wayland" and displayServer.compositor() == "sway":
			tree = arbitrator._swayQueryTree()
			if tree is not None:
				focused = arbitrator._findSwayFocusedNode(tree)
				if focused is not None and isinstance(focused.get("pid"), int):
					return int(focused["pid"])
	except Exception as e:  # noqa: BLE001
		log.debug(f"Wine discovery: active window query unavailable: {e}")
	return None


def _prefixFromWineserverProc(pid: int) -> str | None:
	cwd = _readLinkSafe(f"/proc/{pid}/cwd")
	if cwd and ((Path(cwd) / "system.reg").is_file() or (Path(cwd) / "drive_c").is_dir()):
		return cwd
	for target in _wineserverFdTargets(pid):
		for marker in ("/system.reg", "/user.reg", "/userdef.reg", "/drive_c/", "/dosdevices/"):
			if marker in target:
				cand = target.split(marker, 1)[0]
				if cand and Path(cand).is_dir():
					return cand
	return None


def _resolvePrefixForEntry(entry: _ProcEntry, liveSocketStats: set[tuple[int, int]]) -> str | None:
	if winePrefix := entry.env.get("WINEPREFIX", "").strip():
		return winePrefix
	if compatData := entry.env.get("STEAM_COMPAT_DATA_PATH", "").strip():
		return os.path.join(compatData, "pfx")
	if entry.isWineserver and (wsPrefix := _prefixFromWineserverProc(entry.pid)):
		return wsPrefix
	if not entry.envReadable:
		return None
	defaultWine = os.path.expanduser("~/.wine")
	if Path(defaultWine).is_dir() and (
		(Path(defaultWine) / "system.reg").is_file() or (Path(defaultWine) / "drive_c").is_dir()
	):
		try:
			st = os.stat(defaultWine)
			if not liveSocketStats or (st.st_dev, st.st_ino) in liveSocketStats:
				return defaultWine
		except OSError:
			return defaultWine
	return None


def _isExecutable(path: str | None) -> bool:
	if not path:
		return False
	try:
		return os.path.isfile(path) and os.access(path, os.X_OK)
	except OSError:
		return False


def _resolveRunnerForGroup(
	entries: list[_ProcEntry],
	arch: str,
) -> tuple[str | None, str | None, dict[str, str]]:
	mergedEnv: dict[str, str] = {}
	wsExe = ""
	clientExe = ""
	for entry in entries:
		if entry.isWineserver:
			if entry.exe:
				wsExe = entry.exe
			elif entry.cmdline:
				cand = os.path.normpath(entry.cmdline[0])
				if _isExecutable(cand):
					wsExe = cand
		elif not entry.isWineserver and not clientExe:
			if entry.exe:
				clientExe = entry.exe
			elif entry.cmdline:
				cand = os.path.normpath(entry.cmdline[0])
				if _isExecutable(cand):
					clientExe = cand
		for key in _COPY_ENV_KEYS:
			if key not in mergedEnv and key in entry.env:
				mergedEnv[key] = entry.env[key]
		if "WINEPREFIX" not in mergedEnv and "WINEPREFIX" in entry.env:
			mergedEnv["WINEPREFIX"] = entry.env["WINEPREFIX"]

	wineServerBin: str | None = None
	if _isExecutable(mergedEnv.get("WINESERVER")):
		wineServerBin = mergedEnv["WINESERVER"]
	elif _isExecutable(wsExe):
		wineServerBin = wsExe

	wineBin: str | None = None
	envLoader = mergedEnv.get("WINELOADER", "").strip()
	if envLoader and not os.path.basename(envLoader).endswith("-preloader") and _isExecutable(envLoader):
		wineBin = envLoader

	if wineBin is None and wineServerBin:
		wsDir = os.path.dirname(wineServerBin)
		candidates = ("wine", "wine64") if arch == "win32" else ("wine64", "wine")
		for cand in candidates:
			path = os.path.join(wsDir, cand)
			if _isExecutable(path):
				wineBin = path
				break

	if wineBin is None and clientExe:
		base = os.path.basename(clientExe)
		if not base.endswith("-preloader") and _isExecutable(clientExe):
			wineBin = clientExe
		elif base.endswith("-preloader"):
			p = Path(clientExe)
			if len(p.parents) >= 3:
				for cand in ("wine", "wine64") if arch == "win32" else ("wine64", "wine"):
					path = str(p.parents[2] / "bin" / cand)
					if _isExecutable(path):
						wineBin = path
						break

	if wineBin is None:
		wineBin = shutil.which("wine") or shutil.which("wine64")

	if wineServerBin is None and wineBin:
		sib = os.path.join(os.path.dirname(wineBin), "wineserver")
		wineServerBin = sib if _isExecutable(sib) else shutil.which("wineserver")

	return wineBin, wineServerBin, mergedEnv


def _probeNsenter(targetPid: int) -> list[str] | None:
	nsenter = shutil.which("nsenter")
	if not nsenter:
		return None
	for flags in (["--preserve-credentials", "-U", "-m", "-t"], ["-m", "-t"]):
		cmd = [nsenter, *flags, str(targetPid)]
		try:
			res = subprocess.run(
				[*cmd, "true"],
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
				timeout=2.0,
				check=False,
			)
			if res.returncode == 0:
				return cmd
		except (OSError, subprocess.SubprocessError):
			continue
	return None


def _normalizePrefixId(prefixId: str) -> str:
	if not prefixId:
		return ""
	if prefixId.startswith("/") or os.path.exists(prefixId):
		return os.path.realpath(prefixId)
	return prefixId


class WinePrefixDiscovery:
	"""Background monitor discovering live Wine/Proton prefixes and managing bridge helpers."""

	def __init__(self, server: WineBridgeServer) -> None:
		self._server = server
		self._lock = threading.Lock()
		self._stopEvent = threading.Event()
		self._wakeEvent = threading.Event()
		self._thread: threading.Thread | None = None
		self._managed: dict[str, _ManagedPrefixState] = {}
		self._managedPids: set[int] = set()
		self._selfMntNs = _readLinkSafe("/proc/self/ns/mnt")
		self._loggedMissingAssets = False
		self._knownAssetHashes: set[str] = set()
		self._statPrefixCache: dict[tuple[int, int], str] = {}

	def start(self) -> None:
		with self._lock:
			if self._thread is not None and self._thread.is_alive():
				return
			self._stopEvent.clear()
			self._wakeEvent.clear()
			self._thread = threading.Thread(
				target=self._runLoop,
				name="lindaWineDiscovery",
				daemon=True,
			)
			self._thread.start()

	def wake(self) -> None:
		"""Wake the discovery loop early (e.g., on focus change)."""
		self._wakeEvent.set()

	def stop(self, timeout: float = 1.0) -> None:
		self._stopEvent.set()
		self._wakeEvent.set()
		with self._lock:
			thr = self._thread
			self._thread = None
		if thr is not None and thr.is_alive():
			thr.join(max(0.0, timeout))

		with self._lock:
			states = list(self._managed.values())
		for state in states:
			self._closeNcalrpcStdin(state)

	def terminate(self, timeout: float = 0.5) -> None:
		self.stop(timeout=0.1)
		deadline = time.monotonic() + max(0.0, timeout)
		with self._lock:
			states = list(self._managed.values())
			self._managed.clear()
			self._managedPids.clear()

		for state in states:
			self._terminateProc(state.ncalrpcProc, deadline)
			self._terminateProc(state.bridgeProc, deadline)

	@staticmethod
	def _closeNcalrpcStdin(state: _ManagedPrefixState) -> None:
		proc = state.ncalrpcProc
		if proc is None:
			return
		stdinPipe = proc.stdin
		if stdinPipe is None:
			return
		try:
			if proc.poll() is None and not getattr(stdinPipe, "closed", False):
				stdinPipe.write(b"quit\n")
				stdinPipe.flush()
		except (OSError, ValueError):
			pass
		finally:
			try:
				if not getattr(stdinPipe, "closed", False):
					stdinPipe.close()
			except (OSError, ValueError):
				pass
			proc.stdin = None

	def _abortSpawnedProc(self, proc: subprocess.Popen[bytes]) -> None:
		stdinPipe = proc.stdin
		if stdinPipe is not None:
			try:
				if not getattr(stdinPipe, "closed", False):
					stdinPipe.close()
			except (OSError, ValueError):
				pass
			proc.stdin = None
		self._terminateProc(proc, time.monotonic())

	@staticmethod
	def _terminateProc(proc: subprocess.Popen[bytes] | None, deadline: float) -> None:
		if proc is None:
			return
		if proc.poll() is not None:
			return
		remaining = max(0.0, deadline - time.monotonic())
		if remaining > 0:
			try:
				proc.wait(timeout=remaining)
				return
			except subprocess.TimeoutExpired:
				pass
		try:
			proc.terminate()
		except OSError:
			pass
		try:
			proc.wait(timeout=0.3)
		except subprocess.TimeoutExpired:
			try:
				proc.kill()
				proc.wait(timeout=0.3)
			except (OSError, subprocess.TimeoutExpired):
				pass

	def _runLoop(self) -> None:
		while not self._stopEvent.is_set():
			self._wakeEvent.clear()
			try:
				self.scanOnce()
			except Exception as e:  # noqa: BLE001
				log.debugWarning(f"Wine prefix discovery scan error: {e}")
			self._wakeEvent.wait(SCAN_INTERVAL)

	def _scanProc(self) -> list[_ProcEntry]:
		uid = os.getuid()
		myPid = os.getpid()
		with self._lock:
			managedPids = set(self._managedPids)

		entries: list[_ProcEntry] = []
		try:
			procNames = os.listdir("/proc")
		except OSError:
			return entries

		for name in procNames:
			if not name.isdigit():
				continue
			pid = int(name)
			if pid == myPid or pid in managedPids:
				continue
			procDir = f"/proc/{pid}"
			try:
				if os.stat(procDir).st_uid != uid:
					continue
			except OSError:
				continue
			state = _readStatState(pid)
			if state is None or state in ("Z", "X"):
				continue
			commBytes = _readBytes(f"{procDir}/comm")
			comm = commBytes.decode("utf-8", errors="surrogateescape").rstrip("\n") if commBytes else ""
			exe = _readLinkSafe(f"{procDir}/exe")
			cmdline = _parseCmdline(_readBytes(f"{procDir}/cmdline"))
			rawEnv = _readBytes(f"{procDir}/environ")
			envReadable = rawEnv is not None
			env = _parseEnviron(rawEnv)

			lindaExe = _extractLindaExe(cmdline, comm)
			isWine, isWineserver = _isWineProcess(comm, exe, cmdline, env, envReadable=envReadable)
			if not isWine and lindaExe is None:
				continue
			mntNs = _readLinkSafe(f"{procDir}/ns/mnt") or None
			entries.append(
				_ProcEntry(
					pid=pid,
					comm=comm,
					exe=exe,
					cmdline=cmdline,
					env=env,
					isWineserver=isWineserver,
					lindaExe=lindaExe,
					mntNs=mntNs,
					envReadable=envReadable,
				)
			)
		return entries

	def _discoverPrefixes(self) -> list[DiscoveredPrefix]:
		entries = self._scanProc()
		wineserverPids = [e.pid for e in entries if e.isWineserver]
		liveSocketStats, wsToStat = _liveWineServerSocketStats(wineserverPids)
		activeWinPid = _activeWindowPid()

		grouped: dict[str, list[_ProcEntry]] = {}
		rawByReal: dict[str, str] = {}
		unresolved: list[_ProcEntry] = []
		matchedByStat: dict[tuple[int, int], str] = {}
		if liveSocketStats:
			matchedByStat = _findPrefixesBySocketStats(liveSocketStats, self._statPrefixCache)

		for entry in entries:
			prefixRaw = _resolvePrefixForEntry(entry, liveSocketStats)
			if not prefixRaw and entry.isWineserver and (wsPair := wsToStat.get(entry.pid)) is not None:
				prefixRaw = matchedByStat.get(wsPair)
			if not prefixRaw:
				unresolved.append(entry)
				continue
			prefixPath = Path(os.path.abspath(os.path.expanduser(prefixRaw)))
			if not prefixPath.is_dir():
				continue
			prefixReal = os.path.realpath(prefixPath)
			grouped.setdefault(prefixReal, []).append(entry)
			rawByReal.setdefault(prefixReal, str(prefixPath))

		attachedEntries: set[int] = set()
		if unresolved and matchedByStat:
			# Attach unresolved non-wineserver client entries (when /proc/<pid>/environ is restricted
			# across userns) to live matched prefixes without polluting host prefixes whose wineserver
			# already has readable environ.
			unresolvedClients = [e for e in unresolved if not e.isWineserver and not e.envReadable]
			if unresolvedClients:
				for cand in matchedByStat.values():
					candPath = Path(os.path.abspath(cand))
					if not candPath.is_dir():
						continue
					candReal = os.path.realpath(candPath)
					existingGroup = grouped.get(candReal, [])
					if any(
						e.isWineserver
						and e.envReadable
						and (not self._selfMntNs or not e.mntNs or e.mntNs == self._selfMntNs)
						for e in existingGroup
					):
						continue
					wsMntNses = {e.mntNs for e in existingGroup if e.isWineserver and e.mntNs}
					matching = [
						entry
						for entry in unresolvedClients
						if entry not in existingGroup
						and (not wsMntNses or entry.mntNs is None or entry.mntNs in wsMntNses)
					]
					if not matching:
						continue
					rawByReal.setdefault(candReal, str(candPath))
					group = grouped.setdefault(candReal, [])
					for entry in matching:
						group.append(entry)
						attachedEntries.add(id(entry))

		discovered: list[DiscoveredPrefix] = []
		for prefixReal, group in grouped.items():
			prefixPath = Path(prefixReal)
			# Wait until the prefix is populated enough to determine its architecture without
			# racing wineboot --init (system.reg, a core system32 PE DLL, or syswow64).
			sys32 = setup.findCaseInsensitivePath(prefixPath, "drive_c", "windows", "system32")
			syswow64 = setup.findCaseInsensitivePath(prefixPath, "drive_c", "windows", "syswow64")
			if not (prefixPath / "system.reg").is_file():
				if not sys32.is_dir():
					continue
				if not syswow64.is_dir() and setup._system32PeArch(prefixPath) is None:
					continue

			groupEnv = next((e.env for e in group if "WINEARCH" in e.env), None)
			arch = setup.detectPrefixArch(prefixPath, env=groupEnv)
			wineBin, wineServerBin, runnerEnv = _resolveRunnerForGroup(group, arch)
			if not wineBin:
				continue
			if arch != "win32" and setup.isElf32Binary(wineServerBin or wineBin):
				arch = "win32"

			wsPid = next((e.pid for e in group if e.isWineserver), None)
			wsMntNs = next((e.mntNs for e in group if e.isWineserver and e.mntNs), None)
			if wsMntNs is None and wsPid is None:
				wsMntNs = next((e.mntNs for e in group if e.mntNs and id(e) not in attachedEntries), None)

			hasHostSocket = False
			try:
				pfxStat = os.stat(prefixPath)
				hasHostSocket = (pfxStat.st_dev, pfxStat.st_ino) in liveSocketStats
			except OSError:
				hasHostSocket = False
			if wsMntNs is not None:
				mountIsolated = bool(self._selfMntNs and wsMntNs != self._selfMntNs)
			else:
				mountIsolated = not hasHostSocket

			nsenterPrefix: list[str] = []
			if mountIsolated and wsPid is not None:
				probed = _probeNsenter(wsPid)
				if probed is not None:
					nsenterPrefix = probed

			hasActiveWindow = activeWinPid is not None and any(e.pid == activeWinPid for e in group)
			hasUnmanagedBridge = any(e.lindaExe in _LINDA_BRIDGE_EXES for e in group)
			hasUnmanagedNcalrpc = any(e.lindaExe in _LINDA_NCALRPC_EXES for e in group)
			hasNonLindaClient = any(
				not e.isWineserver and e.lindaExe is None and not _isWineDaemonEntry(e) for e in group
			)

			prefixRaw = rawByReal[prefixReal]
			runnerEnv["WINEPREFIX"] = prefixRaw
			runnerEnv["WINELOADER"] = wineBin
			if wineServerBin:
				runnerEnv["WINESERVER"] = wineServerBin
			runnerEnv.setdefault("WINEDEBUG", "-all")

			hostRuntime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
			if hostRuntime and os.path.isabs(hostRuntime):
				runnerEnv["WINE_HOST_XDG_RUNTIME_DIR"] = hostRuntime
			for fallbackKey in (
				"DISPLAY",
				"WAYLAND_DISPLAY",
				"XAUTHORITY",
				"DBUS_SESSION_BUS_ADDRESS",
				"XDG_RUNTIME_DIR",
				"HOME",
				"USER",
				"PATH",
				"LANG",
				"LC_ALL",
				"TMPDIR",
			):
				if fallbackKey not in runnerEnv and fallbackKey in os.environ:
					runnerEnv[fallbackKey] = os.environ[fallbackKey]
			runnerEnv["LINDA_WINE_BRIDGE_INFO"] = self._server.infoPath

			discovered.append(
				DiscoveredPrefix(
					prefixReal=prefixReal,
					prefixRaw=prefixRaw,
					arch=arch,
					wineBin=wineBin,
					wineServerBin=wineServerBin,
					runnerEnv=runnerEnv,
					wineserverPid=wsPid,
					clientPids=[e.pid for e in group if not e.isWineserver and e.lindaExe is None],
					hasActiveWindow=hasActiveWindow,
					hasUnmanagedBridge=hasUnmanagedBridge,
					hasUnmanagedNcalrpc=hasUnmanagedNcalrpc,
					hasNonLindaClient=hasNonLindaClient,
					mountIsolated=mountIsolated,
					nsenterPrefix=nsenterPrefix,
				)
			)

		discovered.sort(key=lambda d: (not d.hasActiveWindow, d.prefixReal))
		return discovered

	def _manifestPath(self, prefixReal: str) -> Path:
		digest = hashlib.sha256(prefixReal.encode("utf-8", errors="surrogateescape")).hexdigest()[:24]
		xdgRuntime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
		if xdgRuntime and os.path.isabs(xdgRuntime):
			base = Path(xdgRuntime) / "linda" / "staged"
		else:
			base = Path(os.path.dirname(self._server.infoPath)) / "staged"
		base.mkdir(parents=True, exist_ok=True)
		return base / f"{digest}.json"

	def _stageControllerDlls(
		self, prefixPath: Path, prefixReal: str, arch: str, assets: paths.WineAssetPaths
	) -> None:
		manifestPath = self._manifestPath(prefixReal)
		manifest: dict[str, str] = {}
		if manifestPath.is_file():
			try:
				loaded = json.loads(manifestPath.read_text(encoding="utf-8"))
				if isinstance(loaded, dict):
					manifest = {str(k): str(v) for k, v in loaded.items() if isinstance(v, str)}
			except (OSError, ValueError):
				manifest = {}

		if not self._knownAssetHashes:
			for p in (
				assets.controllerDll64,
				assets.controllerDll32,
				assets.unsuffixedControllerDll64,
				assets.unsuffixedControllerDll32,
			):
				if p.is_file():
					self._knownAssetHashes.add(setup.fileSha256(p))

		sys32 = setup.findCaseInsensitivePath(prefixPath, "drive_c", "windows", "system32")
		syswow64 = setup.findCaseInsensitivePath(prefixPath, "drive_c", "windows", "syswow64")
		targets: list[tuple[Path, Path]] = []
		if arch != "win32":
			targets.extend(
				[
					(assets.controllerDll64, sys32 / "nvdaControllerClient64.dll"),
					(assets.unsuffixedControllerDll64, sys32 / "nvdaControllerClient.dll"),
				]
			)
			if syswow64.is_dir():
				targets.extend(
					[
						(assets.controllerDll32, syswow64 / "nvdaControllerClient32.dll"),
						(assets.unsuffixedControllerDll32, syswow64 / "nvdaControllerClient.dll"),
					]
				)
		else:
			targets.extend(
				[
					(assets.controllerDll32, sys32 / "nvdaControllerClient32.dll"),
					(assets.unsuffixedControllerDll32, sys32 / "nvdaControllerClient.dll"),
				]
			)

		changed = False
		if arch == "win32":
			# Clean up Linda-owned 64-bit/syswow64 shims if an earlier race staged win64 DLLs
			# into a win32 prefix; never touch third-party files or non-empty syswow64 dirs.
			staleCandidates = [sys32 / "nvdaControllerClient64.dll"]
			if syswow64.is_dir():
				staleCandidates.extend(
					[
						syswow64 / "nvdaControllerClient32.dll",
						syswow64 / "nvdaControllerClient.dll",
					]
				)
			for stale in staleCandidates:
				if not stale.is_file():
					continue
				try:
					staleHash = setup.fileSha256(stale)
				except OSError:
					continue
				if staleHash in self._knownAssetHashes or manifest.get(str(stale)) == staleHash:
					try:
						stale.unlink()
						manifest.pop(str(stale), None)
						changed = True
					except OSError:
						pass
			if syswow64.is_dir():
				try:
					syswow64.rmdir()
				except OSError:
					pass

		for src, dest in targets:
			try:
				didStage, digest, skipped = setup.atomicStageFile(
					src,
					dest,
					expectedPreviousHash=manifest.get(str(dest)),
					knownHashes=self._knownAssetHashes,
					overwriteExisting=False,
				)
				if not skipped and manifest.get(str(dest)) != digest:
					manifest[str(dest)] = digest
					changed = True
				elif didStage:
					changed = True
			except OSError as e:
				log.debug(f"Wine discovery: failed staging {dest.name} in {prefixReal}: {e}")

		if changed or not manifestPath.is_file():
			try:
				setup._atomicWriteJson(manifestPath, manifest, mode=0o600)
			except OSError:
				pass

	def _reapFinishedProcs(self, now: float) -> None:
		with self._lock:
			states = list(self._managed.values())
		for state in states:
			reapedFailure = False
			for attr in ("bridgeProc", "ncalrpcProc"):
				with self._lock:
					proc = getattr(state, attr)
				if proc is None:
					continue
				rc = proc.poll()
				if rc is None:
					continue
				stdinPipe = proc.stdin
				if stdinPipe is not None:
					try:
						if not getattr(stdinPipe, "closed", False):
							stdinPipe.close()
					except (OSError, ValueError):
						pass
					proc.stdin = None
				with self._lock:
					self._managedPids.discard(proc.pid)
					if getattr(state, attr) is proc:
						setattr(state, attr, None)
				spawnedAt = state.bridgeSpawnedAt if attr == "bridgeProc" else state.ncalrpcSpawnedAt
				shortLived = spawnedAt > 0.0 and (now - spawnedAt) < SHORT_LIVED_HELPER_SEC
				if rc != 0 or shortLived:
					reapedFailure = True
			if reapedFailure:
				with self._lock:
					state.failures += 1
					delay = min(MAX_BACKOFF, INITIAL_BACKOFF * (2 ** (state.failures - 1)))
					state.backoffUntil = now + delay
					failures = state.failures
				log.debugWarning(
					f"Wine discovery: helper exited (failures={failures}) for {state.prefixReal}; "
					f"backoff {delay:.1f}s"
				)

	def _cleanupIdlePrefixes(self, activePrefixes: dict[str, DiscoveredPrefix], now: float) -> None:
		with self._lock:
			items = list(self._managed.items())

		for prefixReal, state in items:
			if self._stopEvent.is_set():
				return
			dp = activePrefixes.get(prefixReal)
			if dp is not None and dp.hasNonLindaClient:
				with self._lock:
					state.lastActiveClientAt = now
				continue
			# If wineserver exited completely or no non-Linda Wine clients remained past grace period,
			# release managed helpers so wineserver does not stay pinned open indefinitely.
			if dp is None or (now - state.lastActiveClientAt) >= IDLE_CLEANUP_GRACE:
				self._closeNcalrpcStdin(state)
				deadline = time.monotonic() + 0.3
				self._terminateProc(state.ncalrpcProc, deadline)
				self._terminateProc(state.bridgeProc, deadline)
				with self._lock:
					for p in (state.ncalrpcProc, state.bridgeProc):
						if p is not None:
							self._managedPids.discard(p.pid)
					if self._managed.get(prefixReal) is state:
						self._managed.pop(prefixReal, None)

	def scanOnce(self) -> None:
		"""Run one discovery scan, staging DLLs and spawning missing bridge/controller helpers."""
		if self._stopEvent.is_set():
			return
		now = time.monotonic()
		self._reapFinishedProcs(now)

		if self._stopEvent.is_set():
			return
		assets = paths.resolveWineAssets()
		if assets is None:
			if not self._loggedMissingAssets:
				self._loggedMissingAssets = True
				log.debug("Wine discovery: PE assets unavailable; skipping automatic prefix attachment")
			return

		discovered = self._discoverPrefixes()
		if self._stopEvent.is_set():
			return
		activeByReal = {dp.prefixReal: dp for dp in discovered}
		self._cleanupIdlePrefixes(activeByReal, now)
		if self._stopEvent.is_set():
			return

		connectedBridgePrefixes: set[str] = set()
		for session in self._server.getSessions():
			if session.isClosed():
				continue
			if session.exeName.lower() == "linda_wine_bridge64.exe":
				connectedBridgePrefixes.add(_normalizePrefixId(session.prefixId))

		for dp in discovered:
			if self._stopEvent.is_set():
				return
			if not dp.hasNonLindaClient:
				continue

			with self._lock:
				if self._stopEvent.is_set():
					return
				state = self._managed.get(dp.prefixReal)
				if state is None:
					state = _ManagedPrefixState(
						prefixReal=dp.prefixReal,
						firstSeenAt=now,
						lastActiveClientAt=now,
					)
					self._managed[dp.prefixReal] = state
				else:
					state.lastActiveClientAt = now

			if dp.mountIsolated and not dp.nsenterPrefix:
				if not state.warnedIsolation:
					state.warnedIsolation = True
					log.debugWarning(
						f"Wine discovery: prefix {dp.prefixReal!r} runs in an isolated mount namespace; "
						"use 'linda --setup-wine' or 'linda --wine-exec' for container support"
					)
				continue

			if self._stopEvent.is_set():
				return
			self._stageControllerDlls(Path(dp.prefixReal), dp.prefixReal, dp.arch, assets)

			with self._lock:
				bridgeProc = state.bridgeProc
				ncalrpcProc = state.ncalrpcProc
				bridgeSpawnedAt = state.bridgeSpawnedAt
				ncalrpcSpawnedAt = state.ncalrpcSpawnedAt
			bridgeAlive = bridgeProc is not None and bridgeProc.poll() is None
			ncalrpcAlive = ncalrpcProc is not None and ncalrpcProc.poll() is None

			bridgeReady = (
				dp.arch == "win32"
				or bridgeAlive
				or dp.hasUnmanagedBridge
				or dp.prefixReal in connectedBridgePrefixes
			)
			ncalrpcReady = ncalrpcAlive or dp.hasUnmanagedNcalrpc
			bridgeStable = (
				dp.arch == "win32"
				or (dp.hasUnmanagedBridge and (bridgeProc is None or bridgeAlive))
				or (dp.prefixReal in connectedBridgePrefixes and (bridgeProc is None or bridgeAlive))
				or (
					bridgeAlive
					and bridgeSpawnedAt > 0.0
					and (now - bridgeSpawnedAt) >= SHORT_LIVED_HELPER_SEC
				)
			)
			ncalrpcStable = (dp.hasUnmanagedNcalrpc and (ncalrpcProc is None or ncalrpcAlive)) or (
				ncalrpcAlive and ncalrpcSpawnedAt > 0.0 and (now - ncalrpcSpawnedAt) >= SHORT_LIVED_HELPER_SEC
			)
			if bridgeReady and ncalrpcReady and bridgeStable and ncalrpcStable:
				with self._lock:
					state.failures = 0
					state.backoffUntil = 0.0

			if now < state.backoffUntil:
				continue

			marker = setup.readSetupMarker(Path(dp.prefixReal))
			if (
				marker
				and marker.get("servicesRegistered")
				and (now - state.firstSeenAt) < SETUP_SERVICE_GRACE
			):
				continue

			spawnFailed = False
			if dp.arch == "win32":
				if not state.warnedWin32:
					state.warnedWin32 = True
					log.debug(
						f"Wine discovery: pure win32 prefix {dp.prefixReal!r} detected; "
						"spawning 32-bit controller host (64-bit bridge skipped)"
					)
			elif not bridgeReady:
				if self._stopEvent.is_set():
					return
				cmd = [*dp.nsenterPrefix, dp.wineBin, str(assets.bridgeExe)]
				try:
					proc = subprocess.Popen(
						cmd,
						env=dp.runnerEnv,
						stdin=subprocess.DEVNULL,
						stdout=subprocess.DEVNULL,
						stderr=subprocess.DEVNULL,
						start_new_session=True,
					)
					aborted = False
					with self._lock:
						if self._stopEvent.is_set():
							aborted = True
						else:
							state.bridgeProc = proc
							state.bridgeSpawnedAt = now
							self._managedPids.add(proc.pid)
					if aborted:
						self._abortSpawnedProc(proc)
						return
					log.debug(f"Wine discovery: spawned bridge64 pid={proc.pid} for {dp.prefixReal!r}")
				except OSError as e:
					spawnFailed = True
					log.debugWarning(f"Wine discovery: failed spawning bridge64 for {dp.prefixReal!r}: {e}")

			if not ncalrpcReady:
				if self._stopEvent.is_set():
					return
				hostExe = assets.ncalrpcHost32Exe if dp.arch == "win32" else assets.ncalrpcHost64Exe
				cmd = [*dp.nsenterPrefix, dp.wineBin, str(hostExe), "--stdin-eof"]
				try:
					proc = subprocess.Popen(
						cmd,
						env=dp.runnerEnv,
						stdin=subprocess.PIPE,
						stdout=subprocess.DEVNULL,
						stderr=subprocess.DEVNULL,
						start_new_session=True,
					)
					aborted = False
					with self._lock:
						if self._stopEvent.is_set():
							aborted = True
						else:
							state.ncalrpcProc = proc
							state.ncalrpcSpawnedAt = now
							self._managedPids.add(proc.pid)
					if aborted:
						self._abortSpawnedProc(proc)
						return
					log.debug(f"Wine discovery: spawned {hostExe.name} pid={proc.pid} for {dp.prefixReal!r}")
				except OSError as e:
					spawnFailed = True
					log.debugWarning(
						f"Wine discovery: failed spawning {hostExe.name} for {dp.prefixReal!r}: {e}"
					)

			if spawnFailed:
				with self._lock:
					state.failures += 1
					state.backoffUntil = now + min(MAX_BACKOFF, INITIAL_BACKOFF * (2 ** (state.failures - 1)))


_discoveryLock = threading.Lock()
_discovery: WinePrefixDiscovery | None = None


def start(server: WineBridgeServer) -> None:
	"""Start the global background Wine prefix discovery monitor if enabled."""
	global _discovery
	if not shouldEnableDiscovery():
		return
	with _discoveryLock:
		if _discovery is not None:
			return
		disc = WinePrefixDiscovery(server)
		disc.start()
		_discovery = disc


def wake() -> None:
	"""Wake the background Wine prefix discovery monitor if running."""
	with _discoveryLock:
		disc = _discovery
	if disc is not None:
		disc.wake()


def stop(timeout: float = 1.0) -> None:
	"""Stop the discovery monitor and close ncalrpc_host stdin pipes."""
	with _discoveryLock:
		disc = _discovery
	if disc is not None:
		disc.stop(timeout=timeout)


def terminate(timeout: float = 0.5) -> None:
	"""Terminate any remaining managed Wine helpers and clear discovery state."""
	global _discovery
	with _discoveryLock:
		disc = _discovery
		_discovery = None
	if disc is not None:
		disc.terminate(timeout=timeout)
