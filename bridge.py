import asyncio
import hmac
import json
import re
import secrets
import subprocess
import threading
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
import urllib.parse
import httpx

from config import DOWNLOADS_DIR, ensure_directories, safe_child_path, sanitize_path_component

ALLOWED_ORIGINS = frozenset({
    "https://www.nexusmods.com",
    "https://next.nexusmods.com",
})

TRUSTED_DOWNLOAD_ROOT_DOMAINS = ("nexus-cdn.com", "nexusmods.com")
MAX_REDIRECT_HOPS = 5


def is_trusted_nexus_download_url(url: str) -> bool:
    """URL'nin yalnızca güvenilir Nexus HTTPS sunucularını hedeflediğini doğrular."""
    if not isinstance(url, str) or not url.strip():
        return False
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme != "https" or not parsed.netloc:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port not in (None, 443):
        return False
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        return False
    return any(
        hostname == domain or hostname.endswith(f".{domain}")
        for domain in TRUSTED_DOWNLOAD_ROOT_DOMAINS
    )


def validate_nexus_download_url(url: str) -> str:
    """Güvenilir Nexus HTTPS URL'si değilse ValueError fırlatır."""
    if not is_trusted_nexus_download_url(url):
        raise ValueError(
            "Güvenlik hatası: Yalnızca güvenilir Nexus HTTPS alan adlarına (*.nexus-cdn.com, *.nexusmods.com) izin verilir."
        )
    return url.strip()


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

    def pop_next_pending(self) -> dict[str, Any] | None:
        with self.lock:
            while self.pending_order:
                tid = self.pending_order.pop(0)
                task = self.tasks.get(tid)
                if task and task.status == "pending":
                    task.status = "processing"
                    return {
                        "task_id": task.task_id,
                        "unique_id": task.unique_id,
                        "name": task.name,
                        "nexus_id": task.nexus_id,
                        "file_id": task.file_id,
                    }
            return None

    def mark_resolved(
        self,
        task_id: str,
        success: bool,
        download_url: str | None = None,
        file_id: int | None = None,
        error: str | None = None,
    ) -> tuple[BridgeDownloadTask | None, bool]:
        """
        Yalnızca 'processing' durumundaki bir görevi günceller.
        Dönüş: (task_veya_None, güncellendi_mi)
        """
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                return None, False
            if task.status != "processing":
                return task, False
            if file_id:
                task.file_id = int(file_id)
            if success and download_url:
                task.download_url = download_url
                task.status = "resolved"
            else:
                task.error = error or "Bilinmeyen Userscript hatası"
                task.status = "failed"
            return task, True

    def try_start_download(self, task_id: str) -> bool:
        with self.lock:
            task = self.tasks.get(task_id)
            if task and task.status == "resolved":
                task.status = "downloading"
                return True
            return False

    def mark_download_completed(self, task_id: str, archive_path: Path) -> None:
        with self.lock:
            task = self.tasks.get(task_id)
            if task:
                task.local_archive = archive_path
                task.status = "completed"

    def mark_download_failed(self, task_id: str, error: str) -> None:
        with self.lock:
            task = self.tasks.get(task_id)
            if task:
                task.error = error
                task.status = "failed"

    def fail_unresolved_tasks(self, task_ids: list[str], error: str) -> list[BridgeDownloadTask]:
        """Yalnızca 'pending' veya 'processing' durumundaki görevleri zaman aşımına uğratır."""
        failed: list[BridgeDownloadTask] = []
        with self.lock:
            for tid in task_ids:
                task = self.tasks.get(tid)
                if task and task.status in ("pending", "processing"):
                    task.status = "failed"
                    task.error = error
                    failed.append(task)
        return failed

    def get_status(self, task_id: str) -> str | None:
        with self.lock:
            task = self.tasks.get(task_id)
            return task.status if task else None


class _BridgeThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class _BridgeHTTPHandler(BaseHTTPRequestHandler):
    """127.0.0.1:<port> üzerinde Userscript ile JSON alışverişi yapan doğrulanmış HTTP işleyicisi."""

    state: _BridgeQueueState
    bridge_token: str

    MAX_BODY_BYTES = 1_048_576  # 1 MiB
    SOCKET_TIMEOUT_SECONDS = 10.0

    def setup(self) -> None:
        super().setup()
        self.request.settimeout(self.SOCKET_TIMEOUT_SECONDS)

    def _validated_origin_or_reject(self) -> tuple[bool, str | None]:
        """
        Host (DNS rebinding koruması) ve Origin (CORS kısıtlaması) başlıklarını doğrular.
        Geçersizse 403 döndürür ve (False, None) verir.
        """
        actual_port = self.server.server_port
        host = (self.headers.get("Host") or "").strip().lower()
        allowed_hosts = {f"127.0.0.1:{actual_port}", f"localhost:{actual_port}"}
        if host not in allowed_hosts:
            self._send_json(403, {"error": "Forbidden host"}, allow_origin=None)
            return False, None

        raw_origin = self.headers.get("Origin")
        if raw_origin is not None:
            origin = raw_origin.strip()
            if origin not in ALLOWED_ORIGINS:
                self._send_json(403, {"error": "Forbidden origin"}, allow_origin=None)
                return False, None
            return True, origin

        return True, None

    def _require_token(self, allow_origin: str | None) -> bool:
        provided = (self.headers.get("X-Bridge-Token") or "").strip()
        if not provided or not hmac.compare_digest(provided, self.bridge_token):
            self._send_json(
                401,
                {"error": "Unauthorized: geçersiz veya eksik X-Bridge-Token"},
                allow_origin=allow_origin,
            )
            return False
        return True

    def _send_cors_headers(self, allow_origin: str | None) -> None:
        if allow_origin is not None:
            self.send_header("Access-Control-Allow-Origin", allow_origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Bridge-Token")

    def _send_json(
        self,
        status_code: int,
        payload: dict[str, Any],
        *,
        allow_origin: str | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_cors_headers(allow_origin)
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        ok, allow_origin = self._validated_origin_or_reject()
        if not ok:
            return
        self.send_response(204)
        self._send_cors_headers(allow_origin)
        self.end_headers()

    def do_GET(self) -> None:
        ok, allow_origin = self._validated_origin_or_reject()
        if not ok:
            return
        if not self._require_token(allow_origin):
            return

        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/api/status":
            with self.state.lock:
                pending_count = sum(1 for t in self.state.tasks.values() if t.status == "pending")
            self._send_json(
                200,
                {"running": True, "pending_count": pending_count},
                allow_origin=allow_origin,
            )
            return

        if parsed.path == "/api/next-task":
            task_payload = self.state.pop_next_pending()
            if not task_payload:
                self._send_json(200, {"has_task": False}, allow_origin=allow_origin)
            else:
                self._send_json(
                    200,
                    {"has_task": True, "task": task_payload},
                    allow_origin=allow_origin,
                )
            return

        self._send_json(404, {"error": "Not found"}, allow_origin=allow_origin)

    def do_POST(self) -> None:
        ok, allow_origin = self._validated_origin_or_reject()
        if not ok:
            return
        if not self._require_token(allow_origin):
            return

        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/api/resolve-task":
            try:
                length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                self._send_json(
                    400,
                    {"ok": False, "error": "Geçersiz Content-Length"},
                    allow_origin=allow_origin,
                )
                return
            if length < 0 or length > self.MAX_BODY_BYTES:
                self._send_json(
                    413,
                    {"ok": False, "error": "İstek gövdesi çok büyük"},
                    allow_origin=allow_origin,
                )
                return

            raw_body = self.rfile.read(length).decode("utf-8", errors="replace")
            try:
                data = json.loads(raw_body)
                if not isinstance(data, dict):
                    raise ValueError("JSON gövdesi bir nesne olmalıdır")

                dl_url = data.get("download_url")
                validated_dl_url: str | None = None
                if dl_url is not None:
                    try:
                        validated_dl_url = validate_nexus_download_url(str(dl_url))
                    except ValueError as url_exc:
                        self._send_json(
                            400,
                            {"ok": False, "error": str(url_exc)},
                            allow_origin=allow_origin,
                        )
                        return

                task, updated = self.state.mark_resolved(
                    task_id=str(data.get("task_id", "")),
                    success=bool(data.get("success")),
                    download_url=validated_dl_url,
                    file_id=data.get("file_id"),
                    error=data.get("error"),
                )
                if not task:
                    self._send_json(
                        404,
                        {"ok": False, "error": "Görev bulunamadı"},
                        allow_origin=allow_origin,
                    )
                    return
                if not updated:
                    self._send_json(
                        409,
                        {"ok": False, "error": "Görev artık işlenebilir (processing) durumda değil"},
                        allow_origin=allow_origin,
                    )
                    return
                self._send_json(200, {"ok": True}, allow_origin=allow_origin)
            except Exception as exc:
                self._send_json(
                    400,
                    {"ok": False, "error": str(exc)},
                    allow_origin=allow_origin,
                )
            return

        self._send_json(404, {"error": "Not found"}, allow_origin=allow_origin)

    def log_message(self, format: str, *args: Any) -> None:
        # TUI ekranını kirletmemek için standart HTTP erişim loglarını bastır
        pass


class LocalBridgeServer:
    """
    Tarayıcıdaki Userscript ile haberleşerek Nexus CDN linklerini çözen
    ve çözülen arşivleri çoklu akışla (streaming) indiren yerel köprü motoru.
    """

    def __init__(self, port: int = 19230, token: str | None = None) -> None:
        ensure_directories()
        self.port = port
        self.token = token or secrets.token_urlsafe(24)
        self.state = _BridgeQueueState()
        self._server: _BridgeThreadingHTTPServer | None = None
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
            {"state": self.state, "bridge_token": self.token},
        )
        try:
            self._server = _BridgeThreadingHTTPServer(("127.0.0.1", self.port), handler_cls)
            self.port = self._server.server_port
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

    @staticmethod
    def _download_headers() -> dict[str, str]:
        return {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Stardew-TUI/0.3.0",
            "Referer": "https://www.nexusmods.com/",
        }

    async def _download_cdn_stream(
        self,
        task: BridgeDownloadTask,
        client: httpx.AsyncClient | None = None,
    ) -> Path:
        """
        Userscript tarafından çözülen CDN bağlantısını doğrulayarak (yönlendirmeler dahil)
        ~/.cache/stardew-tui/downloads/ altına indirir.
        """
        with self.state.lock:
            download_url = task.download_url
        if not download_url:
            raise ValueError("İndirme URL'si bulunamadı")

        initial_url = validate_nexus_download_url(download_url)
        ensure_directories()

        parsed = urllib.parse.urlparse(initial_url)
        raw_name = Path(urllib.parse.unquote(parsed.path)).name
        safe_prefix = re.sub(r"[^a-zA-Z0-9_.-]", "_", task.unique_id)
        if not raw_name.lower().endswith(".zip"):
            raw_name = f"{safe_prefix}_{task.nexus_id}.zip"
        else:
            raw_name = f"{safe_prefix}_{raw_name}"

        safe_filename = sanitize_path_component(raw_name, fallback=f"{safe_prefix}_{task.nexus_id}.zip")
        dest_path = safe_child_path(DOWNLOADS_DIR, safe_filename)

        async def _stream_with_client(http_client: httpx.AsyncClient) -> Path:
            current_url = initial_url
            for _ in range(MAX_REDIRECT_HOPS + 1):
                validate_nexus_download_url(current_url)
                async with http_client.stream("GET", current_url, follow_redirects=False) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location")
                        if not location:
                            raise ValueError("Yönlendirme yanıtında Location başlığı eksik")
                        next_url = urllib.parse.urljoin(current_url, location)
                        current_url = validate_nexus_download_url(next_url)
                        continue

                    resp.raise_for_status()
                    with dest_path.open("wb") as f:
                        async for chunk in resp.aiter_bytes(chunk_size=65536):
                            f.write(chunk)
                    return dest_path

            raise ValueError(
                f"Güvenlik hatası: En fazla {MAX_REDIRECT_HOPS} yönlendirmeye izin verilir"
            )

        if client is not None:
            return await _stream_with_client(client)

        async with httpx.AsyncClient(
            headers=self._download_headers(),
            follow_redirects=False,
            timeout=180.0,
        ) as owned_client:
            return await _stream_with_client(owned_client)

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
        loop = asyncio.get_running_loop()
        total_deadline = loop.time() + (timeout_per_mod * max(1, len(created_tasks)))

        async with httpx.AsyncClient(
            headers=self._download_headers(),
            follow_redirects=False,
            timeout=180.0,
        ) as shared_client:

            async def _handle_download(task_obj: BridgeDownloadTask) -> None:
                if on_progress:
                    on_progress(task_obj)
                try:
                    archive_path = await self._download_cdn_stream(task_obj, client=shared_client)
                    self.state.mark_download_completed(task_obj.task_id, archive_path)
                except Exception as exc:
                    self.state.mark_download_failed(task_obj.task_id, f"İndirme hatası: {exc}")
                if on_progress:
                    on_progress(task_obj)

            while True:
                all_done = True
                for t in created_tasks:
                    if t.task_id not in active_downloads and self.state.try_start_download(t.task_id):
                        active_downloads[t.task_id] = asyncio.create_task(_handle_download(t))

                    status = self.state.get_status(t.task_id)
                    if status not in ("completed", "failed"):
                        all_done = False

                if all_done:
                    break

                if loop.time() > total_deadline:
                    # Önce yeni çözülenler varsa indirmelerini başlat; yalnızca pending/processing görevleri fail et
                    for t in created_tasks:
                        if t.task_id not in active_downloads and self.state.try_start_download(t.task_id):
                            active_downloads[t.task_id] = asyncio.create_task(_handle_download(t))

                    timed_out = self.state.fail_unresolved_tasks(
                        [t.task_id for t in created_tasks],
                        "Zaman aşımı: Tarayıcıdaki Userscript yanıt vermedi.",
                    )
                    if on_progress:
                        for failed_task in timed_out:
                            on_progress(failed_task)
                    break

                await asyncio.sleep(0.5)

            if active_downloads:
                await asyncio.gather(*active_downloads.values(), return_exceptions=True)

        return created_tasks
