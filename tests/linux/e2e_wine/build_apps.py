"""Two-tier 32-bit and 64-bit Windows PE compiler and manifest-hashed cache."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
APPS_DIR = HERE / "apps"
ROOT = HERE.parent.parent.parent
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
	mcf_lib: Path | None
	mcf_inc: Path | None

	@property
	def mcfgthread_flags(self) -> list[str]:
		"""Extra paths for compilers whose thread runtime lives outside their defaults."""
		flags = []
		if self.mcf_inc is not None:
			flags.extend(("-isystem", str(self.mcf_inc)))
		if self.mcf_lib is not None:
			flags.append(f"-L{self.mcf_lib}")
		return flags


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


def _resolve_wine() -> tuple[Path, Path, Path]:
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
	if wine_path is None or not wine_path.is_file():
		raise ToolchainError("Wine binary not found on PATH. Set LINDA_WINE to a Wine executable or prefix.")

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
		if found := shutil.which(val):
			return Path(found)
		raise ToolchainError(f"{explicit_env}={val!r} is not executable")
	if directory := os.environ.get(bin_env):
		if found := shutil.which(str(Path(directory).absolute() / tool_name)):
			return Path(found)
		raise ToolchainError(f"{bin_env}={directory!r} contains no executable {tool_name}")
	if found := shutil.which(tool_name):
		return Path(found)
	return None


def _configured_directory(filename: str, *variables: str) -> Path | None:
	for variable in variables:
		if value := os.environ.get(variable):
			directory = Path(value)
			if (directory / filename).is_file():
				return directory
			raise ToolchainError(f"{variable}={value!r} contains no {filename}")
	return None


def _find_mcf_lib(bits: int, gxx: Path) -> Path | None:
	configured = _configured_directory(
		"libmcfgthread.a", f"LINDA_MINGW{bits}_MCFGTHREAD_LIB", f"LINDA_MINGW{bits}_MCF_LIB"
	)
	if configured is not None:
		return configured

	probe = subprocess.run(
		[str(gxx), "-print-file-name=libmcfgthread.a"],
		capture_output=True,
		text=True,
		check=False,
	)
	out = probe.stdout.strip()
	if "/" in out and Path(out).is_file():
		return Path(out).parent

	return None


def _find_mcf_inc(bits: int, mcf_lib: Path | None) -> Path | None:
	configured = _configured_directory(
		"mcfgthread/gthr.h",
		f"LINDA_MINGW{bits}_MCFGTHREAD_INC",
		f"LINDA_MINGW{bits}_MCFGTHREAD_INCLUDE",
		f"LINDA_MINGW{bits}_MCF_INC",
	)
	if configured is not None:
		return configured
	if mcf_lib is not None:
		include = mcf_lib.parent / "include"
		if (include / "mcfgthread" / "gthr.h").is_file():
			return include
	return None


def _resolve_mingw_arch(bits: int, triple: str) -> MingwArch:
	cxx_env = f"LINDA_MINGW{bits}_CXX"
	bin_env = f"LINDA_MINGW{bits}_BIN"
	gxx = _find_tool(cxx_env, bin_env, f"{triple}-g++")
	gcc = _find_tool("", bin_env, f"{triple}-gcc")
	dlltool = _find_tool("", bin_env, f"{triple}-dlltool")

	if gxx is None or gcc is None or dlltool is None:
		raise ToolchainError(
			f"MinGW {bits}-bit toolchain ({triple}) is incomplete. Put its gcc, g++ and dlltool on PATH, "
			f"set {bin_env} to their directory, or set LINDA_WINE_FIXTURES_DIR to prebuilt fixtures."
		)

	mcf_lib = _find_mcf_lib(bits, gxx)
	return MingwArch(
		bits=bits,
		triple=triple,
		gcc=gcc,
		gxx=gxx,
		dlltool=dlltool,
		mcf_lib=mcf_lib,
		mcf_inc=_find_mcf_inc(bits, mcf_lib),
	)


def discover_toolchain(*, require_mingw: bool = True) -> Toolchain:
	wine, wineserver, wineboot = _resolve_wine()
	mingw64 = _resolve_mingw_arch(64, "x86_64-w64-mingw32") if require_mingw else None
	mingw32 = _resolve_mingw_arch(32, "i686-w64-mingw32") if require_mingw else None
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
	common_cxx = [
		"-std=c++17",
		"-O2",
		"-Wall",
		"-Wextra",
		"-mconsole",
		"-municode",
		"-static",
		*arch.mcfgthread_flags,
		"-s",
	]
	common_c = [
		"-O2",
		"-Wall",
		"-Wextra",
		"-mconsole",
		"-municode",
		"-static",
		*arch.mcfgthread_flags,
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
	dll_flags = ["-O2", "-Wall", "-Wextra", "-shared", "-static", *arch.mcfgthread_flags, "-s"]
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
