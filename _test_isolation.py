"""Imported first by every test file: point the user's real stores at temporary
copies, so tests never write the owner's routines, memory, audit log or consent."""
import atexit
import os
import shutil
import tempfile
from pathlib import Path

os.environ["JARVIS_MCP"] = "0"  # tests never reach the owner's accounts through outside servers
os.environ["CANVAS_TOKEN"] = ""
from jarvis import memory, recipes, safety, trace

_TMP = Path(tempfile.mkdtemp(prefix="jarvis-test-"))
for _mod, _attr in ((recipes, "PATH"), (memory, "DB"), (safety, "AUDIT_LOG"), (safety, "CONSENT_PATH")):
    _real = Path(getattr(_mod, _attr))
    if _real.exists():
        shutil.copy2(_real, _TMP / _real.name)
    setattr(_mod, _attr, _TMP / _real.name)
from jarvis import owner
owner.DIR = str(_TMP / "owner")  # the owner's own profile and skills stay out of tests
trace.DIR, trace.KEY = _TMP / "traces", ""
from jarvis import lessons
lessons.ON = False  # no reviewer calls from tests
from jarvis import workers
from jarvis import reminders
reminders.FILE = _TMP / "reminders.json"
from jarvis import goals, link
goals.FILE = _TMP / "goals.json"
link.FILE = _TMP / "cloud.json"  # tests never reach the owner's cloud
workers.DIR = _TMP / "workers"  # test requests are never kept or uploaded
from jarvis import config as _config
# shell scratch folder: inside the repo (temp folders live under AppData, which is private)
_config.WORK_DIR = _config.ROOT / "tmp" / "_test_work"
_config.SHARED_DIRS.append(_config.WORK_DIR)
atexit.register(shutil.rmtree, _TMP, True)
