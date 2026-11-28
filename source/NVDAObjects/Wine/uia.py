"""UIA overlay class for Wine objects exposing native UI Automation providers."""

from __future__ import annotations

from NVDAObjects import NVDAObject

from .textInfo import WineUIATextInfo


class WineUIA(NVDAObject):
	"""Overlay for Wine objects backed by UIA (IRawElementProviderSimple / IUIAutomationElement)."""

	def _get_TextInfo(self):
		if self._snapshot.get("hasText"):
			return WineUIATextInfo
		return super()._get_TextInfo()
