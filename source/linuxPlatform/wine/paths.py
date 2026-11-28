"""Locate Linda's cross-compiled Wine PE bridge and Controller Client binaries."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

from linuxPlatform import installSettings

ENV_WINE_BIN_DIR = "LINDA_WINE_BIN_DIR"
ENV_WINE_DIR = "LINDA_WINE_DIR"
ENV_WINE_BRIDGE_DIR = "LINDA_WINE_BRIDGE_DIR"

RUNTIME_BIN_FILES: tuple[str, ...] = (
	"linda_wine_bridge64.exe",
	"linda_wine_helper32.exe",
	"linda_hook64.dll",
	"linda_hook32.dll",
	"linda_browse64.dll",
	"linda_browse32.dll",
	"linda_ncalrpc_host64.exe",
	"linda_ncalrpc_host32.exe",
	"nvdaControllerClient64.dll",
	"nvdaControllerClient32.dll",
)


@dataclass(frozen=True)
class WineAssetPaths:
	"""Validated paths for all 12 runtime PE assets required by Linda's Wine bridge."""

	rootDir: Path
	binDir: Path
	bin64Dir: Path
	bin32Dir: Path
	bridgeExe: Path
	helper32Exe: Path
	hook64Dll: Path
	hook32Dll: Path
	browse64Dll: Path
	browse32Dll: Path
	ncalrpcHost64Exe: Path
	ncalrpcHost32Exe: Path
	controllerDll64: Path
	controllerDll32: Path
	unsuffixedControllerDll64: Path
	unsuffixedControllerDll32: Path


def validateWineAssetDir(candidate: Path) -> WineAssetPaths | None:
	"""Return a validated :class:`WineAssetPaths` for *candidate*, or ``None`` if incomplete.

	Supports both a ``wine/`` root directory containing ``bin/``, ``bin64/``, and ``bin32/``,
	and a direct ``bin/`` directory whose parent holds ``bin64/`` and ``bin32/``.
	"""
	if not candidate.is_dir():
		return None
	if (candidate / "linda_wine_bridge64.exe").is_file():
		binDir = candidate
		rootDir = candidate.parent
	elif (candidate / "bin").is_dir():
		rootDir = candidate
		binDir = candidate / "bin"
	else:
		return None

	bin64Dir = rootDir / "bin64"
	bin32Dir = rootDir / "bin32"

	bridgeExe = binDir / "linda_wine_bridge64.exe"
	helper32Exe = binDir / "linda_wine_helper32.exe"
	hook64Dll = binDir / "linda_hook64.dll"
	hook32Dll = binDir / "linda_hook32.dll"
	browse64Dll = binDir / "linda_browse64.dll"
	browse32Dll = binDir / "linda_browse32.dll"
	ncalrpcHost64Exe = binDir / "linda_ncalrpc_host64.exe"
	ncalrpcHost32Exe = binDir / "linda_ncalrpc_host32.exe"
	controllerDll64 = binDir / "nvdaControllerClient64.dll"
	controllerDll32 = binDir / "nvdaControllerClient32.dll"
	unsuffixedControllerDll64 = bin64Dir / "nvdaControllerClient.dll"
	unsuffixedControllerDll32 = bin32Dir / "nvdaControllerClient.dll"

	required = (
		bridgeExe,
		helper32Exe,
		hook64Dll,
		hook32Dll,
		browse64Dll,
		browse32Dll,
		ncalrpcHost64Exe,
		ncalrpcHost32Exe,
		controllerDll64,
		controllerDll32,
		unsuffixedControllerDll64,
		unsuffixedControllerDll32,
	)
	if not all(p.is_file() for p in required):
		return None

	return WineAssetPaths(
		rootDir=rootDir,
		binDir=binDir,
		bin64Dir=bin64Dir,
		bin32Dir=bin32Dir,
		bridgeExe=bridgeExe,
		helper32Exe=helper32Exe,
		hook64Dll=hook64Dll,
		hook32Dll=hook32Dll,
		browse64Dll=browse64Dll,
		browse32Dll=browse32Dll,
		ncalrpcHost64Exe=ncalrpcHost64Exe,
		ncalrpcHost32Exe=ncalrpcHost32Exe,
		controllerDll64=controllerDll64,
		controllerDll32=controllerDll32,
		unsuffixedControllerDll64=unsuffixedControllerDll64,
		unsuffixedControllerDll32=unsuffixedControllerDll32,
	)


def resolveWineAssets() -> WineAssetPaths | None:
	"""Resolve the directory holding Linda's Wine PE artifacts following precedence rules."""
	# 1. Explicit environment variable overrides. An explicit empty value in
	# LINDA_WINE_BIN_DIR or LINDA_WINE_DIR disables Wine asset resolution.
	for disableVar in (ENV_WINE_BIN_DIR, ENV_WINE_DIR):
		if disableVar in os.environ:
			raw = os.environ[disableVar].strip()
			if not raw:
				return None
			if (assets := validateWineAssetDir(Path(raw))) is not None:
				return assets

	if ENV_WINE_BRIDGE_DIR in os.environ:
		raw = os.environ[ENV_WINE_BRIDGE_DIR].strip()
		if raw and (assets := validateWineAssetDir(Path(raw))) is not None:
			return assets

	# 2. Installed path from installPaths.py (via installSettings).
	if (installedWineDir := installSettings.get(ENV_WINE_DIR)) and (
		assets := validateWineAssetDir(Path(installedWineDir))
	) is not None:
		return assets

	# 3. Sibling 'wine' directory next to installed native libraries (DESTDIR-safe).
	for libVar in ("LINDA_VBUF_LIB", "LINDA_PWSINK_LIB", "LINDA_VBUF_ENGINE"):
		if (libPath := installSettings.get(libVar)) and (
			assets := validateWineAssetDir(Path(libPath).parent / "wine")
		) is not None:
			return assets

	# 4. Sibling 'wine' directory next to globalVars.appDir.
	globalVarsMod = sys.modules.get("globalVars")
	if globalVarsMod is not None:
		appDir = getattr(globalVarsMod, "appDir", None)
		if (
			isinstance(appDir, (str, os.PathLike))
			and str(appDir)
			and (assets := validateWineAssetDir(Path(appDir).parent / "wine")) is not None
		):
			return assets

	# 5. Source checkout fallback: <repo>/build/wine.
	checkoutWineDir = Path(__file__).resolve().parents[3] / "build" / "wine"
	return validateWineAssetDir(checkoutWineDir)
