# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2022-2025 NV Access Limited
# This file may be used under the terms of the GNU General Public License, version 2 or later.
# For more details see: https://www.gnu.org/licenses/gpl-2.0.html

import os
import sys
import time
from importlib.util import find_spec

import globalVars


class _WritePaths:
	@property
	def configDir(self) -> str:
		return globalVars.appArgs.configPath

	@configDir.setter
	def configDir(self, configPath: str):
		globalVars.appArgs.configPath = configPath
		return configPath

	@property
	def addonsDir(self) -> str:
		return os.path.join(self.configDir, "addons")

	@property
	def addonStoreDir(self) -> str:
		# A cache, which the XDG specification keeps apart from configuration.
		from linuxPlatform import xdg

		return os.path.join(xdg.cacheDirFor(self.configDir), "addonStore")

	@property
	def addonStoreDownloadDir(self) -> str:
		return os.path.join(self.addonStoreDir, "_dl")

	@property
	def profilesDir(self) -> str:
		return os.path.join(self.configDir, "profiles")

	@property
	def remoteAccessDir(self) -> str:
		return os.path.join(self.configDir, "remoteAccess")

	@property
	def scratchpadDir(self) -> str:
		return os.path.join(self.configDir, "scratchpad")

	@property
	def speechDictsDir(self) -> str:
		return os.path.join(self.configDir, "speechDicts")

	@property
	def voiceDictsDir(self) -> str:
		return os.path.join(self.speechDictsDir, "voiceDicts.v1")

	@property
	def voiceDictsBackupDir(self) -> str:
		return os.path.join(self.speechDictsDir, "voiceDictsBackup.v0")

	@property
	def nvdaConfigFile(self) -> str:
		return os.path.join(self.configDir, "nvda.ini")

	@property
	def nvdaCustomSectionsFile(self) -> str:
		return os.path.join(self.configDir, "customSections.yaml")

	@property
	def addonStateFile(self) -> str:
		from addonHandler import STATE_FILENAME

		return os.path.join(self.configDir, STATE_FILENAME)

	@property
	def _oldAddonStateFile(self) -> str:
		from addonHandler import _OLD_STATE_FILENAME

		return os.path.join(self.configDir, _OLD_STATE_FILENAME)

	@property
	def profileTriggersFile(self) -> str:
		return os.path.join(self.configDir, "profileTriggers.ini")

	@property
	def gesturesConfigFile(self) -> str:
		return os.path.join(self.configDir, "gestures.ini")

	@property
	def speechDictDefaultFile(self) -> str:
		return os.path.join(self.speechDictsDir, "default.dic")

	@property
	def guiStateFile(self) -> str:
		return os.path.join(self.configDir, "guiState.ini")

	def getSymbolsConfigFile(self, locale: str) -> str:
		return os.path.join(self.configDir, f"symbols-{locale}.dic")

	def getProfileConfigFile(self, name: str) -> str:
		return os.path.join(self.profilesDir, f"{name}.ini")


class _ReadPaths:
	@property
	def cppjiebaDll(self) -> str:
		raise FileNotFoundError("cppjieba native library is not built on Linux")

	@property
	def cppjiebaDictsDir(self) -> str:
		return os.path.join(globalVars.appDir, "cppjieba", "dicts")

	@property
	def mathCATDir(self) -> str:
		"""
		Base directory for MathCAT assets (rules etc.).
		"""
		if (binding := find_spec("libmathcat_py")) and binding.origin:
			assets = os.path.join(os.path.dirname(os.path.realpath(binding.origin)), "mathcatAssets")
			if os.path.isdir(assets):
				return assets
		return os.path.join(globalVars.appDir, "mathcatAssets")


WritePaths = _WritePaths()
ReadPaths = _ReadPaths()


def isRunningAsSource() -> bool:
	"""True if Linda is running from a source checkout."""
	return getattr(sys, "frozen", None) is None


def _allowDeprecatedAPI() -> bool:
	"""
	Used for marking code as deprecated.
	This should never be False in released code.

	Making this False may be useful for testing if code is compliant without using deprecated APIs.
	Note that deprecated code may be imported at runtime,
	and as such, this value cannot be changed at runtime to test compliance.
	"""
	return True


def getStartTime() -> float:
	return globalVars.startTime


def _initializeStartTime() -> None:
	assert globalVars.startTime == 0
	globalVars.startTime = time.time()


def _getExitCode() -> int:
	return globalVars.exitCode


def _setExitCode(exitCode: int) -> None:
	globalVars.exitCode = exitCode


def shouldWriteToDisk() -> bool:
	"""
	Never save config or state if running securely or if running from the launcher.
	"""
	return not (globalVars.appArgs.secure or globalVars.appArgs.launcher)


class _TrackNVDAInitialization:
	"""
	During NVDA initialization,
	core._initializeObjectCaches needs to cache the desktop object,
	regardless of lock state.
	Security checks may cause the desktop object to not be set if NVDA starts on the lock screen.
	As such, during initialization, NVDA should behave as if the session is unlocked,
	i.e. winAPI.sessionTracking.isLockScreenModeActive should return False.
	"""

	_isNVDAInitialized = False
	"""When False, isLockScreenModeActive is forced to return False.
	"""

	@staticmethod
	def markInitializationComplete():
		assert not _TrackNVDAInitialization._isNVDAInitialized
		_TrackNVDAInitialization._isNVDAInitialized = True

	@staticmethod
	def isInitializationComplete() -> bool:
		return _TrackNVDAInitialization._isNVDAInitialized


def _forceSecureModeEnabled() -> bool:
	return False


def _serviceDebugEnabled() -> bool:
	return False


def _configInLocalAppDataEnabled() -> bool:
	return False
