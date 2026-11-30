"""Re-export hwIo's Linux background I/O thread and waitable timer."""

from hwIo.ioThread import IoThread, WaitableTimer

__all__ = ("IoThread", "WaitableTimer")
