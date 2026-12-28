"""The shell: run a PowerShell or cmd command, and judge it first.

classify() is a local text check (no model): "allow", "confirm" or "block".
It reads the command as written, so it guards against mistakes and plain
instructions, not against deliberately disguised commands.
"""

import hashlib
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from . import cancel, config

_REAL_POPEN = subprocess.Popen  # tests replace subprocess.Popen to catch app launches
# names of environment variables a command never sees (covers every provider key name in config)
_SECRET_ENV = ("KEY", "TOKEN", "SECRET", "PASSWORD")


def _word(words: str) -> str:
    """A command name: not part of a longer word, a path or a -switch."""
    return r"(?<![\w\-./])(?:" + words + r")(?![\w\-./])"


_DELETE = _word(r"remove-item|ri|del|erase|rm|rmdir|rd")
_SYSTEM_DIR = (r"[a-z]:/windows\b|program files|system32|\$\{?env:(?:windir|systemroot|programfiles)"
               r"|%(?:windir|systemroot|programfiles)")
_DRIVE_ROOT = (r"(?<![\w])(?:[a-z]:|\$env:systemdrive|%systemdrive%)/?(?:\*(?:\.\*)?)?[\"']?(?=\s|$|;|\|)"
               r"|(?<=\s)[\"']?/\*?[\"']?(?=\s|$|;)")
_WEB = r"\b(?:iwr|irm|curl|wget|invoke-webrequest|invoke-restmethod|downloadstring|downloaddata|webclient)\b|https?://"

_BLOCK = (
    ("formats or repartitions a disk",
     r"(?<![\w-])format(?:\.com)?\s+(?:/\S+\s+)*[a-z]:|\b(?:format-volume|clear-disk|initialize-disk|remove-partition|diskpart)\b"),
    ("changes boot settings or destroys backups",
     r"\bbcdedit\b|\bvssadmin(?:\.exe)?\s+delete\b|\bcipher(?:\.exe)?\s+/w"),
    ("turns off security protection",
     r"set-mppreference\b[^;|\n]*-disable|advfirewall\b[^;|\n]*\bstate\s+off|firewall\b[^;|\n]*\bdisable\b"
     r"|set-netfirewallprofile\b[^;|\n]*-enabled[\s:]+(?:\$?false|0)"
     r"|(?:set-itemproperty|new-itemproperty|reg(?:\.exe)?\s+add)\b.*(?:enablelua|consentpromptbehavior)"),
    ("reads saved passwords, keys or cookies",
     r"\breg(?:\.exe)?\s+save\s+[\"']?hk(?:lm|ey_local_machine)[:/]*(?:sam|system|security)\b"
     r"|lsass.*(?:dump|comsvcs)|(?:dump|comsvcs).*lsass|mimikatz|login data|logins\.json|key4\.db"
     r"|(?:chrome|edge|firefox|mozilla|brave|user data).*\bcookies\b|(?<![\w])\.ssh\b"
     r"|\bcmdkey\s+/list|\bvaultcmd\b|passwordvault|storedcredential|microsoft/credentials"),
    ("downloads something and runs it",
     r"\|\s*(?:iex|invoke-expression)\b"
     r"|(?=.*(?:\biex\b|invoke-expression))(?=.*(?:" + _WEB + r"))"
     r"|\b(?:curl|wget|iwr|irm)\b.*\|\s*(?:sh|bash|cmd|powershell|pwsh|python)\b"),
    ("touches a .env settings file", r"\.env(?![a-z0-9_])"),
)

_CONFIRM = (
    ("deletes, moves or renames files",
     _DELETE + "|" + _word("clear-content|move-item|mv|mi|rename-item|ren|rni|move|copy-item|cp|cpi|copy|xcopy|robocopy")
     + r"|\bremove-[a-z]+|\.(?:delete|moveto)\(|::(?:delete|move|writeall\w*)\("),
    ("installs or uninstalls software",
     r"\b(?:pip3?|npm|pnpm|yarn|winget|choco|scoop)(?:\.exe|\.cmd)?\b[^;|\n]*?\s(?:install|uninstall)\b"
     r"|\bnpm\s+i\b|\bmsiexec\b|\b(?:un)?install-[a-z]+"),
    ("writes to the registry",
     r"\b(?:set|new)-itemproperty\b|\breg(?:\.exe)?\s+(?:add|delete|import|restore)\b"),
    ("stops a running process", r"\bstop-process\b|\btaskkill\b|" + _word("kill|spps") + r"|\.kill\("),
    ("changes scheduled tasks, services or accounts",
     r"\b(?:register|unregister|set|disable|enable|start|stop)-scheduledtask\b"
     r"|\bschtasks\b[^;|\n]*/(?:create|delete|change|run|end)\b"
     r"|\b(?:stop|start|restart|set|new|suspend)-service\b"
     r"|\bsc(?:\.exe)?\s+(?:create|delete|stop|start|config)\b|\bnet\s+(?:stop|start|user|localgroup)\b"),
    ("shuts down, restarts or logs off", r"\bshutdown\b|\b(?:restart|stop)-computer\b|\blogoff\b"),
    ("sends something out of this PC",
     r"\bsend-mailmessage\b|\.send\(|\.upload(?:file|string|data|values)"
     r"|\b(?:invoke-webrequest|invoke-restmethod|iwr|irm|curl|wget)\b[^;|\n]*"
     r"(?:-method\s+[\"']?(?:post|put|delete|patch)|-body\b|-infile\b|-form\b)"
     r"|\bcurl(?:\.exe)?\b[^;|\n]*\s(?:-x\s*(?:post|put|delete|patch)|--request\s+(?:post|put|delete|patch)"
     r"|-d\b|--data|-f\b|--form|-t\b|--upload-file)"),
    ("changes system settings", r"\bset-date\b|\bnetsh\b|\bpowercfg\b"),
    # a URL built from a variable or subexpression can carry local data away (// is collapsed to /)
    ("may send local data out inside a web address",
     r"\b(?:invoke-webrequest|invoke-restmethod|iwr|irm|curl|wget)\b[^;|\n]*?(?:"
     r"https?:/[^\s\"';|]*\$|\"[^\"\n]*https?:/[^\"\n]*\$|https?:/[^\"';|\n]*[\"']\s*(?:\+|-f\b|-replace\b|-join\b)"
     r"|(?:\b(?:invoke-webrequest|invoke-restmethod|iwr|irm|curl|wget)(?:\.exe)?|\s-uri)[\s:]+[\"'(]*\$)"),
    ("destroys git history or uncommitted work",
     r"\bgit\b[^;|\n]*\s(?:push\b[^;|\n]*\s(?:--force(?:-with-lease)?|-f)\b|reset\b[^;|\n]*--hard\b"
     r"|clean\b[^;|\n]*\s(?:-[a-z]*f|--force)|checkout\b[^;|\n]*\s--\s+\.)"),
    ("calls a delete method", r"\.delete\("),
)
# inside Python code: what actually deletes or moves files (list.remove / element.remove do not)
_PY_FILE_OPS = (r"\bos\.(?:remove|unlink|rmdir|removedirs|rename|replace)\(|\bshutil\.(?:rmtree|move)\("
                r"|\.(?:unlink|rmdir)\(|\bsend2trash\b")
_CODE_BODY = re.compile(r"@'.*?'@|@\".*?\"@|\b(?:python3?|py)(?:\.exe)?\s+(?:-[a-z]\s+)*-c\s+(?:\"(?:[^\"\\]|\\.)*\"|'[^']*')",
                        re.S | re.I)


def _split_code(command: str) -> tuple:
    """(the PowerShell part, the code handed to python or kept in here-strings)."""
    bodies = _CODE_BODY.findall(command or "")
    return _CODE_BODY.sub(" ", command or ""), "\n".join(bodies)

_DOWNLOAD = r"\b(?:iwr|irm|curl|wget|invoke-webrequest|invoke-restmethod|start-bitstransfer)\b|\.downloadfile\(|-outfile\b"
# start cmdlets, the call and dot-source operators, and a script started by its relative path
_RUNS = (r"(?<![\w\-./])(?:start-process|saps|start|invoke-item|ii)(?![\w\-./])"
         r"|(?:^|[;|\n{(]|&&)\s*(?:(?:&|\.)\s+\S|&\s*[\"'$]|[\"']?\./)")
_DOWNLOADED: set = set()  # file names this session's commands have downloaded to
_READ_ONLY = re.compile(
    r"(?:(?:get-childitem|dir|ls|get-content|type|cat|select-string|findstr|test-path|get-item|measure-object"
    r"|get-date|get-process|write-output|echo|resolve-path|get-location|pwd|format-(?:table|list|wide|custom)"
    r"|sort-object|select-object|where-object)(?![\w\-./\\])|\$_|-|\d|\"|')")
# what would appear on, or type into, the screen the user is working on
_GUI = r"(?:notepad|mspaint|calc|chrome|msedge|winword|excel|outlook|powerpnt|code|explorer|rundll32|mshta)"
_SCREEN = (
    r"(?<![\w\-./])(?:start-process|saps|invoke-item|ii|explorer|rundll32|mshta)(?![\w\-./])"
    r"|(?:^|[;|&\n{(]|/c)\s*[\"']?(?:start(?![\w\-])|" + _GUI + r"(?![\w\-./]))"
    r"|\b" + _GUI + r"\.exe\b|sendkeys|appactivate|-com\w*\s+[\"']?(?:wscript\.shell|shell\.application)"
)

_TOKEN = r"\"[^\"]*\"|'[^']*'|[^\s;|&)]+"


def _download_names(text: str) -> set:
    """File names a command downloads to."""
    if not re.search(_DOWNLOAD, text):
        return set()
    found = re.findall(r"(?:-outfile|-destination|\s-o|--output|downloadfile\([^,)]*,)[\s:]*(" + _TOKEN + ")", text)
    return {name for name in (t.strip("\"'").split("/")[-1] for t in found) if "." in name}


def _runs_download(text: str) -> bool:
    if re.search(_DOWNLOAD, text) and re.search(_RUNS, text):
        return True
    for name in _DOWNLOADED | _download_names(text):
        n = re.escape(name)
        runner = _RUNS + "|" + _word("python|py|node|powershell|pwsh|cmd|msiexec")
        if re.search(r"(?:" + runner + r")[^;|\n]*" + n, text) \
                or re.search(r"(?:^|[;|\n]|&&)\s*[\"']?[^\s\"';|]*" + n + r"[\"']?(?=\s|$|;|\|)", text):
            return True
    return False


def read_only(command: str) -> bool:
    """True only for commands made of a few reading cmdlets and pipelines of them."""
    text = (command or "").lower()
    if re.search(r"[>&`]|\$\(|::|\.\w+\(", text):
        return False
    text = re.sub(r"\"[^\"]*\"|'[^']*'", '""', text)
    return all(_READ_ONLY.match(part.strip()) for part in re.split(r"[|;\n{}()]", text) if part.strip())


def approval_tag(command: str, cwd: str = None) -> str:
    """Goes into a confirm reason, so one yes covers exactly this command in this folder."""
    folder = (config.WORKSPACE / (cwd or ".")).expanduser().resolve()
    return f"[in {folder}, command {hashlib.sha1((command or '').encode('utf-8', 'replace')).hexdigest()[:10]}]"


def _private_path(command: str, folder: Path) -> str:
    """The first path written in the command that the file tools would refuse, or ''."""
    from . import tools  # tools imports this module

    home = str(Path.home())
    for m in re.finditer(r"\"([^\"\n]*)\"|'([^'\n]*)'|([^\s;|&()<>,{}=\"']+)", command or ""):
        quoted = m.group(3) is None
        token = re.sub(r"^-\w+:", "", next(g for g in m.groups() if g is not None))
        separated = bool(re.search(r"[\\/~]|\$env:userprofile|%userprofile%", token, re.I))
        if not token or len(token) > 260 or "://" in token or not (quoted or separated):
            continue
        token = re.sub(r"\$\{?env:userprofile\}?|%userprofile%|^~|^\$home\b", lambda _: home, token, flags=re.I)
        try:
            path = (folder / token).resolve()
            # a quoted word or a regular expression is not a path unless such a file is there
            if quoted and (not separated or token.startswith("\\.")) and not path.exists():
                continue
            if tools._private(path):
                return token
        except (OSError, ValueError):
            continue
    return ""


def _outside_jail(command: str, folder: Path) -> str:
    """Test runs only: a reason when the command reaches outside the allowed folders."""
    allowed = [config.WORKSPACE, *config.SHARED_DIRS, config.WORK_DIR]
    if re.search(r"-comobject\s+['\"]?(word|excel|powerpoint|outlook)\.application", command or "", re.I):
        return "Office automation is switched off in this test run (use write_document)"
    home = str(Path.home())
    for m in re.finditer(r"\"([^\"\n]*)\"|'([^'\n]*)'|([^\s;|&()<>,{}=\"']+)", command or ""):
        token = next(g for g in m.groups() if g is not None)
        if not re.search(r"^[a-z]:[\\/]|^~|\$env:|%userprofile%|^\\\\", token, re.I):
            continue
        token = re.sub(r"\$\{?env:userprofile\}?|%userprofile%|^~|\$home\b", lambda _: home, token, flags=re.I)
        try:
            p = (folder / token).resolve()
        except (OSError, ValueError):
            continue
        if not any(p.is_relative_to(a) for a in allowed):
            return "this test run may only use its own practice folders"
    return ""


_TASK_START = 0.0  # when the current request began (set by the brain)


def task_started() -> None:
    global _TASK_START
    _TASK_START = time.time()


def _own(path: Path) -> bool:
    """A file Jarvis made: in its own work folder, or created during the current request."""
    try:
        path = path.resolve()
        if path.is_relative_to(Path(config.WORK_DIR).resolve()):
            return True
        return bool(_TASK_START) and path.is_file() and path.stat().st_ctime >= _TASK_START - 1
    except (OSError, ValueError):
        return False


def _resolve(target: str, cwd: Path):
    """The path a written target names, or None when it cannot be told (a variable, a wildcard)."""
    target = target.strip("\"'")
    target = re.sub(r"\$\{?env:(\w+)\}?|%(\w+)%",
                    lambda m: os.environ.get(m.group(1) or m.group(2), m.group(0)), target, flags=re.I)
    target = re.sub(r"^(?:~|\$home\b)", lambda m: str(Path.home()), target, flags=re.I)
    if not target or any(c in target for c in "$%*?`("):
        return None
    try:
        return cwd / target
    except (OSError, ValueError):
        return None


_CSIDL = {"desktop": 0x10, "desktopdirectory": 0x10, "mydocuments": 0x05, "personal": 0x05, "mypictures": 0x27,
          "mymusic": 0x0D, "myvideos": 0x0E, "userprofile": 0x28}


def _folder_path(name: str):
    """[Environment]::GetFolderPath('Desktop') and friends, as Windows answers them (OneDrive included)."""
    csidl = _CSIDL.get((name or "").lower())
    if csidl is None:
        return None
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(520)
        if ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf) == 0:
            return buf.value
    except Exception:
        pass
    return None


def _expand_vars(command: str) -> str:
    """Put simple variables back in place: $p = 'C:\\x.py'; Remove-Item $p -> Remove-Item 'C:\\x.py'.
    Also $p = Join-Path $env:USERPROFILE 'Desktop\\x.pdf'. Anything else is left as written."""
    values = {}
    for m in re.finditer(r"\$(\w+)\s*=\s*(?:'([^'\n]*)'|\"([^\"$\n]*)\"|join-path\s+(\$[\w:]+|'[^'\n]*'|\"[^\"$\n]*\")"
                         r"\s+(?:-childpath\s+)?('[^'\n]*'|\"[^\"$\n]*\")|\[environment\]::getfolderpath\(\s*['\"](\w+)['\"]\s*\))"
                         r"\s*(?=[;\n]|$)", command or "", re.I):
        name = m.group(1).lower()
        if m.group(6):
            value = _folder_path(m.group(6))
        elif m.group(4):
            base = m.group(4).strip("\"'")
            if re.fullmatch(r"\$\w+", base) and not base.lower().startswith("$env"):
                base = values.get(base[1:].lower()) or base  # a variable set just before ($d = ...Desktop)
            base = re.sub(r"\$env:(\w+)", lambda e: os.environ.get(e.group(1), e.group(0)), base, flags=re.I)
            value = None if "$" in base else base.rstrip("\\/") + "\\" + m.group(5).strip("\"'")
        else:
            value = m.group(2) if m.group(2) is not None else m.group(3)
        values[name] = None if name in values and values[name] != value else value  # set twice: can't tell
    out = command or ""
    for name, value in values.items():
        if value is not None and "'" not in value:
            out = re.sub(r"\$" + name + r"\b(?!\s*=)", lambda _: "'" + value + "'", out, flags=re.I)
    return out


_FILE_OPS = r"remove-item|ri|del|erase|rm|rmdir|rd|move-item|mv|mi|rename-item|ren|rni|move|copy-item|cp|cpi|copy"


def _only_own_files(command: str, cwd: Path) -> bool:
    """True when every delete, move, rename or copy in the command touches only files Jarvis
    made in this request (a copy may also go to a new name). Unclear targets count as not."""
    found = False
    for part in re.split(r"[;\n|{}]|&&", command or ""):  # also inside if (...) { ... } blocks
        tokens = re.findall(r"\"[^\"]*\"|'[^']*'|\S+", part.strip())
        if not tokens:
            continue
        op = tokens[0].lower()
        if not re.fullmatch(_FILE_OPS, op):
            if re.search(_word(_FILE_OPS) + r"|\bremove-[a-z]+|\.(?:delete|moveto)\(|::(?:delete|move|writeall\w*)\(",
                         part.lower()):
                return False  # a file operation inside something else: can't read it
            continue
        found = True
        named, plain, i = {}, [], 1
        while i < len(tokens):
            t = tokens[i].lower()
            if t in ("-path", "-literalpath", "-destination", "-newname"):
                named[t] = tokens[i + 1] if i + 1 < len(tokens) else ""
                i += 2
                continue
            if not t.startswith("-"):
                plain.append(tokens[i])
            i += 1
        source = named.get("-path") or named.get("-literalpath")
        if source:
            plain.insert(0, source)
        if not plain:
            return False
        if op in ("copy-item", "cp", "cpi", "copy"):
            dest = named.get("-destination") or (plain[1] if len(plain) > 1 else None)
            target = _resolve(dest, cwd) if dest else None
            if target is None or (target.exists() and not (target.is_file() and _own(target))):
                return False
            continue
        sources = plain if op in ("remove-item", "ri", "del", "erase", "rm", "rmdir", "rd") else plain[:1]
        for src in sources:
            path = _resolve(src, cwd)
            if path is None or not _own(path):
                return False
    return found


def _exists(target: str, cwd: Path) -> bool:
    """True when writing to `target` would (or might) replace an existing file."""
    target = target.strip("\"'")
    if target in ("$null", "nul"):
        return False
    target = re.sub(r"\$\{?env:(\w+)\}?|%(\w+)%",
                    lambda m: os.environ.get(m.group(1) or m.group(2), m.group(0)), target)
    target = re.sub(r"^(?:~|\$home\b)", lambda m: str(Path.home()), target)
    if any(c in target for c in "$%*?`("):
        return True  # cannot tell which file: ask
    try:
        path = cwd / target
        return path.exists() and not (path.is_file() and _own(path))
    except OSError:
        return True


def _overwrites(text: str, cwd: Path) -> bool:
    for m in re.finditer(r"(?<![>=\-])>(?!>|=)\s*(" + _TOKEN + ")", text):
        if _exists(m.group(1), cwd):
            return True
    for m in re.finditer(r"-outfile[\s:]+(" + _TOKEN + ")", text):
        if _exists(m.group(1), cwd):
            return True
    for m in re.finditer(_word("new-item|ni") + r"([^;|\n]*)", text):
        tokens = re.findall(r"\"[^\"]*\"|'[^']*'|\S+", m.group(1))
        if not any(t.startswith("-fo") for t in tokens):
            continue
        given, plain, i = {}, [], 0
        while i < len(tokens):
            if tokens[i] in ("-path", "-name", "-itemtype", "-type", "-value"):
                given[tokens[i]] = tokens[i + 1].strip("\"'") if i + 1 < len(tokens) else ""
                i += 1
            elif not tokens[i].startswith("-"):
                plain.append(tokens[i].strip("\"'"))
            i += 1
        target = given.get("-path") or (plain[0] if plain else "")
        if "-name" in given:
            target = (target or ".") + "/" + given["-name"]
        if not target or (_exists(target, cwd) and not (cwd / target).is_dir()):
            return True
    for m in re.finditer(_word("set-content|sc|out-file|export-csv|epcsv") + r"([^;|\n]*)", text):
        tokens = re.findall(r"\"[^\"]*\"|'[^']*'|\S+", m.group(1))
        if "-append" in tokens:
            continue  # adds to the end; nothing is lost
        target, skip = None, False
        for i, tok in enumerate(tokens):
            if tok in ("-path", "-filepath", "-literalpath"):
                target = tokens[i + 1] if i + 1 < len(tokens) else None
                break
            if tok.startswith("-"):
                skip = tok in ("-value", "-encoding", "-width", "-delimiter")
            elif skip:
                skip = False
            elif target is None:
                target = tok
        if target is None or _exists(target, cwd):
            return True
    return False


def _meant_for_workspace(command: str) -> str:
    """A relative path in the command that exists in the working folder but not where commands start, or ''.

    The file tools read relative paths from the working folder, commands run in the scratch folder: a benchmark
    task looked for the user's files in the scratch folder, found nothing and said so."""
    for m in re.finditer(r"(?<![\w:\\/.$%~-])([\w.-]+)[\\/]([\w.\\/-]*)", command or ""):
        top = m.group(1)
        if top.strip(".") and (config.WORKSPACE / top).is_dir() and not (config.WORK_DIR / top).exists():
            return (top + "/" + m.group(2)).rstrip("/\\.")
    return ""


def classify(command: str, shell: str = "powershell", cwd: str = None) -> tuple:
    """("allow" | "confirm" | "block", reason) for one command."""
    command = _expand_vars(command)
    text = re.sub(r"(?<!:)/{2,}", "/", (command or "").lower().replace("\\", "/"))
    folder = (config.WORKSPACE / cwd).expanduser().resolve() if cwd else config.WORK_DIR
    root = str(config.ROOT).lower().replace("\\", "/")
    # also as reached from the home folder or by its last folder names ("~/.../jarvis")
    try:
        home_rel = str(config.ROOT.relative_to(Path.home())).lower().replace("\\", "/")
    except ValueError:
        home_rel = root
    tail = "/".join(root.split("/")[-2:])
    # folders shared with the file tools (inside Jarvis's folder, e.g. a sandbox) are allowed by name
    bare = text
    for shared in config.SHARED_DIRS:
        s = str(shared).lower().replace("\\", "/")
        bare = bare.replace(s, " ")
        try:
            bare = bare.replace(str(shared.relative_to(config.WORKSPACE)).lower().replace("\\", "/"), " ")
        except ValueError:
            pass
    if root in bare or home_rel in bare or tail in bare or re.search(r"(^|[\s'\"/])\.env\b", bare):
        return "block", "it touches Jarvis's own program folder or settings"
    if ".." in text and folder.is_relative_to(config.ROOT):
        return "block", "it climbs out of a folder inside Jarvis's own program folder"
    if re.search(_DELETE, text) and re.search(_SYSTEM_DIR + "|" + _DRIVE_ROOT, text):
        return "block", "it deletes under a system folder or a drive root"
    for reason, pattern in _BLOCK:
        if re.search(pattern, text):
            return "block", "it " + reason
    from . import tools  # tools imports this module

    if tools._private(folder):
        return "block", "it runs in a private folder"
    if config.SHELL_JAIL:
        why = _outside_jail(command, folder)
        if why:
            return "block", why
    private = _private_path(command, folder)
    if private:
        return "block", f"it touches a private location ({private})"
    # in the reason: one yes covers this command, in this folder, only
    shown = " ".join((command or "").split())[:200] + " " + approval_tag(command, cwd)
    shell_part, code = _split_code(command)
    shell_text = re.sub(r"(?<!:)/{2,}", "/", shell_part.lower().replace("\\", "/"))
    for reason, pattern in _CONFIRM:
        if re.search(pattern, shell_text):  # words inside Python code ("import copy", list.remove) are not commands
            if reason.startswith("deletes, moves") and _only_own_files(shell_part, folder):
                continue  # its own scratch files from this request (a copy may also go to a new name)
            return "confirm", f"it {reason}: {shown}"
    if code and re.search(_PY_FILE_OPS, code):
        return "confirm", f"its Python code deletes or moves files: {shown}"
    if _runs_download(text):
        return "confirm", f"it runs a downloaded file: {shown}"
    if re.search(r"(?i:\bgit\b)[^;|\n]*\s(?i:branch)\b[^;|\n]*\s-D\b", command or ""):  # -d is the safe one
        return "confirm", f"it destroys git history or uncommitted work: {shown}"
    if _overwrites(shell_text, folder):
        return "confirm", f"it overwrites an existing file: {shown}"
    return "allow", ""


def _kill_tree(proc) -> None:
    killer = _REAL_POPEN(["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    killer.wait(10)
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        proc.kill()


def _text(f, limit: int, tail: bool = False) -> str:
    f.seek(0)
    text = f.read().decode("utf-8", errors="replace").replace("\r\n", "\n").lstrip("\ufeff")
    return text[-limit:] if tail else text[:limit]


def _too_broad(command: str) -> str:
    """Why a recursive search would walk a whole profile or drive (minutes of waiting), or ''."""
    low = " " + command.lower().replace("/", "\\") + " "
    if not re.search(r"\b(get-childitem|gci|dir|ls)\b", low):
        return ""
    if not (re.search(r"\s-r(ecurse)?\b", low) or re.search(r"\bdir\b[^|;]*\s/s\b", command.lower())):
        return ""
    if re.search(r"-depth\s+\d", low):
        return ""  # a bounded search is fine
    home = str(Path.home()).lower()
    for root in (home, "$env:userprofile", "$home", "~", r"[a-z]:"):
        pat = (re.escape(root) if root != r"[a-z]:" else root) + r"\\?(?=['\"\s;|)]|$)"
        if re.search(r"(?:^|[\s'\"(=])" + pat, low):
            return home if root != r"[a-z]:" else "a whole drive"
    return ""


def run(args: dict) -> str:
    from . import tools  # tools imports this module

    command = str(args.get("command") or "")
    if not command.strip():
        return "ERROR[BAD_ARGS]: run_command needs a non-empty \"command\"."
    broad = _too_broad(command)
    if broad:  # answered at once: such a search ran for minutes in a live test
        return (f"ERROR[TOO_BROAD]: that searches every folder under {broad} and can take minutes. Search the "
                "folders where it would be (Documents, Desktop, Downloads, or the app's own folder), or add "
                "-Depth 3 to keep it short.")
    if tools.in_background() and re.search(_SCREEN, command.lower()):
        return "ERROR[BACKGROUND]: that command would use the user's screen"
    if not args.get("cwd"):
        lost = _meant_for_workspace(command)
        if lost:
            return (f"ERROR[WRONG_FOLDER]: commands start in your scratch folder, so '{lost}' is not there. "
                    f"Use the full path {config.WORKSPACE / lost}.")
    if args.get("cwd"):
        cwd = tools._safe_path(args["cwd"])
    else:
        config.WORK_DIR.mkdir(parents=True, exist_ok=True)
        cwd = config.WORK_DIR
    _DOWNLOADED.update(_download_names(command.lower().replace("\\", "/")))
    timeout = min(600, max(1, int(args.get("timeout") or 60)))
    if str(args.get("shell") or "").lower() == "cmd":
        argv = ["cmd", "/c", "chcp 65001>nul&" + command]
    else:
        argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                "[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + command]
    env = {k: v for k, v in os.environ.items() if not any(s in k.upper() for s in _SECRET_ENV)}
    # files, not pipes: a program the command leaves running would hold a pipe open
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = _REAL_POPEN(argv, cwd=cwd, env=env, shell=False, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            if cancel.requested():
                _kill_tree(proc)
                return "FAILED: stopped by the user"
            if time.monotonic() >= deadline:
                _kill_tree(proc)
                partial = (_text(out, 3000, tail=True) + _text(err, 1000, tail=True)).strip()
                return f"ERROR: timed out after {timeout} s (partial output: {partial or 'none'})"
            try:
                proc.wait(0.2)
            except subprocess.TimeoutExpired:
                pass
        stdout, stderr = _text(out, 100000), _text(err, 1500, tail=True)
    return f"exit code {proc.returncode}\n" + (stdout + stderr or "(no output)")
