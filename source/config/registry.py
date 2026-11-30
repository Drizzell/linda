# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2006-2025 NV Access Limited
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

from enum import Enum, nonmember

EASE_OF_ACCESS_APP_KEY_NAME = "nvda_nvda_v1"
NVDA_ADDON_PROG_ID = "NVDA.Addon.1"
ADDON_BUNDLE_EXTENSION = "nvda-addon"


class RegistryKey(str, Enum):
	_SOFTWARE = nonmember("SOFTWARE")
	CURRENT_VERSION = rf"{_SOFTWARE}\Microsoft\Windows\CurrentVersion"
	INSTALLED_COPY = rf"{CURRENT_VERSION}\Uninstall\NVDA"
	RUN = rf"{CURRENT_VERSION}\Run"
	NVDA = rf"{_SOFTWARE}\NVDA"
	APP_PATH = rf"{CURRENT_VERSION}\App Paths\nvda.exe"
	EXPLORER_ADVANCED = rf"{CURRENT_VERSION}\Explorer\Advanced"
	SYSTEM_POLICIES = rf"{CURRENT_VERSION}\Policies\System"
	NT_CURRENT_VERSION = rf"{_SOFTWARE}\Microsoft\Windows NT\CurrentVersion"
	EASE_OF_ACCESS = rf"{NT_CURRENT_VERSION}\Accessibility"
	EASE_OF_ACCESS_TEMP = rf"{NT_CURRENT_VERSION}\AccessibilityTemp"
	EASE_OF_ACCESS_APP = rf"{EASE_OF_ACCESS}\ATs\{EASE_OF_ACCESS_APP_KEY_NAME}"
	ADDON_PROG = rf"{_SOFTWARE}\Classes\{NVDA_ADDON_PROG_ID}"
	ADDON_EXT = rf"{_SOFTWARE}\Classes\.{ADDON_BUNDLE_EXTENSION}"
	REMOTE_URL_HANDLER = rf"{_SOFTWARE}\Classes\nvdaremote"

	CONFIG_IN_LOCAL_APPDATA_SUBKEY = "configInLocalAppData"
	FORCE_SECURE_MODE_SUBKEY = "forceSecureMode"
	SERVICE_DEBUG_SUBKEY = "serviceDebug"
