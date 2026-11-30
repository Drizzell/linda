# -*- coding: UTF-8 -*-
# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2017-2026 NV Access Limited, Thomas Stivers, Linda contributors
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

import html
import os
import pathlib
import typing

import wx
from linuxPlatform import xdg
from linuxPlatform.files import startfile
from logHandler import log

from gui import blockAction


def writeRedirect(helpId: str, helpFilePath: str, contextHelpPath: str):
	url = f"{pathlib.Path(os.path.abspath(helpFilePath)).as_uri()}#{helpId}"
	redirect = f"""
<html><head>
<meta http-equiv="refresh" content="0;url={html.escape(url)}" />
</head></html>
	"""
	with open(contextHelpPath, "w") as f:
		f.write(redirect)


def showHelp(helpId: str):
	"""Display the corresponding section of the user guide when either the Help
	button in an NVDA dialog is pressed or the F1 key is pressed on a
	recognized control.
	"""

	import documentationUtils
	import queueHandler
	import ui

	if not helpId:
		# Translators: Message indicating no context sensitive help is available for the control or dialog.
		noHelpMessage = _("No help available here.")
		queueHandler.queueFunction(queueHandler.eventQueue, ui.message, noHelpMessage)
		return
	helpFile = documentationUtils.getDocFilePath("userGuide.html")
	if helpFile is None:
		documentationUtils.reportNoDocumentation("userGuide.html")
		return
	log.debug(f"Opening help: helpId = {helpId}, userGuidePath: {helpFile}")

	nvdaTempDir = xdg.userCacheDir()
	os.makedirs(nvdaTempDir, exist_ok=True)

	contextHelpRedirect = os.path.join(nvdaTempDir, "contextHelp.html")
	try:
		# a redirect is necessary because not all browsers support opening a fragment URL from the command line.
		writeRedirect(helpId, helpFile, contextHelpRedirect)
	except Exception:
		log.error("Unable to write context help redirect file.", exc_info=True)  # noqa: G201
		return

	try:
		startfile(f"file://{contextHelpRedirect}")
	except Exception:
		log.error("Unable to launch context help.", exc_info=True)  # noqa: G201


def bindHelpEvent(helpId: str, window: wx.Window):
	window.Unbind(wx.EVT_HELP)
	window.Bind(
		wx.EVT_HELP,
		lambda evt: _onEvtHelp(helpId, evt),
	)
	_bindF1(window)
	log.debug(f"Did context help binding for {window.__class__.__qualname__}")


@blockAction.when(blockAction.Context.SECURE_MODE)
def _onEvtHelp(helpId: str, evt: wx.HelpEvent):
	# Don't call evt.skip. Events bubble upwards through parent controls.
	# Context help for more specific controls should override the less specific parent controls.
	showHelp(helpId)


def _bindF1(window: wx.Window):
	"""wxGTK makes no help event of F1. The key's char hook event starts at the
	focused control and rises through its parents as the help event does, so the innermost window
	with context help turns it into that window's help event."""
	if not getattr(window, "_lindaF1Bound", False):
		window.Bind(wx.EVT_CHAR_HOOK, lambda evt: _onCharHook(window, evt))
		window._lindaF1Bound = True


def _onCharHook(window: wx.Window, evt: wx.KeyEvent):
	if evt.GetKeyCode() != wx.WXK_F1 or evt.GetModifiers() != wx.MOD_NONE:
		evt.Skip()
		return
	helpEvent = wx.HelpEvent(wx.wxEVT_HELP, window.GetId(), origin=wx.HelpEvent.Origin_Keyboard)
	helpEvent.SetEventObject(window)
	window.GetEventHandler().ProcessEvent(helpEvent)


class ContextHelpMixin:
	#: The name of the appropriate anchor in NVDA help that provides help for the wx.Window this mixin is
	# used with.
	helpId = ""

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		helpId = getattr(self, "helpId", None)
		if helpId is None or not isinstance(helpId, str):
			log.warning(
				f"No helpId (or incorrect type) for: {self.__class__.__qualname__} helpId: {helpId!r}",
			)
			helpId = ""
		window = typing.cast(wx.Window, self)
		bindHelpEvent(helpId, window)

	def bindHelpEvent(self, helpId: str, window: wx.Window):
		"""A helper method, to bind helpId strings to sub-controls of this Window.
		Useful for adding context help to wx controls directly.
		"""
		bindHelpEvent(helpId, window)
