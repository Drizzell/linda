"""What the launcher makes of its arguments before it starts NVDA, run in a child that does not start it."""

from pathlib import Path

import harness

#: Relative paths, add-ons given both ways and a Remote Access link, from a start directory, and the
#: arguments a restart would then give the new copy.
ARGUMENTS_CHILD = """
import core
import globalVars
import linda
from argsParsing import getParser

given = ["-c", "cfg", "-f", "logs/linda.log", "--install-addon", "one.nvda-addon", "two.nvda-addon"]
given.append("nvdaremote://example.com?key=k&mode=slave")
appArgs, unknown = getParser().parse_known_args(given)
addons, links, left = linda._takeArguments(appArgs, unknown, "/home/user/start")
globalVars.appArgs = appArgs
result = {
	"config": appArgs.configPath,
	"log": appArgs.logFileName,
	"addons": addons,
	"links": links,
	"left": left,
	"restart": core.computeRestartCLIArgs(removeArgsList=["easeOfAccess"]),
}
"""


def test_argumentsResolveFromWhereLindaWasStartedAndAreNotGivenToARestart(tmp_path: Path):
	"""-c and -f are taken from the directory linda was started in, not its own; and the add-ons it was
	given are installed once, not handed to the copy a restart starts."""
	done = harness.runChild(tmp_path, ARGUMENTS_CHILD, prepare="config", timeout=60)
	done.assertClean()
	value = done.value
	assert value["config"] == "/home/user/start/cfg", value
	assert value["log"] == "/home/user/start/logs/linda.log", value
	assert value["addons"] == ["/home/user/start/one.nvda-addon", "/home/user/start/two.nvda-addon"], value
	assert value["links"] == ["nvdaremote://example.com?key=k&mode=slave"], value
	assert value["left"] == [], value
	assert "--install-addon" not in value["restart"], value
	assert value["restart"] == ["-f", "/home/user/start/logs/linda.log", "-c", "/home/user/start/cfg"], value
