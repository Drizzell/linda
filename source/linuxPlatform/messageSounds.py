"""The sound of one of Linda's message boxes as it opens.

A Linux desktop has the like in its sound theme (dialog-error, dialog-warning, dialog-information),
but the themes ship them as Ogg Vorbis, which Linda's audio output cannot decode without a decoder
Linda does not have, and a theme player would be a second route to the speakers. So each kind of box
has notes of its own, played through Linda's tone player as every other tone Linda makes is.
"""

from ctypes import create_string_buffer

import tones
from logHandler import log

MB_OK = 0x00000000
MB_ICONHAND = 0x00000010
MB_ICONQUESTION = 0x00000020
MB_ICONEXCLAMATION = 0x00000030
MB_ICONASTERISK = 0x00000040

#: The notes, as hertz and milliseconds, for each message sound: an error falls an
#: octave, a warning (asterisk) rises, and an exclamation is one note held.
#: MB_OK is the short beep browse mode makes for a key it traps.
NOTES: dict[int, tuple[tuple[int, int], ...]] = {
	MB_ICONHAND: ((880, 90), (440, 160)),
	MB_ICONASTERISK: ((587, 90), (880, 140)),
	MB_ICONEXCLAMATION: ((784, 180),),
	MB_ICONQUESTION: ((659, 90), (784, 140)),
	MB_OK: ((500, 30),),
}


def _samples(hz: int, length: int) -> bytes:
	from NVDAHelper.localLib import generateBeep

	buf = create_string_buffer(generateBeep(None, hz, length))
	generateBeep(buf, hz, length)
	return buf.raw


def play(soundId: int) -> None:
	"""Play the notes for soundId (one of the MB_* constants) through Linda's tone player.

	Returns once they are queued, as tones.beep does; a beep made after them cuts them short.
	"""
	notes = NOTES.get(soundId, NOTES[MB_OK])
	log.io(f"Message beep {soundId:#x}: {notes}")
	# Those who decide on beeps, Remote Access among them, hear of it as one beep of the whole length.
	length = sum(ms for _hz, ms in notes)
	if not tones.decide_beep.decide(
		hz=notes[0][0], length=length, left=50, right=50, isSpeechBeepCommand=False
	):
		return
	player = tones.player
	if player is None:
		return
	player.stop()
	player.feed(b"".join(_samples(hz, ms) for hz, ms in notes))
