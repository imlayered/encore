#!/usr/bin/env python3
"""encore coding agent: a headless worker that lets your encore dashboard do coding tasks on this device.

The model runs on the encore server; this agent only carries out the tools it asks for
(reading, searching and editing files, running commands) inside the folders you allow.
It talks to the server over HTTPS long-polling, so it needs no open ports, and it uses only
the Python standard library (3.8+), so there is nothing to install.

Quick start (the dashboard shows these commands with your pairing code filled in):
    python3 encore_agent.py pair --server https://encore.example.com --code ABCD-EFGH
    python3 encore_agent.py run                 # or: install-service, to start at login
"""
import argparse
import fnmatch
import http.client
import json
import os
import platform
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

VERSION = "1.2.0"
WINDOWS = os.name == "nt"
POLL_TIMEOUT = 45            # the server holds a poll open for up to 25s
MAX_WORKERS = 8
IGNORE_DIRS = {".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", ".tox", ".mypy_cache",
               ".pytest_cache", ".ruff_cache", ".next", ".nuxt", ".turbo", ".gradle", ".idea", "dist", "build",
               "target", "coverage", ".cache", ".parcel-cache", "bower_components", ".terraform", "Pods"}
INSTRUCTION_FILES = ("AGENTS.md", "ENCORE.md", "CLAUDE.md", ".github/copilot-instructions.md", "CONTRIBUTING.md")
READ_LIMIT_LINES = 2000
MAX_FILE_BYTES = 8 * 1024 * 1024
OUTPUT_HEAD, OUTPUT_TAIL = 12_000, 18_000          # command output kept for the model
MAX_OUTPUT_CHARS = 200_000                         # command output kept in memory (head); the tail is kept too
COMMAND_ENV = {"CI": "1", "GIT_TERMINAL_PROMPT": "0", "PAGER": "cat", "GIT_PAGER": "cat", "NO_COLOR": "1",
               "TERM": "dumb", "DEBIAN_FRONTEND": "noninteractive", "PYTHONUNBUFFERED": "1",
               "npm_config_yes": "true", "PIP_NO_INPUT": "1"}


# ------------------------------------------------------------------ config
def config_dir() -> Path:
    if os.environ.get("ENCORE_AGENT_HOME"):
        return Path(os.environ["ENCORE_AGENT_HOME"]).expanduser()
    if WINDOWS:
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "encore-agent"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "encore-agent"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "encore-agent"


CONFIG_PATH = config_dir() / "config.json"


def load_config() -> dict:
    cfg = {}
    if CONFIG_PATH.is_file():
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    # Environment overrides make containers and CI easy.
    if os.environ.get("ENCORE_SERVER"):
        cfg["server"] = os.environ["ENCORE_SERVER"]
    if os.environ.get("ENCORE_AGENT_TOKEN"):
        cfg["token"] = os.environ["ENCORE_AGENT_TOKEN"]
    if os.environ.get("ENCORE_AGENT_ROOTS"):
        cfg["roots"] = [r for r in os.environ["ENCORE_AGENT_ROOTS"].split(os.pathsep) if r]
    return cfg


def save_config(cfg: dict):
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    if not WINDOWS:
        os.chmod(tmp, 0o600)
    os.replace(tmp, CONFIG_PATH)


# ------------------------------------------------------------------ logging
_log_file = None


def log(*parts):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(p) for p in parts)
    if _log_file:
        _log_file.write(line + "\n")
        _log_file.flush()
    if sys.stderr:
        try:
            print(line, file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass


# ------------------------------------------------------------------ http
class AuthError(Exception):
    pass


class Http:
    """JSON-over-HTTP(S) client with one keep-alive connection per thread (no TLS handshake per request)."""

    def __init__(self, server: str, token: str = "", insecure: bool = False):
        self.server = server.rstrip("/")
        u = urlsplit(self.server)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError(f"invalid server address {server!r}")
        self.https, self.host, self.base = u.scheme == "https", u.hostname, u.path.rstrip("/")
        self.port = u.port or (443 if self.https else 80)
        self.token = token
        self.ctx = (ssl._create_unverified_context() if insecure else ssl.create_default_context()) if self.https else None
        self.proxy = self._proxy()
        self.local = threading.local()

    def _proxy(self):
        """(host, port) from HTTPS_PROXY / HTTP_PROXY unless NO_PROXY covers the server."""
        names = ("HTTPS_PROXY", "https_proxy") if self.https else ("HTTP_PROXY", "http_proxy")
        url = next((os.environ[n] for n in names if os.environ.get(n)), "")
        no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
        if not url or any(h.strip() and (h.strip() == "*" or self.host.endswith(h.strip().lstrip("."))) for h in no_proxy.split(",")):
            return None
        p = urlsplit(url if "://" in url else "http://" + url)
        return (p.hostname, p.port or 8080) if p.hostname else None

    def _conn(self, timeout):
        conn = getattr(self.local, "conn", None)
        if conn is None:
            host, port = self.proxy or (self.host, self.port)
            if self.https:
                conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=self.ctx)
            else:
                conn = http.client.HTTPConnection(host, port, timeout=timeout)
            if self.proxy:
                conn.set_tunnel(self.host, self.port)
            self.local.conn = conn
        conn.timeout = timeout
        if conn.sock:
            conn.sock.settimeout(timeout)
        return conn

    def post(self, path: str, body: dict, timeout: float = 30) -> dict:
        data = json.dumps(body).encode()
        headers = {"Content-Type": "application/json", "User-Agent": f"encore-agent/{VERSION}"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        for attempt in (0, 1):
            conn = self._conn(timeout)
            try:
                conn.request("POST", self.base + path, body=data, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                break
            except (http.client.HTTPException, OSError) as exc:
                conn.close()
                self.local.conn = None
                # A kept-alive connection the server already closed fails on first use: retry once on a new one.
                if attempt or isinstance(exc, (socket.timeout, ssl.SSLCertVerificationError)) or not getattr(self.local, "used", False):
                    raise
        self.local.used = True
        if resp.status >= 400:
            detail = raw.decode("utf-8", "replace")
            try:
                detail = json.loads(detail).get("detail", detail)
            except (ValueError, AttributeError):
                pass
            if resp.status in (401, 403):
                raise AuthError(detail)
            raise RuntimeError(f"HTTP {resp.status}: {str(detail)[:300]}")
        if resp.getheader("Connection", "").lower() == "close":
            conn.close()
            self.local.conn = None
        return json.loads(raw or b"{}")


# ------------------------------------------------------------------ tools
class ToolError(Exception):
    pass


def _is_within(path: str, root: str) -> bool:
    path, root = os.path.normcase(path), os.path.normcase(root)
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:      # different drives on Windows
        return False


def _is_binary(sample: bytes) -> bool:
    return b"\0" in sample[:8192]


def _read_text(path: Path) -> str:
    raw = path.read_bytes()
    if _is_binary(raw):
        raise ToolError(f"{path} looks like a binary file")
    return raw.decode("utf-8", errors="replace")


def _diff(old: str, new: str, name: str, limit: int = 30_000):
    import difflib   # only needed when a file changes
    lines = list(difflib.unified_diff(old.splitlines(), new.splitlines(), f"a/{name}", f"b/{name}", n=3, lineterm=""))
    added = sum(1 for l in lines if l.startswith("+") and not l.startswith("+++"))
    removed = sum(1 for l in lines if l.startswith("-") and not l.startswith("---"))
    text = "\n".join(lines[2:])
    if len(text) > limit:
        text = text[:limit] + "\n… diff truncated"
    return text, added, removed


def _clip(text: str, head: int = OUTPUT_HEAD, tail: int = OUTPUT_TAIL) -> str:
    if len(text) <= head + tail:
        return text
    return text[:head] + f"\n\n… [{len(text) - head - tail:,} characters omitted] …\n\n" + text[-tail:]


def _shell():
    if WINDOWS:
        exe = shutil.which("pwsh") or shutil.which("powershell")
        return ("powershell", [exe, "-NoProfile", "-NonInteractive", "-Command"]) if exe else ("cmd", [os.environ.get("COMSPEC", "cmd.exe"), "/c"])
    for candidate in (os.environ.get("SHELL"), "/bin/bash", "/usr/bin/bash", "/bin/zsh", "/bin/sh"):
        if candidate and os.path.basename(candidate) in ("bash", "zsh", "sh", "dash", "ash", "ksh") and os.path.exists(candidate):
            return (os.path.basename(candidate), [candidate, "-c"])
    return ("sh", ["/bin/sh", "-c"])


def _kill_tree(proc: subprocess.Popen):
    if proc.poll() is not None:
        return
    try:
        if WINDOWS:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=15)
        else:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(3)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError, subprocess.SubprocessError):
        try:
            proc.kill()
        except OSError:
            pass


def _popen(command: str, cwd: str, stdout, shell_argv):
    kwargs = dict(cwd=cwd, stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.STDOUT,
                  env={**os.environ, **COMMAND_ENV})
    if WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(shell_argv + [command], **kwargs)


class Tools:
    """The tools the server can ask for. Each returns (output_for_model, display_dict)."""

    def __init__(self, cfg: dict):
        self.allow_anywhere = bool(cfg.get("allow_anywhere"))
        self.read_only = bool(cfg.get("read_only"))
        roots = cfg.get("roots") or [str(Path.home())]
        self.roots = [os.path.realpath(os.path.expanduser(r)) for r in roots]
        self.shell_name, self.shell_argv = _shell()
        self.rg = shutil.which("rg")
        self.git = shutil.which("git")
        self.procs = {}          # background processes: handle -> dict
        self.lock = threading.Lock()

    # ---- paths
    def resolve(self, path, cwd=None) -> Path:
        base = self.resolve_cwd(cwd)
        raw = os.path.expanduser(str(path or "."))
        full = os.path.realpath(raw if os.path.isabs(raw) else os.path.join(base, raw))
        self._check(full)
        return Path(full)

    def resolve_cwd(self, cwd) -> str:
        if not cwd:
            return self.roots[0]
        full = os.path.realpath(os.path.expanduser(str(cwd)))
        self._check(full)
        if not os.path.isdir(full):
            raise ToolError(f"Working directory {full} does not exist")
        return full

    def _check(self, full: str):
        if not self.allow_anywhere and not any(_is_within(full, r) for r in self.roots):
            raise ToolError(f"{full} is outside the folders this agent may use ({', '.join(self.roots)})")

    def _writable(self):
        if self.read_only:
            raise ToolError("This agent was started in read-only mode, so it cannot change files or run commands")

    def rel(self, path: Path, cwd) -> str:
        try:
            r = os.path.relpath(path, self.resolve_cwd(cwd))
            return path.as_posix() if r.startswith("..") else Path(r).as_posix()
        except (ValueError, ToolError):
            return str(path)

    # ---- tools
    def list_dir(self, args, cwd):
        root = self.resolve(args.get("path"), cwd)
        if not root.is_dir():
            raise ToolError(f"{root} is not a directory")
        depth = max(1, min(int(args.get("depth") or 2), 4))
        lines, hidden, limit = [], 0, 500

        def walk(d: Path, level: int, prefix: str):
            nonlocal hidden
            try:
                entries = sorted(os.scandir(d), key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower()))
            except OSError as exc:
                lines.append(prefix + f"[unreadable: {exc.strerror}]")
                return
            for e in entries:
                if len(lines) >= limit:
                    return
                is_dir = e.is_dir(follow_symlinks=False)
                if is_dir and e.name in IGNORE_DIRS:
                    lines.append(f"{prefix}{e.name}/  (skipped)")
                    hidden += 1
                    continue
                if is_dir:
                    lines.append(f"{prefix}{e.name}/")
                    if level < depth:
                        walk(Path(e.path), level + 1, prefix + "  ")
                else:
                    try:
                        size = e.stat(follow_symlinks=False).st_size
                    except OSError:
                        size = 0
                    lines.append(f"{prefix}{e.name}  ({_human(size)})")

        walk(root, 1, "")
        if len(lines) >= limit:
            lines.append(f"… listing stopped at {limit} entries; list a subfolder for more")
        out = f"{root}\n" + ("\n".join(lines) or "(empty directory)")
        return out, {"path": self.rel(root, cwd), "count": len(lines), "preview": _clip(out, 3000, 1000)}

    def read_file(self, args, cwd):
        path = self.resolve(args.get("path"), cwd)
        if not path.is_file():
            raise ToolError(f"{path} does not exist or is not a file")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise ToolError(f"{path} is too large to read ({_human(path.stat().st_size)})")
        lines = _read_text(path).splitlines()
        start = max(1, int(args.get("offset") or 1))
        count = max(1, min(int(args.get("limit") or READ_LIMIT_LINES), READ_LIMIT_LINES))
        chunk = lines[start - 1:start - 1 + count]
        end = start + len(chunk) - 1
        width = len(str(end))
        body = "\n".join(f"{i:>{width}}| {line[:2000]}" for i, line in enumerate(chunk, start))
        note = ""
        if end < len(lines):
            note = f"\n… {len(lines) - end} more lines (file has {len(lines)}); read again with offset={end + 1}"
        if not lines:
            body = "(empty file)"
        return body + note, {"path": self.rel(path, cwd), "lines": f"{start}-{end}" if chunk else "", "total": len(lines)}

    def search(self, args, cwd):
        pattern = str(args.get("pattern") or "")
        if not pattern:
            raise ToolError("pattern is required")
        root = self.resolve(args.get("path"), cwd)
        literal, icase = bool(args.get("literal")), bool(args.get("ignore_case"))
        glob = args.get("glob") or None
        limit = max(1, min(int(args.get("max_results") or 100), 500))
        results = []
        if self.rg:
            cmd = [self.rg, "--line-number", "--no-heading", "--color", "never", "--max-columns", "300",
                   "--max-columns-preview", "--max-count", "50", "--hidden"]
            for d in IGNORE_DIRS:
                cmd += ["--glob", f"!{d}/"]
            if literal:
                cmd.append("--fixed-strings")
            if icase:
                cmd.append("--ignore-case")
            if glob:
                cmd += ["--glob", glob]
            cmd += ["-e", pattern, str(root)]
            proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=60)
            if proc.returncode == 2 and not proc.stdout:
                raise ToolError(proc.stderr.strip()[:500] or "search failed")
            for line in proc.stdout.splitlines():
                results.append(line)
                if len(results) >= limit:
                    break
            results = [self._relative_hit(r, root, cwd) for r in results]
        else:
            try:
                rx = re.compile(re.escape(pattern) if literal else pattern, re.I if icase else 0)
            except re.error as exc:
                raise ToolError(f"invalid regular expression: {exc}")
            for file in self._walk_files(root, glob):
                try:
                    if file.stat().st_size > 2 * 1024 * 1024:
                        continue
                    raw = file.read_bytes()
                except OSError:
                    continue
                if _is_binary(raw):
                    continue
                for n, line in enumerate(raw.decode("utf-8", "replace").splitlines(), 1):
                    if rx.search(line):
                        results.append(f"{self.rel(file, cwd)}:{n}:{line.strip()[:300]}")
                        if len(results) >= limit:
                            break
                if len(results) >= limit:
                    break
        out = "\n".join(results) if results else "No matches."
        if len(results) >= limit:
            out += f"\n… stopped at {limit} matches; narrow the search with path or glob"
        return out, {"count": len(results), "preview": _clip(out, 3000, 1000)}

    def _relative_hit(self, line: str, root: Path, cwd):
        if root.is_file():
            return f"{self.rel(root, cwd)}:{line}"
        path, sep, rest = line.partition(":")
        return f"{self.rel(Path(path), cwd)}{sep}{rest}" if sep else line

    def _walk_files(self, root: Path, glob=None):
        if root.is_file():
            yield root
            return
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in IGNORE_DIRS]
            for name in filenames:
                p = Path(dirpath) / name
                if glob and not (fnmatch.fnmatch(name, glob) or fnmatch.fnmatch(p.relative_to(root).as_posix(), glob)):
                    continue
                yield p

    def find_files(self, args, cwd):
        pattern = str(args.get("pattern") or "*")
        root = self.resolve(args.get("path"), cwd)
        if not root.is_dir():
            raise ToolError(f"{root} is not a directory")
        wildcard = any(ch in pattern for ch in "*?[")
        hits = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in IGNORE_DIRS)
            for name in sorted(filenames) + [d + "/" for d in dirnames]:
                rel = (Path(dirpath) / name).relative_to(root).as_posix()
                ok = (fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(name.rstrip("/"), pattern)) if wildcard else pattern.lower() in name.lower()
                if ok:
                    hits.append(self.rel(Path(dirpath) / name, cwd) + ("/" if name.endswith("/") else ""))
                    if len(hits) >= 300:
                        break
            if len(hits) >= 300:
                break
        out = "\n".join(hits) if hits else "No files found."
        if len(hits) >= 300:
            out += "\n… stopped at 300 results; use a narrower pattern"
        return out, {"count": len(hits), "preview": _clip(out, 3000, 1000)}

    def write_file(self, args, cwd):
        self._writable()
        path = self.resolve(args.get("path"), cwd)
        content = args.get("content")
        if not isinstance(content, str):
            raise ToolError("content must be a string")
        if path.is_dir():
            raise ToolError(f"{path} is a directory")
        old = _read_text(path) if path.exists() else ""
        created = not path.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, content)
        diff, added, removed = _diff(old, content, self.rel(path, cwd))
        verb = "Created" if created else "Wrote"
        return (f"{verb} {self.rel(path, cwd)} ({len(content.splitlines())} lines).",
                {"path": self.rel(path, cwd), "created": created, "diff": diff, "added": added, "removed": removed})

    def edit_file(self, args, cwd):
        self._writable()
        path = self.resolve(args.get("path"), cwd)
        old_text, new_text = args.get("old_text"), args.get("new_text")
        if not isinstance(old_text, str) or not isinstance(new_text, str):
            raise ToolError("old_text and new_text must be strings")
        if not path.is_file():
            raise ToolError(f"{path} does not exist; use write_file to create it")
        original = _read_text(path)
        crlf = "\r\n" in original
        text = original.replace("\r\n", "\n") if crlf else original
        old_n, new_n = old_text.replace("\r\n", "\n"), new_text.replace("\r\n", "\n")
        if old_n == "":
            raise ToolError("old_text is empty; use write_file to replace a whole file")
        count = text.count(old_n)
        if count == 0:
            # Tolerate trailing-whitespace differences, a common slip.
            stripped = "\n".join(l.rstrip() for l in old_n.split("\n"))
            norm = "\n".join(l.rstrip() for l in text.split("\n"))
            if stripped and norm.count(stripped) == 1 and len(norm) == len(text):
                text, old_n, count = norm, stripped, 1
            else:
                raise ToolError("old_text was not found in the file. Read the file again and copy the exact text, including indentation.")
        if count > 1 and not args.get("replace_all"):
            starts, i = [], text.find(old_n)
            while i != -1 and len(starts) < 10:
                starts.append(text.count("\n", 0, i) + 1)
                i = text.find(old_n, i + 1)
            raise ToolError(f"old_text matches {count} places (lines {', '.join(map(str, starts))}). "
                            "Include more surrounding lines to make it unique, or set replace_all=true.")
        updated = text.replace(old_n, new_n) if args.get("replace_all") else text.replace(old_n, new_n, 1)
        if crlf:
            updated = updated.replace("\n", "\r\n")
        _atomic_write(path, updated)
        diff, added, removed = _diff(original, updated, self.rel(path, cwd))
        return (f"Edited {self.rel(path, cwd)}: replaced {count if args.get('replace_all') else 1} occurrence(s).\n{diff[:4000]}",
                {"path": self.rel(path, cwd), "diff": diff, "added": added, "removed": removed})

    def run_command(self, args, cwd, progress=None, cancel=None):
        self._writable()
        command = str(args.get("command") or "").strip()
        if not command:
            raise ToolError("command is required")
        workdir = self.resolve_cwd(args.get("cwd") and str(self.resolve(args.get("cwd"), cwd)) or cwd)
        if args.get("background"):
            return self._start_background(command, workdir)
        timeout = max(1, min(float(args.get("timeout") or 120), 3600))
        started = time.monotonic()
        proc = _popen(command, workdir, subprocess.PIPE, self.shell_argv)
        if cancel is not None:
            cancel.append(lambda: _kill_tree(proc))
        chunks, tail, pending, lock = [], [], [], threading.Lock()
        kept, dropped = [0], [0]          # characters read so far / discarded by the memory cap

        def reader():
            for raw in iter(lambda: proc.stdout.read1(4096) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096), b""):
                text = raw.decode("utf-8", "replace")
                with lock:
                    pending.append(text)
                    kept[0] += len(text)
                    if kept[0] <= MAX_OUTPUT_CHARS:
                        chunks.append(text)
                    else:
                        dropped[0] += len(text)
                        tail.append(text)
                        while sum(map(len, tail)) > MAX_OUTPUT_CHARS // 4:
                            tail.pop(0)

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        timed_out = False
        while True:
            try:
                proc.wait(0.5)
                break
            except subprocess.TimeoutExpired:
                pass
            if time.monotonic() - started > timeout:
                timed_out = True
                _kill_tree(proc)
                break
            self._flush(pending, lock, progress)
        t.join(5)
        self._flush(pending, lock, progress)
        code = proc.poll()
        secs = round(time.monotonic() - started, 1)
        output = "".join(chunks)
        if dropped[0]:
            output += f"\n\n… [{dropped[0]:,} characters omitted] …\n\n" + "".join(tail)
        output = _clip(output).rstrip()
        status = f"[timed out after {int(timeout)}s; process killed]" if timed_out else f"[exit code {code} · {secs}s]"
        return (f"{output}\n{status}" if output else status,
                {"exit_code": code, "secs": secs, "timed_out": timed_out, "cwd": workdir, "output": _clip(output, 6000, 10000)})

    @staticmethod
    def _flush(pending, lock, progress):
        if not progress:
            return
        with lock:
            if not pending:
                return
            chunk = "".join(pending)
            pending.clear()
        progress(chunk[-16000:])

    def _start_background(self, command, workdir):
        handle = f"p{int(time.time() * 1000) % 10_000_000}"
        log_path = Path(tempfile.gettempdir()) / f"encore-agent-{handle}.log"
        fh = open(log_path, "wb")
        proc = _popen(command, workdir, fh, self.shell_argv)
        with self.lock:
            self.procs[handle] = {"proc": proc, "log": log_path, "fh": fh, "command": command, "started": time.time()}
        time.sleep(3)          # catch immediate failures and the first lines of output
        status = self._proc_status(handle)
        return (f"Started in the background as handle {handle} (pid {proc.pid}).\n{status}",
                {"handle": handle, "background": True, "output": status[-6000:]})

    def _proc_status(self, handle, tail=8000):
        p = self.procs.get(handle)
        if not p:
            raise ToolError(f"No background process {handle}. Use process with action=list.")
        code = p["proc"].poll()
        state = "running" if code is None else f"exited with code {code}"
        try:
            with open(p["log"], "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - tail))
                out = f.read().decode("utf-8", "replace")
        except OSError:
            out = ""
        return f"[{handle}] {state}: {p['command']}\n--- recent output ---\n{out.strip() or '(no output yet)'}"

    def process(self, args, cwd):
        action = args.get("action") or "list"
        if action == "list":
            if not self.procs:
                return "No background processes.", {"preview": "No background processes."}
            out = "\n".join(f"{h}: {'running' if p['proc'].poll() is None else 'exited ' + str(p['proc'].poll())} — {p['command']}"
                            for h, p in self.procs.items())
            return out, {"preview": out}
        handle = str(args.get("handle") or "")
        if action == "status":
            out = self._proc_status(handle)
            return out, {"handle": handle, "output": out[-6000:]}
        if action == "stop":
            p = self.procs.get(handle)
            if not p:
                raise ToolError(f"No background process {handle}")
            _kill_tree(p["proc"])
            out = self._proc_status(handle)
            p["fh"].close()
            return "Stopped. " + out, {"handle": handle, "output": out[-6000:]}
        raise ToolError("action must be list, status or stop")

    # ---- internal helpers the server uses
    def _context(self, args, cwd):
        root = Path(self.resolve_cwd(cwd))
        listing, _ = self.list_dir({"path": str(root), "depth": 1}, cwd)
        instructions = []
        for name in INSTRUCTION_FILES:
            f = root / name
            if f.is_file():
                try:
                    instructions.append(f"--- {name} ---\n{_read_text(f)[:8000]}")
                except (OSError, ToolError):
                    pass
            if len(instructions) >= 2:
                break
        git = ""
        if self.git:
            try:
                br = subprocess.run([self.git, "rev-parse", "--abbrev-ref", "HEAD"], cwd=root, capture_output=True, text=True, timeout=10)
                if br.returncode == 0:
                    st = subprocess.run([self.git, "status", "--short"], cwd=root, capture_output=True, text=True, timeout=15)
                    changes = st.stdout.strip().splitlines()
                    git = f"branch {br.stdout.strip()}, " + (f"{len(changes)} changed file(s):\n" + "\n".join(changes[:30]) if changes else "clean working tree")
            except (OSError, subprocess.SubprocessError):
                pass
        ctx = {"cwd": str(root), "listing": listing[:6000], "instructions": "\n\n".join(instructions), "git": git}
        return json.dumps(ctx), {"context": ctx}

    def _browse(self, args, cwd):
        raw = args.get("path") or self.roots[0]
        path = os.path.realpath(os.path.expanduser(str(raw)))
        if not os.path.isdir(path):
            raise ToolError(f"{path} is not a folder")
        self._check(path)
        dirs = []
        try:
            for e in sorted(os.scandir(path), key=lambda e: e.name.lower()):
                if e.is_dir() and not e.name.startswith(".") and e.name not in IGNORE_DIRS:
                    dirs.append(e.name)
        except OSError as exc:
            raise ToolError(f"Can't open {path}: {exc.strerror}")
        parent = os.path.dirname(path)
        can_up = parent != path and (self.allow_anywhere or any(_is_within(parent, r) for r in self.roots))
        markers = [m for m in (".git", "package.json", "pyproject.toml", "Cargo.toml", "go.mod") if os.path.exists(os.path.join(path, m))]
        data = {"path": path, "parent": parent if can_up else None, "dirs": dirs[:400], "roots": self.roots, "project": markers, "sep": os.sep}
        return json.dumps(data), {"browse": data}


def _atomic_write(path: Path, content: str):
    mode = path.stat().st_mode if path.exists() else None
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


# ------------------------------------------------------------------ presence (GPU sharing)
# When a buddy asks to borrow your GPU, encore can ask this computer two things: how long since the
# last keyboard or mouse input, and how busy it is. Both come from counters the OS already keeps (the
# same ones screen locks use); no input is read or recorded, and nothing runs until encore asks.
PRESENCE_SAMPLE = 2.0          # seconds the CPU, GPU and disk are watched for each check
WAYLAND_IDLE_MS = 5000         # the compositor says "idle" after this long without input


def gpu_watts():
    """What this computer's GPUs draw right now, in watts, or None if it can't be read.
    NVIDIA through nvidia-smi; AMD and Intel on Linux through hwmon. (encore's usage page meters model replies with it.)"""
    total, seen = 0.0, False
    if shutil.which("nvidia-smi"):
        for value in re.findall(r"\d+(?:\.\d+)?", _run(["nvidia-smi", "--query-gpu=power.draw", "--format=csv,noheader,nounits"])):
            total += float(value)
            seen = True
    if sys.platform.startswith("linux"):
        for hwmon in Path("/sys/class/drm").glob("card[0-9]*/device/hwmon/hwmon*"):
            for name in ("power1_average", "power1_input"):
                try:
                    total += int((hwmon / name).read_text().strip()) / 1e6
                    seen = True
                    break
                except (OSError, ValueError):
                    continue
    return round(total, 1) if seen else None


def _run(argv, timeout=5) -> str:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


class WaylandIdle(threading.Thread):
    """Follows the compositor's ext-idle-notify-v1 events (KDE, GNOME 45+, Sway, Hyprland...).

    Speaks just enough of the Wayland wire protocol to ask "tell me when nobody has touched the
    keyboard or mouse for 5 seconds, and when they're back". Apps that keep the screen awake (a
    video, a game) count as activity, like they do for the screen lock.
    """

    def __init__(self):
        super().__init__(daemon=True, name="wayland-idle")
        self.idle_since = None     # monotonic time the last input happened, while idle
        self.ready = False         # True once the compositor accepted the request

    @staticmethod
    def socket_path():
        runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        name = os.environ.get("WAYLAND_DISPLAY")
        if name:
            return name if name.startswith("/") else os.path.join(runtime, name)
        try:
            found = sorted(n for n in os.listdir(runtime) if re.fullmatch(r"wayland-\d+", n))
        except OSError:
            return None
        return os.path.join(runtime, found[0]) if found else None

    def idle_seconds(self):
        if not self.ready:
            return None
        return 0.0 if self.idle_since is None else time.monotonic() - self.idle_since

    @staticmethod
    def _msg(obj, opcode, payload=b""):
        import struct
        return struct.pack("<II", obj, ((8 + len(payload)) << 16) | opcode) + payload

    @staticmethod
    def _string(text):
        import struct
        raw = text.encode() + b"\0"
        return struct.pack("<I", len(raw)) + raw + b"\0" * (-len(raw) % 4)

    def run(self):
        while True:
            try:
                self._session()
            except Exception:  # noqa: BLE001 - try again later; the check just says "unknown" meanwhile
                pass
            self.ready, self.idle_since = False, None
            time.sleep(60)

    def _session(self):
        import struct
        path = self.socket_path()
        if not path or not os.path.exists(path):
            return
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(path)
        buf = b""

        def messages():
            nonlocal buf
            while True:
                while len(buf) >= 8:
                    obj, word = struct.unpack_from("<II", buf)
                    size = word >> 16
                    if size < 8 or len(buf) < size:
                        break
                    body, buf = buf[8:size], buf[size:]
                    yield obj, word & 0xFFFF, body
                chunk = sock.recv(4096)
                if not chunk:
                    return
                buf += chunk

        with sock:
            # wl_display(1).get_registry -> 2, then sync -> 3 so we know when every global was announced.
            sock.sendall(self._msg(1, 1, struct.pack("<I", 2)) + self._msg(1, 0, struct.pack("<I", 3)))
            globals_ = {}
            stream = messages()
            for obj, op, body in stream:
                if obj == 2 and op == 0:                       # wl_registry.global(name, interface, version)
                    name, length = struct.unpack_from("<II", body)
                    iface = body[8:8 + length - 1].decode(errors="replace")
                    globals_.setdefault(iface, name)
                elif obj == 3 and op == 0:                     # wl_callback.done
                    break
                elif obj == 1 and op == 0:                     # wl_display.error
                    return
            if "ext_idle_notifier_v1" not in globals_ or "wl_seat" not in globals_:
                return
            bind = lambda name, iface, new_id: self._msg(2, 0, struct.pack("<I", name) + self._string(iface) + struct.pack("<II", 1, new_id))
            sock.sendall(bind(globals_["wl_seat"], "wl_seat", 4) + bind(globals_["ext_idle_notifier_v1"], "ext_idle_notifier_v1", 5)
                         # ext_idle_notifier_v1(5).get_idle_notification(new id 6, timeout, seat 4)
                         + self._msg(5, 1, struct.pack("<III", 6, WAYLAND_IDLE_MS, 4)))
            self.ready = True
            for obj, op, body in stream:
                if obj == 6 and op == 0:                       # idled
                    self.idle_since = time.monotonic() - WAYLAND_IDLE_MS / 1000
                elif obj == 6 and op == 1:                     # resumed
                    self.idle_since = None
                elif obj == 1 and op == 0:
                    return


class Presence:
    def __init__(self):
        self.wayland = None
        if sys.platform.startswith("linux") and WaylandIdle.socket_path():
            self.wayland = WaylandIdle()
            self.wayland.start()

    # -- time since the last input ------------------------------------------------------------
    def idle(self):
        """(seconds since the last keyboard/mouse input, where that came from), or (None, None)."""
        if sys.platform == "win32":
            import ctypes

            class LASTINPUTINFO(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
            info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
            if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
                ticks = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
                return ((ticks - info.dwTime) & 0xFFFFFFFF) / 1000, "windows"
            return None, None
        if sys.platform == "darwin":
            found = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', _run(["ioreg", "-c", "IOHIDSystem", "-d", "4"]))
            return (int(found.group(1)) / 1e9, "macos") if found else (None, None)
        if self.wayland and self.wayland.ready:
            return self.wayland.idle_seconds(), "wayland"
        found = re.search(r"uint64 (\d+)", _run(["gdbus", "call", "--session", "--dest", "org.gnome.Mutter.IdleMonitor",
                                                 "--object-path", "/org/gnome/Mutter/IdleMonitor/Core",
                                                 "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime"]))
        if found:
            return int(found.group(1)) / 1000, "gnome"
        found = re.search(r"\(uint32 (\d+),\)|\((\d+),\)", _run(["gdbus", "call", "--session", "--dest", "org.freedesktop.ScreenSaver",
                                                                "--object-path", "/ScreenSaver",
                                                                "--method", "org.freedesktop.ScreenSaver.GetSessionIdleTime"]))
        if found:
            return int(found.group(1) or found.group(2)) / 1000, "screensaver"
        return self._x11_idle(), "x11"

    @staticmethod
    def _x11_idle():
        if not os.environ.get("DISPLAY"):
            return None
        import ctypes
        import ctypes.util

        class Info(ctypes.Structure):
            _fields_ = [("window", ctypes.c_ulong), ("state", ctypes.c_int), ("kind", ctypes.c_int),
                        ("til_or_since", ctypes.c_ulong), ("idle", ctypes.c_ulong), ("eventMask", ctypes.c_ulong)]
        try:
            x11 = ctypes.cdll.LoadLibrary(ctypes.util.find_library("X11") or "libX11.so.6")
            xss = ctypes.cdll.LoadLibrary(ctypes.util.find_library("Xss") or "libXss.so.1")
        except OSError:
            return None
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        xss.XScreenSaverAllocInfo.restype = ctypes.POINTER(Info)
        xss.XScreenSaverQueryInfo.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(Info)]
        display = x11.XOpenDisplay(None)
        if not display:
            return None
        try:
            info = xss.XScreenSaverAllocInfo()
            if not xss.XScreenSaverQueryInfo(display, x11.XDefaultRootWindow(display), info):
                return None
            return info.contents.idle / 1000
        finally:
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x11.XCloseDisplay(display)

    @staticmethod
    def locked():
        """True when the screen is locked (Linux desktops that say so), else None when unknown."""
        if not sys.platform.startswith("linux"):
            return None
        for dest, path in (("org.freedesktop.ScreenSaver", "/ScreenSaver"), ("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver")):
            out = _run(["gdbus", "call", "--session", "--dest", dest, "--object-path", path, "--method", f"{dest}.GetActive"], timeout=3)
            if "true" in out:
                return True
            if "false" in out:
                return False
        return None

    # -- how busy the computer is ------------------------------------------------------------
    @staticmethod
    def _cpu_times():
        if sys.platform.startswith("linux"):
            try:
                fields = [int(v) for v in open("/proc/stat").readline().split()[1:]]
            except (OSError, ValueError):
                return None
            return fields[3] + (fields[4] if len(fields) > 4 else 0), sum(fields)   # idle + iowait, total
        if sys.platform == "win32":
            import ctypes
            idle, kernel, user = (ctypes.c_ulonglong(), ctypes.c_ulonglong(), ctypes.c_ulonglong())
            if ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
                return idle.value, kernel.value + user.value                          # kernel time includes idle
        return None

    @staticmethod
    def _disk_ticks():
        """Milliseconds each whole disk spent busy (Linux), or None."""
        try:
            lines = open("/proc/diskstats").read().splitlines()
        except OSError:
            return None
        out = {}
        for line in lines:
            parts = line.split()
            if len(parts) > 12 and os.path.exists(f"/sys/block/{parts[2]}/device"):   # real disks, not partitions or loops
                out[parts[2]] = int(parts[12])
        return out

    @staticmethod
    def _gpu():
        """Busiest GPU's utilization in percent, or None."""
        values = []
        if shutil.which("nvidia-smi"):
            values += [int(v) for v in re.findall(r"\d+", _run(["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"]))]
        if sys.platform.startswith("linux"):
            for p in Path("/sys/class/drm").glob("card*/device/gpu_busy_percent"):
                try:
                    values.append(int(p.read_text().strip()))
                except (OSError, ValueError):
                    pass
        elif sys.platform == "darwin":
            values += [int(v) for v in re.findall(r'"Device Utilization %"=(\d+)', _run(["ioreg", "-r", "-d", "1", "-c", "IOAccelerator"]))]
        return max(values) if values else None

    def check(self) -> dict:
        idle, source = self.idle()
        cpu0, disk0, t0 = self._cpu_times(), self._disk_ticks(), time.monotonic()
        try:
            import psutil   # optional: disk activity on Windows and macOS
            io0 = psutil.disk_io_counters()
        except Exception:  # noqa: BLE001
            psutil = io0 = None
        gpu = [self._gpu()]
        time.sleep(PRESENCE_SAMPLE)
        gpu.append(self._gpu())
        cpu1, disk1, elapsed = self._cpu_times(), self._disk_ticks(), time.monotonic() - t0
        cpu = None
        if cpu0 and cpu1 and cpu1[1] > cpu0[1]:
            cpu = 100 * (1 - (cpu1[0] - cpu0[0]) / (cpu1[1] - cpu0[1]))
        elif hasattr(os, "getloadavg"):
            cpu = min(100.0, os.getloadavg()[0] / (os.cpu_count() or 1) * 100)
        disk = None
        if disk0 and disk1:
            disk = max([min(100.0, (disk1[d] - disk0[d]) / (elapsed * 1000) * 100) for d in disk1 if d in disk0] or [0.0])
        elif io0 is not None:
            io1 = psutil.disk_io_counters()
            spent = (io1.read_time + io1.write_time) - (io0.read_time + io0.write_time)   # ms, summed over disks
            disk = min(100.0, spent / (elapsed * 1000) * 100)
        gpus = [g for g in gpu if g is not None]
        rounded = lambda v: None if v is None else round(v, 1)
        return {"idle_seconds": rounded(idle), "idle_source": source if idle is not None else None, "locked": self.locked(),
                "cpu": rounded(cpu), "gpu": rounded(sum(gpus) / len(gpus)) if gpus else None, "disk": rounded(disk)}


# ------------------------------------------------------------------ agent loop
class Agent:
    def __init__(self, cfg: dict):
        if not cfg.get("server") or not cfg.get("token"):
            raise SystemExit("This device isn't paired yet. Run: encore_agent.py pair --server <url> --code <code>")
        self.cfg = cfg
        self.http = Http(cfg["server"], cfg["token"], cfg.get("insecure", False))
        self.tools = Tools(cfg)
        self.presence = Presence()
        self.pool = ThreadPoolExecutor(MAX_WORKERS, thread_name_prefix="tool")
        self.running = {}                 # command id -> list of cancel callbacks
        self.cancelled = set()            # cancelled before they could start
        self.done = OrderedDict()         # command id -> result (re-sent if the server asks again)
        self.lock = threading.Lock()
        self.stop = threading.Event()

    def info(self) -> dict:
        return {"hostname": socket.gethostname(), "os": f"{platform.system()} {platform.release()}",
                "platform": sys.platform, "arch": platform.machine(), "python": platform.python_version(),
                "version": VERSION, "shell": self.tools.shell_name, "roots": self.tools.roots,
                "read_only": self.tools.read_only, "allow_anywhere": self.tools.allow_anywhere,
                "home": str(Path.home()), "git": bool(self.tools.git), "ripgrep": bool(self.tools.rg),
                "cpus": os.cpu_count()}

    def serve(self):
        log(f"encore agent {VERSION} connecting to {self.cfg['server']} as \"{self.cfg.get('name', '?')}\"")
        log("allowed folders:", "anywhere" if self.tools.allow_anywhere else ", ".join(self.tools.roots),
            "(read-only)" if self.tools.read_only else "")
        if self.cfg["server"].startswith("http://") and not re.match(r"http://(localhost|127\.|\[::1\])", self.cfg["server"]):
            log("warning: the server address uses plain http; use https so commands and code aren't sent in the clear")
        backoff, connected, info = 1.0, False, self.info()
        while not self.stop.is_set():
            try:
                with self.lock:
                    running = list(self.running)
                reply = self.http.post("/api/agent/poll", {"info": info, "running": running}, timeout=POLL_TIMEOUT)
                if not connected:
                    log("connected; waiting for work from the dashboard")
                    connected = True
                backoff = 1.0
                for cmd in reply.get("commands", []):
                    self.dispatch(cmd)
            except AuthError as exc:
                log(f"the server rejected this agent: {exc}")
                return 3
            except Exception as exc:  # noqa: BLE001 - keep the agent alive through network trouble
                if connected:
                    log(f"lost connection ({exc}); retrying")
                    connected = False
                elif backoff >= 8:
                    log(f"can't reach the server ({exc}); retrying in {int(backoff)}s")
                self.stop.wait(backoff)
                backoff = min(backoff * 2, 30)
        return 0

    def dispatch(self, cmd: dict):
        cid, tool = cmd.get("id"), cmd.get("tool")
        if tool == "_cancel":
            target = (cmd.get("args") or {}).get("id")
            with self.lock:
                callbacks = list(self.running.get(target, []))
                if target in self.running:
                    self.cancelled.add(target)
            for cb in callbacks:
                cb()
            if target in self.cancelled:
                log(f"cancelled {target}")
            return
        with self.lock:
            if cid in self.running:
                return                                   # already working on it
            if cid in self.done:
                self.pool.submit(self.report, self.done[cid])  # our earlier answer got lost
                return
            self.running[cid] = []
        self.pool.submit(self.execute, cmd)

    def execute(self, cmd: dict):
        cid, tool, args = cmd["id"], cmd.get("tool", ""), cmd.get("args") or {}
        cwd = cmd.get("cwd")
        started = time.monotonic()
        try:
            fn = getattr(self.tools, tool, None) if tool and (tool[0] != "_" or tool in ("_context", "_browse")) else None
            if tool == "_presence":
                fn = lambda args, cwd: ("", self.presence.check())
            elif tool == "_power":
                fn = lambda args, cwd: ("", {"watts": gpu_watts()})
            if fn is None or tool in ("resolve", "resolve_cwd", "rel"):
                raise ToolError(f"unknown tool {tool}")
            if cid in self.cancelled:
                raise ToolError("cancelled")
            if tool == "run_command":
                cancel = self.running[cid]
                output, display = fn(args, cwd, progress=lambda chunk: self.progress(cid, chunk), cancel=cancel)
            else:
                output, display = fn(args, cwd)
            result = {"id": cid, "ok": True, "output": output, "display": display}
        except ToolError as exc:
            result = {"id": cid, "ok": False, "output": f"Error: {exc}", "display": {"error": str(exc)}}
        except Exception as exc:  # noqa: BLE001
            result = {"id": cid, "ok": False, "output": f"Error: {type(exc).__name__}: {exc}", "display": {"error": f"{type(exc).__name__}: {exc}"}}
        if tool[:1] != "_":
            log(f"{tool} {'ok' if result['ok'] else 'failed'} in {time.monotonic() - started:.1f}s"
                + ("" if result["ok"] else f": {result['display'].get('error', '')[:200]}"))
        with self.lock:
            self.running.pop(cid, None)
            self.cancelled.discard(cid)
            self.done[cid] = result
            while len(self.done) > 200:
                self.done.popitem(last=False)
        self.report(result)

    def report(self, result: dict):
        for attempt in range(6):
            try:
                self.http.post("/api/agent/result", result, timeout=30)
                return
            except AuthError:
                return
            except Exception:  # noqa: BLE001
                if self.stop.wait(min(2 ** attempt, 20)):
                    return

    def progress(self, cid: str, chunk: str):
        try:
            self.http.post("/api/agent/progress", {"id": cid, "chunk": chunk}, timeout=10)
        except Exception:  # noqa: BLE001 - progress is best effort
            pass

    def shutdown(self):
        self.stop.set()
        with self.lock:
            callbacks = [cb for cbs in self.running.values() for cb in cbs]
        for cb in callbacks:
            cb()
        for p in self.tools.procs.values():
            _kill_tree(p["proc"])


# ------------------------------------------------------------------ service install
SERVICE_NAME = "encore-agent"


def _script_path() -> str:
    return str(Path(__file__).resolve())


def install_service(extra_args):
    script, py = _script_path(), sys.executable
    run_args = ["run"] + extra_args
    if WINDOWS:
        pyw = Path(py).with_name("pythonw.exe")
        exe = str(pyw if pyw.exists() else py)
        logf = str(config_dir() / "agent.log")
        tr = f'"{exe}" "{script}" ' + " ".join(run_args + ["--log", f'"{logf}"'])
        r = subprocess.run(["schtasks", "/Create", "/F", "/SC", "ONLOGON", "/RL", "LIMITED", "/TN", SERVICE_NAME, "/TR", tr],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit("Could not create the scheduled task: " + (r.stderr or r.stdout).strip())
        subprocess.run(["schtasks", "/Run", "/TN", SERVICE_NAME], capture_output=True)
        print(f"Installed: the agent now starts when you log in (Task Scheduler: {SERVICE_NAME}). Log: {logf}")
        return
    if sys.platform == "darwin":
        plist = Path.home() / "Library" / "LaunchAgents" / "lol.auri.encore-agent.plist"
        plist.parent.mkdir(parents=True, exist_ok=True)
        logf = config_dir() / "agent.log"
        args_xml = "".join(f"<string>{_xml(a)}</string>" for a in [py, script] + run_args)
        plist.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>lol.auri.encore-agent</string>
  <key>ProgramArguments</key><array>{args_xml}</array>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>{_xml(os.environ.get("PATH", ""))}</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>{_xml(str(logf))}</string>
  <key>StandardErrorPath</key><string>{_xml(str(logf))}</string>
</dict></plist>
""", encoding="utf-8")
        subprocess.run(["launchctl", "unload", str(plist)], capture_output=True)
        r = subprocess.run(["launchctl", "load", "-w", str(plist)], capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit("launchctl failed: " + r.stderr.strip())
        print(f"Installed: the agent runs in the background and starts at login. Log: {logf}")
        return
    if shutil.which("systemctl") and subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True).returncode == 0:
        unit = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user" / f"{SERVICE_NAME}.service"
        unit.parent.mkdir(parents=True, exist_ok=True)
        cmdline = " ".join(_sq(a) for a in [py, script] + run_args)
        unit.write_text(f"""[Unit]
Description=encore coding agent
After=network-online.target
Wants=network-online.target

[Service]
ExecStart={cmdline}
Restart=on-failure
RestartSec=5
Environment=PYTHONUNBUFFERED=1
Environment="PATH={os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")}"
Nice=5

[Install]
WantedBy=default.target
""", encoding="utf-8")
        for cmd in (["daemon-reload"], ["enable", "--now", SERVICE_NAME], ["restart", SERVICE_NAME]):
            r = subprocess.run(["systemctl", "--user"] + cmd, capture_output=True, text=True)
            if r.returncode != 0:
                raise SystemExit(f"systemctl --user {' '.join(cmd)} failed: {r.stderr.strip()}")
        print(f"Installed: systemd user service '{SERVICE_NAME}' is running.")
        print(f"  logs:   journalctl --user -u {SERVICE_NAME} -f")
        if shutil.which("loginctl"):
            print(f"  To keep it running after you log out (servers, Raspberry Pi): sudo loginctl enable-linger {_user()}")
        return
    # No service manager (containers, Termux, minimal systems): run detached now.
    pid = run_detached(run_args)
    print(f"No service manager found, so the agent was started in the background (pid {pid}).")
    print(f"To start it at boot, add this to your crontab (crontab -e):\n  @reboot {_sq(py)} {_sq(script)} run --log {_sq(str(config_dir() / 'agent.log'))}")


def uninstall_service():
    if WINDOWS:
        subprocess.run(["schtasks", "/End", "/TN", SERVICE_NAME], capture_output=True)
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", SERVICE_NAME], capture_output=True)
    elif sys.platform == "darwin":
        plist = Path.home() / "Library" / "LaunchAgents" / "lol.auri.encore-agent.plist"
        subprocess.run(["launchctl", "unload", "-w", str(plist)], capture_output=True)
        if plist.exists():
            plist.unlink()
    elif shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "disable", "--now", SERVICE_NAME], capture_output=True)
        unit = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user" / f"{SERVICE_NAME}.service"
        if unit.exists():
            unit.unlink()
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
    pidfile = config_dir() / "agent.pid"
    if pidfile.exists():
        try:
            os.kill(int(pidfile.read_text()), signal.SIGTERM)
        except (OSError, ValueError):
            pass
        pidfile.unlink()
    print("The agent service was removed.")


def run_detached(run_args) -> int:
    logf = config_dir() / "agent.log"
    logf.parent.mkdir(parents=True, exist_ok=True)
    kwargs = {"creationflags": 0x00000008 | 0x00000200} if WINDOWS else {"start_new_session": True}
    proc = subprocess.Popen([sys.executable, _script_path()] + run_args + ["--log", str(logf)], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)
    (config_dir() / "agent.pid").write_text(str(proc.pid))
    return proc.pid


def _sq(s: str) -> str:
    return s if re.fullmatch(r"[\w@%+=:,./-]+", s) else "'" + s.replace("'", "'\\''") + "'"


def _xml(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _user() -> str:
    try:
        import getpass
        return getpass.getuser()
    except Exception:  # noqa: BLE001
        return "$USER"


# ------------------------------------------------------------------ CLI
def cmd_pair(a):
    server = (a.server or "").strip().rstrip("/")
    if not server.startswith(("http://", "https://")):
        raise SystemExit("--server must be the address of your encore dashboard, e.g. https://encore.example.com")
    if not a.code:
        raise SystemExit("--code is required: create a pairing code in the dashboard under Agents → Add a device")
    roots = [os.path.realpath(os.path.expanduser(r)) for r in (a.root or [])]
    for r in roots:
        if not os.path.isdir(r):
            raise SystemExit(f"--root {r} is not a folder")
    cfg = {"server": server, "roots": roots or [str(Path.home())], "read_only": a.read_only,
           "allow_anywhere": a.allow_anywhere, "insecure": a.insecure}
    tools = Tools(cfg)
    probe = Agent.__new__(Agent)
    probe.tools = tools
    info = Agent.info(probe)
    try:
        reply = Http(server, insecure=a.insecure).post("/api/agent/pair", {"code": a.code, "name": a.name or "", "info": info})
    except AuthError as exc:
        raise SystemExit(f"Pairing failed: {exc}")
    except (RuntimeError, OSError, ValueError) as exc:
        raise SystemExit(f"Could not reach {server}: {exc}")
    cfg.update(token=reply["token"], device_id=reply["device_id"], name=reply["name"])
    save_config(cfg)
    print(f"Paired as \"{reply['name']}\". Settings saved to {CONFIG_PATH}")
    print("Allowed folders: " + ("anywhere" if a.allow_anywhere else ", ".join(cfg["roots"])) + (" (read-only)" if a.read_only else ""))


def cmd_run(a):
    global _log_file
    if a.log:
        Path(a.log).parent.mkdir(parents=True, exist_ok=True)
        _log_file = open(a.log, "a", encoding="utf-8")
    cfg = load_config()
    if a.root:
        cfg["roots"] = [os.path.realpath(os.path.expanduser(r)) for r in a.root]
    if a.read_only:
        cfg["read_only"] = True
    agent = Agent(cfg)

    def handle(sig, frame):
        log("stopping")
        agent.shutdown()

    signal.signal(signal.SIGINT, handle)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle)
    code = agent.serve()
    agent.shutdown()
    # A removed device exits cleanly so service managers don't restart it in a loop.
    sys.exit(0 if code in (0, 3) else code)


def cmd_status(a):
    cfg = load_config()
    if not cfg.get("token"):
        print("Not paired. Run: encore_agent.py pair --server <url> --code <code>")
        return
    print(f"Paired as \"{cfg.get('name')}\" with {cfg.get('server')}")
    print("Allowed folders: " + ("anywhere" if cfg.get("allow_anywhere") else ", ".join(cfg.get("roots") or [])) + (" (read-only)" if cfg.get("read_only") else ""))
    print(f"Config: {CONFIG_PATH}")
    try:
        Http(cfg["server"], cfg["token"], cfg.get("insecure", False)).post("/api/agent/hello", {}, timeout=10)
        print("Server: reachable, token accepted")
    except AuthError:
        print("Server: this device was removed from the dashboard; pair it again")
    except Exception as exc:  # noqa: BLE001
        print(f"Server: unreachable ({exc})")


def cmd_unpair(a):
    if CONFIG_PATH.exists():
        CONFIG_PATH.unlink()
    print("Removed this device's pairing. Also remove it in the dashboard if it's still listed.")


def main(argv=None):
    p = argparse.ArgumentParser(prog="encore_agent.py", description="Headless coding agent for the encore dashboard.")
    p.add_argument("--version", action="version", version=VERSION)
    # Shortcut: `encore_agent.py --server URL --code CODE` pairs and runs.
    p.add_argument("--server", help=argparse.SUPPRESS)
    p.add_argument("--code", help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="cmd")

    def pair_args(sp):
        sp.add_argument("--server", required=True, help="your encore dashboard address, e.g. https://encore.example.com")
        sp.add_argument("--code", required=True, help="pairing code from the dashboard (Agents → Add a device)")
        sp.add_argument("--name", help="name shown in the dashboard (default: this computer's hostname)")
        sp.add_argument("--root", action="append", metavar="DIR", help="folder the agent may work in (repeatable; default: your home folder)")
        sp.add_argument("--read-only", action="store_true", help="only allow reading and searching, never writing or running commands")
        sp.add_argument("--allow-anywhere", action="store_true", help="allow any path on this device (not recommended)")
        sp.add_argument("--insecure", action="store_true", help="skip TLS certificate checks (self-signed servers)")

    pair_args(sub.add_parser("pair", help="pair this device with your dashboard"))
    r = sub.add_parser("run", help="run the agent in the foreground (default)")
    r.add_argument("--root", action="append", metavar="DIR", help="override the allowed folders")
    r.add_argument("--read-only", action="store_true", help="read-only for this run")
    r.add_argument("--log", help="also write the log to this file")
    r.add_argument("--detach", action="store_true", help="run in the background")
    sub.add_parser("status", help="show pairing and connection status")
    sub.add_parser("install-service", help="start the agent automatically at login (systemd, launchd or Task Scheduler)")
    sub.add_parser("uninstall-service", help="stop and remove the background service")
    sub.add_parser("unpair", help="forget this device's pairing")
    a, rest = p.parse_known_args(argv)

    if a.cmd is None and a.server and a.code:
        cmd_pair(argparse.Namespace(server=a.server, code=a.code, name=None, root=None, read_only=False,
                                    allow_anywhere=False, insecure=False))
        a = p.parse_args(["run"])
    if a.cmd == "pair":
        if rest:
            p.error("unrecognized arguments: " + " ".join(rest))
        return cmd_pair(a)
    if a.cmd in (None, "run"):
        if a.cmd is None:
            a = p.parse_args(["run"] + rest)
        if a.detach:
            pid = run_detached(["run"] + (sum((["--root", x] for x in a.root), []) if a.root else []) + (["--read-only"] if a.read_only else []))
            print(f"Agent started in the background (pid {pid}); log: {config_dir() / 'agent.log'}")
            return
        return cmd_run(a)
    if a.cmd == "status":
        return cmd_status(a)
    if a.cmd == "install-service":
        if not load_config().get("token"):
            raise SystemExit("Pair the device first: encore_agent.py pair --server <url> --code <code>")
        return install_service([])
    if a.cmd == "uninstall-service":
        return uninstall_service()
    if a.cmd == "unpair":
        return cmd_unpair(a)


if __name__ == "__main__":
    main()
