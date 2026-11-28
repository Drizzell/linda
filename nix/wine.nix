# Cross-compiled 32-bit and 64-bit Windows PE binaries for Linda's Wine/Proton bridge and
# NVDA Controller Client support. Built in a no-CC derivation so MinGW's setup-hook never clobbers
# the native C/C++ compiler in nix/linda.nix.
{
  lib,
  stdenvNoCC,
  gnumake,
  mingw64Cc,
  mingw32Cc,
  wine,
  mingw64McfgLib,
  mingw32McfgLib,
  mingw64McfgInc,
  mingw32McfgInc,
}:
stdenvNoCC.mkDerivation {
  pname = "linda-wine";
  version = "0.1";

  src = lib.fileset.toSource {
    root = ../.;
    fileset = ../wine;
  };

  nativeBuildInputs = [
    gnumake
    mingw64Cc
    mingw32Cc
    wine
  ];

  LINDA_MINGW64_MCFGTHREAD_LIB = mingw64McfgLib;
  LINDA_MINGW32_MCFGTHREAD_LIB = mingw32McfgLib;
  LINDA_MINGW64_MCFGTHREAD_INC = mingw64McfgInc;
  LINDA_MINGW32_MCFGTHREAD_INC = mingw32McfgInc;

  buildPhase = ''
    runHook preBuild
    make -C wine -j$NIX_BUILD_CORES BUILD_DIR="$PWD/build/wine" all
    runHook postBuild
  '';

  installPhase = ''
    runHook preInstall
    make -C wine BUILD_DIR="$PWD/build/wine" PREFIX="$out" install
    runHook postInstall
  '';

  meta = {
    description = "Linda's Wine bridge and NVDA Controller Client PE binaries";
    license = lib.licenses.gpl2Plus;
    platforms = lib.platforms.linux;
  };
}
