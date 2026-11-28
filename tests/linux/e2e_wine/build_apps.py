"""Two-tier 32-bit and 64-bit Windows PE compiler and manifest-hashed cache."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
APPS_DIR = HERE / "apps"
ROOT = HERE.parent.parent.parent
LOCKED_NIXPKGS_FALLBACK = "github:NixOS/nixpkgs/d4f25a3e562008648d45bcf2d70bcc7422cad84e"
MANIFEST_SCHEMA = 1

I686_STD_CALL_EXPORTS = (
	"nvdaController_testIfRunning@0",
	"nvdaController_speakText@4",
	"nvdaController_cancelSpeech@0",
	"nvdaController_brailleMessage@4",
	"nvdaController_speakSsml@16",
	"nvdaController_setOnSsmlMarkReachedCallback@4",
	"nvdaController_getProcessId@4",
	"nvdaController_isSpeaking@4",
)

CXX_APPS = (
	(
		"win32_msaa",
		"win32_msaa.cpp",
		("-lole32", "-loleaut32", "-loleacc", "-luuid", "-lcomctl32", "-luser32", "-lgdi32"),
	),
	(
		"uia_controls",
		"uia_controls.cpp",
		("-lole32", "-loleaut32", "-luuid", "-luiautomationcore", "-luser32", "-lgdi32"),
	),
	(
		"uia_document",
		"uia_document.cpp",
		("-lole32", "-loleaut32", "-luuid", "-luiautomationcore", "-luser32", "-lgdi32"),
	),
)


class ToolchainError(RuntimeError):
	"""Raised when Wine or MinGW toolchain prerequisites are missing or invalid."""


@dataclass(frozen=True)
class MingwArch:
	bits: int
	triple: str
	gcc: Path
	gxx: Path
	dlltool: Path
	mcf_lib: Path
	mcf_inc: Path | None


@dataclass(frozen=True)
class Toolchain:
	wine: Path
	wineserver: Path
	wineboot: Path
	mingw64: MingwArch | None
	mingw32: MingwArch | None


@dataclass(frozen=True)
class WineBins:
	root: Path
	bin_dir: Path
	dll_dir: Path
	lib_dir: Path

	def exe(self, name: str, bits: int) -> Path:
		return self.bin_dir / f"{name}_{bits}.exe"

	def dll(self, bits: int) -> Path:
		return self.dll_dir / f"nvdaControllerClient{bits}.dll"

	def import_lib(self, bits: int) -> Path:
		return self.lib_dir / f"libnvdaControllerClient{bits}.a"

	@property
	def win32_msaa_32(self) -> Path:
		return self.exe("win32_msaa", 32)

	@property
	def win32_msaa_64(self) -> Path:
		return self.exe("win32_msaa", 64)

	@property
	def uia_controls_32(self) -> Path:
		return self.exe("uia_controls", 32)

	@property
	def uia_controls_64(self) -> Path:
		return self.exe("uia_controls", 64)

	@property
	def uia_document_32(self) -> Path:
		return self.exe("uia_document", 32)

	@property
	def uia_document_64(self) -> Path:
		return self.exe("uia_document", 64)

	@property
	def controller_app_32(self) -> Path:
		return self.exe("controller_app", 32)

	@property
	def controller_app_64(self) -> Path:
		return self.exe("controller_app", 64)

	@property
	def controller_linked_32(self) -> Path:
		return self.exe("controller_linked", 32)

	@property
	def controller_linked_64(self) -> Path:
		return self.exe("controller_linked", 64)

	@property
	def controller_dll_32(self) -> Path:
		return self.dll(32)

	@property
	def controller_dll_64(self) -> Path:
		return self.dll(64)

	@property
	def controller_lib_32(self) -> Path:
		return self.import_lib(32)

	@property
	def controller_lib_64(self) -> Path:
		return self.import_lib(64)


def _locked_nixpkgs_ref() -> str:
	lock_file = ROOT / "flake.lock"
	if lock_file.is_file():
		try:
			data = json.loads(lock_file.read_text(encoding="utf-8"))
			rev = data["nodes"]["nixpkgs"]["locked"]["rev"]
			if rev:
				return f"github:NixOS/nixpkgs/{rev}"
		except (KeyError, TypeError, json.JSONDecodeError):
			pass
	return LOCKED_NIXPKGS_FALLBACK


def _nix_build_out(installable: str) -> Path:
	proc = subprocess.run(
		["nix", "build", "--no-link", "--print-out-paths", installable],
		capture_output=True,
		text=True,
		check=False,
	)
	if proc.returncode != 0 or not proc.stdout.strip():
		raise ToolchainError(f"nix build {installable} failed: {proc.stderr.strip()}")
	return Path(proc.stdout.strip().splitlines()[0])


def _resolve_wine(in_rig: bool) -> tuple[Path, Path, Path]:
	wine_path: Path | None = None
	if env_wine := os.environ.get("LINDA_WINE"):
		cand = Path(env_wine)
		if cand.is_dir():
			cand = (cand / "bin" / "wine") if (cand / "bin" / "wine").is_file() else (cand / "wine")
		if cand.is_file() and os.access(cand, os.X_OK):
			wine_path = cand
		else:
			raise ToolchainError(f"LINDA_WINE={env_wine!r} does not point to an executable wine binary")
	elif which_wine := shutil.which("wine"):
		wine_path = Path(which_wine)
	elif not in_rig and shutil.which("nix"):
		out = _nix_build_out(f"{_locked_nixpkgs_ref()}#wineWow64Packages.stable")
		wine_path = out / "bin" / "wine"

	if wine_path is None or not wine_path.is_file():
		raise ToolchainError(
			"Wine binary not found; run inside `nix develop .` or set LINDA_WINE=/path/to/wine"
		)

	wineserver = _sibling_or_which(wine_path.parent, "wineserver")
	wineboot = _sibling_or_which(wine_path.parent, "wineboot")
	return wine_path, wineserver, wineboot


def _sibling_or_which(bin_dir: Path, name: str) -> Path:
	cand = bin_dir / name
	if cand.is_file() and os.access(cand, os.X_OK):
		return cand
	if found := shutil.which(name):
		return Path(found)
	raise ToolchainError(f"Required Wine tool {name!r} not found beside {bin_dir} or on PATH")


def _find_tool(explicit_env: str, bin_env: str, tool_name: str) -> Path | None:
	if val := os.environ.get(explicit_env):
		p = Path(val)
		return p if p.is_file() else None
	if bdir := os.environ.get(bin_env):
		p = Path(bdir) / tool_name
		if p.is_file():
			return p
	if found := shutil.which(tool_name):
		return Path(found)
	return None


def _find_mcf_lib(bits: int, gxx: Path, in_rig: bool) -> Path | None:
	for var in (f"LINDA_MINGW{bits}_MCFGTHREAD_LIB", f"LINDA_MINGW{bits}_MCF_LIB"):
		if val := os.environ.get(var):
			p = Path(val)
			if (p / "libmcfgthread.a").is_file():
				return p

	probe = subprocess.run(
		[str(gxx), "-print-file-name=libmcfgthread.a"],
		capture_output=True,
		text=True,
		check=False,
	)
	out = probe.stdout.strip()
	if "/" in out and Path(out).is_file():
		return Path(out).parent

	if not in_rig:
		ldflags = os.environ.get("NIX_LDFLAGS", "")
		for match in re.finditer(r"-L\s*(\S+)", ldflags):
			p = Path(match.group(1))
			if (p / "libmcfgthread.a").is_file():
				return p

	return None


def _find_mcf_inc(bits: int, mcf_lib: Path, in_rig: bool) -> Path | None:
	for var in (f"LINDA_MINGW{bits}_MCFGTHREAD_INCLUDE", f"LINDA_MINGW{bits}_MCF_INC"):
		if val := os.environ.get(var):
			p = Path(val)
			if (p / "mcfgthread" / "gthr.h").is_file():
				return p

	if not in_rig:
		cflags = os.environ.get("NIX_CFLAGS_COMPILE", "")
		for match in re.finditer(r"(?:-isystem|-I)\s*(\S+)", cflags):
			p = Path(match.group(1))
			if (p / "mcfgthread" / "gthr.h").is_file():
				return p

	cand = mcf_lib.parent / "include"
	if (cand / "mcfgthread" / "gthr.h").is_file():
		return cand

	store_name = mcf_lib.parent.name
	pkg_name = store_name.split("-", 1)[1] if "-" in store_name else store_name
	nix_store = Path("/nix/store")
	if nix_store.is_dir():
		for pattern in (f"*-{pkg_name}-dev", f"*-{store_name}-dev"):
			for dev_dir in sorted(nix_store.glob(pattern)):
				inc = dev_dir / "include"
				if (inc / "mcfgthread" / "gthr.h").is_file():
					return inc

	return None


def _resolve_mingw_arch(bits: int, triple: str, in_rig: bool) -> MingwArch:
	cxx_env = f"LINDA_MINGW{bits}_CXX"
	bin_env = f"LINDA_MINGW{bits}_BIN"
	gxx = _find_tool(cxx_env, bin_env, f"{triple}-g++")
	gcc = _find_tool("", bin_env, f"{triple}-gcc")
	dlltool = _find_tool("", bin_env, f"{triple}-dlltool")

	nix_pkg = f"pkgsCross.mingw-msvcrt-{'x86_64' if bits == 64 else 'i686'}"
	if (gxx is None or gcc is None or dlltool is None) and not in_rig and shutil.which("nix"):
		cc_out = _nix_build_out(f"{_locked_nixpkgs_ref()}#{nix_pkg}.stdenv.cc")
		gxx = gxx or (cc_out / "bin" / f"{triple}-g++")
		gcc = gcc or (cc_out / "bin" / f"{triple}-gcc")
		dlltool = dlltool or (cc_out / "bin" / f"{triple}-dlltool")

	if gxx is None or not gxx.is_file() or gcc is None or not gcc.is_file() or dlltool is None:
		raise ToolchainError(
			f"MinGW {bits}-bit toolchain ({triple}) not found. "
			"Enter `nix develop .` or prebuild with `build_apps.py --out <dir>` and set LINDA_WINE_FIXTURES_DIR."
		)

	mcf_lib = _find_mcf_lib(bits, gxx, in_rig)
	if mcf_lib is None and not in_rig and shutil.which("nix"):
		mcf_out = _nix_build_out(f"{_locked_nixpkgs_ref()}#{nix_pkg}.windows.mcfgthreads")
		for cand in (mcf_out / "lib", mcf_out):
			if (cand / "libmcfgthread.a").is_file():
				mcf_lib = cand
				break

	if mcf_lib is None:
		raise ToolchainError(
			f"libmcfgthread.a for {bits}-bit MinGW not found; set LINDA_MINGW{bits}_MCFGTHREAD_LIB "
			f"or LINDA_MINGW{bits}_MCF_LIB, or run inside `nix develop .`."
		)

	mcf_inc = _find_mcf_inc(bits, mcf_lib, in_rig)
	if mcf_inc is None and not in_rig and shutil.which("nix"):
		dev_out = _nix_build_out(f"{_locked_nixpkgs_ref()}#{nix_pkg}.windows.mcfgthreads.dev")
		if (dev_out / "include" / "mcfgthread" / "gthr.h").is_file():
			mcf_inc = dev_out / "include"

	return MingwArch(
		bits=bits,
		triple=triple,
		gcc=gcc,
		gxx=gxx,
		dlltool=dlltool,
		mcf_lib=mcf_lib,
		mcf_inc=mcf_inc,
	)


def discover_toolchain(*, require_mingw: bool = True) -> Toolchain:
	in_rig = os.environ.get("LINDA_RIG") == "1"
	wine, wineserver, wineboot = _resolve_wine(in_rig)
	mingw64 = _resolve_mingw_arch(64, "x86_64-w64-mingw32", in_rig) if require_mingw else None
	mingw32 = _resolve_mingw_arch(32, "i686-w64-mingw32", in_rig) if require_mingw else None
	return Toolchain(
		wine=wine,
		wineserver=wineserver,
		wineboot=wineboot,
		mingw64=mingw64,
		mingw32=mingw32,
	)


def _bins_for_root(root: Path) -> WineBins:
	return WineBins(
		root=root,
		bin_dir=root / "bin",
		dll_dir=root / "dlls",
		lib_dir=root / "lib",
	)


def _validate_bins(bins: WineBins, *, require_libs: bool = False) -> None:
	required = [
		bins.win32_msaa_32,
		bins.win32_msaa_64,
		bins.uia_controls_32,
		bins.uia_controls_64,
		bins.uia_document_32,
		bins.uia_document_64,
		bins.controller_app_32,
		bins.controller_app_64,
		bins.controller_linked_32,
		bins.controller_linked_64,
		bins.controller_dll_32,
		bins.controller_dll_64,
	]
	if require_libs:
		required.extend([bins.controller_lib_32, bins.controller_lib_64])
	missing = [str(p) for p in required if not p.is_file() or p.stat().st_size == 0]
	if missing:
		raise ToolchainError(f"Incomplete Wine PE fixtures in {bins.root}: missing {missing}")


def _arch_manifest_hash(arch: MingwArch) -> str:
	h = hashlib.sha256()
	h.update(f"schema={MANIFEST_SCHEMA};bits={arch.bits};mcf={arch.mcf_lib};inc={arch.mcf_inc}\n".encode())
	ver = subprocess.run(
		[str(arch.gxx), "--version"], capture_output=True, text=True, check=True
	).stdout.splitlines()[0]
	h.update(f"gxx={ver}\n".encode())
	for path in sorted(APPS_DIR.rglob("*")):
		if path.is_file():
			rel = path.relative_to(APPS_DIR).as_posix()
			h.update(rel.encode() + b"\0" + path.read_bytes() + b"\0")
	return h.hexdigest()


def _load_manifest(path: Path) -> dict[str, str]:
	if not path.is_file():
		return {}
	try:
		data = json.loads(path.read_text(encoding="utf-8"))
		return data if isinstance(data, dict) else {}
	except (OSError, json.JSONDecodeError):
		return {}


def _save_manifest(path: Path, data: dict[str, str]) -> None:
	tmp = path.with_suffix(".json.tmp")
	tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
	os.replace(tmp, path)


def _arch_outputs_exist(bins: WineBins, bits: int) -> bool:
	targets = [
		bins.exe("win32_msaa", bits),
		bins.exe("uia_controls", bits),
		bins.exe("uia_document", bits),
		bins.exe("controller_app", bits),
		bins.exe("controller_linked", bits),
		bins.dll(bits),
		bins.import_lib(bits),
	]
	return all(p.is_file() and p.stat().st_size > 0 for p in targets)


def _run_compile(cmd: list[str], *, cwd: Path | None = None) -> None:
	proc = subprocess.run(cmd, capture_output=True, text=True, check=False, cwd=cwd)
	if proc.returncode != 0:
		raise ToolchainError(
			f"Build command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stdout}\n{proc.stderr}"
		)


def _build_arch(arch: MingwArch, bins: WineBins) -> None:
	bits = arch.bits
	mcf_flag = f"-L{arch.mcf_lib}"
	mcf_inc_flags = ["-isystem", str(arch.mcf_inc)] if arch.mcf_inc is not None else []
	common_cxx = [
		"-std=c++17",
		"-O2",
		"-Wall",
		"-Wextra",
		"-mconsole",
		"-municode",
		"-static",
		*mcf_inc_flags,
		mcf_flag,
		"-s",
	]
	common_c = [
		"-O2",
		"-Wall",
		"-Wextra",
		"-mconsole",
		"-municode",
		"-static",
		*mcf_inc_flags,
		mcf_flag,
		"-s",
	]

	for name, src, libs in CXX_APPS:
		_run_compile(
			[str(arch.gxx), *common_cxx, str(APPS_DIR / src), "-o", str(bins.exe(name, bits)), *libs]
		)

	# Controller stub DLL + import library
	dll_out = bins.dll(bits)
	lib_out = bins.import_lib(bits)
	def_file = APPS_DIR / "nvdaController.def"
	dll_flags = ["-O2", "-Wall", "-Wextra", "-shared", "-static", *mcf_inc_flags, mcf_flag, "-s"]
	if bits == 32:
		dll_flags.append("-Wl,--kill-at")
	_run_compile(
		[
			str(arch.gcc),
			*dll_flags,
			"-o",
			str(dll_out),
			str(APPS_DIR / "controller_stub_dll.c"),
			str(def_file),
			"-lrpcrt4",
			"-luser32",
			"-lkernel32",
		]
	)

	if bits == 32:
		implib_def = bins.lib_dir / "nvdaController32_implib.def"
		implib_def.write_text("EXPORTS\n" + "\n".join(I686_STD_CALL_EXPORTS) + "\n", encoding="utf-8")
		_run_compile(
			[
				str(arch.dlltool),
				"-k",
				"-D",
				dll_out.name,
				"-d",
				str(implib_def),
				"-l",
				str(lib_out),
			],
			cwd=bins.lib_dir,
		)
	else:
		_run_compile(
			[
				str(arch.dlltool),
				"-D",
				dll_out.name,
				"-d",
				str(def_file),
				"-l",
				str(lib_out),
			],
			cwd=bins.lib_dir,
		)

	# controller_app (dynamic LoadLibraryW) and controller_linked (PE import linked)
	_run_compile(
		[
			str(arch.gcc),
			*common_c,
			str(APPS_DIR / "controller_app.c"),
			"-o",
			str(bins.exe("controller_app", bits)),
			"-lrpcrt4",
			"-luser32",
			"-lkernel32",
		]
	)
	_run_compile(
		[
			str(arch.gcc),
			*common_c,
			str(APPS_DIR / "controller_linked.c"),
			f"-L{bins.lib_dir}",
			f"-lnvdaControllerClient{bits}",
			"-o",
			str(bins.exe("controller_linked", bits)),
			"-lrpcrt4",
			"-luser32",
			"-lkernel32",
		]
	)


def ensure_apps(out_dir: Path, toolchain: Toolchain | None = None) -> WineBins:
	if prebuilt := os.environ.get("LINDA_WINE_FIXTURES_DIR"):
		bins = _bins_for_root(Path(prebuilt))
		_validate_bins(bins, require_libs=False)
		return bins

	tc = toolchain or discover_toolchain(require_mingw=True)
	if tc.mingw64 is None or tc.mingw32 is None:
		raise ToolchainError("MinGW 64-bit and 32-bit toolchains are required to compile Wine fixtures")

	bins = _bins_for_root(out_dir)
	bins.bin_dir.mkdir(parents=True, exist_ok=True)
	bins.dll_dir.mkdir(parents=True, exist_ok=True)
	bins.lib_dir.mkdir(parents=True, exist_ok=True)

	manifest_path = out_dir / ".build-manifest.json"
	manifest = _load_manifest(manifest_path)

	for arch in (tc.mingw64, tc.mingw32):
		key = f"arch_{arch.bits}"
		digest = _arch_manifest_hash(arch)
		if manifest.get(key) == digest and _arch_outputs_exist(bins, arch.bits):
			continue
		_build_arch(arch, bins)
		manifest[key] = digest

	_save_manifest(manifest_path, manifest)
	_validate_bins(bins, require_libs=True)
	return bins


def main(argv: list[str] | None = None) -> int:
	parser = argparse.ArgumentParser(description="Build 32-bit and 64-bit Wine E2E PE fixtures.")
	parser.add_argument("--out", required=True, type=Path, help="Output directory for bin/, dlls/, lib/")
	args = parser.parse_args(argv)
	bins = ensure_apps(args.out.resolve())
	print(f"Built Wine PE fixtures into {bins.root}")
	return 0


if __name__ == "__main__":
	raise SystemExit(main())
