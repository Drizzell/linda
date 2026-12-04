"""Keys in a Wayland session: from the kernel through linda-keyd alone, with no X source beneath.

There is no X display to read keys from, and none is opened: a client's first X connection would
start Xwayland on GNOME, and a reader of the X display there hears only the X programs' keys. So
until linda-keyd admits NVDA and holds the keyboard, NVDA has no keys, and says so; the screen is
read meanwhile. The layout comes from the desktop's settings and a document's keys from AT-SPI,
through the one WaylandEnvironment every kernel source is attached to in turn.

Admission, asking again every two seconds, losing the helper, asking each new kernel source what NVDA
asked, releasing what a lost source left down, and the emergency chord are RoutedKeySource's own,
shared with the X route and unchanged. What differs is said here: the X source's part, the wording,
and a block that only a new helper or the user lifts, since no X display can show that the helper's
virtual keyboard is read again. In its place the delivery watch says whether the keys passed on reach
the desktop, and the helper is given up the moment they are proved not to.
"""

import collections
import os
import threading
import time
from functools import partial
from typing import TYPE_CHECKING

from logHandler import log

from . import VIRTUAL_KEYBOARD, CaptureMode, KeySource, deliveryWatch, keydClient
from .route import RoutedKeySource
from .waylandEnvironment import WaylandEnvironment

if TYPE_CHECKING:
	from .desktopLayout import LayoutSnapshot

#: What the route asks the helper for. The helper grants those it knows, so this never has to change
#: as it learns more.
FEATURES = (
	keydClient.FEATURE_WAIT
	| keydClient.FEATURE_TYPING
	| keydClient.FEATURE_LATE_PASS
	| keydClient.FEATURE_VIRTUAL_SEEN
	| keydClient.FEATURE_CONTROLLER
)
#: Losses of the helper within LOSS_SPAN seconds after which NVDA says the helper keeps stopping, and
#: no more of them until the losses thin out again.
LOSSES_TOO_MANY = 3
LOSS_SPAN = 120.0
#: compositor() names whose session has a run dialog on Alt+F2 that starts a program by name.
RUN_DIALOG_DESKTOPS = ("gnome", "kde")
#: Seconds a note on a keyboard waits before it is said: one scan's notes come together, a keyboard left
#: alone perhaps just before one held, and only then is it known whether NVDA has any keys.
DEVICE_SETTLE = 0.3


class WaylandRoute(RoutedKeySource):
	"""A KeySource that is the kernel source whenever linda-keyd serves NVDA, and nothing otherwise."""

	_withoutKernel = "NVDA has no keys in this Wayland session"
	_staysWithout = "NVDA stays without keys in this Wayland session"

	def __init__(
		self,
		route: str,
		socketPath: str,
		notify=None,
		environment: WaylandEnvironment | None = None,
		holdEvents: float = 0.0,
		watch: deliveryWatch.DeliveryWatch | None = None,
	) -> None:
		"""
		:param route: One of route.ROUTES; x11 is taken as auto, as there is no X display to read.
		:param environment: The environment for every kernel source; by default one over the desktop's
			layout and AT-SPI, made as the route starts.
		:param holdEvents: Seconds the default environment's capture feed holds back window events, for
			tests.
		:param watch: Whether the keys passed on reach the desktop; by default one over this desktop's
			proofs, made as the route starts.
		"""
		self._routeLogged = False
		super().__init__(self._ownRoute(route), socketPath, notify, VIRTUAL_KEYBOARD)
		self._environment = environment
		self._holdEvents = holdEvents
		self._watch = watch
		#: (the kernel source, why) once the watch has proved that what it passes on goes nowhere, until
		#: the route's own thread gives it up.
		self._absent: tuple[KeySource, str] | None = None
		#: Lines to say, from threads that must not wait on NVDA's speech: said by the route's own thread.
		self._toSay: collections.deque[str] = collections.deque()
		self._saidNoHelper = False
		self._saidTurnedAway = False
		self._everTaken = False
		self._saidHasKeyboard = False
		self._hinted = False
		self._saidUnheard = False
		self._saidNoKeyboard = False
		#: (when, status) of the helper's notes on keyboards not yet said, from the kernel source's thread.
		self._deviceNotes: collections.deque[tuple[float, int]] = collections.deque()
		#: What wakes the route as the oldest of those settles; None once it has.
		self._settleTimer: threading.Timer | None = None
		self._saidNotices: set[str] = set()
		#: The helper's sockets, by identity, for which BUSY, or REPLACED, which BUSY follows, was said.
		self._saidBusyFor: set[tuple[int, int, int] | None] = set()
		#: Kernel sources the helper said goodbye to as REPLACED, and the last one given up.
		self._replaced: set[KeySource] = set()
		self._dropped: KeySource | None = None
		#: When the helper was lost, for the last LOSS_SPAN seconds.
		self._losses: collections.deque[float] = collections.deque()
		self._waitLogged = False
		self._loggedCapture: CaptureMode | None = None

	def _ownRoute(self, route: str) -> str:
		if route != "x11":
			return route
		if not self._routeLogged:
			self._routeLogged = True
			log.info(
				"The key route is set to the X display, which this Wayland session does not read keys from; "
				"keys come from linda-keyd"
			)
		return "auto"

	def setRoute(self, route: str) -> None:
		super().setRoute(self._ownRoute(route))

	def _startBase(self, why: str) -> None:
		environment = self._environment
		if environment is None:
			from linuxPlatform import testHooks

			environment = WaylandEnvironment(
				os.environ.get("XDG_CURRENT_DESKTOP"),
				self._holdEvents or testHooks.captureDelay() / 1000,
			)
		watch = self._watch or self._newWatch()
		environment.onDevice = self._onDevice
		environment.onNotice = self._onNotice
		environment.onPassedLock = watch.passedLock
		environment.onLocks = watch.locks
		environment.onVirtual = watch.virtual
		environment.start()
		with self._lock:
			self._environment = environment
			if self._capture[0] != "off":
				environment.setCapture(*self._capture)
		self._watch = watch
		watch.start()
		log.info(f"{self._withoutKernel}: {why}")
		if not os.path.exists(self._socketPath):
			self._sayNoHelper()

	def _newWatch(self) -> deliveryWatch.DeliveryWatch:
		"""The watch for this desktop. A test's stand-in for the helper puts keys out on no keyboard of
		its own, so sway is asked only of one the test names, and the record is the test's."""
		from linuxPlatform import displayServer

		from . import swayLayout

		ownHelper = self._socketPath == keydClient.SOCKET_PATH
		if ownHelper:
			from linuxPlatform import logSupport

			recordPath = os.path.join(logSupport.stateDirectory(), deliveryWatch.RECORD_NAME)
			identifier = swayLayout.VIRTUAL_IDENTIFIER
		else:
			recordPath = os.environ.get(deliveryWatch.TEST_RECORD_VARIABLE) or None
			identifier = os.environ.get(deliveryWatch.TEST_IDENTIFIER_VARIABLE)
		listing = None
		if identifier and displayServer.compositor() == "sway":
			path = swayLayout.socketPath(os.environ.get("XDG_CURRENT_DESKTOP"))
			if path is not None:
				listing = deliveryWatch.SwayListing(path, identifier)
		return deliveryWatch.DeliveryWatch(
			deliveryWatch.compositorName(),
			self._onAbsent,
			record=deliveryWatch.Record(recordPath),
			listing=listing,
			layoutSource=lambda: getattr(self.layout, "source", None),
		)

	def _sayNoHelper(self) -> None:
		self._saidNoHelper = True
		self._say(
			# Translators: Said on Linux as NVDA starts in a Wayland session where linda-keyd, the program
			# that takes the keyboard in the kernel, is not running: NVDA has no keys at all there without
			# it.
			_(
				"NVDA cannot take keys in this Wayland session until linda-keyd runs. "
				"It reads the screen meanwhile. The readme says how to install linda-keyd.",
			),
		)

	def stop(self) -> None:
		super().stop()
		if self._watch is not None:
			self._watch.stop()
		environment = self._environment
		if environment is not None:
			environment.stop()

	def _connect(self, wait: float):
		connection, welcome = keydClient.connect(self._socketPath, wait, FEATURES)
		if not welcome.features & keydClient.FEATURE_WAIT and not self._waitLogged:
			self._waitLogged = True
			log.info(
				"linda-keyd cannot hold a key while NVDA looks where the focus is, so a key typed just "
				"as the focus moves is passed on"
			)
		return connection, welcome

	def _newKernel(self, connection, welcome) -> KeySource:
		from .. import controllerInterrupt
		from . import kernel

		source = kernel.KernelKeySource(connection, welcome, environment=self._environment)
		source.setCallbacks(partial(self._onKernelLost, source), partial(self._onKernelHeld, source))
		source.setControllerCallback(controllerInterrupt.onControllerInput)
		return source

	# What is said.

	def _later(self, message: str) -> None:
		"""Say message from the route's own thread, as soon as it turns."""
		self._toSay.append(message)
		self._wake.set()

	def _turn(self) -> None:
		try:
			self._giveUpAbsent()
			super()._turn()
		finally:
			self._sayUnheard()
			while self._toSay:
				self._say(self._toSay.popleft())

	def _refused(self, error: keydClient.Refused) -> None:
		goodbye = error.goodbye
		if goodbye is None or goodbye.reason != keydClient.GOODBYE_BUSY:
			self._refusedBeforeTaken(goodbye)
			return
		identity = self._socketIdentity()
		if identity in self._saidBusyFor:
			return
		self._saidBusyFor.add(identity)
		self._say(
			# Translators: Said on Linux in a Wayland session when linda-keyd, the program that takes the
			# keyboard in the kernel, turns NVDA away because another program of this session has it.
			_(
				"Another program holds linda-keyd for this session, so NVDA has no keys. "
				"If you started no other screen reader, something may be reading your keys.",
			),
		)

	def _refusedBeforeTaken(self, goodbye: keydClient.Goodbye | None) -> None:
		"""Until the route is first taken, a refusal leaves NVDA with no keys at all, which must be said
		once; once taken, losing the helper has lines of its own."""
		if self._everTaken:
			return
		if self._takingBack:
			# The user asked, and is told it failed in the base class's words; the keys that come later
			# without asking must still be said.
			self._saidNoHelper = True
			return
		if goodbye is None:
			# Nothing answered on the socket, as when the helper left it behind as it stopped.
			if not self._saidNoHelper:
				self._sayNoHelper()
			return
		if self._saidTurnedAway:
			return
		self._saidTurnedAway = self._saidNoHelper = True
		self._say(
			# Translators: Said on Linux in a Wayland session when linda-keyd, the program that takes the
			# keyboard in the kernel, refuses NVDA, as when this user may not use it: NVDA has no keys at
			# all there without it. The log is NVDA's log, which names the reason.
			_(
				"NVDA cannot take keys in this Wayland session: linda-keyd turned it away, and the log says "
				"why. It reads the screen meanwhile.",
			),
		)

	def _onKernelLost(self, kernel: KeySource, why: str, emergency: bool) -> None:
		if not emergency and getattr(kernel, "lostReason", None) == keydClient.GOODBYE_REPLACED:
			self._replaced.add(kernel)
			self._saidBusyFor.add(self._socketIdentity())
			self._later(
				# Translators: Said on Linux in a Wayland session when another program took NVDA's place
				# with linda-keyd, the program that takes the keyboard in the kernel.
				_("Another program took NVDA's place with linda-keyd and reads every key now."),
			)
		super()._onKernelLost(kernel, why, emergency)

	def _dropKernel(self) -> bool:
		kernel = self._dropped = self._kernel
		if kernel is not None and self._watch is not None:
			self._watch.released(kernel)
		return super()._dropKernel()

	def _onKernelHeld(self, kernel: KeySource) -> None:
		super()._onKernelHeld(kernel)
		if kernel is self._kernel and self._watch is not None:
			self._watch.held(kernel)

	def _onAbsent(self, kernel: KeySource, why: str) -> None:
		"""The watch's word, on its own thread, that what kernel passes on goes nowhere."""
		self._absent = (kernel, why)
		self._wake.set()

	def _giveUpAbsent(self) -> None:
		"""Give the helper up once the keys passed on are proved to go nowhere, and ask it again only once
		it is another or the user asks: asked at the next look, it would take the keyboard away again."""
		absent, self._absent = self._absent, None
		if absent is None or absent[0] is not self._kernel:
			return
		kernel = absent[0]
		if not getattr(kernel, "isHolding", True) or any(lost[0] is kernel for lost in self._lost):
			# The helper let go meanwhile, for a console switch or as it broke its virtual keyboard, as
			# the desktop took that keyboard away: no word on the keys passed on, and a loss is asked
			# again as any is.
			log.debug(f"Key delivery: set aside, as linda-keyd let go meanwhile: {absent[1]}")
			return
		self._blocked = self._socketIdentity()
		self._takingBack = False
		log.info(
			f"{self._withoutKernel}: linda-keyd was given up: {absent[1]}; it is asked again once it starts "
			"again or the user asks"
		)
		# Said before the kernel source has stopped, which takes up to half a second, as the helper lets go
		# the moment its connection closes.
		self._say(
			# Translators: Said on Linux in a Wayland session when the desktop does not take the keys NVDA
			# passes on through linda-keyd, the program that takes the keyboard in the kernel, so NVDA has
			# let go of the keyboard and has no keys; typing reaches programs without it meanwhile.
			_(
				"Keys NVDA passes on do not reach the desktop, so NVDA has let go of the keyboard. "
				"Start NVDA again once that is put right.",
			),
		)
		self._dropKernel()
		self._dropped = None

	def _sayFellBack(self) -> None:
		dropped, self._dropped = self._dropped, None
		if dropped in self._replaced:
			# Said as it happened, in the words for it.
			self._replaced.discard(dropped)
			return
		now = time.monotonic()
		while self._losses and self._losses[0] <= now - LOSS_SPAN:
			self._losses.popleft()
		self._losses.append(now)
		if len(self._losses) > LOSSES_TOO_MANY:
			return
		if len(self._losses) == LOSSES_TOO_MANY:
			self._say(
				# Translators: Said on Linux in a Wayland session when linda-keyd, the program that takes the
				# keyboard in the kernel, has stopped three times in two minutes.
				_("linda-keyd keeps stopping. NVDA has no keys until it runs again."),
			)
			return
		self._say(
			# Translators: Said on Linux in a Wayland session when linda-keyd, the program that takes the
			# keyboard in the kernel, went away or failed: NVDA has no keys until it is back.
			_("NVDA has lost the keyboard and takes it again as soon as linda-keyd lets it."),
		)

	def _sayEmergency(self) -> None:
		from linuxPlatform import displayServer

		if displayServer.compositor() in RUN_DIALOG_DESKTOPS:
			self._say(
				# Translators: Said on Linux in a GNOME or KDE Wayland session after the emergency chord,
				# Backspace, Escape and Enter held together, made linda-keyd, the program that takes the
				# keyboard in the kernel, let go of it. NVDA then has no keys at all. Alt+F2 opens the
				# desktop's dialog that runs a command, and linda is the command that starts NVDA.
				_(
					"NVDA has let go of the keyboard and has no keys now. "
					"To give it the keyboard back, press Alt+F2, type linda and press Enter.",
				),
			)
			return
		self._say(
			# Translators: Said on Linux in a Wayland session after the emergency chord, Backspace, Escape
			# and Enter held together, made linda-keyd, the program that takes the keyboard in the kernel,
			# let go of it. NVDA then has no keys at all. linda --take-keyboard is a command to type as it
			# is.
			_(
				"NVDA has let go of the keyboard and has no keys now. "
				"To give it the keyboard back, start NVDA again, or run linda --take-keyboard.",
			),
		)

	def _watchVirtual(self) -> None:
		taken, takingBack = self._isKernel, self._takingBack
		super()._watchVirtual()
		if self._isKernel and not taken:
			self._everTaken = True
			if takingBack:
				# The base class said it has the keyboard again.
				self._saidHasKeyboard = True
			self._tookKeyboard()

	def _tookKeyboard(self) -> None:
		"""The helper holds the keyboard for NVDA and the route is taken."""
		if (self._saidNoHelper or self._saidNoKeyboard) and not self._saidHasKeyboard:
			self._saidHasKeyboard = True
			# Translators: Said on Linux in a Wayland session when NVDA takes keys through linda-keyd, the
			# program that takes the keyboard in the kernel, after it said that it had none.
			self._say(_("NVDA has the keyboard"))
		if not self._hinted:
			self._hinted = True
			if self._watch is not None and self._watch.remembered():
				log.debug("The rescue hint is not said: keys passed on have reached this desktop before")
				return
			self._say(
				# Translators: Said on Linux in a Wayland session the first time NVDA takes the keyboard
				# through linda-keyd, the program that takes it in the kernel: what to do should the keys
				# NVDA passes on stop reaching the programs, the emergency chord that makes it let go.
				_("If typing stops reaching programs, hold Backspace, Escape and Enter together."),
			)

	def _onDevice(self, status: int) -> None:
		"""On the thread that answers keys, so it only records and wakes the route, which times the settling."""
		unheard = (keydClient.DEVICE_BUSY, keydClient.DEVICE_IGNORED, keydClient.DEVICE_WAITING)
		if status in unheard and not self._saidUnheard:
			self._deviceNotes.append((time.monotonic(), status))
			self._wake.set()

	def _settled(self) -> None:
		self._settleTimer = None
		self._wake.set()

	def _sayUnheard(self) -> None:
		"""Say, on the route's own thread, what the notes on keyboards that have settled add up to."""
		notes = self._deviceNotes
		now = time.monotonic()
		statuses = set()
		while notes and notes[0][0] + DEVICE_SETTLE <= now:
			statuses.add(notes.popleft()[1])
		if notes and self._settleTimer is None:
			# Notes come in order, so one timer for the oldest serves; when it fires, the next is started.
			timer = self._settleTimer = threading.Timer(notes[0][0] + DEVICE_SETTLE - now, self._settled)
			timer.daemon = True
			timer.start()
		if self._saidUnheard or not statuses & {keydClient.DEVICE_BUSY, keydClient.DEVICE_IGNORED}:
			return
		self._saidUnheard = True
		kernel = self._kernel
		if (
			statuses == {keydClient.DEVICE_IGNORED}
			and kernel is not None
			and not getattr(kernel, "isHolding", True)
		):
			self._saidNoKeyboard = True
			self._say(
				# Translators: Said on Linux in a Wayland session when linda-keyd, the program that takes the
				# keyboard in the kernel, holds no keyboard for NVDA, as it left every one alone: it does
				# not take a keyboard that is also a mouse or touchpad. NVDA has no keys at all then.
				_(
					"NVDA has no keys in this Wayland session, as linda-keyd leaves alone a keyboard that is "
					"also a pointing device. NVDA still reads the screen.",
				),
			)
			return
		self._say(
			# Translators: Said on Linux in a Wayland session when linda-keyd, the program that takes the
			# keyboard in the kernel, cannot take one of the keyboards, or leaves it alone: NVDA does not
			# hear what is typed on it.
			_("NVDA cannot hear one of the keyboards, so its keys reach programs without NVDA."),
		)

	def _onNotice(self, notice: str) -> None:
		if notice not in self._saidNotices:
			self._saidNotices.add(notice)
			self._later(notice)

	# The keyboard.

	def _isBlocked(self) -> bool:
		if self._blocked is None:
			return False
		# No X display can say the helper's virtual keyboard is read again; another helper may.
		if self._socketIdentity() not in (self._blocked, None):
			self._blocked = None
			self._nextTry = 0.0
			return False
		return True

	def setCapture(self, mode: CaptureMode, processID: int | None = None) -> None:
		with self._lock:
			super().setCapture(mode, processID)
			# The kernel source leaves where a document's keys go to its environment, which must know
			# even before the helper admits NVDA.
			if self._environment is not None:
				self._environment.setCapture(mode, processID)
			if mode != self._loggedCapture:
				# As the X source records it, a change of mode only, as NVDA asks again and again.
				self._loggedCapture = mode
				log.debug(f"Keys captured for {mode} mode")

	def setExternalForeground(self, processID: int | None) -> None:
		with self._lock:
			if self._environment is not None:
				self._environment.setExternalForeground(processID)

	def _sender(self) -> KeySource | None:
		kernel = self._kernel
		if kernel is not None and self._isKernel and getattr(kernel, "canType", False):
			return kernel
		return None

	@property
	def canSend(self) -> bool:
		"""Whether a key sent to the programs goes anywhere."""
		return self._sender() is not None

	def keyState(self, vkCode: int) -> int:
		kernel = self._kernel
		if kernel is not None:
			# Its locks are the helper's last word whether or not it holds a keyboard now.
			return kernel.keyState(vkCode)
		from .kernel import LOCK_LIGHTS

		environment = self._environment
		light = LOCK_LIGHTS.get(vkCode)
		if light is None or environment is None:
			return 0
		locks = environment.locks
		if locks is None and environment.layout is not None:
			locks = environment.layout.locksGuess
		return 1 if locks and locks & light else 0

	def _layout(self):
		environment = self._environment
		return environment.queries if environment is not None else None

	@property
	def layout(self) -> "LayoutSnapshot | None":
		"""The desktop's keyboard layout as the environment has it now, replaced whole as it changes; None
		before there is an environment."""
		environment = self._environment
		return environment.layout if environment is not None else None
