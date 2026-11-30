# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2006-2025 NV Access Limited, Peter Vágner, Aleksey Sadovoy, Patrick Zajda, Joseph Lee,
# Babbage B.V., Mozilla Corporation, Julien Cochuyt, Leonard de Ruijter, Cyrille Bougot
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Manages appModules."""

from __future__ import annotations  # noqa: I001
import ctypes
import importlib
import importlib.util
import itertools
import os
import sys
import threading
from types import ModuleType

import api
import appModules
import baseObject
import config
import exceptions
import extensionPoints
import globalVars
import NVDAObjects  # Catches errors before loading default appModule
from linuxPlatform import processes as _linuxProcesses
from logHandler import log
from utils import _deprecate


__getattr__ = _deprecate.handleDeprecations(
	_deprecate.MovedSymbol(
		"NVDAProcessID",
		"globalVars",
		"appPid",
	),
)


# Dictionary of processID:appModule pairs used to hold the currently running modules
runningTable: dict[int, AppModule] = {}
_getAppModuleLock = threading.RLock()
#: Notifies when another application is taking foreground.
#: This allows components to react upon application switches.
#: For example, braille triggers bluetooth polling for braille displays if necessary.
#: Handlers are called with no arguments.
post_appSwitch = extensionPoints.Action()


_executableNamesToAppModsAddons: dict[str, str] = {}
"""AppModules registered with a given binary by add-ons are placed here.
We cannot use l{appModules.EXECUTABLE_NAMES_TO_APP_MODS} for modules included in add-ons,
since appModules in add-ons should take precedence over the one bundled in NVDA.
"""


def registerExecutableWithAppModule(executableName: str, appModName: str) -> None:
	"""Registers appModule to be used for a given executable."""
	_executableNamesToAppModsAddons[executableName] = appModName


def unregisterExecutable(executableName: str) -> None:
	"""Removes the executable of a given name from the mapping of applications to appModules."""
	try:
		del _executableNamesToAppModsAddons[executableName]
	except KeyError:
		log.error(f"Executable {executableName} was not previously registered.")


def _getPossibleAppModuleNamesForExecutable(executableName: str) -> tuple[str, ...]:
	"""Returns list of the appModule names for a given executable.
	The names in the tuple are placed in order in which import of these aliases should be attempted that is:
	- The alias registered by add-ons if any add-on registered an appModule for the executable
	- Just the name of the executable to cover a standard appModule named the same as the executable
	- The alias from `appModules.EXECUTABLE_NAMES_TO_APP_MODS` if it exists.
	"""
	return tuple(
		aliasName
		for aliasName in (
			_executableNamesToAppModsAddons.get(executableName),
			executableName.replace(".", "_"),
			appModules.EXECUTABLE_NAMES_TO_APP_MODS.get(executableName),
		)
		if aliasName is not None
	)


def doesAppModuleExist(name: str) -> bool:
	"""Returns c{True} if App Module with a given name exists, c{False} otherwise."""
	try:
		modSpec = importlib.util.find_spec(f"appModules.{name}", package=appModules)
	except ImportError:
		modSpec = None
	if modSpec is None:
		return False
	return _linuxProcesses.isAppModuleUsable(name, modSpec.origin, os.path.dirname(appModules.__file__))


def _importAppModuleForExecutable(executableName: str) -> ModuleType | None:
	"""Import and return appModule for a given executable or `None` if there is no module."""
	for possibleModName in _getPossibleAppModuleNamesForExecutable(executableName):
		# First, check whether the module exists.
		# We need to do this separately
		# because even though an ImportError is raised when a module can't be found,
		# it might also be raised for other reasons.
		if doesAppModuleExist(possibleModName):
			return importlib.import_module(
				f"appModules.{possibleModName}",
				package="appModules",
			)
	return None  # Module not found


def getAppNameFromProcessID(processID: int, includeExt: bool = False) -> str:
	"""Finds out the application name of the given process.
	@param processID: the ID of the process of the application you wish to get the name of.
	@param includeExt: C{True} to include the extension of the application's executable filename,
	C{False} to exclude it.
	@returns: application name
	"""
	# A Linux executable's name is kept whole: a dot in it is part of the name, not an extension, so
	# LibreOffice is soffice.bin and its app module would be soffice_bin, not Windows' soffice.
	if processID == globalVars.appPid:
		return "nvda"
	appName = _linuxProcesses.getAppName(processID, includeExt=includeExt)
	if not appName:
		return appName
	modKey = _linuxProcesses.getAppName(processID) if includeExt else appName
	# An add-on's app module can fail to import here; fetchAppModule imports it again straight after
	# and reports the failure there.
	try:
		return _importAppModuleForExecutable(modKey).getAppNameFromHost(processID)
	except (AttributeError, LookupError, ImportError):
		pass
	return appName


def getProcessHandleFromProcessId(
	processId: int,
	fallBackToTopLevelWindowEnumeration: bool = True,
) -> int | None:
	"""Linux has no process handles; AppModule watches the process through a pidfd instead."""
	return None


def getAppModuleForNVDAObject(obj: NVDAObjects.NVDAObject) -> AppModule:
	if not isinstance(obj, NVDAObjects.NVDAObject):
		return
	return getAppModuleFromProcessID(obj.processID)


def getAppModuleFromProcessID(processID: int) -> AppModule:
	"""Finds the appModule that is for the given process ID. The module is also cached for later retrievals.
	@param processID: The ID of the process for which you wish to find the appModule.
	@returns: the appModule
	"""
	with _getAppModuleLock:
		mod = runningTable.get(processID)
		if not mod:
			appName = getAppNameFromProcessID(processID)
			mod = fetchAppModule(processID, appName)
			if not mod:
				raise RuntimeError("error fetching default appModule")
			runningTable[processID] = mod
	return mod


def update(processID, helperLocalBindingHandle=None, inprocRegistrationHandle=None):
	"""Tries to load a new appModule for the given process ID if need be."""
	mod = getAppModuleFromProcessID(processID)
	if helperLocalBindingHandle:
		mod.helperLocalBindingHandle = helperLocalBindingHandle
	if inprocRegistrationHandle:
		mod._inprocRegistrationHandle = inprocRegistrationHandle


def cleanup():
	"""Removes any appModules from the cache whose process has died."""
	for deadMod in [mod for mod in runningTable.values() if not mod.isAlive]:
		log.debug("application %s closed" % deadMod.appName)  # noqa: UP031
		del runningTable[deadMod.processID]
		if deadMod in set(  # noqa: C401, SIM102
			o.appModule for o in api.getFocusAncestors() + [api.getFocusObject()] if o and o.appModule
		):
			if hasattr(deadMod, "event_appLoseFocus"):
				deadMod.event_appLoseFocus()
		import eventHandler

		eventHandler.handleAppTerminate(deadMod)
		try:
			deadMod.terminate()
		except:  # noqa: E722
			log.exception("Error terminating app module %r" % deadMod)  # noqa: UP031


def fetchAppModule(processID: int, appName: str) -> AppModule:
	"""Returns an appModule found in the appModules directory, for the given application name.
	@param processID: process ID for it to be associated with
	@param appName: the application name for which an appModule should be found.
	@returns: the appModule.
	"""
	modName = appName

	try:
		importedMod = _importAppModuleForExecutable(modName)
		if importedMod is not None:
			return importedMod.AppModule(processID, appName)
		# Broad except since we do not know
		# what exceptions may be thrown during import / construction of the App Module.
	except Exception:
		log.exception(f"error in appModule {modName!r}")
		import ui  # noqa: I001
		import speech.priorities

		ui.message(
			# Translators: This is presented when errors are found in an appModule
			# (example output: error in appModule explorer).
			_("Error in appModule %s") % modName,
			speechPriority=speech.priorities.Spri.NOW,
		)

	# Use the base AppModule.
	return AppModule(processID, appName)


def reloadAppModules():
	"""Reloads running appModules.
	especially, it clears the cache of running appModules and deletes them from sys.modules.
	Each appModule will then be reloaded immediately.
	"""
	global appModules
	state = []
	for mod in runningTable.values():
		state.append(
			{
				key: getattr(mod, key)
				for key in (
					"processID",
					"helperLocalBindingHandle",
					"_inprocRegistrationHandle",
					# #5380: We must save config profile triggers so they can be cleaned up correctly.
					# Otherwise, they'll remain active forever.
					"_configProfileTrigger",
				)
				if hasattr(mod, key)
			},
		)
	terminate()
	del appModules
	mods = [k for k, v in sys.modules.items() if k.startswith("appModules") and v is not None]
	for mod in mods:
		del sys.modules[mod]
	import appModules
	from addonHandler.packaging import addDirsToPythonPackagePath

	addDirsToPythonPackagePath(appModules)
	initialize()
	for entry in state:
		pid = entry.pop("processID")
		mod = getAppModuleFromProcessID(pid)
		mod.__dict__.update(entry)
	# The appModule property for existing NVDAObjects will now be None, since their AppModule died.
	# Force focus, navigator, etc. objects to re-fetch,
	# since NVDA depends on the appModule property for these.
	for obj in itertools.chain((api.getFocusObject(), api.getNavigatorObject()), api.getFocusAncestors()):
		try:
			del obj._appModuleRef
		except AttributeError:
			continue
		# Fetch and cache right away; the process could die any time.
		obj.appModule  # noqa: B018


def initialize():
	"""Initializes the appModule subsystem."""
	if not initialize._alreadyInitialized:
		initialize._alreadyInitialized = True


initialize._alreadyInitialized = False


def terminate():
	for processID, app in runningTable.items():  # noqa: PERF102
		try:
			app.terminate()
		except:  # noqa: E722
			log.exception("Error terminating app module %r" % app)  # noqa: UP031
	runningTable.clear()


def handleAppSwitch(oldMods, newMods):
	newModsSet = set(newMods)
	processed = set()
	nextStage = []

	if not oldMods or oldMods[-1].appName != newMods[-1].appName:
		post_appSwitch.notify()

	# Determine all apps that are losing focus and fire appropriate events.
	for mod in reversed(oldMods):
		if mod in processed:
			# This app has already been handled.
			continue
		processed.add(mod)
		if mod in newModsSet:
			# This app isn't losing focus.
			continue
		processed.add(mod)
		# This app is losing focus.
		nextStage.append(mod)
		if not mod.sleepMode and hasattr(mod, "event_appModule_loseFocus"):
			try:
				mod.event_appModule_loseFocus()
			except exceptions.CallCancelled:
				pass

	nvdaGuiLostFocus = nextStage and nextStage[-1].appName == "nvda"
	if (
		not nvdaGuiLostFocus
		and (not oldMods or oldMods[-1].appName != "nvda")
		and newMods[-1].appName == "nvda"
	):
		# NVDA's GUI just got focus.
		import gui

		if gui.shouldConfigProfileTriggersBeSuspended():
			config.conf.suspendProfileTriggers()

	with config.conf.atomicProfileSwitch():
		# Exit triggers for apps that lost focus.
		for mod in nextStage:
			mod._configProfileTrigger.exit()
			mod._configProfileTrigger = None

		nextStage = []
		# Determine all apps that are gaining focus and enter triggers.
		for mod in newMods:
			if mod in processed:
				# This app isn't gaining focus or it has already been handled.
				continue
			processed.add(mod)
			# This app is gaining focus.
			nextStage.append(mod)
			trigger = mod._configProfileTrigger = AppProfileTrigger(mod.appName)
			trigger.enter()

	if nvdaGuiLostFocus:
		import gui

		if not gui.shouldConfigProfileTriggersBeSuspended():
			config.conf.resumeProfileTriggers()

	# Fire appropriate events for apps gaining focus.
	for mod in nextStage:
		if not mod.sleepMode and hasattr(mod, "event_appModule_gainFocus"):
			mod.event_appModule_gainFocus()


# base class for appModules
class AppModule(baseObject.ScriptableObject):
	"""Base app module.
	App modules provide specific support for a single application.
	Each app module should be a Python module or a package in the appModules package
	named according to the executable it supports.
	It should contain a C{AppModule} class which inherits from this base class.
	App modules can implement and bind gestures to scripts.
	These bindings will only take effect while an object in the associated application has focus.
	See L{ScriptableObject} for details.
	App modules can also receive NVDAObject events for objects within the associated application.
	This is done by implementing methods called C{event_eventName},
	where C{eventName} is the name of the event; e.g. C{event_gainFocus}.
	These event methods take two arguments: the NVDAObject on which the event was fired
	and a callable taking no arguments which calls the next event handler.
	"""

	#: Whether NVDA should sleep while in this application (e.g. the application is self-voicing).
	#: If C{True}, all events and script requests inside this application are silently dropped.
	#: @type: bool
	sleepMode = False

	processID: int
	"""The ID of the process this appModule is for"""

	appName: str
	"""The application name"""

	def __init__(self, processID, appName=None):
		super().__init__()
		self.processID = processID
		if appName is None:
			appName = getAppNameFromProcessID(processID)
		self.appName = appName
		self.processHandle = None
		self._processWatch = _linuxProcesses.ProcessWatch(processID)
		self.helperLocalBindingHandle: ctypes.c_long | None = None
		self._inprocRegistrationHandle = None

	processExecutablePath: str
	"""The path to the executable of the current process."""

	def _get_processExecutablePath(self) -> str:
		return _linuxProcesses.getExecutablePath(self.processID)

	def _setProductInfo(self):
		"""Set productName and productVersion attributes."""
		self.productName, self.productVersion = _linuxProcesses.getProductInfo(self.processID)

	def _get_productName(self):
		self._setProductInfo()
		return self.productName

	def _get_productVersion(self):
		self._setProductInfo()
		return self.productVersion

	def __repr__(self):
		return (
			f"{self.__class__.__name__}"
			f"({self.appModuleName}, appName={self.appName!r}, processID={self.processID!r})"
		)

	def _get_appModuleName(self):
		return self.__class__.__module__.split(".")[-1]

	_liveForEver: bool = False
	isAlive: bool

	def _get_isAlive(self) -> bool:
		if self._liveForEver:
			return True
		return self._processWatch.isAlive

	def terminate(self):
		"""Terminate this app module.
		This is called to perform any clean up when this app module is being destroyed.
		Subclasses should call the superclass method first.
		"""
		self._processWatch.close()

	def chooseNVDAObjectOverlayClasses(self, obj, clsList):
		"""Choose NVDAObject overlay classes for a given NVDAObject.
		This is called when an NVDAObject is being instantiated after L{NVDAObjects.NVDAObject.findOverlayClasses} has been called on the API-level class.
		This allows an AppModule to add or remove overlay classes.
		"""

	# optimisation: Make it easy to detect that this hasn't been overridden.
	chooseNVDAObjectOverlayClasses._isBase = True

	def _get_appPath(self):
		"""Returns the full path for the executable."""
		self.appPath = _linuxProcesses.findExecutablePath(self.processID)
		return self.appPath

	def _get_is64BitProcess(self) -> bool:
		"""Whether the underlying process is a 64 bit process."""
		self.is64BitProcess = _linuxProcesses.is64Bit(self.processID)
		return self.is64BitProcess

	def _get_isWindowsStoreApp(self) -> bool:
		return False

	def _get_isRunningUnderDifferentLogonSession(self) -> bool:
		"""Returns whether the application for this appModule was started under a different user."""
		self.isRunningUnderDifferentLogonSession = _linuxProcesses.isOtherUser(self.processID)
		return self.isRunningUnderDifferentLogonSession

	def _get_appArchitecture(self) -> str:
		"""Returns the target architecture for the specified app."""
		self.appArchitecture = _linuxProcesses.getArchitecture(self.processID)
		return self.appArchitecture

	def _get_statusBar(self):
		"""Retrieve the status bar object of the application."""
		# AT-SPI finds it by role, where a lookup by position finds whatever lies at the corner.
		findStatusBar = getattr(api.getForegroundObject(), "findStatusBar", None)
		return findStatusBar() if findStatusBar is not None else None

	def getStatusBarText(self, obj: NVDAObjects.NVDAObject) -> str:
		"""Get the text from the given status bar.
		If C{NotImplementedError} is raised, L{api.getStatusBarText} will resort to
		retrieve the name of the status bar and the names and values of all of its children.
		"""
		raise NotImplementedError()

	def _get_statusBarTextInfo(self):
		"""Retrieve a L{TextInfo} positioned at the status bar of the application."""
		raise NotImplementedError()

	devInfo: list[str]
	"""Information about this appModule useful to developers."""

	def _get_devInfo(self) -> list[str]:
		"""Information about this appModule useful to developers.
		For an NVDAObject, its appModule devInfo is appended to NVDAObject.devInfo.
		Subclasses may extend this, calling the superclass property first.
		@return: A list of text strings providing information about this appModule useful to developers.
		"""
		info = []
		try:
			ret = repr(self)
		except Exception as e:  # noqa: BLE001
			ret = f"exception: {e}"
		info.append(f"appModule: {ret}")
		try:
			ret = repr(self.productName)
		except Exception as e:  # noqa: BLE001
			ret = f"exception: {e}"
		info.append(f"appModule.productName: {ret}")
		try:
			ret = repr(self.productVersion)
		except Exception as e:  # noqa: BLE001
			ret = f"exception: {e}"
		info.append(f"appModule.productVersion: {ret}")
		try:
			ret = repr(self.helperLocalBindingHandle)
		except Exception as e:  # noqa: BLE001
			ret = f"exception: {e}"
		info.append(f"appModule.helperLocalBindingHandle: {ret}")
		try:
			ret = repr(self.appArchitecture)
		except Exception as e:  # noqa: BLE001
			ret = f"exception: {e}"
		info.append(f"appModule.appArchitecture: {ret}")
		return info


class AppProfileTrigger(config.ProfileTrigger):
	"""A configuration profile trigger for when a particular application has focus."""

	def __init__(self, appName):
		self.spec = "app:%s" % appName  # noqa: UP031
