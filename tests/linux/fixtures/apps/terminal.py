"""MATE Terminal, titled "Terminal fixture", running bash with line editing, a short prompt and nothing
from the host's start-up files.

terminal.py [title]

The shell's prompt is "$ ". Its functions run the other terminal fixtures by short names, so that a
test types little:
	menu    runs terminalMenu.py, a full-screen list in curses
	ai      runs terminalAssistant.py, an imitation of a coding assistant, with its arguments
	secret  asks for a password that is not shown, then says how long it was
	lines N prints N numbered lines
	spin    turns a spinner in the window title, as Claude Code does while it works, then says done
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
TITLE = "Terminal fixture"
PROMPT = "$ "
FUNCTIONS = {
	"menu": f"'{sys.executable}' '{HERE / 'terminalMenu.py'}'",
	"ai": f"'{sys.executable}' '{HERE / 'terminalAssistant.py'}' \"$@\"",
	"secret": "read -r -s -p 'Password: ' p; echo; echo \"${#p} characters\"",
	"lines": "seq -f 'line %g' \"$1\"",
	# Octal UTF-8 for the half circles Claude Code alternates while working, then its idle star.
	"spin": "for i in 1 2 3; do printf '\\033]0;\\342\\227\\220 Working\\007'; sleep 0.3; "
	"printf '\\033]0;\\342\\227\\221 Working\\007'; sleep 0.3; done; "
	"printf '\\033]0;\\342\\234\\263 Working\\007'; echo done",
}


def hasLineEditing(bash: str) -> bool:
	result = subprocess.run([bash, "--norc", "-c", "set -o emacs"], capture_output=True, check=False)
	return result.returncode == 0


def interactiveBash() -> str:
	"""A bash built with readline, which the dev shell names. The build environment's own bash, first on
	PATH, has none, so the arrows would type escape sequences."""
	for candidate in (os.environ.get("LINDA_BASH"), shutil.which("bash")):
		if candidate and hasLineEditing(candidate):
			return candidate
	raise SystemExit("no bash with line editing found")


def main() -> None:
	title = sys.argv[1] if len(sys.argv) > 1 else TITLE
	env = dict(os.environ)
	env["TERM"] = "xterm-256color"
	env["PS1"] = PROMPT
	env["HISTFILE"] = "/dev/null"
	env["INPUTRC"] = "/dev/null"
	for name, body in FUNCTIONS.items():
		env[f"BASH_FUNC_{name}%%"] = f"() {{ {body}; }}"
	# --norc, because nixpkgs' bash reads /etc/bashrc first otherwise, which on NixOS replaces PATH.
	command = [
		"mate-terminal",
		"--disable-factory",
		f"--title={title}",
		"--geometry=80x24",
		"--",
		interactiveBash(),
		"--norc",
		"--noprofile",
		"-i",
	]
	os.execvpe(command[0], command, env)


if __name__ == "__main__":
	main()
