"""Early interpreter setup for Linda on Linux.

The launcher and every test runner call install() before importing any NVDA/Linda module.
"""

import builtins
import sys

_installed = False


class WindowsError(OSError):
	"""OSError subclass carrying a Windows HRESULT/winerror attribute.

	wasapi raises this with winerror set for nvwave compatibility, while plain Linux OSError
	instances remain distinct from WindowsError.
	"""

	winerror: int | None = None

	def __init__(self, *args: object):
		super().__init__(*args)
		if len(args) >= 4 and args[3] is not None:
			self.winerror = args[3]


def install() -> None:
	"""Prepare the interpreter for Linda on Linux. Safe to call more than once."""
	global _installed
	if _installed:
		return
	if sys.platform != "linux":
		raise RuntimeError(f"linuxPlatform is for Linux, not {sys.platform}")
	try:
		import louis  # noqa: F401
	except ImportError as e:
		raise RuntimeError("liblouis's Python binding is missing, and Linda cannot start without it") from e

	if getattr(builtins, "WindowsError", WindowsError) is not WindowsError:
		raise RuntimeError("builtins.WindowsError already exists and is not the Linux one")
	builtins.WindowsError = WindowsError
	from . import xlibErrors

	xlibErrors.install()
	_installed = True
