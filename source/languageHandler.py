# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2007-2026 NV Access Limited, Joseph Lee, Łukasz Golonka, Cyrille Bougot, Leonard de Ruijter
# This file may be used under the terms of the GNU General Public License, version 2 or later, as modified by the NVDA license.
# For full terms and any additional permissions, see the NVDA license file: https://github.com/nvaccess/nvda/blob/master/copying.txt

"""Language and localization support."""

import enum
import gettext
import locale
import os
import weakref

import globalVars
from linuxPlatform import branding, posixLocale
from logHandler import log
from utils._deprecate import RemovedSymbol, handleDeprecations

LOCALE_USER_DEFAULT = 0x400
LOCALE_CUSTOM_UNSPECIFIED = 0x1000
CP_ACP = "0"
LCID_NONE = 0

LANGS_WITHOUT_TRANSLATIONS: frozenset[str] = frozenset(("en",))

_language: str | None = None
installedTranslation: weakref.ReferenceType | None = None

_LCID_TO_LOCALE_NAME_OVERRIDES = {
	0x0092: "ckb",  # Central Kurdish
	0x0492: "ckb",  # Central Kurdish - Iraq
	0x7C92: "ckb",  # Central Kurdish
}

__getattr__ = handleDeprecations(
	RemovedSymbol(
		"LCIDS_TO_TRANSLATED_LOCALES",
		_LCID_TO_LOCALE_NAME_OVERRIDES,
		message="Use languageHandler.windowsLCIDToLocaleName instead.",
	),
)


class LOCALE(enum.IntEnum):
	SLANGUAGE = 0x2
	SLIST = 0xC
	IMEASURE = 0xD
	SLANGDISPLAYNAME = 0x6F
	SENGLISHLANGUAGENAME = 0x00001001
	SENGLISHCOUNTRYNAME = 0x00001002
	IDEFAULTANSICODEPAGE = 0x00001004


def isNormalizedWin32Locale(localeName: str) -> bool:
	hyphensCount = localeName.count("-")
	underscoresCount = localeName.count("_")
	if not hyphensCount and not underscoresCount:
		return True
	return bool(hyphensCount)


def normalizeLocaleForWin32(localeName: str) -> str:
	if not isNormalizedWin32Locale(localeName):
		localeName = localeName.replace("_", "-", 1)
	return localeName


def localeNameToWindowsLCID(localeName: str) -> int:
	return LCID_NONE


def windowsLCIDToLocaleName(lcid: int) -> str | None:
	"""Gets a normalized locale from a Windows LCID."""
	localeName = _LCID_TO_LOCALE_NAME_OVERRIDES.get(lcid)
	if not localeName:
		localeName = locale.windows_locale.get(lcid)
	if localeName:
		return normalizeLanguage(localeName)
	return None


def getLanguageDescription(language: str) -> str | None:
	"""Finds out the description (localized full name) of a given locale name."""
	if language == "Windows":
		# Translators: the label for the system default NVDA interface language.
		return _("User default")
	desc: str | None = posixLocale.languageDescription(language)
	if not desc:
		import localesData

		desc = localesData.LANG_NAMES_TO_LOCALIZED_DESCS.get(language, None)
	if not desc:
		log.debugWarning(f"Unable to provide a description for the following language: {language}")
	return desc


def englishLanguageNameFromNVDALocale(localeName: str) -> str | None:
	return posixLocale.englishLanguageName(localeName)


def englishCountryNameFromNVDALocale(localeName: str) -> str | None:
	return posixLocale.englishCountryName(localeName)


def ansiCodePageFromNVDALocale(localeName: str) -> str | None:
	return posixLocale.ansiCodePage(localeName)


def listNVDALocales() -> list[str]:
	localesDir = os.path.join(globalVars.appDir, "locale")
	locales = [
		x
		for x in os.listdir(localesDir)
		if os.path.isfile(os.path.join(localesDir, x, "LC_MESSAGES", "nvda.mo"))
	]
	if "en" not in locales:
		locales.append("en")
		locales.sort()
	locales.insert(0, "Windows")
	return locales


def getAvailableLanguages(presentational: bool = False) -> list[tuple[str, str]]:
	"""Generates a list of locale names, plus their full localized language and country names."""
	locales = listNVDALocales()
	langs = [(lc, getLanguageDescription(lc)) for lc in locales]
	# Translators: The pattern defining how languages are displayed and sorted in the general
	# setting panel language list.
	fullDescPattern = _("{desc}, {lc}")
	isDescFirst = fullDescPattern.find("{desc}") < fullDescPattern.find("{lc}")
	if presentational and isDescFirst:
		langs.sort(key=lambda lang: locale.strxfrm(lang[1] if lang[1] else lang[0]))
	for index, lang in enumerate(langs):
		if lang[0] == "Windows":
			break
	userDefault = langs.pop(index)
	langs = [userDefault] + [
		(lc, (fullDescPattern.format(desc=desc, lc=lc) if desc else lc)) for lc, desc in langs
	]
	return langs


def isLanguageForced() -> bool:
	"""Returns `True` if language is provided from the command line - `False` otherwise."""
	return globalVars.appArgs.language is not None


def getWindowsLanguage():
	"""Fetches the locale name of the user's configured UI language."""
	return posixLocale.uiLanguage(listNVDALocales())


def _createGettextTranslation(
	localeName: str,
) -> tuple[(None | gettext.GNUTranslations | gettext.NullTranslations), (str | None)]:
	if localeName in LANGS_WITHOUT_TRANSLATIONS:
		return gettext.translation("nvda", fallback=True), localeName
	try:
		trans = gettext.translation("nvda", localedir="locale", languages=[localeName])
		return trans, localeName
	except OSError:
		log.debugWarning(f"couldn't set the translation service locale to {localeName}")
		return None, None


def setLanguage(lang: str) -> None:
	"""Sets the translation service and process locale for `lang`."""
	global _language

	if lang == "Windows":
		localeName = getWindowsLanguage()
	else:
		localeName = lang

	trans, validatedLocalName = _createGettextTranslation(localeName)
	if trans is None and "_" in localeName:
		localeName = localeName.split("_")[0]
		trans, validatedLocalName = _createGettextTranslation(localeName)
	if trans is None:
		trans, validatedLocalName = _createGettextTranslation("en")
	_language = validatedLocalName

	trans = branding.RenamingTranslations(trans)
	trans.install(names=["pgettext", "npgettext", "ngettext"])
	setLocale(getLanguage())

	global installedTranslation
	installedTranslation = weakref.ref(trans)


def localeStringFromLocaleCode(localeCode: str) -> str:
	normalizedLocaleCode = normalizeLocaleForWin32(localeCode)
	langName = englishLanguageNameFromNVDALocale(normalizedLocaleCode)
	if langName is None:
		raise ValueError(f"Locale code {localeCode} not supported")
	countryName = englishCountryNameFromNVDALocale(normalizedLocaleCode)
	codePage = ansiCodePageFromNVDALocale(normalizedLocaleCode)
	return f"{langName}_{countryName}.{codePage}"


def _setPythonLocale(localeString: str) -> bool:
	try:
		locale.setlocale(locale.LC_ALL, localeString)
		locale.getlocale()
		log.debug(f"set python locale to {localeString}")
		return True
	except locale.Error:
		log.debugWarning(f"python locale {localeString} could not be set")
		return False
	except ValueError:
		log.debugWarning(f"python locale {localeString} could not be retrieved with getlocale")
		return False


def setLocale(localeName: str) -> None:
	posixLocale.setLocale(localeName)


def getLanguage() -> str:
	return _language


def normalizeLanguage(lang: str) -> str | None:
	"""Normalizes a language-dialect string into a standard form."""
	lang = lang.replace("-", "_")
	ld = lang.split("_")
	ld[0] = ld[0].lower()
	# Filter out meta languages such as x-western
	if ld[0] == "x":
		return None
	if len(ld) >= 2:
		ld[1] = ld[1].upper()
	return "_".join(ld)


def useImperialMeasurements() -> bool:
	"""Whether measurements should be reported as imperial rather than metric."""
	return posixLocale.usesImperialMeasurements()


def stripLocaleFromLangCode(langWithOptionalLocale: str) -> str:
	"""Get the lang code e.g. 'en' for 'en-au' or 'chr' for 'chr-US-Qaaa-x-west'."""
	return langWithOptionalLocale.split("-")[0]
