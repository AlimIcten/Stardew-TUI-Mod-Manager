import asyncio
import json
import re
import subprocess
import threading
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable
import urllib.parse
import httpx

from config import DOWNLOADS_DIR, ensure_directories


@dataclass
class BridgeDownloadTask:
    """Tarayıcıdaki Userscript tarafından CDN bağlantısı çözülecek tekil Nexus görevi."""
    task_id: str
    unique_id: str
    name: str
    nexus_id: int
    file_id: int | None = None
    status: str = "pending"  # pending | processing | resolved | downloading | completed | failed
    download_url: str | None = None
    local_archive: Path | None = None
    error: str | None = None


class _BridgeQueueState:
    """HTTP işleyicisi ile asenkron Python döngüsü arasındaki iş parçacığı güvenli (thread-safe) durum."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.tasks: dict[str, BridgeDownloadTask] = {}
        self.pending_order: list[str] = []

    def add_task(
        self, unique_id: str, name: str, nexus_id: int, file_id: int | None = None
    ) -> BridgeDownloadTask:
        with self.lock:
            task_id = uuid.uuid4().hex[:10]
            task = BridgeDownloadTask(
                task_id=task_id,
                unique_id=unique_id,
                name=name,
                nexus_id=int(nexus_id),
                file_id=int(file_id) if file_id else None,
            )
            self.tasks[task_id] = task
            self.pending_order.append(task_id)
            return task

    def pop_next_pending(self) -> BridgeDownloadTask | None:
        with self.lock:
            while self.pending_order:
                tid = self.pending_order.pop(0)
                task = self.tasks.get(tid)
                if task and task.status == "pending":
                    task.status = "processing"
                    return task
            return None

    def mark_resolved(
        self,
        task_id: str,
        success: bool,
        download_url: str | None = None,
        file_id: int | None = None,
        error: str | None = None,
    ) -> BridgeDownloadTask | None:
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                return None
            if file_id:
                task.file_id = int(file_id)
            if success and download_url:
                task.download_url = download_url
                task.status = "resolved"
            else:
                task.error = error or "Bilinmeyen Userscript hatası"
                task.status = "failed"
            return task


class _BridgeHTTPHandler(BaseHTTPRequestHandler):
    """127.0.0.1:19230 üzerinde Userscript ile JSON alışverişi yapan HTTP işleyicisi."""

    state: _BridgeQueueState

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "https://www.nexusmods.com")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "https://www.nexusmods.com")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/api/status":
            with self.state.lock:
                pending_count = sum(1 for t in self.state.tasks.values() if t.status == "pending")
            self._send_json(200, {"running": True, "pending_count": pending_count})
            return

        if parsed.path == "/api/next-task":
            task = self.state.pop_next_pending()
            if not task:
                self._send_json(200, {"has_task": False})
            else:
                self._send_json(
                    200,
                    {
                        "has_task": True,
                        "task": {
                            "task_id": task.task_id,
                            "unique_id": task.unique_id,
                            "name": task.name,
                            "nexus_id": task.nexus_id,
                            "file_id": task.file_id,
                        },
                    },
                )
            return

        self._send_json(404, {"error": "Not found"})

    MAX_BODY_BYTES = 1_048_576  # 1 MiB

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/api/resolve-task":
            try:
                length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                self._send_json(400, {"ok": False, "error": "Geçersiz Content-Length"})
                return
            if length < 0 or length > self.MAX_BODY_BYTES:
                self._send_json(413, {"ok": False, "error": "İstek gövdesi çok büyük"})
                return

            raw_body = self.rfile.read(length).decode("utf-8", errors="replace")
            try:
                data = json.loads(raw_body)
                dl_url = data.get("download_url")
                if dl_url is not None:
                    dl_parsed = urllib.parse.urlparse(str(dl_url))
                    if dl_parsed.scheme != "https" or not dl_parsed.netloc:
                        self._send_json(400, {"ok": False, "error": "Yalnızca geçerli HTTPS URL kabul edilir"})
                        return

                task = self.state.mark_resolved(
                    task_id=str(data.get("task_id", "")),
                    success=bool(data.get("success")),
                    download_url=dl_url,
                    file_id=data.get("file_id"),
                    error=data.get("error"),
                )
                if not task:
                    self._send_json(404, {"ok": False, "error": "Görev bulunamadı"})
                    return
                self._send_json(200, {"ok": True})
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        self._send_json(404, {"error": "Not found"})

    def log_message(self, format: str, *args: Any) -> None:
        # TUI ekranını kirletmemek için standart HTTP erişim loglarını bastır
        pass


class LocalBridgeServer:
    """
    Tarayıcıdaki Userscript ile haberleşerek Nexus CDN linklerini çözen
    ve çözülen arşivleri çoklu akışla (streaming) indiren yerel köprü motoru.
    """

    def __init__(self, port: int = 19230) -> None:
        ensure_directories()
        self.port = port
        self.state = _BridgeQueueState()
        self._server: HTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.last_error: str | None = None

    @property
    def is_running(self) -> bool:
        return self._server is not None

    def start(self) -> bool:
        if self._server is not None:
            return True

        handler_cls = type(
            "BoundBridgeHandler",
            (_BridgeHTTPHandler,),
            {"state": self.state},
        )
        try:
            HTTPServer.allow_reuse_address = True
            self._server = HTTPServer(("127.0.0.1", self.port), handler_cls)
            self._thread = threading.Thread(
                target=self._server.serve_forever,
                name="stardew-bridge-http",
                daemon=True,
            )
            self._thread.start()
            self.last_error = None
            return True
        except OSError as exc:
            self.last_error = str(exc)
            self._server = None
            self._thread = None
            return False

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
            self._thread = None

    def open_nexus_tab_if_needed(self) -> None:
        """Kullanıcının varsayılan tarayıcısında tek bir Nexus sekmesi açar."""
        try:
            subprocess.Popen(
                ["xdg-open", "https://www.nexusmods.com/stardewvalley"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception:
            pass

    async def _download_cdn_stream(self, task: BridgeDownloadTask) -> Path:
        """Userscript tarafından çözülen CDN bağlantısını ~/.cache/stardew-tui/downloads/ altına indirir."""
        assert task.download_url is not None
        ensure_directories()

        parsed = urllib.parse.urlparse(task.download_url)
        raw_name = Path(urllib.parse.unquote(parsed.path)).name
        safe_prefix = re.sub(r"[^a-zA-Z0-9_.-]", "_", task.unique_id)
        if not raw_name.lower().endswith(".zip"):
            raw_name = f"{safe_prefix}_{task.nexus_id}.zip"
        else:
            raw_name = f"{safe_prefix}_{raw_name}"

        dest_path = DOWNLOADS_DIR / raw_name
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Stardew-TUI/0.3.0",
            "Referer": "https://www.nexusmods.com/",
        }

        async with httpx.AsyncClient(headers=headers, follow_redirects=True, timeout=180.0) as client:
            async with client.stream("GET", task.download_url) as resp:
                resp.raise_for_status()
                with dest_path.open("wb") as f:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        f.write(chunk)

        return dest_path

    async def resolve_and_download_batch(
        self,
        items: list[dict[str, Any]],
        on_progress: Callable[[BridgeDownloadTask], None] | None = None,
        timeout_per_mod: float = 90.0,
        open_browser: bool = True,
    ) -> list[BridgeDownloadTask]:
        """
        Verilen mod listesini kuyruğa ekler, Userscript'in CDN linklerini çözmesini bekler
        ve çözülen her modu anında arka planda indirir.
        items elemanları: {"unique_id": str, "name": str, "nexus_id": int, "file_id": int | None}
        """
        if not items:
            return []

        self.start()
        created_tasks: list[BridgeDownloadTask] = []
        for item in items:
            t = self.state.add_task(
                unique_id=item["unique_id"],
                name=item.get("name") or item["unique_id"],
                nexus_id=int(item["nexus_id"]),
                file_id=item.get("file_id"),
            )
            created_tasks.append(t)

        if open_browser:
            self.open_nexus_tab_if_needed()

        active_downloads: dict[str, asyncio.Task[None]] = {}

        async def _handle_download(task_obj: BridgeDownloadTask) -> None:
            task_obj.status = "downloading"
            if on_progress:
                on_progress(task_obj)
            try:
                archive_path = await self._download_cdn_stream(task_obj)
                task_obj.local_archive = archive_path
                task_obj.status = "completed"
            except Exception as exc:
                task_obj.error = f"İndirme hatası: {exc}"
                task_obj.status = "failed"
            if on_progress:
                on_progress(task_obj)

        total_deadline = asyncio.get_event_loop().time() + (timeout_per_mod * max(1, len(created_tasks)))

        while True:
            all_done = True
            for t in created_tasks:
                if t.status == "resolved" and t.task_id not in active_downloads:
                    active_downloads[t.task_id] = asyncio.create_task(_handle_download(t))

                if t.status not in ("completed", "failed"):
                    all_done = False

            if all_done:
                break

            if asyncio.get_event_loop().time() > total_deadline:
                for t in created_tasks:
                    if t.status not in ("completed", "failed"):
                        t.status = "failed"
                        t.error = "Zaman aşımı: Tarayıcıdaki Userscript yanıt vermedi."
                break

            await asyncio.sleep(0.5)

        if active_downloads:
            await asyncio.gather(*active_downloads.values(), return_exceptions=True)

        return created_tasks
