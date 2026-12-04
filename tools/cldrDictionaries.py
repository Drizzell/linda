#!/usr/bin/env python3
# Copyright 2018-2022 NV Access Limited, Babbage B.V
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License version 2.0, as published by
# the Free Software Foundation.
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
# This license can be found at:
# http://www.gnu.org/licenses/old-licenses/gpl-2.0.html
"""Generates NVDA's CLDR symbol dictionaries, locale/LANG/cldr.dic, from the Unicode CLDR's annotations.

This is nvaccess/nvda-cldr's build.py, which NVDA's own dictionaries come from, made to read the CLDR
data a distribution packages and to write where it is told: Debian's unicode-cldr-core, Fedora's
cldr-emoji-annotation, Arch's unicode-cldr and Nixpkgs' cldr-annotations all hold the CLDR's common
directory, under /usr/share/unicode/cldr/common but on Nix. What it writes, and from which CLDR
locales for which of NVDA's, is upstream's; an older CLDR that lacks a locale's annotations leaves that
locale without a dictionary, where upstream's, written from the CLDR release it pins, stops.

	tools/cldrDictionaries.py --cldr-common /usr/share/unicode/cldr/common --out out/locale
"""

import argparse
import sys
from pathlib import Path
from xml.etree import ElementTree

#: Where distributions put the CLDR's common directory.
DEFAULT_CLDR_COMMON = Path("/usr/share/unicode/cldr/common")

#: The CLDR locales each of NVDA's locales is made from, in upstream's order: the annotations of the
#: first, then of the others, each overriding what came before.
NVDA_TO_CLDR_LOCALES: dict[str, tuple[str, ...]] = {
	"af_ZA": ("af",),
	"am": ("am",),
	# "an":(),
	"ar": ("ar",),
	"as": ("as",),
	"be": ("be",),
	"bg": ("bg",),
	"bn": ("bn",),
	"bs": ("bs",),
	"ca": ("ca",),
	"ckb": ("ckb",),
	"cs": ("cs",),
	"da": ("da",),
	"de": ("de",),
	"de_CH": ("de_CH",),
	"el": ("el",),
	"en": ("en_001", "en"),
	"es": ("es",),
	"es_CO": ("es_419",),
	"fa": ("fa",),
	"fi": ("fi",),
	"fr": ("fr",),
	"ga": ("ga",),
	"gl": ("gl",),
	"gu": ("gu",),
	"he": ("he",),
	"hi": ("hi",),
	"hr": ("hr",),
	"hu": ("hu",),
	"id": ("id",),
	"is": ("is",),
	"it": ("it",),
	"ja": ("ja",),
	"ka": ("ka",),
	# "kmr":(),
	"kn": ("kn",),
	"ko": ("ko",),
	"kok": ("kok",),
	"ky": ("ky",),
	"lb": ("lb",),
	"lt": ("lt",),
	"mk": ("mk",),
	"ml": ("ml",),
	"mn": ("mn",),
	"mni": ("mni",),
	"my": ("my",),
	"nb_NO": ("no",),
	"ne": ("ne",),
	"nl": ("nl",),
	"nn_NO": ("nn",),
	"pa": ("pa",),
	"pl": ("pl",),
	"pt_BR": ("pt",),
	"pt_pt": ("pt", "pt_PT"),
	"ro": ("ro",),
	"ru": ("ru",),
	"sk": ("sk",),
	"sl": ("sl",),
	"so": ("so",),
	"sq": ("sq",),
	"sr": ("sr",),
	"sv": ("sv",),
	"ta": ("ta",),
	"te": ("te",),
	"th": ("th",),
	"tr": ("tr",),
	"uk": ("uk",),
	"ur": ("ur",),
	"vi": ("vi",),
	"zh_cn": ("zh",),
	"zh_hk": ("zh", "zh_Hant_HK"),
	"zh_tw": ("zh", "zh_Hant"),
}
#: The locale every other's dictionary falls back to.
FALLBACK_LOCALE = "en"


class CldrError(Exception):
	"""The CLDR data cannot give the dictionaries."""


def sourcesFor(common: Path, cldrLocales: tuple[str, ...]) -> list[Path] | None:
	"""The annotation files a dictionary is made from, every locale's annotations before every locale's
	derived annotations, as upstream orders them; None when the CLDR lacks any of them."""
	sources = [
		common / directory / f"{locale}.xml"
		for directory in ("annotations", "annotationsDerived")
		for locale in cldrLocales
	]
	return sources if all(source.is_file() for source in sources) else None


def dictionaryText(sources: list[Path], level: str) -> str:
	"""A dictionary of the text-to-speech names the sources give, at symbol level level."""
	names: dict[str, str] = {}
	for source in sources:
		for element in ElementTree.parse(source).iter("annotation"):
			if element.attrib.get("type") == "tts" and element.text is not None:
				names[element.attrib["cp"]] = element.text.replace(":", "")
	if not names:
		raise CldrError(f"no text-to-speech annotations in {', '.join(map(str, sources))}")
	return "symbols:\r\n" + "".join(f"{pattern}\t{name}\t{level}\r\n" for pattern, name in names.items())


def generate(common: Path, outLocaleDir: Path) -> tuple[list[str], list[str]]:
	"""Write outLocaleDir/LANG/cldr.dic for each of NVDA's locales the CLDR data in common has annotations
	for; the locales written, and those left out for want of them.

	:raise CldrError: When common holds no annotations, or none for English, which every other locale's
		dictionary falls back to.
	"""
	if not (common / "annotations").is_dir() or not (common / "annotationsDerived").is_dir():
		raise CldrError(f"{common} holds no annotations/ and annotationsDerived/ directories")
	written: list[str] = []
	missing: list[str] = []
	for nvdaLocale, cldrLocales in NVDA_TO_CLDR_LOCALES.items():
		sources = sourcesFor(common, cldrLocales)
		if sources is None:
			if nvdaLocale == FALLBACK_LOCALE:
				raise CldrError(f"{common} holds no annotations for {', '.join(cldrLocales)}")
			missing.append(nvdaLocale)
			continue
		# English's are said whatever the punctuation level, so that a symbol it names is heard even with
		# punctuation off; every other locale's take their level from English's.
		level = "none" if nvdaLocale == FALLBACK_LOCALE else "-"
		text = dictionaryText(sources, level)
		target = outLocaleDir / nvdaLocale / "cldr.dic"
		target.parent.mkdir(parents=True, exist_ok=True)
		target.write_bytes(text.encode("utf_8_sig", errors="replace"))
		written.append(nvdaLocale)
	return written, missing


def main() -> None:
	parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
	parser.add_argument(
		"--cldr-common",
		type=Path,
		default=DEFAULT_CLDR_COMMON,
		help=f"the CLDR's common directory; {DEFAULT_CLDR_COMMON} by default",
	)
	parser.add_argument("--out", type=Path, required=True, help="the locale directory to write under")
	args = parser.parse_args()
	try:
		written, missing = generate(args.cldr_common, args.out)
	except CldrError as e:
		sys.exit(f"cldrDictionaries: {e}")
	print(f"cldrDictionaries: {len(written)} dictionaries written")
	if missing:
		print(f"cldrDictionaries: no annotations for {', '.join(missing)}", file=sys.stderr)


if __name__ == "__main__":
	main()
