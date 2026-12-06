"""Скрытый движок ComfyUI: запуск дочернего процесса и выполнение API-графов."""
import asyncio
import json
import os
import subprocess
import sys
import time
import uuid

import aiohttp
import psutil

from . import config

NODE_STAGES = {
    "UNETLoader": "Загрузка модели",
    "UnetLoaderGGUF": "Загрузка модели",
    "CLIPLoader": "Загрузка текстового энкодера",
    "VAELoader": "Загрузка VAE",
    "CLIPTextEncode": "Кодирование промпта",
    "VAEEncode": "Кодирование референсов",
    "SamplerCustomAdvanced": "Генерация",
    "KSampler": "Генерация",
    "VAEDecode": "Декодирование",
    "SaveImage": "Сохранение",
    "SaveVideo": "Сохранение",
}


class ComfyError(Exception):
    def __init__(self, msg, oom=False):
        super().__init__(msg)
        self.oom = oom


PID_FILE = config.CACHE / "engine.pid"  # PID движка, запущенного студией

# Порог «живости» за один замер сторожа (раз в PROBE_EVERY секунд).
PROBE_EVERY = 15
CPU_ACTIVE_S = 1.0          # процессорного времени движка за замер
IO_ACTIVE_BYTES = 32 << 20  # прочитано с диска за замер
GPU_ACTIVE_PCT = 20         # загрузка GPU


class Watchdog:
    """Отслеживает признаки работы движка, пока выполняется задача.

    Зависание = нет ни сообщений движка, ни роста журнала, ни процессорного времени,
    ни чтения с диска, ни загрузки GPU. Тяжёлые узлы (декодирование 720p, загрузка
    моделей) молчат в сообщениях, но нагружают процессор, диск или GPU.
    """

    def __init__(self, engine):
        self.engine = engine
        self.last = time.time()
        self.next_probe = 0.0
        self.prev = engine.probe()

    def touch(self):
        self.last = time.time()

    @property
    def idle(self):
        return time.time() - self.last

    async def check(self):
        now = time.time()
        if now < self.next_probe:
            return
        self.next_probe = now + PROBE_EVERY
        cur = self.engine.probe()
        p = self.prev
        busy = (cur["log"] != p["log"]
                or cur["cpu"] - p["cpu"] >= CPU_ACTIVE_S
                or cur["io"] - p["io"] >= IO_ACTIVE_BYTES)
        self.prev = cur
        if not busy and self.idle >= 60:
            busy = (await gpu_utilization() or 0) >= GPU_ACTIVE_PCT
        if busy:
            self.touch()


async def gpu_utilization():
    """Загрузка GPU в процентах через nvidia-smi; None, если узнать не удалось."""
    try:
        p = await asyncio.create_subprocess_exec(
            "nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits",
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        out, _ = await asyncio.wait_for(p.communicate(), 10)
        return int(out.decode().split()[0])
    except (OSError, ValueError, IndexError, asyncio.TimeoutError):
        return None


def _mins(sec):
    return f"{int(sec // 60)} мин" if sec >= 60 else f"{int(sec)} с"


class Cancelled(Exception):
    pass


class ComfyEngine:
    def __init__(self):
        self.proc = None
        self.client_id = "studio-" + uuid.uuid4().hex[:8]
        self.session = None
        self.log_file = None
        self.starting = False
        self.watch = None       # Watchdog выполняющейся задачи
        self.last_restart = None  # {"time", "reason"} — последний принудительный перезапуск

    def own_alive(self):
        return self.proc is not None and self.proc.poll() is None

    def probe(self):
        """Снимок счётчиков активности: размер журнала, процессорное время и чтение с диска процесса движка."""
        snap = {"log": None, "cpu": 0.0, "io": 0}
        try:
            snap["log"] = os.path.getsize(config.LOGS / "comfy.log")
        except OSError:
            pass
        if self.own_alive():
            try:
                root = psutil.Process(self.proc.pid)
                for p in [root] + root.children(recursive=True):
                    try:
                        t = p.cpu_times()
                        snap["cpu"] += t.user + t.system
                        snap["io"] += p.io_counters().read_bytes
                    except psutil.Error:
                        pass
            except psutil.Error:
                pass
        return snap

    def kill(self, reason):
        """Принудительно завершить свой процесс движка; следующая задача запустит его заново."""
        if self.own_alive():
            try:
                for p in psutil.Process(self.proc.pid).children(recursive=True):
                    p.kill()
            except psutil.Error:
                pass
            self.proc.kill()
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                pass
        self.last_restart = {"time": time.time(), "reason": reason}
        with open(config.LOGS / "comfy.log", "ab") as f:
            f.write(f"\n[STUDIO] {time.strftime('%Y-%m-%d %H:%M:%S')} движок остановлен студией: {reason}\n".encode("utf-8"))

    async def state(self):
        """running | busy (занят, не отвечает на API) | not_responding | starting | stopped."""
        if self.starting:
            return "starting"
        if await self.alive():
            return "running"
        if self.watch is not None and self.watch.idle < config.ENGINE_STALL_WARN:
            return "busy"
        if self.own_alive():
            return "not_responding"
        return "stopped"

    def _stalled(self, what):
        idle = self.watch.idle if self.watch else 0
        reason = f"{what}: нет признаков работы {_mins(idle)}"
        if self.own_alive():
            self.kill(reason)
            return ComfyError(f"Движок завис ({reason}). Движок перезапущен, задачу можно повторить.")
        return ComfyError(f"Движок не отвечает ({reason}). Он запущен не студией — перезапустите его вручную.")

    async def _session(self):
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=5))
        return self.session

    async def alive(self):
        try:
            s = await self._session()
            async with s.get(config.COMFY_URL + "/system_stats", timeout=aiohttp.ClientTimeout(total=3)) as r:
                return r.status == 200
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return False

    async def system_stats(self):
        s = await self._session()
        async with s.get(config.COMFY_URL + "/system_stats") as r:
            return await r.json()

    async def ensure_running(self):
        if await self.alive():
            return
        self.starting = True
        try:
            for attempt in range(2):
                try:
                    return await self._start()
                except ComfyError:
                    # свой процесс, который не отвечает, — перезапускаем один раз
                    if attempt or not self.own_alive():
                        raise
                    self.kill("не ответил при запуске за 3 минуты")
        finally:
            self.starting = False

    async def _start(self):
        if self.proc is None or self.proc.poll() is not None:
            self.log_file = open(config.LOGS / "comfy.log", "ab")
            args = [
                sys.executable, "main.py",
                "--listen", "127.0.0.1", "--port", str(config.COMFY_PORT),
                "--lowvram", "--disable-auto-launch", "--disable-api-nodes",
                "--input-directory", str(config.COMFY_INPUT),
                "--output-directory", str(config.COMFY_OUTPUT),
            ]
            flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            self.proc = subprocess.Popen(args, cwd=config.COMFY_DIR, stdout=self.log_file,
                                         stderr=subprocess.STDOUT, creationflags=flags)
            PID_FILE.write_text(str(self.proc.pid))
        deadline = time.time() + 180
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise ComfyError(f"Движок ComfyUI завершился при запуске (код {self.proc.returncode}), см. cache/logs/comfy.log")
            if await self.alive():
                return
            await asyncio.sleep(1)
        raise ComfyError("Движок ComfyUI не ответил за 3 минуты, см. cache/logs/comfy.log")

    def reap_orphan(self):
        """Завершить движок, оставшийся от прошлого запуска студии (окно закрыли без штатной остановки).
        Его задача к этому моменту уже помечена «Прервано перезапуском студии»."""
        try:
            pid = int(PID_FILE.read_text())
        except (OSError, ValueError):
            return
        try:
            p = psutil.Process(pid)
            if "python" in p.name().lower() and any(
                    c.laddr.port == config.COMFY_PORT for c in p.net_connections() if c.status == psutil.CONN_LISTEN):
                for c in p.children(recursive=True):
                    c.kill()
                p.kill()
                p.wait(15)
                with open(config.LOGS / "comfy.log", "ab") as f:
                    f.write(f"\n[STUDIO] {time.strftime('%Y-%m-%d %H:%M:%S')} остановлен движок от прошлого запуска студии (PID {pid})\n".encode("utf-8"))
        except (psutil.Error, OSError):
            pass
        PID_FILE.unlink(missing_ok=True)

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        PID_FILE.unlink(missing_ok=True)
        if self.session and not self.session.closed:
            asyncio.get_event_loop().create_task(self.session.close())

    async def interrupt(self):
        s = await self._session()
        try:
            async with s.post(config.COMFY_URL + "/interrupt", json={}, timeout=aiohttp.ClientTimeout(total=20)) as r:
                await r.read()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass  # не ответил — сторож решит, завис ли движок

    async def free_memory(self):
        """Выгрузить все модели из VRAM. Флаг обрабатывается воркером ComfyUI сразу, если очередь пуста."""
        await self.ensure_running()
        s = await self._session()
        try:
            async with s.post(config.COMFY_URL + "/free", json={"unload_models": True, "free_memory": True},
                              timeout=aiohttp.ClientTimeout(total=120)) as r:
                await r.read()
        except asyncio.TimeoutError:
            if self.own_alive():
                self.kill("не ответил на выгрузку видеопамяти за 2 минуты")
                raise ComfyError("Движок не ответил на выгрузку видеопамяти за 2 минуты и был перезапущен. Задачу можно повторить.")
            raise ComfyError("Движок не ответил на выгрузку видеопамяти за 2 минуты.")
        await asyncio.sleep(2)

    async def run(self, graph, on_progress, is_cancelled):
        """Выполнить API-граф. on_progress(stage, step, total). Возвращает outputs из history."""
        await self.ensure_running()
        self.watch = Watchdog(self)
        try:
            return await self._run(graph, on_progress, is_cancelled)
        finally:
            self.watch = None

    async def _run(self, graph, on_progress, is_cancelled):
        s = await self._session()
        ws_url = config.COMFY_URL.replace("http", "ws") + f"/ws?clientId={self.client_id}"
        # Без heartbeat: во время тяжёлых узлов (VAE 720p) движок может долго не отвечать на ping.
        connect = lambda: asyncio.wait_for(s.ws_connect(ws_url, heartbeat=None, max_msg_size=0), 30)
        try:
            ws = await connect()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            raise self._stalled("не открыл соединение за 30 секунд")
        watch = self.watch
        try:
            try:
                async with s.post(config.COMFY_URL + "/prompt", json={"prompt": graph, "client_id": self.client_id},
                                  timeout=aiohttp.ClientTimeout(total=120)) as r:
                    body = await r.json()
                    if r.status != 200:
                        raise ComfyError(_format_validation_error(body))
            except asyncio.TimeoutError:
                raise self._stalled("не принял задачу за 2 минуты")
            prompt_id = body["prompt_id"]
            watch.touch()
            cancel_sent = False
            quiet = 0.0
            while True:
                await watch.check()
                if watch.idle >= config.ENGINE_STALL_KILL:
                    raise self._stalled("во время выполнения задачи")
                if cancel_sent and watch.idle >= 60:
                    # отмена не дошла до зависшего движка — останавливаем его
                    if self.own_alive():
                        self.kill("не отреагировал на отмену задачи")
                    raise Cancelled()
                if is_cancelled() and not cancel_sent:
                    await self.interrupt()
                    cancel_sent = True
                if ws.closed:
                    # Соединение оборвалось: если процесс жив — переподключаемся, иначе это падение движка.
                    if self.proc is not None and self.proc.poll() is not None:
                        raise ComfyError(f"Движок ComfyUI аварийно завершился (код {self.proc.returncode}), см. cache/logs/comfy.log")
                    await asyncio.sleep(2)
                    try:
                        ws = await connect()
                    except (aiohttp.ClientError, asyncio.TimeoutError):
                        # свой процесс проверяется через poll() выше; чужой (запущенный вручную) — по ответу API
                        if self.proc is None and not await self.alive():
                            raise ComfyError("Движок ComfyUI перестал отвечать, см. cache/logs/comfy.log")
                        continue
                    quiet = 30.0  # сразу сверить историю: сообщения о завершении могли потеряться
                if quiet >= 30.0:
                    quiet = 0.0
                    done = await self._history_status(prompt_id)
                    if done is not None:
                        break
                try:
                    msg = await ws.receive(timeout=1.0)
                except asyncio.TimeoutError:
                    quiet += 1.0
                    continue
                if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR):
                    continue  # обработается веткой ws.closed
                watch.touch()
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue  # бинарные превью
                data = json.loads(msg.data)
                t, d = data.get("type"), data.get("data", {})
                if d.get("prompt_id") not in (None, prompt_id):
                    continue
                if t == "executing" and d.get("node"):
                    cls = graph.get(d["node"], {}).get("class_type", "")
                    on_progress(NODE_STAGES.get(cls, "Обработка"), None, None)
                elif t == "progress":
                    on_progress(None, d.get("value"), d.get("max"))
                elif t == "execution_error":
                    raise ComfyError(_format_exec_error(d), oom=_is_oom(d))
                elif t == "execution_interrupted":
                    raise Cancelled()
                elif t == "execution_success" or (t == "executing" and d.get("node") is None):
                    break
        finally:
            await ws.close()
        # Сообщения о завершении приходят до записи истории (task_done) — ждём, пока она появится.
        hist = {}
        deadline = time.time() + 60
        while True:
            try:
                hist = await self._history(prompt_id)
            except asyncio.TimeoutError:
                hist = {}
            if hist.get("status", {}).get("completed") is not None:
                break
            if time.time() > deadline:
                raise ComfyError("Движок не записал результат задачи в историю за 60 секунд")
            await asyncio.sleep(0.5)
        status = hist.get("status", {})
        if status.get("status_str") == "error":
            for kind, d in status.get("messages", []):
                if kind == "execution_error":
                    raise ComfyError(_format_exec_error(d), oom=_is_oom(d))
                if kind == "execution_interrupted":
                    raise Cancelled()
            raise ComfyError("Движок сообщил об ошибке выполнения")
        if cancel_sent:
            raise Cancelled()
        return hist.get("outputs", {})

    async def _history(self, prompt_id):
        s = await self._session()
        async with s.get(config.COMFY_URL + f"/history/{prompt_id}", timeout=aiohttp.ClientTimeout(total=30)) as r:
            return (await r.json()).get(prompt_id, {})

    async def _history_status(self, prompt_id):
        """None — ещё выполняется; иначе статус из истории движка."""
        try:
            hist = await self._history(prompt_id)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None
        return hist.get("status") if hist.get("status", {}).get("completed") is not None else None


def _is_oom(d):
    return "out of memory" in d.get("exception_message", "").lower() or "OutOfMemory" in d.get("exception_type", "")


def _format_exec_error(d):
    msg = d.get("exception_message", "").strip()
    if _is_oom(d):
        return "Не хватило видеопамяти. Уменьшите разрешение, длительность или число референсов."
    return f"{d.get('node_type', '')}: {msg}"[:1500]


def _format_validation_error(body):
    err = body.get("error", {})
    parts = [err.get("message", "Ошибка проверки графа")]
    for node_id, info in (body.get("node_errors") or {}).items():
        for e in info.get("errors", []):
            parts.append(f"{info.get('class_type', node_id)}: {e.get('message')} {e.get('details', '')}")
    return "; ".join(parts)[:1500]


engine = ComfyEngine()
