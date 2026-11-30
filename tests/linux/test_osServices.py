"""Paths, saved configuration, language, the command line and the operating system's answers on Linux.

nix develop . -c tests/linux/rig python -m pytest tests/linux/test_osServices.py
"""

import logging
import os
import stat
import subprocess
import textwrap
from pathlib import Path

import harness

#: The steps of core.main that the tests take one at a time, on top of what nvda.pyw establishes
#: before it, which runChild's appDir level sets up.
PRELUDE = """
import os

import globalVars


def startConfig():
	# core.main's own steps, from finding the configuration directory to loading it.
	import config
	from NVDAState import WritePaths

	if not WritePaths.configDir:
		WritePaths.configDir = config.getUserDefaultConfigPath()
	config.initConfigPath()
	config.initialize()
	return config


def startCore():
	# NVDA's modules import each other in one big cycle, which resolves only when entered where
	# core.main enters it.
	config = startConfig()
	import NVDAHelper  # noqa: F401

	return config
"""

#: The rig's environment holds LANG=C.UTF-8 and no other locale variable. A test that gives a child
#: its own locale clears all of them first, so that only the variables it names decide.
NO_LOCALE = {name: "" for name in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LC_MEASUREMENT", "LC_TIME", "LANG")}


def run(tmpPath: Path, body: str, env: dict[str, str] | None = None) -> harness.ChildResult:
	"""Run body after PRELUDE, keeping every record logged at WARNING or above in logRecords."""
	return harness.runChild(
		tmpPath,
		PRELUDE + textwrap.dedent(body),
		prepare="appDir",
		env=env,
		recordLevel=logging.WARNING,
	)


def warnings(done: harness.ChildResult, about: str) -> list[str]:
	"""The warnings the run logged whose text holds about."""
	return [r for r in done.logRecords if r.startswith("WARNING: ") and about in r]


def xdgEnv(tmpPath: Path) -> dict[str, str]:
	return {"XDG_CONFIG_HOME": str(tmpPath / "xdgConfig"), "XDG_CONFIG_DIRS": str(tmpPath / "xdgSystem")}


def test_firstRunCreatesConfigurationUnderXdgConfigHome(tmp_path):
	done = run(
		tmp_path,
		"""
		config = startConfig()
		from NVDAState import WritePaths

		with open(WritePaths.nvdaConfigFile, encoding="utf-8") as f:
			nvdaIni = f.read()
		result = {
			"configDir": WritePaths.configDir,
			"entries": sorted(os.listdir(WritePaths.configDir)),
			"nvdaIni": nvdaIni,
			"baseConfigError": config.conf.baseConfigError,
		}
		""",
		env=xdgEnv(tmp_path),
	)
	done.assertClean()
	assert done.value["configDir"] == str(tmp_path / "xdgConfig" / "linda")
	assert done.value["entries"] == ["addons", "nvda.ini", "profiles", "speechDicts"]
	assert done.value["nvdaIni"].startswith("schemaVersion = 25")
	assert done.value["baseConfigError"] is False


def test_defaultConfigurationIgnoresARelativeXdgConfigHome(tmp_path):
	done = run(
		tmp_path,
		"""
		import config

		result = config.getUserDefaultConfigPath()
		""",
		# The specification makes a relative path invalid, so ~/.config is used instead.
		env={"XDG_CONFIG_HOME": "relative/config"},
	)
	done.assertClean()
	assert done.value == os.path.join(os.path.expanduser("~"), ".config", "linda")
	assert not done.value.startswith(str(harness.SOURCE))


def test_formerNamesDirectoriesAreAdoptedOnlyWhereTheCurrentOnesAreMissing(tmp_path):
	configHome = tmp_path / "xdgConfig"
	stateHome = tmp_path / "xdgState"
	(configHome / "basedreader").mkdir(parents=True)
	(configHome / "basedreader" / "nvda.ini").write_text("schemaVersion = 25\n", encoding="utf-8")
	(stateHome / "basedreader").mkdir(parents=True)
	(stateHome / "linda").mkdir()
	done = run(
		tmp_path,
		"""
		from linuxPlatform import xdg

		before = xdg.readableUserConfigDir()
		failures = xdg.adoptFormerDirectories()
		result = {"before": before, "after": xdg.readableUserConfigDir(), "failures": failures}
		""",
		env={"XDG_CONFIG_HOME": str(configHome), "XDG_STATE_HOME": str(stateHome)},
	)
	done.assertClean()
	assert done.value == {
		"before": str(configHome / "basedreader"),
		"after": str(configHome / "linda"),
		"failures": [],
	}
	assert sorted(os.listdir(configHome)) == ["basedreader", "linda"]
	# What a copy from before the rename reads and writes is the same directory.
	assert os.readlink(configHome / "basedreader") == "linda"
	assert (configHome / "linda" / "nvda.ini").read_text(encoding="utf-8") == "schemaVersion = 25\n"
	# Something already started under the current name there, so the former directory stays as it is.
	assert sorted(os.listdir(stateHome)) == ["basedreader", "linda"]


def test_changedSettingSurvivesSaveAndReload(tmp_path):
	env = xdgEnv(tmp_path)
	saved = run(
		tmp_path,
		"""
		config = startConfig()
		config.conf["keyboard"]["speakTypedWords"] = 2
		config.conf["speech"]["symbolLevel"] = 300
		config.conf.save()
		from NVDAState import WritePaths

		result = sorted(os.listdir(WritePaths.configDir))
		""",
		env=env,
	)
	saved.assertClean()
	assert not [name for name in saved.value if name.endswith(".tmp")], saved.value
	reloaded = run(
		tmp_path,
		"""
		config = startConfig()
		result = {
			"speakTypedWords": config.conf["keyboard"]["speakTypedWords"],
			"symbolLevel": config.conf["speech"]["symbolLevel"],
			"baseConfigError": config.conf.baseConfigError,
		}
		""",
		env=env,
	)
	reloaded.assertClean()
	assert reloaded.value == {"speakTypedWords": 2, "symbolLevel": 300, "baseConfigError": False}


def test_faultTolerantFileReplacesWholeOrNotAtAll(tmp_path):
	target = tmp_path / "nvda.ini"
	target.write_text("original\n", encoding="utf-8")
	done = run(
		tmp_path,
		f"""
		import stat
		from fileUtils import FaultTolerantFile

		target = {str(target)!r}
		synced = []
		realFsync = os.fsync


		def fsync(fd):
			fd = fd if isinstance(fd, int) else fd.fileno()
			synced.append("directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
			realFsync(fd)


		os.fsync = fsync
		try:
			with FaultTolerantFile(target) as f:
				f.write(b"half a fil")
				raise RuntimeError("interrupted by the test")
		except RuntimeError:
			pass
		with open(target, encoding="utf-8") as f:
			afterFailure = f.read()
		synced.clear()
		with FaultTolerantFile(target) as f:
			f.write(b"replacement\\n")
		with open(target, encoding="utf-8") as f:
			afterSuccess = f.read()
		result = {{"afterFailure": afterFailure, "afterSuccess": afterSuccess, "synced": synced}}
		""",
	)
	done.assertClean()
	assert done.value["afterFailure"] == "original\n"
	assert done.value["afterSuccess"] == "replacement\n"
	# The new content is on disk before it takes the old file's name, and the name is on disk after.
	assert done.value["synced"] == ["file", "directory"]
	assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_savingThroughALinkKeepsTheLink(tmp_path):
	configDir = tmp_path / "config"
	dotfiles = tmp_path / "dotfiles"
	readOnly = tmp_path / "readOnly"
	for directory in (configDir, dotfiles, readOnly):
		directory.mkdir()
	(dotfiles / "nvda.ini").write_text("original\n", encoding="utf-8")
	(configDir / "nvda.ini").symlink_to(dotfiles / "nvda.ini")
	(readOnly / "profile.ini").write_text("original\n", encoding="utf-8")
	(configDir / "profile.ini").symlink_to(readOnly / "profile.ini")
	readOnly.chmod(0o555)
	try:
		done = run(
			tmp_path,
			f"""
			from fileUtils import FaultTolerantFile

			with FaultTolerantFile({str(configDir / "nvda.ini")!r}) as f:
				f.write(b"replacement\\n")
			try:
				with FaultTolerantFile({str(configDir / "profile.ini")!r}) as f:
					f.write(b"replacement\\n")
				intoReadOnly = "saved"
			except PermissionError:
				intoReadOnly = "PermissionError"
			result = {{"intoReadOnly": intoReadOnly, "left": sorted(os.listdir({str(configDir)!r}))}}
			""",
		)
	finally:
		readOnly.chmod(0o755)
	done.assertClean()
	assert (configDir / "nvda.ini").is_symlink()
	assert (dotfiles / "nvda.ini").read_text(encoding="utf-8") == "replacement\n"
	# A link into a directory NVDA may not write fails as a read-only file does, and leaves no debris.
	assert done.value == {"intoReadOnly": "PermissionError", "left": ["nvda.ini", "profile.ini"]}
	assert (configDir / "profile.ini").is_symlink()
	assert (readOnly / "profile.ini").read_text(encoding="utf-8") == "original\n"


def test_saveSurvivesAFileSystemThatCannotSyncDirectories(tmp_path):
	target = tmp_path / "nvda.ini"
	target.write_text("original\n", encoding="utf-8")
	done = run(
		tmp_path,
		f"""
		import errno
		import stat
		from fileUtils import FaultTolerantFile

		realFsync = os.fsync


		def fsync(fd):
			fd = fd if isinstance(fd, int) else fd.fileno()
			if stat.S_ISDIR(os.fstat(fd).st_mode):
				raise OSError(errno.EINVAL, "Invalid argument")
			realFsync(fd)


		os.fsync = fsync
		with FaultTolerantFile({str(target)!r}) as f:
			f.write(b"replacement\\n")
		""",
	)
	done.assertClean()
	assert target.read_text(encoding="utf-8") == "replacement\n"


# Upgrading a schema 13 configuration looks the old speech output device up among the audio devices.
def test_olderWindowsConfigurationUpgrades(tmp_path):
	configDir = tmp_path / "xdgConfig" / "linda"
	configDir.mkdir(parents=True)
	(configDir / "nvda.ini").write_text(
		"schemaVersion = 13\n[speech]\n\toutputDevice = Speakers (Realtek High Definition Audio)\n"
		"\tsymbolLevel = 300\n",
		encoding="utf-8",
	)
	done = run(
		tmp_path,
		"""
		config = startConfig()
		result = {
			"baseConfigError": config.conf.baseConfigError,
			"entries": sorted(os.listdir(config.conf.profiles[0].filename.rpartition("/")[0])),
			"symbolLevel": config.conf["speech"]["symbolLevel"],
			"outputDevice": config.conf["audio"]["outputDevice"],
		}
		""",
		env=xdgEnv(tmp_path),
	)
	done.assertClean()
	assert done.value == {
		"baseConfigError": False,
		"entries": ["addons", "nvda.ini", "profiles", "speechDicts"],
		"symbolLevel": 300,
		"outputDevice": "default",
	}


def test_profileIsCreatedActivatedAndSaved(tmp_path):
	env = xdgEnv(tmp_path)
	created = run(
		tmp_path,
		"""
		# Creating a profile registers a command to switch to it, from globalCommands.
		config = startCore()
		config.conf.createProfile("work")
		config.conf.manualActivateProfile("work")
		config.conf["speech"]["symbolLevel"] = 200
		inProfile = config.conf["speech"]["symbolLevel"]
		config.conf.manualActivateProfile(None)
		inBase = config.conf["speech"]["symbolLevel"]
		config.conf.save()
		from NVDAState import WritePaths

		result = {
			"inProfile": inProfile,
			"inBase": inBase,
			"profiles": sorted(os.listdir(WritePaths.profilesDir)),
			"listed": list(config.conf.listProfiles()),
		}
		""",
		env=env,
	)
	created.assertClean()
	assert created.value == {"inProfile": 200, "inBase": 100, "profiles": ["work.ini"], "listed": ["work"]}
	activated = run(
		tmp_path,
		"""
		config = startConfig()
		inBase = config.conf["speech"]["symbolLevel"]
		config.conf.manualActivateProfile("work")
		result = {"inBase": inBase, "inProfile": config.conf["speech"]["symbolLevel"]}
		""",
		env=env,
	)
	activated.assertClean()
	assert activated.value == {"inBase": 100, "inProfile": 200}


def test_polishCatalogueLoadsFromLang(tmp_path):
	done = run(
		tmp_path,
		"""
		import locale
		import languageHandler

		languageHandler.setLanguage("Windows")
		result = {
			"language": languageHandler.getLanguage(),
			"off": _("Off"),
			"withContext": pgettext("languageName", "Aragonese"),
			"cLocale": locale.setlocale(locale.LC_ALL),
			"described": languageHandler.getLanguageDescription("pt_BR"),
		}
		""",
		env={**NO_LOCALE, "LANG": "pl_PL.UTF-8"},
	)
	done.assertClean()
	# Named with its region, as NVDA on a Polish Windows names it; the catalogue is the plain "pl" one.
	assert done.value["language"] == "pl_PL"
	assert done.value["off"] == "Wyłączone"
	assert done.value["withContext"] == "Aragoński"
	assert done.value["cLocale"] == "pl_PL.UTF-8"
	# Named in the desktop's language, as Windows names languages in the user's display language.
	assert done.value["described"] == "portugalski (Brazylia)"


def test_messagesNameLindaInEveryLanguage(tmp_path):
	done = run(
		tmp_path,
		"""
		import languageHandler
		from linuxPlatform import branding

		PROFILE = "Can't change the active profile while an NVDA dialog is open"
		languageHandler.setLanguage("en")
		english = {
			"plain": _("Exit NVDA"),
			"words": _("NVDA+n opens the NVDA menu with NVDA's settings, not nvda.ini or NVDAObjects"),
			"articles": _(PROFILE + ". An NVDA key"),
			"aboutNVAccess": _("NVDA is developed by NV Access"),
			"aboutItsSite": _("NVDA is at https://www.nvaccess.org/"),
			"plural": ngettext("an NVDA copy", "{n} NVDA copies", 1),
			"context": pgettext("keyLabel", "NVDA"),
			"pluralContext": npgettext("context", "an NVDA copy", "{n} NVDA copies", 2),
			"untouched": branding.upstreamGettext("Copyright (C) {years} NVDA Contributors"),
		}
		languageHandler.setLanguage("pl")
		polish = {
			"exit": _("Exit NVDA"),
			"profile": _(PROFILE),
			"untouched": branding.upstreamGettext("Copyright (C) {years} NVDA Contributors"),
		}
		import versionInfo

		languageHandler.setLanguage("de")
		german = {"profile": _(PROFILE)}
		languageHandler.setLanguage("ja")
		japanese = {"portable": _("Create Portable NVDA")}
		result = {
			"english": english,
			"polish": polish,
			"german": german,
			"japanese": japanese,
			"installed": type(languageHandler.installedTranslation()).__name__,
			"name": versionInfo.name,
			"longName": versionInfo.longName,
			"copyright": versionInfo.copyright,
			"about": versionInfo.aboutMessage,
		}
		""",
	)
	done.assertClean()
	assert done.value["english"] == {
		"plain": "Exit Linda",
		"words": "Linda+n opens the Linda menu with Linda's settings, not nvda.ini or NVDAObjects",
		"articles": "Can't change the active profile while a Linda dialog is open. A Linda key",
		"aboutNVAccess": "NVDA is developed by NV Access",
		"aboutItsSite": "NVDA is at https://www.nvaccess.org/",
		"plural": "a Linda copy",
		"context": "Linda",
		"pluralContext": "{n} Linda copies",
		"untouched": "Copyright (C) {years} NVDA Contributors",
	}
	assert done.value["polish"] == {
		"exit": "Zakończ Linda",
		"profile": "Nie można zmienić aktualnie używanego profilu konfiguracyjnego, gdy jest otwarte okno "
		"dialogowe Linda",
		"untouched": "Copyright (C) {years} Współautorzy NVDA",
	}
	assert done.value["german"] == {
		"profile": "Das aktive Profil konnte nicht geändert werden, solange ein Dialogfeld von Linda noch "
		"geöffnet ist",
	}
	# Japanese writes no space between words, and the name still changes.
	assert done.value["japanese"] == {"portable": "ポータブル版Lindaの作成"}
	assert done.value["installed"] == "RenamingTranslations"
	assert done.value["name"] == "Linda"
	assert done.value["longName"] == "Linda Is Non-visual Desktop Access"
	assert done.value["copyright"].startswith("Copyright (C) 2006-")
	assert done.value["copyright"].endswith(" Współautorzy NVDA")
	about = done.value["about"]
	assert about.startswith("Linda Is Non-visual Desktop Access (Linda)\nVersion: ")
	assert "based on NVDA " in about
	assert "not affiliated with or endorsed by NV Access" in about
	assert "GNU General Public License (Version 2 or later)" in about
	assert done.value["copyright"] in about
	assert "developed by NV Access" not in about


def test_interfaceLanguageFollowsPosixPrecedence(tmp_path):
	# Each case: the environment, what getWindowsLanguage reports, and the interface language that
	# setLanguage("Windows") then settles on.
	cases = [
		# A language is reported with its region, as Windows reports it, and its catalogue is found.
		({"LANG": "de_AT.UTF-8"}, "de_AT", "de_AT"),
		({"LANG": "pt_BR.UTF-8"}, "pt_BR", "pt_BR"),
		({"LANG": "en_GB.UTF-8"}, "en_GB", "en"),
		({"LANG": "sr_RS.UTF-8@latin"}, "sr_RS", "sr_RS"),
		({"LANG": "pl"}, "pl", "pl"),
		({"LANG": "en_GB.UTF-8", "LC_MESSAGES": "pl_PL.UTF-8"}, "pl_PL", "pl_PL"),
		({"LANG": "de_DE.UTF-8", "LC_ALL": "fr_FR.UTF-8", "LC_MESSAGES": "pl_PL.UTF-8"}, "fr_FR", "fr_FR"),
		({"LANG": "pl_PL.UTF-8", "LC_MESSAGES": "C"}, "en", "en"),
		# LANGUAGE is a list; an entry with no catalogue gives way to the next.
		({"LANG": "en_GB.UTF-8", "LANGUAGE": "eo:pt_BR:pl"}, "pt_BR", "pt_BR"),
		# A language listed alone finds a catalogue NVDA has only for a region: the language's usual
		# region where glibc's aliases name one, or the first by name.
		({"LANG": "en_US.UTF-8", "LANGUAGE": "nb"}, "nb_NO", "nb_NO"),
		({"LANG": "en_US.UTF-8", "LANGUAGE": "pt:pl"}, "pt_PT", "pt_PT"),
		({"LANG": "en_US.UTF-8", "LANGUAGE": "zh:pl"}, "zh_CN", "zh_CN"),
		({"LANG": "polish"}, "pl_PL", "pl_PL"),
		# glibc ignores LANGUAGE under the C locale, and so does NVDA.
		({"LANG": "C.UTF-8", "LANGUAGE": "pl"}, "en", "en"),
		({"LANG": "pl_PL.UTF-8", "LC_ALL": "C", "LANGUAGE": "de"}, "en", "en"),
		({}, "en", "en"),
		# A language NVDA has no translation for is still the user's language, as on Windows, and only the
		# interface falls back: to English, or to the language's usual region where gettext's own aliases
		# find one, as they do on Windows.
		({"LANG": "zh_SG.UTF-8"}, "zh_SG", "zh"),
		({"LANG": "xx_YY.UTF-8"}, "xx_YY", "en"),
	]
	done = run(
		tmp_path,
		f"""
		import languageHandler

		result = []
		for env, _reported, _interface in {cases!r}:
			for name in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
				os.environ.pop(name, None)
			os.environ.update(env)
			reported = languageHandler.getWindowsLanguage()
			languageHandler.setLanguage("Windows")
			result.append([env, reported, languageHandler.getLanguage()])
		""",
	)
	done.assertClean()
	assert done.value == [[env, reported, interface] for env, reported, interface in cases]


def test_localeFallsBackToCUtf8(tmp_path):
	done = run(
		tmp_path,
		"""
		import locale
		import languageHandler

		results = {}
		for language in ("sq", "en", "pl", "pt_BR", "tlh", "pl_XX"):
			languageHandler.setLocale(language)
			results[language] = locale.setlocale(locale.LC_ALL)
		result = results
		""",
		env={**NO_LOCALE, "LANG": "en_GB.UTF-8"},
	)
	done.assertClean()
	# The dev shell's locale archive holds every locale glibc has, so each that exists is found.
	assert done.value == {
		# The user's own locale is used for their own language.
		"en": "en_GB.UTF-8",
		# A language alone gets its usual region.
		"sq": "sq_AL.UTF-8",
		"pl": "pl_PL.UTF-8",
		"pt_BR": "pt_BR.UTF-8",
		# glibc has no Klingon, and no Polish for a region that does not exist.
		"tlh": "C.UTF-8",
		"pl_XX": "C.UTF-8",
	}


def test_everyListedLanguageIsDescribed(tmp_path):
	done = run(
		tmp_path,
		"""
		import languageHandler

		languageHandler.setLanguage("en")
		result = {
			"languages": languageHandler.getAvailableLanguages(presentational=True),
			"polish": languageHandler.getLanguageDescription("pl"),
			"northernKurdish": languageHandler.getLanguageDescription("kmr"),
			"unknown": languageHandler.getLanguageDescription("xx"),
			"lcidName": languageHandler.windowsLCIDToLocaleName(0x0415),
			"centralKurdish": languageHandler.windowsLCIDToLocaleName(0x0492),
			"lcid": languageHandler.localeNameToWindowsLCID("pl_PL"),
		}
		""",
		env={**NO_LOCALE, "LANG": "en_GB.UTF-8"},
	)
	done.assertClean()
	languages = dict(done.value["languages"])
	assert len(languages) > 50, languages
	assert languages.pop("Windows") == "User default"
	undescribed = [code for code, label in languages.items() if label == code]
	assert not undescribed
	assert languages["pl"] == "Polish, pl"
	assert languages["pt_BR"] == "Portuguese (Brazil), pt_BR"
	assert done.value["polish"] == "Polish"
	# NVDA's translators' own name wins over ICU's plain "Kurdish".
	assert done.value["northernKurdish"] == "Northern Kurdish"
	assert done.value["unknown"] is None
	assert done.value["lcidName"] == "pl_PL"
	assert done.value["centralKurdish"] == "ckb"
	assert done.value["lcid"] == 0


def test_languagesWithoutIcuAreListedByCode(tmp_path):
	done = run(
		tmp_path,
		"""
		import languageHandler

		languageHandler.setLanguage("en")
		languages = dict(languageHandler.getAvailableLanguages(presentational=True))
		result = {
			"german": languageHandler.getLanguageDescription("de"),
			"germanListed": languages["de"],
			"northernKurdish": languageHandler.getLanguageDescription("kmr"),
		}
		""",
		env={
			**NO_LOCALE,
			"LANG": "en_GB.UTF-8",
			"LINDA_ICU_LIB_DIR": "",
			"LINDA_ICU_VERSION_MAJOR": "",
		},
	)
	done.assertClean()
	value = done.value
	# As upstream's getLanguageDescription does for a language nothing can name.
	assert value["german"] is None
	assert value["germanListed"] == "de"
	# NVDA's translators' own names need no ICU.
	assert value["northernKurdish"] == "Northern Kurdish"
	assert len(warnings(done, "ICU")) == 1, done.logRecords


def test_badOptionIsReportedOnStandardError(tmp_path):
	done = run(
		tmp_path,
		"""
		import argsParsing

		try:
			argsParsing.getParser().parse_known_args(["--log-level", "loud"])
		except SystemExit as e:
			result = e.code
		""",
	)
	done.assertClean(ignoring={"stderr"})
	assert done.value == 2
	assert "usage:" in done.stderr
	assert "error: argument -l/--log-level" in done.stderr
	assert done.stdout == ""


def test_helpGoesToStandardOutput(tmp_path):
	done = run(
		tmp_path,
		"""
		import argsParsing

		try:
			argsParsing.getParser().parse_known_args(["--help"])
		except SystemExit as e:
			result = e.code
		""",
	)
	done.assertClean()
	assert done.value == 0
	assert "--config-path" in done.stdout
	assert "Quit already running copy of Linda" in done.stdout
	assert "NVDA" not in done.stdout


def test_windowsOnlyOptionsStillParse(tmp_path):
	done = run(
		tmp_path,
		"""
		import argsParsing

		args, unknown = argsParsing.getParser().parse_known_args(
			[
				"--ease-of-access",
				"--no-sr-flag",
				"--install-silent",
				"--enable-start-on-logon",
				"False",
				"--portable-path",
				"/somewhere",
				"--lang",
				"Windows",
				"--some-unknown-flag",
			],
		)
		result = {
			"easeOfAccess": args.easeOfAccess,
			"changeScreenReaderFlag": args.changeScreenReaderFlag,
			"installSilent": args.installSilent,
			"enableStartOnLogon": args.enableStartOnLogon,
			"portablePath": args.portablePath,
			"language": args.language,
			"unknown": unknown,
		}
		""",
	)
	done.assertClean()
	assert done.value == {
		"easeOfAccess": True,
		"changeScreenReaderFlag": False,
		"installSilent": True,
		"enableStartOnLogon": False,
		"portablePath": "/somewhere",
		"language": "Windows",
		"unknown": ["--some-unknown-flag"],
	}


def test_registryQuestionsAnswerWithoutARegistry(tmp_path):
	done = run(
		tmp_path,
		"""
		import config
		import NVDAState
		import systemUtils
		from utils.security import isRunningOnSecureDesktop
		from winAPI.sessionTracking import isLockScreenModeActive

		result = {
			"isInstalledCopy": config.isInstalledCopy(),
			"installedUserConfigPath": config.getInstalledUserConfigPath(),
			"forceSecureMode": NVDAState._forceSecureModeEnabled(),
			"serviceDebug": NVDAState._serviceDebugEnabled(),
			"clockSeconds": systemUtils._isSystemClockSecondsVisible(),
			"syswow64": systemUtils.hasSyswow64Dir(),
			"uiAccess": systemUtils.hasUiAccess(),
			"secureDesktop": isRunningOnSecureDesktop(),
			"lockScreen": isLockScreenModeActive(),
		}
		systemUtils.resetThreadExecutionState()
		""",
		env={"XDG_SESSION_CLASS": "user"},
	)
	done.assertClean()
	assert done.value == {
		"isInstalledCopy": False,
		"installedUserConfigPath": None,
		"forceSecureMode": False,
		"serviceDebug": False,
		"clockSeconds": False,
		"syswow64": False,
		"uiAccess": True,
		"secureDesktop": False,
		"lockScreen": False,
	}


def test_loginScreenIsTheSecureDesktop(tmp_path):
	done = run(
		tmp_path,
		"""
		startCore()
		from utils.security import isRunningOnSecureDesktop
		from winAPI.sessionTracking import isLockScreenModeActive

		result = [isRunningOnSecureDesktop(), isLockScreenModeActive()]
		""",
		env={**xdgEnv(tmp_path), "XDG_SESSION_CLASS": "greeter"},
	)
	done.assertClean()
	assert done.value == [True, False]


def test_unbuiltServicesFailLoudly(tmp_path):
	done = run(
		tmp_path,
		"""
		import easeOfAccess

		try:
			easeOfAccess.setAutoStart(easeOfAccess.AutoStartContext.ON_LOGON_SCREEN, True)
			result = "returned"
		except NotImplementedError as e:
			result = type(e).__name__
		""",
	)
	done.assertClean(ignoring={"noLinuxImplementation"})
	assert done.value == "NoLinuxImplementation"
	assert done.noLinuxImplementation == ["easeOfAccess.setAutoStart(ON_LOGON_SCREEN)"]


def test_sayAllStartsReadingFromTheCaret(tmp_path):
	done = run(
		tmp_path,
		"""
		startCore()
		import api
		from speech import sayAll
		from speech.speech import SpeakTextInfoState
		from textInfos.offsets import OffsetsTextInfo


		class Info(OffsetsTextInfo):
			def _getStoryText(self):
				return "Say all reads on from the caret.\\n"

			def _getStoryLength(self):
				return len(self._getStoryText())

			def _getCaretOffset(self):
				return 4


		class Document:
			def makeTextInfo(self, position):
				return Info(self, position)


		document = Document()
		api.getCaretObject = lambda: document
		started = []
		# Reading a line is speech's part; the reader has started once it is asked for the first line.
		sayAll._CaretTextReader.next = lambda reader: started.append(reader)
		handler = sayAll.SayAllHandler = sayAll._SayAllHandler(None, None, None, SpeakTextInfoState)
		handler.readText(sayAll.CURSOR.CARET)
		handler.readText(sayAll.CURSOR.CARET)
		running = handler.isRunning()
		result = {
			"readers": [type(reader).__name__ for reader in started],
			"startOffset": started[0].reader._startOffset,
			"running": running,
		}
		for reader in started:
			reader.stop()
		from linuxPlatform import idleInhibitor

		# Waits for the inhibitor's thread, which looked for a service and found none.
		idleInhibitor.stop()
		""",
		env=xdgEnv(tmp_path),
	)
	done.assertClean()
	value = done.value
	assert value["readers"] == ["_CaretTextReader", "_CaretTextReader"]
	assert value["startOffset"] == 4
	assert value["running"] is True
	# Missing idle inhibition is said once in a run, not once for each say all.
	assert len(warnings(done, "idle")) == 1, done.logRecords


def test_brailleKeyRunsItsScript(tmp_path):
	done = run(
		tmp_path,
		"""
		startCore()
		import api
		import inputCore
		import queueHandler
		import scriptHandler
		from braille.display.gesture import BrailleDisplayGesture
		from speech import sayAll


		class Focus:
			sleepMode = False
			SLEEP_FULL = "full"


		class NotReading:
			def isRunning(self):
				return False


		api.getFocusObject = lambda: Focus()
		sayAll.SayAllHandler = NotReading()
		queued = []
		queueHandler.queueFunction = lambda queue, func, *args, **kwargs: queued.append(func.__name__)
		scriptHandler.queueScript = lambda script, gesture: queued.append(script.__name__)


		def script_testDisplayKey(gesture):
			pass


		class Key(BrailleDisplayGesture):
			source = "testDisplay"
			model = ""
			id = "d1"

			def _get_script(self):
				return script_testDisplayKey


		manager = inputCore.InputManager.__new__(inputCore.InputManager)
		manager._captureFunc = None
		manager.lastModifierWasInSayAll = False
		manager.executeGesture(Key())
		manager.executeGesture(Key())
		result = {"preventsIdle": Key.shouldPreventSystemIdle, "queued": queued}
		""",
		env=xdgEnv(tmp_path),
	)
	done.assertClean()
	assert done.value == {
		"preventsIdle": True,
		"queued": ["cancelSpeech", "script_testDisplayKey"] * 2,
	}
	assert len(warnings(done, "idle")) == 1, done.logRecords


def test_execAndPumpWaitsForItsWork(tmp_path):
	done = run(
		tmp_path,
		"""
		import threading
		import time
		import systemUtils

		finished = threading.Event()


		def work(a, b=0):
			time.sleep(0.3)
			finished.set()
			return a + b


		pump = systemUtils.ExecAndPump(work, 40, b=2)
		finishedOnReturn = finished.is_set()


		def fail():
			time.sleep(0.1)
			raise ValueError("the work failed")


		try:
			systemUtils.ExecAndPump(fail)
			raised = None
		except ValueError as e:
			raised = str(e)
		result = {"funcRes": pump.funcRes, "finishedOnReturn": finishedOnReturn, "raised": raised}
		""",
	)
	done.assertClean()
	assert done.value == {"funcRes": 42, "finishedOnReturn": True, "raised": "the work failed"}


def test_execAndPumpKeepsTheGuiResponsive(tmp_path):
	done = run(
		tmp_path,
		"""
		import threading
		import wx
		import systemUtils

		app = wx.App()
		handledWhileWaiting = threading.Event()
		wx.CallAfter(handledWhileWaiting.set)
		# The work only finishes promptly if wx handled the event while ExecAndPump waited for it.
		pump = systemUtils.ExecAndPump(lambda: handledWhileWaiting.wait(10))
		result = pump.funcRes
		""",
	)
	done.assertClean()
	assert done.value is True


def test_sessionTrackingAnnouncesLockChanges(tmp_path):
	done = run(
		tmp_path,
		"""
		startCore()
		import time
		from baseObject import AutoPropertyObject
		from NVDAState import _TrackNVDAInitialization
		from utils.security import post_sessionLockStateChanged
		from winAPI import sessionTracking

		announced = []


		# Extension points hold their handlers weakly, so this one is a named function that stays alive.
		def onLockStateChanged(isNowLocked):
			announced.append(isNowLocked)


		post_sessionLockStateChanged.register(onLockStateChanged)
		sessionTracking.initialize()
		# It connects on a thread of its own, which warns once it finds nothing to tell by.
		from linuxPlatform import sessionLock

		sessionLock._waitForFirstAttempts(10)
		sessionTracking.pumpAll()
		beforeStartUpEnds = sessionTracking.isLockScreenModeActive()
		_TrackNVDAInitialization.markInitializationComplete()
		sessionTracking.pumpAll()
		sessionTracking._querySessionLocked = lambda: True
		AutoPropertyObject.invalidateCaches()
		sessionTracking.pumpAll()
		sessionTracking.pumpAll()
		whileLocked = sessionTracking.isLockScreenModeActive()
		sessionTracking._querySessionLocked = lambda: False
		AutoPropertyObject.invalidateCaches()
		sessionTracking.pumpAll()
		count = 100000
		start = time.perf_counter()
		for _i in range(count):
			sessionTracking.isLockScreenModeActive()
		perCall = (time.perf_counter() - start) / count
		result = {
			"announced": announced,
			"beforeStartUpEnds": beforeStartUpEnds,
			"whileLocked": whileLocked,
			"perCallMicroseconds": perCall * 1e6,
		}
		""",
		env={**xdgEnv(tmp_path), "XDG_SESSION_CLASS": "user"},
	)
	done.assertClean()
	value = done.value
	assert value["announced"] == [True, False]
	assert value["beforeStartUpEnds"] is False
	assert value["whileLocked"] is True
	assert len(warnings(done, "locked")) == 1, done.logRecords
	# Asked on every object construction, so it must stay far below a millisecond.
	assert value["perCallMicroseconds"] < 200, value


def test_autostartFollowsXdgAutostartEntries(tmp_path):
	user = tmp_path / "xdgConfig" / "autostart"
	system = tmp_path / "xdgSystem" / "autostart"
	user.mkdir(parents=True)
	system.mkdir(parents=True)
	entry = "[Desktop Entry]\nType=Application\nName=Linda\nExec=linda\n"
	done = run(
		tmp_path,
		f"""
		import easeOfAccess

		user = {str(user)!r}
		system = {str(system)!r}
		context = easeOfAccess.AutoStartContext


		def write(directory, text):
			with open(os.path.join(directory, "linda.desktop"), "w", encoding="utf-8") as f:
				f.write(text)


		result = {{"none": easeOfAccess.willAutoStart(context.AFTER_LOGON)}}
		write(system, {entry!r})
		result["system"] = easeOfAccess.willAutoStart(context.AFTER_LOGON)
		write(user, {entry!r} + "Hidden=true\\n")
		result["hiddenByUser"] = easeOfAccess.willAutoStart(context.AFTER_LOGON)
		write(user, {entry!r} + "X-MATE-Autostart-enabled=false\\n")
		result["disabledForMate"] = easeOfAccess.willAutoStart(context.AFTER_LOGON)
		write(user, {entry!r} + "X-GNOME-Autostart-enabled=false\\n")
		result["disabledForGnome"] = easeOfAccess.willAutoStart(context.AFTER_LOGON)
		write(user, {entry!r} + "OnlyShowIn=GNOME;KDE;\\n")
		result["onlyForOthers"] = easeOfAccess.willAutoStart(context.AFTER_LOGON)
		write(user, {entry!r} + "OnlyShowIn=GNOME;MATE;\\n")
		result["onlyForMate"] = easeOfAccess.willAutoStart(context.AFTER_LOGON)
		write(user, {entry!r} + "NotShowIn=MATE;\\n")
		result["notForMate"] = easeOfAccess.willAutoStart(context.AFTER_LOGON)
		write(user, {entry!r} + "TryExec=/nonexistent/linda\\n")
		result["notInstalled"] = easeOfAccess.willAutoStart(context.AFTER_LOGON)
		write(user, {entry!r} + "TryExec=sh\\n")
		result["installed"] = easeOfAccess.willAutoStart(context.AFTER_LOGON)
		write(user, {entry!r})
		result["user"] = easeOfAccess.willAutoStart(context.AFTER_LOGON)
		result["logonScreen"] = easeOfAccess.willAutoStart(context.ON_LOGON_SCREEN)
		result["registered"] = easeOfAccess.isRegistered()
		easeOfAccess.notify(3)
		import config

		result["startAfterLogon"] = config.getStartAfterLogon()
		""",
		env={**xdgEnv(tmp_path), "XDG_CURRENT_DESKTOP": "MATE"},
	)
	done.assertClean()
	assert done.value == {
		"none": False,
		"system": True,
		"hiddenByUser": False,
		"disabledForMate": False,
		"disabledForGnome": True,
		"onlyForOthers": False,
		"onlyForMate": True,
		"notForMate": False,
		"notInstalled": False,
		"installed": True,
		"user": True,
		"logonScreen": False,
		"registered": False,
		"startAfterLogon": True,
	}


def test_configurationDirectoryOpensInTheDesktopsFileManager(tmp_path):
	# A stand-in for xdg-open that only records what it was asked to open.
	fakeBin = tmp_path / "bin"
	fakeBin.mkdir()
	opened = tmp_path / "opened"
	xdgOpen = fakeBin / "xdg-open"
	xdgOpen.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> {opened}\n', encoding="utf-8")
	xdgOpen.chmod(0o755)
	configDir = tmp_path / "config"
	done = run(
		tmp_path,
		f"""
		import time
		import systemUtils
		from NVDAState import WritePaths

		WritePaths.configDir = {str(configDir)!r}
		systemUtils.openUserConfigurationDirectory()
		systemUtils.openDefaultConfigurationDirectory()
		deadline = time.monotonic() + 10
		lines = []
		while time.monotonic() < deadline and len(lines) < 2:
			time.sleep(0.05)
			if os.path.exists({str(opened)!r}):
				with open({str(opened)!r}, encoding="utf-8") as f:
					lines = f.read().splitlines()
		result = lines
		""",
		env={**xdgEnv(tmp_path), "PATH": f"{fakeBin}:{os.environ['PATH']}"},
	)
	done.assertClean()
	# Neither call waits for xdg-open, so the two may record in either order.
	assert sorted(done.value) == sorted([str(configDir), str(tmp_path / "xdgConfig" / "linda")])
	# Opening the default directory creates it first, as upstream does.
	assert (tmp_path / "xdgConfig" / "linda" / "profiles").is_dir()


def test_messageWindowNeedsNoWindow(tmp_path):
	done = run(
		tmp_path,
		"""
		startCore()
		import buildVersion
		from winAPI.messageWindow import _MessageWindow

		window = _MessageWindow(buildVersion.name)
		handle = window.handle
		window.destroy()
		del window
		result = handle
		""",
		env=xdgEnv(tmp_path),
	)
	done.assertClean()
	assert done.value is None


def test_measurementSystemFollowsTheMeasurementLocale(tmp_path):
	# Each case: the environment, and whether NVDA reports measurements in imperial units.
	cases = [
		({"LANG": "en_US.UTF-8"}, True),
		({"LANG": "en_GB.UTF-8"}, False),
		({"LANG": "en_GB.UTF-8", "LC_MEASUREMENT": "en_US.UTF-8"}, True),
		({"LANG": "en_US.UTF-8", "LC_MEASUREMENT": "pl_PL.UTF-8"}, False),
		({"LC_ALL": "en_US.UTF-8", "LC_MEASUREMENT": "en_GB.UTF-8"}, True),
		# A locale glibc does not have measures as the C locale does, in metric.
		({"LANG": "tlh_XX.UTF-8"}, False),
		({}, False),
	]
	done = run(
		tmp_path,
		f"""
		import languageHandler

		# NVDA sets the process's locale to its interface language; the user's units must not follow it.
		languageHandler.setLocale("pl")
		result = []
		for env, _imperial in {cases!r}:
			for name in ("LC_ALL", "LC_MEASUREMENT", "LANG"):
				os.environ.pop(name, None)
			os.environ.update(env)
			result.append([env, languageHandler.useImperialMeasurements()])
		""",
		env=NO_LOCALE,
	)
	done.assertClean()
	assert done.value == [[env, imperial] for env, imperial in cases]


#: Asks winKernel for a time without seconds, the same with them, and a long date, for a fixed
#: moment, under each environment in the name cases, after NVDA has set the process's locale to Polish.
TIME_AND_DATE = """
import datetime
import time

import languageHandler
import winKernel

# NVDA sets the process's locale to its interface language; the user's clock must not follow it.
languageHandler.setLocale("pl")
when = datetime.datetime(2026, 11, 17, 17, 3, 9)
result = {"cases": []}
for env in cases:
	for name in ("LC_ALL", "LC_TIME", "LANG"):
		os.environ.pop(name, None)
	os.environ.update(env)
	result["cases"].append(
		[
			winKernel.GetTimeFormatEx(winKernel.LOCALE_NAME_USER_DEFAULT, winKernel.TIME_NOSECONDS, when, None),
			winKernel.GetTimeFormatEx(winKernel.LOCALE_NAME_USER_DEFAULT, None, when, None),
			winKernel.GetDateFormatEx(winKernel.LOCALE_NAME_USER_DEFAULT, winKernel.DATE_LONGDATE, when, None),
		],
	)
"""


def test_timeAndDateFollowTheTimeLocale(tmp_path):
	# Each case: the environment, then the time without seconds, the time with them and the long date.
	cases = [
		({"LANG": "en_GB.UTF-8"}, ["17:03", "17:03:09", "Tuesday, 17 November 2026"]),
		({"LANG": "en_US.UTF-8"}, ["5:03 PM", "5:03:09 PM", "Tuesday, November 17, 2026"]),
		({"LANG": "pl_PL.UTF-8"}, ["17:03", "17:03:09", "wtorek, 17 listopada 2026"]),
		(
			{"LANG": "en_US.UTF-8", "LC_TIME": "pl_PL.UTF-8"},
			["17:03", "17:03:09", "wtorek, 17 listopada 2026"],
		),
		(
			{"LC_ALL": "en_GB.UTF-8", "LC_TIME": "en_US.UTF-8"},
			["17:03", "17:03:09", "Tuesday, 17 November 2026"],
		),
		# The C locale names no language, and ICU writes for it as for American English.
		({}, ["5:03 PM", "5:03:09 PM", "Tuesday, November 17, 2026"]),
	]
	done = run(
		tmp_path,
		f"cases = {[env for env, _written in cases]!r}"
		+ TIME_AND_DATE
		+ """
os.environ["LANG"] = "en_GB.UTF-8"


def now():
	return time.strftime("%H:%M")


# The time on the clock when none is given: the minute may turn between the two readings.
before = now()
result["now"] = winKernel.GetTimeFormatEx(None, winKernel.TIME_NOSECONDS, None, None) in (before, now())
result["shortDate"] = winKernel.GetDateFormatEx(None, 0, when, None)
result["named"] = winKernel.GetDateFormatEx("pl-PL", winKernel.DATE_LONGDATE, when, None)
try:
	winKernel.GetDateFormatEx(None, 0, when, "yyyy")
except NotImplementedError as e:
	result["picture"] = type(e).__name__
""",
		env=NO_LOCALE,
	)
	done.assertClean(ignoring={"noLinuxImplementation"})
	value = done.value
	assert value["cases"] == [written for _env, written in cases]
	assert value["now"] is True
	assert value["shortDate"] == "17/11/2026"
	assert value["named"] == "wtorek, 17 listopada 2026"
	# Windows' format pictures are read by nothing that runs on Linux.
	assert value["picture"] == "NoLinuxImplementation"
	assert done.noLinuxImplementation == ["winKernel.GetDateFormatEx with a format picture"]


def test_timeAndDateWithoutIcuAreTheCLibrarys(tmp_path):
	done = run(
		tmp_path,
		"cases = [{'LANG': 'en_GB.UTF-8'}, {'LANG': 'en_GB.UTF-8'}]" + TIME_AND_DATE,
		env={**NO_LOCALE, "LINDA_ICU_LIB_DIR": "", "LINDA_ICU_VERSION_MAJOR": ""},
	)
	done.assertClean()
	# In the language NVDA set the process's locale to, which is all the C library can write in.
	assert done.value["cases"] == [["17:03", "17:03:09", "wtorek 17.11.2026"]] * 2
	assert len(warnings(done, "dates and times")) == 1, done.logRecords


def test_localeHelpersAnswerInEnglishFromIcu(tmp_path):
	done = run(
		tmp_path,
		"""
		import languageHandler
		from localesData import LANG_NAMES_TO_LOCALIZED_DESCS

		languageHandler.setLanguage("pl")
		codes = ("en", "de", "ne", "pt-BR", "pt_PT", "de_CH", "nb_NO", "Ne", "zh_HK", "xx", "pl_XX")
		result = {
			"languages": {code: languageHandler.englishLanguageNameFromNVDALocale(code) for code in codes},
			"countries": {code: languageHandler.englishCountryNameFromNVDALocale(code) for code in codes},
			# Upstream's unit tests ask this of every language NVDA names itself.
			"unnamed": [
				code
				for code in LANG_NAMES_TO_LOCALIZED_DESCS
				if languageHandler.englishLanguageNameFromNVDALocale(code) is None
			],
		}
		for name, ask in (
			("codePage", lambda: languageHandler.ansiCodePageFromNVDALocale("pl_PL")),
			("localeString", lambda: languageHandler.localeStringFromLocaleCode("pl_PL")),
		):
			try:
				result[name] = ask()
			except NotImplementedError as e:
				result[name] = type(e).__name__
		""",
		env={**NO_LOCALE, "LANG": "pl_PL.UTF-8"},
	)
	done.assertClean(ignoring={"noLinuxImplementation"})
	value = done.value
	# In English whatever the interface language, as Windows' SENGLISH names are.
	assert value["languages"] == {
		"en": "English",
		"de": "German",
		"ne": "Nepali",
		"pt-BR": "Portuguese",
		"pt_PT": "Portuguese",
		"de_CH": "German",
		"nb_NO": "Norwegian Bokmål",
		"Ne": "Nepali",
		"zh_HK": "Chinese",
		"xx": None,
		"pl_XX": "Polish",
	}
	# A language alone is taken in its likeliest country, as Windows takes it.
	assert value["countries"] == {
		"en": "United States",
		"de": "Germany",
		"ne": "Nepal",
		"pt-BR": "Brazil",
		"pt_PT": "Portugal",
		"de_CH": "Switzerland",
		"nb_NO": "Norway",
		"Ne": "Nepal",
		"zh_HK": "Hong Kong SAR China",
		"xx": None,
		"pl_XX": None,
	}
	assert value["unnamed"] == []
	# Windows' ANSI code pages exist only to name Windows C runtime locales.
	assert value["codePage"] == "NoLinuxImplementation"
	assert value["localeString"] == "NoLinuxImplementation"
	assert done.noLinuxImplementation == ["languageHandler.ansiCodePageFromNVDALocale"] * 2


def test_helpNamesTheLinuxLogFile(tmp_path):
	stateHome = tmp_path / "state%dir"
	done = run(
		tmp_path,
		"""
		import argsParsing
		import logHandler

		try:
			argsParsing.getParser().parse_known_args(["--help"])
		except SystemExit:
			pass
		result = logHandler._getDefaultLogFilePath()
		""",
		env={"XDG_STATE_HOME": str(stateHome)},
	)
	done.assertClean()
	assert done.value == str(stateHome / "linda" / "nvda.log")
	assert f'Default destination is "{done.value}".' in done.stdout
	assert "TEMP" not in done.stdout


def test_addonStoreOpensLinksWithTheDefaultApplication(tmp_path):
	fakeBin = tmp_path / "bin"
	fakeBin.mkdir()
	opened = tmp_path / "opened"
	xdgOpen = fakeBin / "xdg-open"
	xdgOpen.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> {opened}\n', encoding="utf-8")
	xdgOpen.chmod(0o755)
	done = run(
		tmp_path,
		f"""
		import pathlib
		import time

		startCore()
		from gui.addonStoreGui.viewModels import store


		def openedSoFar(count):
			deadline = time.monotonic() + 30
			lines = []
			while time.monotonic() < deadline and len(lines) < count:
				time.sleep(0.05)
				if os.path.exists({str(opened)!r}):
					with open({str(opened)!r}, encoding="utf-8") as f:
						lines = f.read().splitlines()
			return lines


		store.startfile("https://example.org/addon")
		openedSoFar(1)
		store.startfile(pathlib.Path("/somewhere/readme.txt"))
		try:
			store.startfile("/somewhere/readme.txt", "print")
			printed = "returned"
		except NotImplementedError as e:
			printed = str(e)
		result = {{"opened": openedSoFar(2), "printed": printed}}
		""",
		env={**xdgEnv(tmp_path), "PATH": f"{fakeBin}:{os.environ['PATH']}"},
	)
	done.assertClean(ignoring={"noLinuxImplementation"})
	assert done.value == {
		"opened": ["https://example.org/addon", "/somewhere/readme.txt"],
		"printed": "startfile(operation='print') has no Linux implementation",
	}
	assert done.noLinuxImplementation == ["startfile(operation='print')"]


def test_chineseWordSegmentationIsUnavailableWithoutItsLibrary(tmp_path):
	done = run(
		tmp_path,
		"""
		startCore()
		from NVDAState import ReadPaths
		from textUtils._wordSeg.wordSegStrategy import ChineseWordSegmentationStrategy

		try:
			ReadPaths.cppjiebaDll
			raised = []
		except Exception as e:
			raised = [type(e).__name__, isinstance(e, FileNotFoundError)]
		# A user who sets Chinese word segmentation starts this with the library missing.
		ChineseWordSegmentationStrategy._initCppJieba(forceInit=True)
		result = {"raised": raised, "loaded": ChineseWordSegmentationStrategy._lib is not None}
		""",
		env=xdgEnv(tmp_path),
	)
	done.assertClean(ignoring={"logErrors"})
	assert done.value == {"raised": ["FileNotFoundError", True], "loaded": False}
	# A library that will not load is logged, and execution carries on without it.
	assert done.logErrors == ["ERROR: Failed to load cppjieba library"]


def test_lockedSessionWithholdsEverythingButTheDesktop(tmp_path):
	done = run(
		tmp_path,
		"""
		startCore()
		import api
		import controlTypes
		from baseObject import AutoPropertyObject
		from linuxPlatform.desktop import Desktop
		from NVDAObjects import NVDAObject
		from NVDAState import _TrackNVDAInitialization
		from utils.security import objectBelowLockScreenAndWindowsIsLocked as isWithheld
		from winAPI import sessionTracking


		class Mail(NVDAObject):
			processID = 4242
			role = controlTypes.Role.DOCUMENT
			name = "a private message"


		api.setDesktopObject(Desktop())
		sessionTracking.initialize()
		_TrackNVDAInitialization.markInitializationComplete()
		unlocked = [isWithheld(Mail()), isWithheld(Desktop())]
		sessionTracking._querySessionLocked = lambda: True
		AutoPropertyObject.invalidateCaches()
		locked = [isWithheld(Mail()), isWithheld(Desktop())]
		navigatorSet = api.setNavigatorObject(Mail())
		result = {"unlocked": unlocked, "locked": locked, "navigatorSet": navigatorSet}
		""",
		env={**xdgEnv(tmp_path), "XDG_SESSION_CLASS": "user"},
	)
	done.assertClean()
	assert done.value == {
		"unlocked": [False, False],
		# Nothing tells the screen locker's objects apart, so everything but the desktop is withheld.
		"locked": [True, False],
		"navigatorSet": False,
	}


def test_xdgDirectoriesFollowTheSpecification(tmp_path):
	done = run(
		tmp_path,
		"""
		from linuxPlatform import xdg

		result = {}
		os.environ["XDG_CONFIG_DIRS"] = "relative/xdg:/etc/one::/etc/two"
		result["configDirs"] = xdg.configDirs()
		os.environ["XDG_CONFIG_DIRS"] = "relative/xdg"
		result["onlyRelative"] = xdg.configDirs()
		os.environ["XDG_STATE_HOME"] = "relative/state"
		result["stateHome"] = xdg.stateHome()
		result["userStateDir"] = xdg.userStateDir()
		""",
	)
	done.assertClean()
	home = os.path.expanduser("~")
	assert done.value == {
		# The specification says relative entries are invalid and must be ignored.
		"configDirs": ["/etc/one", "/etc/two"],
		"onlyRelative": ["/etc/xdg"],
		"stateHome": os.path.join(home, ".local", "state"),
		"userStateDir": os.path.join(home, ".local", "state", "linda"),
	}


def test_cachesLiveInTheXdgCacheDirectoryUnlessTheConfigurationWasChosen(tmp_path):
	chosen = tmp_path / "chosen"
	done = run(
		tmp_path,
		f"""
		import config
		from NVDAState import WritePaths


		def paths():
			return [
				WritePaths.addonStoreDir,
				WritePaths.addonStoreDownloadDir,
				WritePaths.addonsDir,
				WritePaths.guiStateFile,
			]


		WritePaths.configDir = config.getUserDefaultConfigPath()
		result = {{"default": paths()}}
		WritePaths.configDir = {str(chosen)!r}
		result["chosen"] = paths()
		os.environ["XDG_CACHE_HOME"] = "relative/cache"
		WritePaths.configDir = config.getUserDefaultConfigPath()
		result["relativeCacheHome"] = WritePaths.addonStoreDir
		""",
		env={**xdgEnv(tmp_path), "XDG_CACHE_HOME": str(tmp_path / "xdgCache")},
	)
	done.assertClean()
	config = tmp_path / "xdgConfig" / "linda"
	cache = tmp_path / "xdgCache" / "linda"
	assert done.value == {
		"default": [
			str(cache / "addonStore"),
			str(cache / "addonStore" / "_dl"),
			str(config / "addons"),
			str(config / "guiState.ini"),
		],
		# A configuration directory given with -c stays self-contained.
		"chosen": [
			str(chosen / "addonStore"),
			str(chosen / "addonStore" / "_dl"),
			str(chosen / "addons"),
			str(chosen / "guiState.ini"),
		],
		"relativeCacheHome": os.path.join(os.path.expanduser("~"), ".cache", "linda", "addonStore"),
	}


def test_cachesLeftInTheConfigurationMoveOnlyWhereTheCacheHasNone(tmp_path):
	config = tmp_path / "xdgConfig" / "linda"
	cache = tmp_path / "xdgCache" / "linda"
	(config / "addonStore" / "_dl").mkdir(parents=True)
	(config / "addonStore" / "_cachedSettings.json").write_text('{"showWarning": false}', encoding="utf-8")
	(config / "updateCheckState.pickle").write_bytes(b"old state")
	cache.mkdir(parents=True)
	(cache / "updateCheckState.pickle").write_bytes(b"new state")
	done = run(
		tmp_path,
		"""
		from linuxPlatform import xdg

		result = [xdg.moveCachesOutOfConfigDir(), xdg.moveCachesOutOfConfigDir()]
		""",
		env={**xdgEnv(tmp_path), "XDG_CACHE_HOME": str(tmp_path / "xdgCache")},
	)
	done.assertClean()
	assert done.value == [[], []]
	settings = cache / "addonStore" / "_cachedSettings.json"
	assert settings.read_text(encoding="utf-8") == '{"showWarning": false}'
	assert (cache / "addonStore" / "_dl").is_dir()
	assert not (config / "addonStore").exists()
	# The cache already had its own, so nothing is moved over it and nothing of the user's is deleted.
	assert (cache / "updateCheckState.pickle").read_bytes() == b"new state"
	assert (config / "updateCheckState.pickle").read_bytes() == b"old state"


#: Loads a copy of linuxPlatform.launcher installed under the prefix given as the first argument, as
#: an installed copy's is, PREFIX/share/linda/source/linuxPlatform/launcher.py, with the launcher at
#: PREFIX/bin/linda unless the second argument is False. Leaves the module in the name launcher.
INSTALLED_LAUNCHER = """
import importlib.util
import shutil
import stat


def installedLauncher(prefix, withLauncher=True):
	package = os.path.join(prefix, "share", "linda", "source", "linuxPlatform")
	os.makedirs(package)
	shutil.copy(os.path.join(harness.SOURCE, "linuxPlatform", "launcher.py"), package)
	if withLauncher:
		os.makedirs(os.path.join(prefix, "bin"))
		path = os.path.join(prefix, "bin", "linda")
		with open(path, "w") as f:
			f.write("#!/bin/sh\\n")
		os.chmod(path, stat.S_IRWXU)
	spec = importlib.util.spec_from_file_location("installedLauncher", os.path.join(package, "launcher.py"))
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	return module


def lastingOrWhy(launcher):
	try:
		return launcher.lastingCommand()
	except launcher.NoLastingCommand as e:
		return f"refused: {e}"
"""


def test_lastingCommandIsTheLauncherOnPathOrAnInstalledOneOutsideTheStore(tmp_path):
	done = run(
		tmp_path,
		INSTALLED_LAUNCHER
		+ textwrap.dedent(f"""
		root = {str(tmp_path)!r}
		from linuxPlatform import launcher as treeLauncher

		result = {{"sourceTree": lastingOrWhy(treeLauncher)}}
		usr = installedLauncher(os.path.join(root, "usr"))
		os.environ["PATH"] = "/nonexistent"
		result["notOnPath"] = lastingOrWhy(usr)
		# A profile's bin directory links to the store path that its current generation installed.
		profileBin = os.path.join(root, "profile", "bin")
		os.makedirs(profileBin)
		os.symlink(os.path.join(root, "usr", "bin", "linda"), os.path.join(profileBin, "linda"))
		os.environ["PATH"] = "/nonexistent:" + profileBin
		result["onPath"] = lastingOrWhy(usr)
		# Run from the store as nix run runs it, while the profile holds another copy.
		store = installedLauncher(os.path.join(root, "store", "abc-linda"))
		store._NIX_STORE = os.path.join(root, "store") + "/"
		result["storeWithAnotherOnPath"] = lastingOrWhy(store)
		os.symlink(os.path.join(root, "store", "abc-linda", "bin", "linda"), os.path.join(root, "linda"))
		os.environ["PATH"] = root
		result["storeOnPath"] = lastingOrWhy(store)
		"""),
	)
	done.assertClean()
	assert done.value == {
		"sourceTree": "refused: this copy runs from a source tree rather than from an installed launcher,"
		" so there is no command that would start it again",
		"notOnPath": str(tmp_path / "usr" / "bin" / "linda"),
		"onPath": str(tmp_path / "profile" / "bin" / "linda"),
		"storeWithAnotherOnPath": "refused: this copy was started straight from the Nix store, as nix run"
		" starts it, and its path there stops working once it is updated;"
		" install it with nix profile install first",
		"storeOnPath": str(tmp_path / "linda"),
	}


def test_startAfterSignInWritesTheUsersAutostartEntry(tmp_path):
	user = tmp_path / "xdgConfig" / "autostart"
	system = tmp_path / "xdgSystem" / "autostart"
	system.mkdir(parents=True)
	(system / "linda.desktop").write_text(
		"[Desktop Entry]\nType=Application\nName=Linda\nExec=linda\n", encoding="utf-8"
	)
	done = run(
		tmp_path,
		INSTALLED_LAUNCHER
		+ textwrap.dedent(f"""
		import builtins

		builtins._ = lambda text: text
		startCore()
		import easeOfAccess
		from gui.message import MessageDialog
		from linuxPlatform import launcher

		told = []
		MessageDialog.alert = lambda message, caption: told.append([message, caption])
		installed = installedLauncher(os.path.join({str(tmp_path)!r}, "with space"))
		os.environ["PATH"] = "/nonexistent"
		launcher.lastingCommand = installed.lastingCommand
		context = easeOfAccess.AutoStartContext.AFTER_LOGON
		path = os.path.join({str(user)!r}, "linda.desktop")


		def entry():
			with open(path, encoding="utf-8") as f:
				return f.read()


		result = {{"before": easeOfAccess.willAutoStart(context)}}
		easeOfAccess.setAutoStart(context, False)
		result["off"] = [easeOfAccess.willAutoStart(context), entry()]
		easeOfAccess.setAutoStart(context, True)
		result["on"] = [easeOfAccess.willAutoStart(context), entry()]
		import config

		config.setStartAfterLogon(False)
		result["offAgain"] = easeOfAccess.willAutoStart(context)


		def noLastingCommand():
			raise launcher.NoLastingCommand("it cannot")


		launcher.lastingCommand = noLastingCommand
		config.setStartAfterLogon(True)
		result["refused"] = [easeOfAccess.willAutoStart(context), told]
		"""),
		env=xdgEnv(tmp_path),
	)
	done.assertClean()
	quotedExec = '"' + str(tmp_path / "with space" / "bin" / "linda") + '"'
	assert done.value == {
		"before": True,
		# Hidden, which also overrides the system directory's entry.
		"off": [False, "[Desktop Entry]\nType=Application\nName=Linda\nExec=linda\nHidden=true\n"],
		"on": [
			True,
			f"[Desktop Entry]\nType=Application\nName=Linda\nExec={quotedExec}\nX-MATE-Autostart-Phase=Initialization\n",
		],
		"offAgain": False,
		"refused": [
			False,
			[["Linda cannot start after you sign in, because it cannot.", "Start after sign-in"]],
		],
	}
	assert sorted(os.listdir(user)) == ["linda.desktop"]


#: MATE's schema for its choice of screen reader, as mate-desktop 1.28 installs it.
MATE_AT_VISUAL_SCHEMA = """\
<schemalist>
  <schema id="org.mate.applications-at-visual" path="/org/mate/desktop/applications/at/visual/">
    <key name="exec" type="s">
      <default>'orca'</default>
    </key>
    <key name="startup" type="b">
      <default>false</default>
    </key>
  </schema>
</schemalist>
"""


def gsettingsEnv(tmpPath: Path, withMateSchema: bool = True) -> dict[str, str]:
	"""A GSettings of the test's own, kept in a key file under tmpPath, whose only schema is a stand-in
	for MATE's, or none."""
	data = tmpPath / "xdgData"
	schemas = data / "glib-2.0" / "schemas"
	schemas.mkdir(parents=True)
	if withMateSchema:
		(schemas / "org.mate.applications-at-visual.gschema.xml").write_text(
			MATE_AT_VISUAL_SCHEMA, encoding="utf-8"
		)
		subprocess.run(["glib-compile-schemas", str(schemas)], check=True)
	return {
		**xdgEnv(tmpPath),
		"XDG_DATA_DIRS": str(data),
		"GSETTINGS_SCHEMA_DIR": None,
		"GSETTINGS_BACKEND": "keyfile",
		"XDG_CURRENT_DESKTOP": "MATE",
	}


def savedMateSettings(tmpPath: Path) -> str:
	path = tmpPath / "xdgConfig" / "glib-2.0" / "settings" / "keyfile"
	return path.read_text(encoding="utf-8") if path.exists() else ""


def test_registeringWithTheDesktopNamesLindaAndStartsItFromItsOwnEntry(tmp_path):
	done = run(
		tmp_path,
		"""
		from gi.repository import Gio
		from linuxPlatform import desktopRegistration, launcher, xdg

		launcher.lastingCommand = lambda: "/opt/my linda/bin/linda"
		settings = Gio.Settings.new(desktopRegistration.SCHEMA)
		path = xdg.autostartEntryPath(xdg.autostartEntryName)


		def state():
			try:
				with open(path, encoding="utf-8") as f:
					entry = f.read()
			except FileNotFoundError:
				entry = None
			return [settings.get_string("exec"), settings.get_boolean("startup"), entry]


		def again(action):
			try:
				return action()
			except desktopRegistration._Unchanged as e:
				return f"unchanged: {e}"


		result = {"before": state(), "register": desktopRegistration.register(), "registered": state()}
		result["again"] = again(desktopRegistration.register)
		result["unregister"] = desktopRegistration.unregister()
		result["unregistered"] = state()
		result["unregisterAgain"] = again(desktopRegistration.unregister)
		# As MATE's own settings leave it with Orca chosen to start at sign-in.
		settings.set_boolean("startup", True)
		result["fromMatesStart"] = desktopRegistration.register()
		result["fromMatesStartState"] = state()[:2]
		""",
		env=gsettingsEnv(tmp_path),
	)
	done.assertClean()
	entry = tmp_path / "xdgConfig" / "autostart" / "linda.desktop"
	enabled = (
		'[Desktop Entry]\nType=Application\nName=Linda\nExec="/opt/my linda/bin/linda"\n'
		"X-MATE-Autostart-Phase=Initialization\n"
	)
	assert done.value == {
		"before": ["orca", False, None],
		"register": "MATE's screen reader is now linda in place of orca. Linda now starts when you sign in,"
		f" before the rest of the desktop, from {entry}.",
		# MATE knows Linda by its application entry and never starts it itself, as Linda's own entry does.
		"registered": ["linda", False, enabled],
		"again": "unchanged: MATE's screen reader is already linda, and Linda already starts when you sign"
		f" in, from {entry}",
		"unregister": "MATE's screen reader is back to its default, orca, in place of linda. Linda no longer"
		f" starts when you sign in, as {entry} is turned off.",
		"unregistered": [
			"orca",
			False,
			"[Desktop Entry]\nType=Application\nName=Linda\nExec=linda\nHidden=true\n",
		],
		"unregisterAgain": "unchanged: MATE's screen reader is already its default, orca, and Linda does not"
		" start when you sign in",
		"fromMatesStart": "MATE's screen reader is now linda in place of orca. MATE no longer starts its"
		" screen reader itself when you sign in, so that only one copy of Linda starts. Linda now starts"
		f" when you sign in, before the rest of the desktop, from {entry}.",
		"fromMatesStartState": ["linda", False],
	}
	# Reset, not written over with the defaults, once unregistered, so a later change of default reaches
	# the user; the last registration set them again.
	assert "exec='linda'" in savedMateSettings(tmp_path) and "startup=false" in savedMateSettings(tmp_path)


def test_registeringRefusesWhatItCannotWriteAndChangesNothing(tmp_path):
	autostart = tmp_path / "xdgConfig" / "autostart"
	autostart.mkdir(parents=True)
	# A directory where the entry would be, so that the entry cannot be written.
	(autostart / "linda.desktop.new").mkdir()
	done = run(
		tmp_path,
		"""
		from gi.repository import Gio
		from linuxPlatform import desktopRegistration, launcher

		launcher.lastingCommand = lambda: "/usr/bin/linda"
		settings = Gio.Settings.new(desktopRegistration.SCHEMA)
		try:
			desktopRegistration.register()
		except desktopRegistration._Unchanged as e:
			result = [str(e), settings.get_string("exec"), settings.get_boolean("startup")]
		""",
		env=gsettingsEnv(tmp_path),
	)
	done.assertClean()
	why, mateExec, startup = done.value
	assert why.startswith(f"{autostart / 'linda.desktop'} could not be written: "), why
	assert [mateExec, startup] == ["orca", False]
	assert savedMateSettings(tmp_path) == ""


def registration(launches, name: str, *arguments: str, env: dict[str, str | None]) -> harness.Launch:
	launch = launches(name, *arguments, env=env)
	launch.waitForExit(60)
	return launch


def test_registrationOptionsSayWhyTheyChangedNothing(launches, tmp_path):
	mate = gsettingsEnv(tmp_path)
	sourceTree = registration(launches, "sourceTree", "--register-desktop", env=mate)
	gnome = registration(
		launches, "gnome", "--register-desktop", env={**mate, "XDG_CURRENT_DESKTOP": "GNOME"}
	)
	noSchema = gsettingsEnv(tmp_path / "noSchema", withMateSchema=False)
	missing = registration(launches, "missing", "--unregister-desktop", env=noSchema)
	withOthers = registration(launches, "withOthers", "--register-desktop", "-c", str(tmp_path), env=mate)
	for launch in (sourceTree, gnome, missing):
		assert launch.process.returncode == 1, launch.describe()
		launch.assertClean(ignoring={"returnCode"})
	assert sourceTree.text("stdout.txt") == (
		"Nothing was changed, because this copy runs from a source tree rather than from an installed"
		" launcher, so there is no command that would start it again.\n"
	)
	assert gnome.text("stdout.txt") == (
		"Nothing was changed, because the running desktop is GNOME, not MATE, the only one whose choice"
		" of screen reader Linda knows how to set.\n"
	)
	assert missing.text("stdout.txt") == (
		"Nothing was changed, because MATE's setting for its screen reader, the GSettings schema"
		" org.mate.applications-at-visual, is not installed.\n"
	)
	assert withOthers.process.returncode == 2, withOthers.describe()
	assert withOthers.text("stderr.txt") == (
		"linda: --register-desktop takes no other argument, so nothing was changed\n"
	)
	withOthers.assertClean(ignoring={"returnCode", "stderr"})
	assert savedMateSettings(tmp_path) == ""
	# What an installed copy registered, which a copy without a lasting command can still undo.
	keyfile = tmp_path / "xdgConfig" / "glib-2.0" / "settings" / "keyfile"
	keyfile.parent.mkdir(parents=True, exist_ok=True)
	keyfile.write_text("[org/mate/desktop/applications/at/visual]\nexec='linda'\n", encoding="utf-8")
	entry = tmp_path / "xdgConfig" / "autostart" / "linda.desktop"
	entry.parent.mkdir(parents=True, exist_ok=True)
	entry.write_text(
		"[Desktop Entry]\nType=Application\nName=Linda\nExec=/usr/bin/linda\n"
		"X-MATE-Autostart-Phase=Initialization\n",
		encoding="utf-8",
	)
	unregister = registration(launches, "unregister", "--unregister-desktop", env=mate)
	assert unregister.process.returncode == 0, unregister.describe()
	unregister.assertClean()
	assert unregister.text("stdout.txt") == (
		"MATE's screen reader is back to its default, orca, in place of linda. Linda no longer starts when"
		f" you sign in, as {entry} is turned off.\n"
	)
	again = registration(launches, "unregisterAgain", "--unregister-desktop", env=mate)
	assert again.process.returncode == 1, again.describe()
	again.assertClean(ignoring={"returnCode"})
	assert again.text("stdout.txt") == (
		"Nothing was changed, because MATE's screen reader is already its default, orca, and Linda does"
		" not start when you sign in.\n"
	)


def test_helpListsTheRegistrationOptions(tmp_path):
	done = run(
		tmp_path,
		"""
		import argsParsing

		try:
			argsParsing.getParser().parse_known_args(["--help"])
		except SystemExit as e:
			result = e.code
		""",
	)
	done.assertClean()
	assert "--register-desktop" in done.stdout
	assert "Make Linda MATE's screen reader, and start it when you sign in" in done.stdout
	assert "--unregister-desktop" in done.stdout


def test_desktopEntryExecQuotesAsTheSpecificationSays(tmp_path):
	done = run(
		tmp_path,
		"""
		from linuxPlatform import xdg

		result = [
			xdg.desktopEntryExec(argument)
			for argument in ("/usr/bin/linda", "/opt/my linda/bin/linda", '/a"b$c`d\\\\e', "/100%/linda")
		]
		""",
	)
	done.assertClean()
	assert done.value == [
		"/usr/bin/linda",
		'"/opt/my linda/bin/linda"',
		'"/a\\\\"b\\\\$c\\\\`d\\\\\\\\e"',
		"/100%%/linda",
	]
