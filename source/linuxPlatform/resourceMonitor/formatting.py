# A part of Linda (NVDA for Linux)
# Covered by the GNU General Public License, version 2 or later (see copying.txt).
# Inspired by and modeled after the Resource Monitor add-on for NVDA
# (https://github.com/kefaslungu/resourceMonitor) by Alex Hall, Joseph Lee, Kefas Lungu,
# Beqa Gozalishvili, Tuukka Ojala, Ethin Probst, Kevin Derome, Wencong, Jonathan Rodriguez,
# and other NVDA contributors (GPL).

"""Size, temperature, percentage, and uptime formatting for Linux Resource Monitor.

This module intentionally avoids importing wx so it can run in non-GUI callers and unit tests.
"""

from __future__ import annotations

import builtins
import contextlib
from typing import Any

#: Traditional binary size notation (1024-based: B, K, M, G, ...).
TRADITIONAL_UNITS: tuple[tuple[float, str | tuple[str, str]], ...] = (
	(1024.0**10, "Q"),
	(1024.0**9, "R"),
	(1024.0**8, "Y"),
	(1024.0**7, "Z"),
	(1024.0**6, "E"),
	(1024.0**5, "P"),
	(1024.0**4, "T"),
	(1024.0**3, "G"),
	(1024.0**2, "M"),
	(1024.0**1, "K"),
	(1.0, "B"),
)

#: Alternative binary size notation (1024-based: bytes, KB, MB, GB, ...).
ALTERNATIVE_UNITS: tuple[tuple[float, str | tuple[str, str]], ...] = (
	(1024.0**10, " QB"),
	(1024.0**9, " RB"),
	(1024.0**8, " YB"),
	(1024.0**7, " ZB"),
	(1024.0**6, " EB"),
	(1024.0**5, " PB"),
	(1024.0**4, " TB"),
	(1024.0**3, " GB"),
	(1024.0**2, " MB"),
	(1024.0**1, " KB"),
	(1.0, (" byte", " bytes")),
)

#: Verbose binary size notation (1024-based: bytes, kilobytes, megabytes, ...).
VERBOSE_UNITS: tuple[tuple[float, str | tuple[str, str]], ...] = (
	(1024.0**10, " quettabytes"),
	(1024.0**9, " ronnabytes"),
	(1024.0**8, " yottabytes"),
	(1024.0**7, " zettabytes"),
	(1024.0**6, " exabytes"),
	(1024.0**5, (" petabyte", " petabytes")),
	(1024.0**4, (" terabyte", " terabytes")),
	(1024.0**3, (" gigabyte", " gigabytes")),
	(1024.0**2, (" megabyte", " megabytes")),
	(1024.0**1, (" kilobyte", " kilobytes")),
	(1.0, (" byte", " bytes")),
)

#: IEC binary size notation used across Linux tools (1024-based: bytes, KiB, MiB, GiB, ...).
IEC_UNITS: tuple[tuple[float, str | tuple[str, str]], ...] = (
	(1024.0**10, " QiB"),
	(1024.0**9, " RiB"),
	(1024.0**8, " YiB"),
	(1024.0**7, " ZiB"),
	(1024.0**6, " EiB"),
	(1024.0**5, " PiB"),
	(1024.0**4, " TiB"),
	(1024.0**3, " GiB"),
	(1024.0**2, " MiB"),
	(1024.0**1, " KiB"),
	(1.0, (" byte", " bytes")),
)

#: SI decimal size notation (1000-based: bytes, kB, MB, GB, ...).
SI_UNITS: tuple[tuple[float, str | tuple[str, str]], ...] = (
	(1000.0**10, " QB"),
	(1000.0**9, " RB"),
	(1000.0**8, " YB"),
	(1000.0**7, " ZB"),
	(1000.0**6, " EB"),
	(1000.0**5, " PB"),
	(1000.0**4, " TB"),
	(1000.0**3, " GB"),
	(1000.0**2, " MB"),
	(1000.0**1, " kB"),
	(1.0, (" byte", " bytes")),
)

SIZE_SYSTEMS: dict[str, tuple[tuple[float, str | tuple[str, str]], ...]] = {
	"traditional": TRADITIONAL_UNITS,
	"alternative": ALTERNATIVE_UNITS,
	"verbose": VERBOSE_UNITS,
	"iec": IEC_UNITS,
	"si": SI_UNITS,
}

DEFAULT_SIZE_UNIT = "alternative"
DEFAULT_TEMP_UNIT = "celsius"


def tr(text: str) -> str:
	"""Translate ``text`` through NVDA's gettext builtin when installed."""
	translate = getattr(builtins, "_", None)
	return translate(text) if callable(translate) else text


def ntr(singular: str, plural: str, count: int) -> str:
	"""Plural-aware translation through NVDA's ngettext builtin when installed."""
	translate = getattr(builtins, "ngettext", None)
	if callable(translate):
		return translate(singular, plural, count)
	return singular if count == 1 else plural


def getConfigValue(key: str, default: Any) -> Any:
	"""Read a value from ``config.conf['resourceMonitor']`` if configuration is initialized."""
	with contextlib.suppress(ImportError, KeyError, AttributeError, TypeError):
		import config

		if config.conf is not None:
			return config.conf["resourceMonitor"][key]
	return default


def trimZero(value: float) -> int | float:
	"""Drop a trailing ``.0`` so ``50.0`` formats as ``50`` while ``50.5`` stays ``50.5``."""
	rounded = int(value)
	return rounded if value == rounded else value


def formatPercent(value: float) -> str:
	"""Format a percentage rounded to one decimal place without trailing ``.0``."""
	return f"{trimZero(round(value, 1))}%"


def formatSize(numBytes: float, style: str | None = None) -> str:
	"""Format ``numBytes`` using the configured (or specified) size notation."""
	if style is None:
		style = str(getConfigValue("memorySizeUnit", DEFAULT_SIZE_UNIT))
	units = SIZE_SYSTEMS.get(style, ALTERNATIVE_UNITS)
	clamped = max(0.0, float(numBytes))
	factor = 1.0
	suffix: str | tuple[str, str] = units[-1][1]
	for factor, suffix in units:
		if clamped >= factor:
			break
	amount = clamped / factor
	if isinstance(suffix, tuple):
		singular, plural = suffix
		isSingular = round(amount) == 1 if factor == 1.0 else round(amount, 2) == 1.0
		unitText = singular if isSingular else plural
	else:
		unitText = suffix
	if factor == 1.0:
		return f"{round(amount)}{unitText}"
	return f"{amount:.2f}{unitText}"


def formatTemperature(celsius: float, unit: str | None = None) -> str:
	"""Format a temperature given in degrees Celsius using the user's preferred unit."""
	if unit is None:
		unit = str(getConfigValue("temperatureUnit", DEFAULT_TEMP_UNIT))
	if unit == "fahrenheit":
		value = celsius * 9.0 / 5.0 + 32.0
		# Translators: Fahrenheit temperature unit appended to a temperature reading.
		return tr("{value} degrees Fahrenheit").format(value=trimZero(round(value, 1)))
	# Translators: Celsius temperature unit appended to a temperature reading.
	return tr("{value} degrees Celsius").format(value=trimZero(round(celsius, 1)))


def formatUptime(totalSeconds: float) -> str:
	"""Format monotonic uptime seconds as a concise human-readable duration."""
	wholeSeconds = max(0, int(totalSeconds))
	days, rem = divmod(wholeSeconds, 86400)
	hours, rem = divmod(rem, 3600)
	minutes, seconds = divmod(rem, 60)
	parts: list[str] = []
	if days:
		# Translators: System uptime in days.
		parts.append(ntr("{days:d} day", "{days:d} days", days).format(days=days))
	if hours:
		# Translators: System uptime in hours.
		parts.append(ntr("{hours:d} hour", "{hours:d} hours", hours).format(hours=hours))
	if minutes:
		# Translators: System uptime in minutes.
		parts.append(ntr("{minutes:d} minute", "{minutes:d} minutes", minutes).format(minutes=minutes))
	if seconds or not parts:
		# Translators: System uptime in seconds.
		parts.append(ntr("{seconds:d} second", "{seconds:d} seconds", seconds).format(seconds=seconds))
	return ", ".join(parts)
