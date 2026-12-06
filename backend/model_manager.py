"""Local llama-server lifecycle."""
import asyncio
import logging
import subprocess
from contextlib import asynccontextmanager

import httpx
import psutil
from . import db


class ModelUnavailable(RuntimeError):
    pass


class ModelManager:
    def __init__(self):
        self.desired_loaded = True
        self.state = "unloaded"
        self.error = None
        self.process = None
        self._popen = None
        self._lock = asyncio.Lock()
        self._operation = None
        self.leases = 0

    @staticmethod
    def installed():
        """True when the optional llama.cpp binary and weights are present."""
        return all(p.is_file() for p in (db.ROOT / "llama.cpp" / "llama-server.exe",
                                         db.ROOT / "models" / "Qwen4-35B-A3B-Q4_K_M-00001-of-00003.gguf",
                                         db.ROOT / "models" / "mmproj-F16.gguf"))

    def snapshot(self):
        if self.state == "ready" and self.process and not self.process.is_running():
            self.state = "error"
            self.error = "The model server stopped. An admin can load it again."
        return {"installed": self.installed(), "desired_loaded": self.desired_loaded, "state": self.state,
                "temporary": not self.desired_loaded and self.state in ("ready", "loading"),
                "active_requests": self.leases, "error": self.error}

    def _find_process(self):
        expected = str((db.ROOT / "llama.cpp" / "llama-server.exe").resolve()).lower()
        for process in psutil.process_iter(["exe", "cmdline"]):
            try:
                if (process.info["exe"] or "").lower() != expected:
                    continue
                args = process.info["cmdline"] or []
                if any(args[i] == "--port" and args[i+1] == "8081" for i in range(len(args)-1)):
                    return process
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return None

    async def start(self):
        row = db.one("SELECT data FROM server_settings WHERE key='model'")
        # The bundled model is retired, so it never starts on boot.
        self.desired_loaded = False
        self.process = self._find_process()
        if self.desired_loaded:
            self._operation = asyncio.create_task(self._manual_load())
        else:
            async with self._lock:
                await self._stop()

    def _persist(self):
        db.run("INSERT INTO server_settings(key,data) VALUES('model',?) "
               "ON CONFLICT(key) DO UPDATE SET data=excluded.data", {"desired_loaded": self.desired_loaded})

    async def set_loaded(self, loaded):
        async with self._lock:
            if not loaded:
                if self.leases:
                    raise ModelUnavailable("The model is busy. Stop active replies or wait for current work before unloading.")
                self.desired_loaded = False
                self._persist()
                await self._stop()
            else:
                self.desired_loaded = True
                self._persist()
                if (self.state != "ready" or not self.process or not self.process.is_running()) and (self._operation is None or self._operation.done()):
                    self.state = "loading"
                    self.error = None
                    self._operation = asyncio.create_task(self._manual_load())
        return self.snapshot()

    async def _manual_load(self):
        try:
            async with self._lock:
                if self.desired_loaded:
                    await self._ensure_ready()
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("Could not load model")

    async def _ensure_ready(self):
        if self.state == "ready" and self.process and self.process.is_running():
            return
        self.error = None
        self.state = "loading"
        try:
            self.process = self.process or self._find_process()
            if not self.process or not self.process.is_running():
                executable = db.ROOT / "llama.cpp" / "llama-server.exe"
                model = db.ROOT / "models" / "Qwen4-35B-A3B-Q4_K_M-00001-of-00003.gguf"
                projector = db.ROOT / "models" / "mmproj-F16.gguf"
                if not all(p.is_file() for p in (executable, model, projector)):
                    raise ModelUnavailable("Model server, model weights, or image projector is missing.")
                command = [str(executable), "-m", str(model), "--mmproj", str(projector),
                           "--host", "127.0.0.1", "--port", "8081", "-c", "32768", "--fit", "on",
                           "-fa", "on", "--jinja", "--reasoning-format", "deepseek", "--alias", "qwen4-35b-a3b", "--no-webui"]
                with (db.ROOT / "data" / "model.log").open("ab") as log:
                    self._popen = subprocess.Popen(command, cwd=db.ROOT, stdout=log, stderr=log,
                                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self.process = psutil.Process(self._popen.pid)
            async with httpx.AsyncClient(timeout=3) as client:
                for _ in range(300):
                    if not self.process.is_running():
                        raise ModelUnavailable("Model server stopped during loading. Check data/model.log.")
                    try:
                        response = await client.get("http://127.0.0.1:8081/health")
                        if response.status_code == 200:
                            self.state = "ready"
                            return
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(1)
            raise ModelUnavailable("Model loading timed out. Check data/model.log.")
        except BaseException as exc:
            await self._stop()
            if not isinstance(exc, asyncio.CancelledError):
                self.state = "error"
                self.error = str(exc)
            raise

    async def _stop(self):
        self.state = "unloading"
        process = self.process or self._find_process()
        if process:
            try:
                process.terminate()
                try:
                    await asyncio.to_thread(process.wait, timeout=10)
                except psutil.TimeoutExpired:
                    process.kill()
                    await asyncio.to_thread(process.wait, timeout=5)
            except psutil.NoSuchProcess:
                pass
        self.process = None
        if self._popen:
            self._popen.poll()
        self._popen = None
        self.state = "unloaded"
        self.error = None

    @asynccontextmanager
    async def lease(self, *, scheduled=False):
        acquired = False
        try:
            async with self._lock:
                if not self.desired_loaded and not scheduled:
                    raise ModelUnavailable("encore is unloaded. An admin can load the model.")
                self.leases += 1
                acquired = True
                await self._ensure_ready()
            yield
        finally:
            if acquired:
                async with self._lock:
                    self.leases -= 1
                    if self.leases == 0 and not self.desired_loaded:
                        await self._stop()

    async def close(self):
        if self._operation and not self._operation.done():
            self._operation.cancel()
            await asyncio.gather(self._operation, return_exceptions=True)
        async with self._lock:
            await self._stop()


manager = ModelManager()
