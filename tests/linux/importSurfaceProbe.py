"""One import-surface check, run in a fresh interpreter; test_importSurface.py starts it.

usage: importSurfaceProbe.py RESULT_JSON core|sweep|hazard NAME|refuse|noLouis|refuseWhen CONDITION

It writes its findings to RESULT_JSON and exits 0 whatever they are; deciding pass or fail is the
test's job. The findings include what harness.Checks recorded in this process, so that the test can
hold the run to the harness's definition of a clean run.
"""

import ast
import builtins
import importlib
import importlib.util
import io
import json
import os
import shutil
import signal
import sys
import tempfile
import traceback
import types
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SOURCE = os.path.join(ROOT, "source")
#: Where prepare puts the configuration directory, removed at the end.
workDir: str | None = None
#: The standard library changes behaviour when any of these imports.
neverImportable = frozenset({"winreg", "msvcrt", "_winapi"})


def _loadHarness() -> types.ModuleType:
	# By its path, as this runs with -I and tests/linux stays off sys.path.
	spec = importlib.util.spec_from_file_location(
		"harness", os.path.join(os.path.dirname(os.path.abspath(__file__)), "harness.py")
	)
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	return module


harness = _loadHarness()
#: What harness.Checks records in this process, as it happens.
events: list[dict] = []


def _record(kind: str, **fields: object) -> None:
	events.append({"kind": kind, "pid": os.getpid(), **fields})


def writeViolations() -> list[str]:
	"""Each write under source/ or tests/unit this process tried, which harness.Checks refused."""
	return [f"{event['event']} {event['path']}" for event in events if event["kind"] == "write"]


def prepare() -> None:
	"""bootstrap.install() and the preconditions linda.py and core.main establish before imports."""
	global workDir
	workDir = tempfile.mkdtemp(prefix="nvda-probe-")
	harness.prepareChild("config", Path(workDir))


def coreMainImports() -> list[dict]:
	"""Every import statement in core.main(), in source order, with the exceptions core.main
	itself catches around it."""
	with open(os.path.join(SOURCE, "core.py"), encoding="utf-8") as f:
		tree = ast.parse(f.read())
	main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
	steps = []

	def visit(node: ast.AST, handled: tuple[str, ...]) -> None:
		for child in ast.iter_child_nodes(node):
			if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
				continue
			if isinstance(child, ast.Import):
				for alias in child.names:
					steps.append(
						{"line": child.lineno, "module": alias.name, "name": None, "handled": handled}
					)
			elif isinstance(child, ast.ImportFrom):
				for alias in child.names:
					steps.append(
						{
							"line": child.lineno,
							"module": child.module,
							"name": alias.name,
							"handled": handled,
						},
					)
			if isinstance(child, ast.Try):
				caught = []
				for handler in child.handlers:
					types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
					caught.extend(t.id for t in types if isinstance(t, ast.Name))
				for stmt in child.body:
					visit(ast.Module(body=[stmt], type_ignores=[]), handled + tuple(caught))
				for part in (child.handlers, child.orelse, child.finalbody):
					for stmt in part:
						visit(ast.Module(body=[stmt], type_ignores=[]), handled)
			else:
				visit(child, handled)

	visit(main, ())
	return steps


def _failure(e: BaseException) -> dict:
	frames = traceback.extract_tb(e.__traceback__)
	inSource = [f for f in frames if f.filename.startswith(SOURCE)]
	where = inSource[-1] if inSource else (frames[-1] if frames else None)
	return {
		"type": f"{type(e).__module__}.{type(e).__qualname__}",
		"message": str(e)[:500],
		"where": f"{os.path.relpath(where.filename, ROOT)}:{where.lineno}" if where else None,
		"traceback": "".join(traceback.format_exception(e))[-3000:],
	}


def _doImport(module: str, name: str | None) -> None:
	imported = __import__(module, fromlist=[name] if name else [])
	if name and not hasattr(imported, name):
		raise ImportError(f"cannot import name {name!r} from {module!r}")


def runCoreMainImports() -> list[dict]:
	results = []
	for step in [{"line": 0, "module": "core", "name": None, "handled": ()}, *coreMainImports()]:
		label = f"from {step['module']} import {step['name']}" if step["name"] else f"import {step['module']}"
		result = {"step": label, "line": step["line"]}
		try:
			_doImport(step["module"], step["name"])
			result["status"] = "ok"
		except Exception as e:  # noqa: BLE001
			# A catch-all handler would hide any failure, so only a named exception counts.
			handledBy = [
				n
				for n in step["handled"]
				if n not in ("Exception", "BaseException") and isinstance(e, getattr(builtins, n, ()))
			]
			if handledBy:
				result["status"] = "handled"
				result["handledBy"] = handledBy
				result["message"] = str(e)
			else:
				result["status"] = "fail"
				result.update(_failure(e))
		results.append(result)
	return results


def allSourceModules() -> list[str]:
	modules = []
	for dirPath, dirNames, fileNames in os.walk(SOURCE):
		dirNames[:] = sorted(d for d in dirNames if d != "__pycache__")
		rel = os.path.relpath(dirPath, SOURCE)
		parts = [] if rel == "." else rel.split(os.sep)
		for fileName in sorted(fileNames):
			if not fileName.endswith(".py"):
				continue
			stem = fileName[:-3]
			modules.append(".".join(parts if stem == "__init__" else [*parts, stem]))
	return sorted(m for m in modules if m)


def _isReferenceAppModule(module: str) -> bool:
	if not module.startswith("appModules."):
		return False
	from linuxPlatform import processes

	top = module.split(".")[1]
	return top not in (processes.portedAppModules | processes.waylandAppModules)


def _importInChild(module: str, timeout: int) -> dict:
	readFd, writeFd = os.pipe()
	pid = os.fork()
	if pid == 0:
		os.close(readFd)
		signal.alarm(timeout)
		sys.stdout = sys.stderr = io.StringIO()
		del events[:]
		try:
			imported = importlib.import_module(module)
			result = {"status": "ok", "file": getattr(imported, "__file__", None)}
		except BaseException as e:  # noqa: BLE001
			result = {"status": "fail", **_failure(e)}
		result["writeViolations"] = writeViolations()
		result["windowsModulesLoaded"] = sorted(neverImportable & set(sys.modules))
		with os.fdopen(writeFd, "w") as pipe:
			json.dump(result, pipe)
		os._exit(0)
	os.close(writeFd)
	with os.fdopen(readFd) as pipe:
		data = pipe.read()
	_, status = os.waitpid(pid, 0)
	if data:
		return json.loads(data)
	if os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGALRM:
		return {"status": "fail", "type": "timeout", "message": f"import took more than {timeout} s"}
	return {"status": "fail", "type": "crash", "message": f"child ended with wait status {status}"}


def runSweep() -> dict:
	import threading

	if threading.active_count() != 1:
		raise RuntimeError(f"cannot fork a clean child: {threading.active_count()} threads are running")
	results = {}
	windowsModulesLoaded = {}
	inChildren: list[str] = []
	for module in allSourceModules():
		if _isReferenceAppModule(module):
			results[module] = {
				"status": "notImported",
				"reason": "unported Windows appModule kept as reference for Wine accessibility",
			}
			continue
		result = results[module] = _importInChild(module, timeout=60)
		inChildren.extend(result.pop("writeViolations", ()))
		if loaded := result.pop("windowsModulesLoaded", None):
			windowsModulesLoaded[module] = loaded
	return {
		"results": results,
		"windowsModulesLoaded": windowsModulesLoaded,
		"writeViolationsInChildren": inChildren,
	}


def _outcome(call: object) -> dict:
	try:
		value = call()
	except BaseException as e:  # noqa: BLE001
		return {
			"raised": type(e).__name__,
			"isNotImplementedError": isinstance(e, NotImplementedError),
			"message": str(e),
		}
	return {"raised": None, "returned": repr(value)}


def runHazard(name: str) -> dict:
	import ctypes

	if name == "windowsModulesAbsent":
		found = {}
		for module in sorted(neverImportable):
			try:
				findable = importlib.util.find_spec(module) is not None
			except ModuleNotFoundError:
				findable = False
			found[module] = {"inSysModules": module in sys.modules, "findable": findable}
		return {"found": found}
	if name == "mimetypes":
		import mimetypes

		return {"guess": mimetypes.guess_type("x.html")[0]}
	if name == "subprocess":
		import subprocess

		done = subprocess.run(
			[sys.executable, "-I", "-c", "print('subprocess ran')"],
			capture_output=True,
			text=True,
			check=False,
		)
		return {"returncode": done.returncode, "stdout": done.stdout.strip()}
	if name == "louisLoader":
		import louis

		return {
			"loaderIsCdll": louis._loader is ctypes.cdll,
			"functypeIsCfunctype": louis._functype is ctypes.CFUNCTYPE,
			"libraryType": type(louis.liblouis).__name__,
			"version": louis.version(),
		}
	if name == "uiaGuards":
		import types

		import controlTypes
		import textInfos
		from browseMode import BrowseModeDocumentTreeInterceptor
		from documentNavigation import paragraphHelper
		from textInfos.offsets import OffsetsTextInfo

		class Document:
			text = "first\nsecond\n\nthird\n"
			caret = 0

		class DocumentText(OffsetsTextInfo):
			encoding = None

			def _getStoryText(self) -> str:
				return self.obj.text

			def _getStoryLength(self) -> int:
				return len(self.obj.text)

			def _getCaretOffset(self) -> int:
				return self.obj.caret

			def _setCaretOffset(self, offset: int) -> None:
				self.obj.caret = offset

		paragraphs = {}
		for move in ("moveToSingleLineBreakParagraph", "moveToMultiLineBreakParagraph"):
			document = Document()
			paragraphs[move] = {
				**_outcome(
					lambda move=move, document=document: getattr(paragraphHelper, move)(
						True,
						False,
						DocumentText(document, textInfos.POSITION_CARET),
					),
				),
				"caret": document.caret,
			}
		fields = [
			textInfos.FieldCommand("controlStart", textInfos.ControlField(role=controlTypes.Role.LINK)),
			textInfos.FieldCommand("formatChange", textInfos.FormatField(color="blue")),
			"a link",
			textInfos.FieldCommand("controlEnd", None),
		]
		info = types.SimpleNamespace(getTextWithFields=lambda formatConfig: fields)
		document = types.SimpleNamespace(STYLE_ATTRIBUTES=BrowseModeDocumentTreeInterceptor.STYLE_ATTRIBUTES)
		styles = BrowseModeDocumentTreeInterceptor._extractStyles(document, info)
		return {
			"paragraphs": paragraphs,
			"linkStyle": [dict(f.field) for f in styles if isinstance(f, textInfos.FieldCommand)],
		}
	if name == "windowsError":
		error = WindowsError(2, "x", None, 5)  # noqa: UP024
		return {
			"osErrorIsWindowsError": isinstance(OSError(), WindowsError),
			"isOSErrorSubclass": issubclass(WindowsError, OSError),
			"isOSError": WindowsError is OSError,
			"winerror": WindowsError(2, "x").winerror,  # noqa: UP024
			"givenWinerror": error.winerror,
			"givenErrno": error.errno,
		}
	if name == "lockScreen":
		# Both run on hot paths: the first for every focus and navigator change, the second on every
		# core pump cycle. A raise from either becomes an ERROR record in the log each time, which the
		# harness's checks record.
		from linuxPlatform import accessibility
		from utils.security import objectBelowLockScreenAndWindowsIsLocked

		return {
			"objectBelowLockScreen": _outcome(lambda: objectBelowLockScreenAndWindowsIsLocked(object())),
			"accessibility.pumpAll": _outcome(accessibility.pumpAll),
		}
	if name == "installTwice":
		from linuxPlatform import bootstrap

		before = {"WindowsError": id(builtins.WindowsError)}
		bootstrap.install()
		bootstrap._installed = False
		bootstrap.install()
		after = {"WindowsError": id(builtins.WindowsError)}
		return {"before": before, "after": after}
	raise ValueError(f"unknown hazard {name}")


def _installState() -> dict:
	return {
		"windowsErrorAdded": hasattr(builtins, "WindowsError"),
	}


def runRefuse() -> dict:
	sys.path.insert(0, SOURCE)
	from linuxPlatform import bootstrap

	sys.platform = "win32"
	try:
		bootstrap.install()
	except RuntimeError as e:
		return {"raised": "RuntimeError", "message": str(e), **_installState()}
	return {"raised": None}


def runRefuseWhen(condition: str) -> dict:
	"""install() refused by a precondition, and called twice, since a caller that catches the
	refusal may well try again."""
	sys.path.insert(0, SOURCE)
	from linuxPlatform import bootstrap

	if condition == "windowsErrorTaken":
		builtins.WindowsError = OSError
	else:
		raise ValueError(f"unknown condition {condition}")
	raised = []
	for _ in range(2):
		try:
			bootstrap.install()
		except Exception as e:  # noqa: BLE001
			raised.append(type(e).__name__)
		else:
			raised.append(None)
	return {
		"raised": raised,
		"installed": bootstrap._installed,
		"windowsErrorIsLinux": getattr(builtins, "WindowsError", None) is bootstrap.WindowsError,
	}


def runNoLouis() -> dict:
	sys.path.insert(0, SOURCE)
	sys.modules["louis"] = None
	from linuxPlatform import bootstrap

	try:
		bootstrap.install()
	except RuntimeError as e:
		return {"raised": "RuntimeError", "message": str(e), **_installState()}
	return {"raised": None}


def main() -> None:
	resultPath, mode = sys.argv[1], sys.argv[2]
	result: dict = {"mode": mode}
	checks = harness.Checks(_record)
	try:
		if mode == "refuse":
			result.update(runRefuse())
		elif mode == "noLouis":
			result.update(runNoLouis())
		elif mode == "refuseWhen":
			result.update(runRefuseWhen(sys.argv[3]))
		else:
			prepare()
			result["core"] = runCoreMainImports()
			if mode == "sweep":
				result.update(runSweep())
			elif mode == "hazard":
				result["hazard"] = runHazard(sys.argv[3])
	except BaseException as e:  # noqa: BLE001
		result["error"] = _failure(e)
	checks.finish()
	result["writeViolations"] = writeViolations() + result.pop("writeViolationsInChildren", [])
	result["events"] = events
	with open(resultPath, "w", encoding="utf-8") as f:
		json.dump(result, f, indent=1, default=repr)
	if workDir:
		shutil.rmtree(workDir, ignore_errors=True)
	sys.stdout.flush()
	sys.stderr.flush()
	# Skips interpreter teardown, where NVDA's atexit handlers would run against a half-built core.
	os._exit(0)


if __name__ == "__main__":
	main()
