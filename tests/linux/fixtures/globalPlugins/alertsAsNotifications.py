"""A global plugin for test_browseFeatures.py: with LINDA_ALERTS_AS_NOTIFICATIONS set, an element of a
page with the alert role is given the role notification, as Firefox 161 gives it, its xml-roles
attribute still saying alert; Firefox 160, the rig's, gives it the role alert. Unset, the plugin does
nothing.
"""

import os

import globalPluginHandler
from linuxPlatform.atspi import client as clientModule
from linuxPlatform.atspi.client import NodeGone

ENVIRONMENT_VARIABLE = "LINDA_ALERTS_AS_NOTIFICATIONS"


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	def __init__(self) -> None:
		super().__init__()
		self._original = None
		if not os.environ.get(ENVIRONMENT_VARIABLE):
			return
		original = self._original = clientModule.Client.role

		def role(client, node):
			found = original(client, node)
			if found != "alert":
				return found
			try:
				if client.toolkit(node).lower() != "gecko":
					return found
			except NodeGone:
				return found
			return "notification"

		clientModule.Client.role = role

	def terminate(self) -> None:
		if self._original is not None:
			clientModule.Client.role = self._original
		super().terminate()
