# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2017-2026 NV Access Limited, Bram Duvigneau, Łukasz Golonka
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

import os
from contextlib import contextmanager
from tempfile import NamedTemporaryFile

from linuxPlatform import files as _linuxFiles
from logHandler import log


@contextmanager
def FaultTolerantFile(name):
	"""Used to write out files in a more fault tolerant way. A temporary file is used, and replaces the
	file `name' when the context manager scope ends and the context manager __exit__ is called.
	`name` must be unicode.

	Usage:
		with FaultTolerantFile("myFile.txt") as f:
			f.write("This is a test")
	"""
	if not isinstance(name, str):
		raise TypeError("name must be an unicode string")
	dirpath, filename = os.path.split(name)
	with NamedTemporaryFile(dir=dirpath, prefix=filename, suffix=".tmp", delete=False) as f:
		log.debug(f.name)
		yield f
		f.flush()
		os.fsync(f)
		f.close()
		_linuxFiles.replaceDurably(f.name, name)


def isDirEmpty(dir: str) -> bool:
	"""Check whether a directory is empty.

	:param dir: The path to the directory to check.
	:return: True if the directory contains no entries, False otherwise.
	"""
	with os.scandir(dir) as scanner:
		return not any(scanner)
