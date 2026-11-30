"""NVDA's upstream Python imports on Linux after linuxPlatform.bootstrap.install().

Each test starts importSurfaceProbe.py in a fresh interpreter, because what is under test is the
state of a whole process. Run under the rig:

	nix develop . -c tests/linux/rig python3 -m pytest -p no:cacheprovider tests/linux/test_importSurface.py
"""

import ast
import json
import os
import re
import subprocess
import sys
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path

import harness
import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
PROBE = HERE / "importSurfaceProbe.py"
ALLOWED_FAILURES = HERE / "importSurfaceAllowedFailures.txt"


def runProbe(tmpPath: Path, *args: str, ignoring: Collection[str] = ()) -> dict:
	"""Run the probe and return its result, once the run has been held to harness.CLEAN_CHECKS,
	apart from those named in ignoring, which the test expects to fail."""
	resultPath = tmpPath / "result.json"
	# The probe's own checks see what its process does; what any process it starts writes lands here.
	overlay = tmpPath / "overlay"
	before = harness.treeState()
	done = subprocess.run(
		harness.isolatedCommand(overlay, [sys.executable, "-I", "-B", str(PROBE), str(resultPath), *args]),
		capture_output=True,
		text=True,
		timeout=900,
		env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
		check=False,
	)
	changed = harness.changedPaths(before, harness.treeState())
	assert not changed, f"the probe changed the repository: {changed}"
	assert resultPath.exists(), (
		f"the probe wrote no result (exit status {done.returncode})\n{done.stdout[-3000:]}\n{done.stderr[-3000:]}"
	)
	result = json.loads(resultPath.read_text(encoding="utf-8"))
	assert "error" not in result, (
		f"the probe failed outside the step under test:\n{result['error']['traceback']}"
	)
	assert not result["writeViolations"], f"wrote into the repository: {result['writeViolations']}"
	harness.ChildResult.fromEvents(
		result["events"],
		overlay,
		returnCode=done.returncode,
		stdout=done.stdout,
		stderr=done.stderr,
	).assertClean(ignoring=ignoring)
	return result


def failedCoreSteps(result: dict) -> list[dict]:
	return [step for step in result["core"] if step["status"] not in ("ok", "handled")]


def describe(failure: dict) -> str:
	return f"{failure['type']}: {failure['message']} (at {failure['where']})\n{failure['traceback']}"


@dataclass
class AllowedFailures:
	"""importSurfaceAllowedFailures.txt, read.

	Modules are listed in groups, each with one reason. Under the reason, a group may list modules
	that import cleanly but import one of the group's modules when they run, each with a sentence
	saying whether and why that is safe.
	"""

	group: dict[str, int] = field(default_factory=dict)
	reasons: list[str] = field(default_factory=list)
	firstModule: list[str] = field(default_factory=list)
	callers: dict[tuple[int, str], str] = field(default_factory=dict)


def readAllowedFailures() -> AllowedFailures:
	allowed = AllowedFailures()
	pending: list[str] = []
	reasonLines: list[str] = []
	callerLines: dict[str, list[str]] = {}
	caller: str | None = None

	def settle() -> None:
		assert reasonLines, f"no reason given for {pending}"
		index = len(allowed.reasons)
		allowed.reasons.append(" ".join(reasonLines))
		allowed.firstModule.append(pending[0])
		for module in pending:
			allowed.group[module] = index
		for name, lines in callerLines.items():
			why = " ".join(lines)
			assert why.startswith(("safe", "not safe")), f"say first whether {name} is safe: {why!r}"
			allowed.callers[(index, name)] = why
		pending.clear()
		reasonLines.clear()
		callerLines.clear()

	for line in ALLOWED_FAILURES.read_text(encoding="utf-8").splitlines():
		if not line.strip() or line.startswith("#"):
			continue
		# A reason has to make sense to a reader with only this repository.
		assert not re.search(r"\bworkstreams?\b|\.md\b", line, re.IGNORECASE), (
			f"a reason points outside: {line!r}"
		)
		if not line[0].isspace():
			if reasonLines:
				settle()
				caller = None
			module = line.strip()
			assert module not in allowed.group and module not in pending, f"{module} is listed twice"
			pending.append(module)
			continue
		assert pending, f"a reason with no module above it: {line.strip()!r}"
		text = line.strip()
		if text.startswith("reached from "):
			caller, _, why = text.removeprefix("reached from ").partition(":")
			assert caller not in callerLines, f"{caller} is listed twice under {pending[0]}"
			callerLines[caller] = [why.strip()] if why.strip() else []
		elif caller is not None:
			callerLines[caller].append(text)
		else:
			reasonLines.append(text)
	if pending:
		settle()
	return allowed


def _isTypeChecking(test: ast.expr) -> bool:
	return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
		isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
	)


#: The platforms a guard may name, each with whether `sys.platform == platform` holds on Linux.
GUARD_PLATFORMS = {"win32": False, "linux": True}

#: Standard-library modules that exist only on Windows.
#: Kept code must not import them directly (unless under a Windows guard, or taking an unrelated
#: name from a linuxPlatform module).
WINDOWS_ONLY_STDLIB = frozenset(
	{"_msi", "_overlapped", "_winapi", "_wmi", "msilib", "msvcrt", "nt", "winreg", "winsound"}
)


def _isSysPlatform(node: ast.AST) -> bool:
	return (
		isinstance(node, ast.Attribute)
		and node.attr == "platform"
		and isinstance(node.value, ast.Name)
		and node.value.id == "sys"
	)


def _isGuardComparison(node: ast.AST) -> bool:
	"""Whether node is `sys.platform == P` or `sys.platform != P`, P one of GUARD_PLATFORMS."""
	return (
		isinstance(node, ast.Compare)
		and len(node.ops) == 1
		and isinstance(node.ops[0], (ast.Eq, ast.NotEq))
		and _isSysPlatform(node.left)
		and isinstance(node.comparators[0], ast.Constant)
		and node.comparators[0].value in GUARD_PLATFORMS
	)


def platformTestOnLinux(test: ast.expr) -> bool | None:
	"""What an if-test is on Linux, where the platform comparisons in it decide that alone.

	:param test: The test of an if statement.
	:return: True or False when the test's value on Linux follows from its platform comparisons, as
		for `sys.platform == "linux" and name in drivers` being False on Windows; None otherwise.
	"""
	if _isGuardComparison(test):
		holds = GUARD_PLATFORMS[test.comparators[0].value]
		return holds if isinstance(test.ops[0], ast.Eq) else not holds
	if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
		operand = platformTestOnLinux(test.operand)
		return None if operand is None else not operand
	if isinstance(test, ast.BoolOp):
		values = [platformTestOnLinux(value) for value in test.values]
		decisive = isinstance(test.op, ast.Or)
		if decisive in values:
			return decisive
		if all(value is (not decisive) for value in values):
			return not decisive
	return None


def unreadableGuards(source: str) -> list[str]:
	"""Every place the source reads the platform in a form other than a guard comparison, so that
	importedModules would not know which branch Linux takes. A platform named in an f-string, as in
	an error message, is not a test."""
	tree = ast.parse(source)
	inFormatting: set[int] = set()
	allowed: set[int] = set()
	found = []
	for node in ast.walk(tree):
		if isinstance(node, ast.FormattedValue):
			inFormatting.update(id(child) for child in ast.walk(node.value))
		elif _isGuardComparison(node):
			allowed.add(id(node.left))
	for node in ast.walk(tree):
		readsPlatform = (
			_isSysPlatform(node)
			or (isinstance(node, ast.Attribute) and node.attr == "name" and ast.unparse(node.value) == "os")
			or (isinstance(node, ast.Call) and ast.unparse(node.func) == "platform.system")
		)
		if readsPlatform and id(node) not in allowed and id(node) not in inFormatting:
			found.append(f"line {node.lineno}: {ast.unparse(node)}")
	return found


def _leaves(statements: list[ast.stmt]) -> bool:
	"""Whether a block always leaves the block that contains it before the next statement."""
	return bool(statements) and isinstance(statements[-1], (ast.Return, ast.Raise, ast.Continue, ast.Break))


def importedModulesInSource(source: str, package: list[str]) -> set[str]:
	"""Every module an import statement names that Linux can reach, at module level or inside a
	function, and every package on the way to it.

	Left out are imports only a type checker sees, imports in a branch a platform guard keeps from
	Linux, and imports after a guard on Linux returns, raises, continues or breaks.

	:param source: The text of a module.
	:param package: The dotted name, split, of the package that relative imports start from.
	"""
	names: set[str] = set()

	def visitBlock(statements: list[ast.stmt]) -> None:
		for statement in statements:
			if isinstance(statement, ast.If) and _isTypeChecking(statement.test):
				visitBlock(statement.orelse)
				continue
			if isinstance(statement, ast.If):
				onLinux = platformTestOnLinux(statement.test)
				if onLinux is not False:
					visitBlock(statement.body)
				if onLinux is not True:
					visitBlock(statement.orelse)
				if (onLinux is True and _leaves(statement.body)) or (
					onLinux is False and _leaves(statement.orelse)
				):
					return
				continue
			if isinstance(statement, ast.Import):
				names.update(alias.name for alias in statement.names)
			elif isinstance(statement, ast.ImportFrom):
				base = statement.module or ""
				if statement.level:
					parts = package[: len(package) - statement.level + 1]
					base = ".".join([*parts, base] if base else parts)
				names.add(base)
				names.update(f"{base}.{alias.name}" for alias in statement.names if alias.name != "*")
			visitNode(statement)

	def visitNode(node: ast.AST) -> None:
		for _, value in ast.iter_fields(node):
			if isinstance(value, list) and value and all(isinstance(item, ast.stmt) for item in value):
				visitBlock(value)
			elif isinstance(value, list):
				for item in value:
					if isinstance(item, ast.AST):
						visitNode(item)
			elif isinstance(value, ast.AST):
				visitNode(value)

	visitBlock(ast.parse(source).body)
	return {".".join(name.split(".")[:i]) for name in names for i in range(1, name.count(".") + 2)}


def importedModules(path: Path, module: str) -> set[str]:
	"""importedModulesInSource for the file of a module."""
	package = module.split(".") if path.name == "__init__.py" else module.split(".")[:-1]
	return importedModulesInSource(path.read_text(encoding="utf-8"), package)


GUARD_CASES = {
	"windowsBody": ('if sys.platform == "win32":\n\timport a\nelse:\n\timport b\n', {"b"}),
	"notWindowsBody": ('if sys.platform != "win32":\n\timport a\nelse:\n\timport b\n', {"a"}),
	"linuxBody": ('if sys.platform == "linux":\n\timport a\nelse:\n\timport b\n', {"a"}),
	"notLinuxBody": ('if sys.platform != "linux":\n\timport a\nelse:\n\timport b\n', {"b"}),
	"linuxAndMore": ('if sys.platform == "linux" and x:\n\timport a\nelse:\n\timport b\n', {"a", "b"}),
	"windowsAndMore": ('if sys.platform == "win32" and x:\n\timport a\nelse:\n\timport b\n', {"b"}),
	"windowsOrMore": ('if sys.platform == "win32" or x:\n\timport a\nelse:\n\timport b\n', {"a", "b"}),
	"notLinuxOrNot": ('if not (sys.platform == "linux"):\n\timport a\nelse:\n\timport b\n', {"b"}),
	"elifAfterWindows": ('if sys.platform == "win32":\n\timport a\nelif x:\n\timport b\n', {"b"}),
	"otherTest": ("if x:\n\timport a\nelse:\n\timport b\n", {"a", "b"}),
	"earlyReturn": (
		'def f():\n\tif sys.platform != "win32":\n\t\treturn\n\timport a\n\ndef g():\n\timport b\n',
		{"b"},
	),
	"earlyContinueInLoop": (
		'for x in y:\n\tif sys.platform == "linux":\n\t\tcontinue\n\timport a\nimport b\n',
		{"b"},
	),
	"returnOnlyOnWindows": ('def f():\n\tif sys.platform == "win32":\n\t\treturn\n\timport a\n', {"a"}),
	"exceptAndFinallyAfterReturn": (
		'try:\n\tif sys.platform != "win32":\n\t\traise E\n\timport a\nexcept E:\n\timport b\nfinally:\n\timport c\n',
		{"b", "c"},
	),
	"typeChecking": ("if TYPE_CHECKING:\n\timport a\nelse:\n\timport b\n", {"b"}),
	"oneLineStandIn": ("from linuxPlatform.windowsModules import winreg\n", None),
}


@pytest.mark.parametrize("case", GUARD_CASES)
def test_importCheckerReadsGuards(case: str):
	"""The import check follows each guard form the tree uses to the branches Linux runs."""
	source, expected = GUARD_CASES[case]
	found = importedModulesInSource(source, [])
	if expected is None:
		assert "winreg" not in found
		assert "linuxPlatform.windowsModules.winreg" in found
	else:
		assert found == expected


@pytest.mark.parametrize(
	"source",
	[
		'if sys.platform.startswith("win"):\n\timport a\n',
		'if sys.platform == "darwin":\n\timport a\n',
		'if "win32" == sys.platform:\n\timport a\n',
		'if sys.platform in ("win32",):\n\timport a\n',
		'if os.name == "nt":\n\timport a\n',
		'if platform.system() == "Windows":\n\timport a\n',
		'onWindows = sys.platform == "cygwin"\n',
	],
)
def test_unreadableGuardsFound(source: str):
	assert unreadableGuards(source)


def test_readableGuardsAccepted():
	source = "\n".join(case for case, _ in GUARD_CASES.values())
	source += '\nraise RuntimeError(f"not for {sys.platform}")\n'
	assert unreadableGuards(source) == []


def test_platformGuardsAreReadable():
	"""Every platform test in source/ and tests/unit/ is one importedModules understands; any other
	form would make it report imports Linux never reaches, or miss ones it does."""
	unreadable = []
	for top in harness.PROTECTED:
		for path in sorted(top.rglob("*.py")):
			unreadable.extend(
				f"{path.relative_to(ROOT)} {place}"
				for place in unreadableGuards(path.read_text(encoding="utf-8"))
			)
	assert not unreadable, (
		'test the platform only as sys.platform == or != "win32" or "linux":\n' + "\n".join(unreadable)
	)


@pytest.fixture(scope="module")
def sweep(tmp_path_factory: pytest.TempPathFactory) -> dict:
	result = runProbe(tmp_path_factory.mktemp("sweep"), "sweep")
	assert not failedCoreSteps(result), "core.main()'s imports fail; see test_coreMainImportsInOrder"
	assert "results" in result, result
	return result


def test_coreMainImportsInOrder(tmp_path: Path):
	"""Every import core.main() performs succeeds, in core.main()'s order."""
	result = runProbe(tmp_path, "core")
	assert len(result["core"]) > 30, "found too few imports in core.main(); has core.py changed shape?"
	failures = failedCoreSteps(result)
	assert not failures, "\n\n".join(
		f"{step['step']} (core.py:{step['line']})\n{describe(step)}" for step in failures
	)


def test_sweepMatchesAllowedFailures(sweep: dict):
	"""Every module under source/, imported after core.main()'s imports, fails only if it is listed."""
	allowed = readAllowedFailures()
	failed = {module: r for module, r in sweep["results"].items() if r["status"] == "fail"}
	imported = {module for module, r in sweep["results"].items() if r["status"] == "ok"}
	unexpected = {module: r for module, r in failed.items() if module not in allowed.group}
	stale = sorted(module for module in allowed.group if module in imported)
	missing = sorted(module for module in allowed.group if module not in sweep["results"])
	report = []
	if unexpected:
		report.append(
			"modules that fail to import and are not in importSurfaceAllowedFailures.txt:\n"
			+ "\n".join(f"{module}: {describe(r)}" for module, r in sorted(unexpected.items())),
		)
	if stale:
		report.append("listed as allowed to fail, but now import; remove them:\n" + "\n".join(stale))
	if missing:
		report.append("listed as allowed to fail, but no such module exists:\n" + "\n".join(missing))
	if sweep["windowsModulesLoaded"]:
		report.append(
			f"importing these put winreg, msvcrt or _winapi in sys.modules: {sweep['windowsModulesLoaded']}",
		)
	assert not report, "\n\n".join(report)
	print(f"{len(imported)} modules import, {len(failed)} are allowed to fail")


def test_keptCodeReachesAllowedFailuresOnlyWhereListed(sweep: dict):
	"""A module that imports can still import a failing one later, inside a function. Each such
	caller is listed under the failing module's group, saying whether that is safe."""
	allowed = readAllowedFailures()
	unlisted = []
	reached: set[tuple[int, str]] = set()
	for module, r in sorted(sweep["results"].items()):
		if r["status"] != "ok" or not r.get("file"):
			continue
		for target in sorted(importedModules(Path(r["file"]), module)):
			index = allowed.group.get(target)
			if index is None:
				continue
			reached.add((index, module))
			if (index, module) not in allowed.callers:
				unlisted.append(f"{module} imports {target}")
	stale = sorted(
		f"{caller}, under {allowed.firstModule[index]}"
		for index, caller in allowed.callers
		if (index, caller) not in reached
	)
	report = []
	if unlisted:
		report.append(
			"modules that import cleanly but import a module allowed to fail, with no entry saying whether "
			"that is safe:\n" + "\n".join(unlisted),
		)
	if stale:
		report.append("listed as reaching a module allowed to fail, but no longer do:\n" + "\n".join(stale))
	assert not report, "\n\n".join(report)


def test_keptCodeImportsWindowsOnlyModulesOnlyUnderAGuard(sweep: dict):
	"""A Windows-only standard-library module imported where Linux can reach it fails there with
	ModuleNotFoundError, which NVDA does not read as a feature being absent. Kept code imports one
	only under a Windows guard, or takes its name from a linuxPlatform module."""
	reached = []
	for module, r in sorted(sweep["results"].items()):
		if r["status"] != "ok" or not r.get("file"):
			continue
		if found := sorted(importedModules(Path(r["file"]), module) & WINDOWS_ONLY_STDLIB):
			reached.append(f"{module} imports {', '.join(found)}")
	assert not reached, "\n".join(reached)


@pytest.mark.parametrize("module", ["winreg", "msvcrt", "_winapi"])
def test_windowsStdlibModulesAbsent(tmp_path: Path, module: str):
	"""The standard library changes behaviour when these import, so they must never exist."""
	found = runProbe(tmp_path, "hazard", "windowsModulesAbsent")["hazard"]["found"][module]
	assert found == {"inSysModules": False, "findable": False}


def test_mimetypesKnowsHtml(tmp_path: Path):
	"""mimetypes reads the Windows registry when winreg imports; with none, it uses its own table."""
	assert runProbe(tmp_path, "hazard", "mimetypes")["hazard"]["guess"] == "text/html"


def test_subprocessRuns(tmp_path: Path):
	"""subprocess takes its Windows code path when msvcrt imports."""
	hazard = runProbe(tmp_path, "hazard", "subprocess")["hazard"]
	assert hazard == {"returncode": 0, "stdout": "subprocess ran"}


def test_louisLoadedThroughCdll(tmp_path: Path):
	"""liblouis's binding loads through ctypes.cdll and CFUNCTYPE on Linux."""
	hazard = runProbe(tmp_path, "hazard", "louisLoader")["hazard"]
	assert hazard["loaderIsCdll"]
	assert hazard["functypeIsCfunctype"]
	assert hazard["libraryType"] == "CDLL"
	assert hazard["version"]


def test_installWithoutLouisFails(tmp_path: Path):
	"""Without liblouis nothing can start, so install() says so and installs nothing."""
	result = runProbe(tmp_path, "noLouis")
	assert result["raised"] == "RuntimeError"
	assert "liblouis" in result["message"]
	assert not result["windowsErrorAdded"]


def test_uiaGuardsTakeTheLinuxBranch(tmp_path: Path):
	"""Paragraph navigation and browse mode's style extraction run cleanly on Linux."""
	hazard = runProbe(tmp_path, "hazard", "uiaGuards")["hazard"]
	assert hazard["paragraphs"] == {
		"moveToSingleLineBreakParagraph": {"raised": None, "returned": "(False, True)", "caret": 6},
		"moveToMultiLineBreakParagraph": {"raised": None, "returned": "(False, True)", "caret": 14},
	}
	assert hazard["linkStyle"] == [{"color": "blue"}]


def test_hotPathsAnswerWithoutError(tmp_path: Path):
	"""The lock-screen check runs on every focus and navigator change, and accessibility.pumpAll
	on every core pump cycle; neither may raise or log an error, which runProbe's clean check sees."""
	hazard = runProbe(tmp_path, "hazard", "lockScreen")["hazard"]
	assert hazard["objectBelowLockScreen"] == {"raised": None, "returned": "False"}
	assert hazard["accessibility.pumpAll"] == {"raised": None, "returned": "None"}


def test_windowsErrorIsDistinct(tmp_path: Path):
	"""An alias of OSError would send every Linux OSError down `exc.winerror` paths."""
	hazard = runProbe(tmp_path, "hazard", "windowsError")["hazard"]
	assert hazard == {
		"osErrorIsWindowsError": False,
		"isOSErrorSubclass": True,
		"isOSError": False,
		"winerror": None,
		"givenWinerror": 5,
		"givenErrno": 2,
	}


def test_installTwiceIsHarmless(tmp_path: Path):
	hazard = runProbe(tmp_path, "hazard", "installTwice")["hazard"]
	assert hazard["before"] == hazard["after"]


def test_refusedInstallChangesNothing(tmp_path: Path):
	result = runProbe(tmp_path, "refuseWhen", "windowsErrorTaken")
	assert result["raised"] == ["RuntimeError", "RuntimeError"]
	assert not result["installed"]
	assert not result["windowsErrorIsLinux"]


def test_installRefusesOffLinux(tmp_path: Path):
	result = runProbe(tmp_path, "refuse")
	assert result["raised"] == "RuntimeError"
	assert not result["windowsErrorAdded"]
