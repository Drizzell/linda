# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2006-2025 NV Access Limited
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""
This module contains localizable version information such as description, copyright and About messages etc.
As there are localizable strings at module level, this can only be imported once localization is set up via languageHandler.initialize.
To access version information for programmatic version checks before languageHandler.initialize, use the buildVersion module which contains all the non-localizable version information such as major and minor version, and version string etc.
"""

from buildVersion import (
	copyrightYears,
	name,
	url,
	version,
	version_detailed,
)
from linuxPlatform import branding

__all__ = [
	"aboutMessage",
	"copyright",
	"copyrightYears",
	"description",
	"longName",
	"name",
	"url",
	"version",
	"version_detailed",
]

longName = branding.LONG_NAME
description = _("A free and open source screen reader for Linux")
# NVDA's own notice, which the translation would otherwise give to Linda's contributors.
copyright = branding.upstreamGettext("Copyright (C) {years} NVDA Contributors").format(
	years=copyrightYears,
)
aboutMessage = branding.aboutMessage(
	version=version,
	version_detailed=version_detailed,
	url=url,
	copyright=copyright,
)
