"""A repair of python-xlib's table of X errors, for every X connection the process opens.

python-xlib keeps the classes of errors in one dictionary that every connection shares, and its RandR
module registers the extension's three errors in it under the codes 0, 1 and 2, rather than above the
extension's first error. So once any connection is opened to a server with RandR, a BadRequest or a
BadValue on any connection arrives as a RandR class it cannot read: the AttributeError raised reading
it leaves that connection waiting for a reply for ever, and the next request on it spins, as a
GetProperty asked again for a title that shrank between the two halves of get_full_property does.
"""

_installed = False


def install() -> None:
	"""Have RandR's errors registered above the extension's first error, in a table of the connection's
	own, and put back the core errors already written over. Safe to call more than once."""
	global _installed
	if _installed:
		return
	try:
		from Xlib import error
		from Xlib.ext import randr
		from Xlib.protocol import display as protocolDisplay
	except ImportError:
		return
	original = randr.init
	errors = ((randr.BadRROutput, randr.BadRROutputError), (randr.BadRRCrtc, randr.BadRRCrtcError))
	errors += ((randr.BadRRMode, randr.BadRRModeError),)

	def _putBack(table: dict) -> None:
		for code, _cls in errors:
			if code in error.xerror_class:
				table[code] = error.xerror_class[code]
			else:
				table.pop(code, None)

	def init(disp, info) -> None:
		connection = disp.display
		# A table of its own, which nothing done for another connection to another server changes.
		if "error_classes" not in vars(connection):
			connection.error_classes = dict(type(connection).error_classes)
		original(disp, info)
		_putBack(connection.error_classes)
		for code, cls in errors:
			connection.error_classes[info.first_error + code] = cls

	randr.init = init
	_putBack(protocolDisplay.Display.error_classes)
	_installed = True
