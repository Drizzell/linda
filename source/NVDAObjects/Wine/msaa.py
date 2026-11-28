"""MSAA and IAccessible2 helpers and overlay classes for Wine objects."""

from __future__ import annotations

from typing import Any

import controlTypes

from NVDAObjects import NVDAObject

from .textInfo import WineOffsetsTextInfo

_ROLE_MAP: dict[str, controlTypes.Role] = {
	name: member for name, member in controlTypes.Role.__members__.items()
}
_STATE_MAP: dict[str, controlTypes.State] = {
	name: member for name, member in controlTypes.State.__members__.items()
}


def mapRoleName(rawRole: str | int | None) -> controlTypes.Role:
	if isinstance(rawRole, str):
		role = _ROLE_MAP.get(rawRole)
		if role is not None:
			return role
	elif isinstance(rawRole, int):
		try:
			return controlTypes.Role(rawRole)
		except ValueError:
			pass
	return controlTypes.Role.UNKNOWN


def mapStateNames(rawStates: Any) -> set[controlTypes.State]:
	out: set[controlTypes.State] = set()
	if not isinstance(rawStates, (list, tuple, set, frozenset)):
		return out
	for name in rawStates:
		if isinstance(name, str):
			st = _STATE_MAP.get(name)
			if st is not None:
				out.add(st)
	return out


class WineIA2(NVDAObject):
	"""Overlay for Wine objects backed by IAccessible2."""

	def _get_TextInfo(self):
		if self._snapshot.get("hasText"):
			return WineOffsetsTextInfo
		return super()._get_TextInfo()
