"""Where a tool Jarvis wrote itself runs: its own process that can compute and nothing else. LOCKED CORE FILE.

Two walls. check() refuses code that could reach outside (only the listed modules, no names that lead elsewhere).
lock() then makes Python itself refuse files, programs and the network, whatever the code manages to call.
Run by forge.py as `python -I -S sandbox.py`, with {"code": ..., "args": {...}} on stdin.
"""

import ast
import builtins
import io
import json
import sys
import types

MODULES = ("base64", "bisect", "calendar", "collections", "csv", "datetime", "decimal", "difflib", "fractions",
           "functools", "hashlib", "heapq", "html", "io", "itertools", "json", "math", "random", "re",
           "statistics", "string", "textwrap", "unicodedata")
_DROP = {"io": None, "string": ("Formatter", "Template"), "functools": ("update_wrapper", "wraps")}  # io: see below
_NAMES = ("abs all any ascii bin bool bytearray bytes callable chr complex dict divmod enumerate filter float "
          "frozenset hash hex int isinstance issubclass iter len list map max min next oct ord pow print range repr "
          "reversed round set slice sorted str sum tuple zip True False None ArithmeticError AssertionError "
          "Exception IndexError KeyError LookupError OverflowError RuntimeError StopIteration TypeError ValueError "
          "ZeroDivisionError").split()
_FORBIDDEN = {"eval", "exec", "compile", "open", "input", "getattr", "setattr", "delattr", "globals", "locals",
              "vars", "dir", "type", "object", "super", "memoryview", "breakpoint", "exit", "quit", "help", "id"}
_ATTRS = ("gi_", "cr_", "ag_", "f_", "tb_", "co_")  # the insides of running code
_ATTR_NAMES = {"format", "format_map", "mro", "with_traceback"}  # these follow attribute names written as text


def check(code: str) -> str:
    """Why this code may not run, or ''."""
    if len(code) > 20000:
        return "it is too long (20,000 characters at most)"
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return f"it does not parse: {exc.msg} on line {exc.lineno}"
    for node in ast.walk(tree):
        if isinstance(node, (ast.ClassDef, ast.Global, ast.Nonlocal, ast.AsyncFunctionDef, ast.Await)):
            return "classes, global and async code are not allowed"
        if isinstance(node, ast.Import):
            bad = [a.name for a in node.names if a.name not in MODULES]
            if bad:
                return f"it may not import {bad[0]} (only: {', '.join(MODULES)})"
        if isinstance(node, ast.ImportFrom) and (node.module not in MODULES or node.level
                                                 or any(a.name.startswith("_") or a.name == "*" for a in node.names)):
            return f"it may not import from {node.module}"
        names = [node.id] if isinstance(node, ast.Name) else [node.attr] if isinstance(node, ast.Attribute) else \
            [node.name] if isinstance(node, ast.FunctionDef) else [node.arg] if isinstance(node, ast.arg) else \
            [a.asname for a in node.names if a.asname] if isinstance(node, (ast.Import, ast.ImportFrom)) else []
        for name in names:
            if name != "_" and (name.startswith("_") or name in _FORBIDDEN):
                return f"it may not use the name {name!r}"
        if isinstance(node, ast.Attribute) and (node.attr in _ATTR_NAMES or node.attr.startswith(_ATTRS)):
            return f"it may not use .{node.attr}" + (" (write an f-string instead)" if "format" in node.attr else "")
    if not any(isinstance(n, ast.FunctionDef) and n.name == "run" for n in tree.body):
        return "it needs a function run(args) that returns text"
    return ""


def _safe_modules() -> dict:
    """Each allowed module as a bare list of its own values: no submodules to walk through to the rest of Python."""
    out = {}
    for name in MODULES:
        real = __import__(name)
        drop = _DROP.get(name, ())
        keep = {"StringIO": io.StringIO, "BytesIO": io.BytesIO} if name == "io" else {
            k: v for k, v in vars(real).items()
            if not k.startswith("_") and k not in (drop or ()) and not isinstance(v, types.ModuleType)}
        out[name] = types.SimpleNamespace(**keep)
    return out


def _limit_memory(megabytes: int = 512) -> None:
    """A tool cannot fill the laptop's memory."""
    if sys.platform != "win32":
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (megabytes << 20, megabytes << 20))
        return
    import ctypes
    from ctypes import wintypes as w

    class Basic(ctypes.Structure):
        _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64), ("flags", w.DWORD), ("c", ctypes.c_size_t),
                    ("d", ctypes.c_size_t), ("e", w.DWORD), ("f", ctypes.c_size_t), ("g", w.DWORD), ("h", w.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6), ("process", ctypes.c_size_t),
                    ("job", ctypes.c_size_t), ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = w.HANDLE
    k.GetCurrentProcess.restype = w.HANDLE
    k.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
    k.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    info = Extended()
    info.basic.flags, info.process = 0x100, megabytes << 20  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
    job = k.CreateJobObjectW(None, None)
    if not (k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
            and k.AssignProcessToJobObject(job, k.GetCurrentProcess())):
        raise OSError("could not limit memory")


_BLOCKED = ("open", "os.", "subprocess", "socket", "ctypes", "winreg", "shutil", "tempfile", "glob", "urllib",
            "http", "ftplib", "smtplib", "msvcrt", "_winapi", "mmap", "sqlite3", "webbrowser", "signal", "gc.")


def lock() -> None:
    """From here on this process cannot touch files, start programs or use the network. It cannot be undone."""
    def hook(event, args):
        if event.startswith(_BLOCKED):
            raise PermissionError(f"not allowed inside a self-made tool: {event}")

    sys.addaudithook(hook)


def main() -> None:
    job = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    out = sys.stdout
    try:
        why = check(job["code"])
        if why:
            raise ValueError(why)
        import _strptime  # noqa: F401 - loaded on first use otherwise, which needs a file
        modules = _safe_modules()

        def load(name, globals=None, locals=None, fromlist=(), level=0):
            if level or name not in modules:
                raise ImportError(f"{name} is not allowed")
            return modules[name]

        safe = {n: getattr(builtins, n) for n in _NAMES if hasattr(builtins, n)}
        safe["__import__"] = load
        code = compile(job["code"], "<tool>", "exec")
        _limit_memory()
        lock()
        space = {"__builtins__": safe}
        sys.stdout = io.StringIO()  # anything the tool prints is kept apart from its answer
        exec(code, space)
        result = {"ok": str(space["run"](dict(job.get("args") or {})))[:8000]}
    except BaseException as exc:
        result = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
    out.write("\nRESULT " + json.dumps(result))
    out.flush()


if __name__ == "__main__":
    main()
