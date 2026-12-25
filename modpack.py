import asyncio
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from config import sanitize_path_component, validate_profile_name, validate_unique_id
from database import ModDatabase
from profile_manager import ProfileManager
from smapi_client import SmapiClient
from github_downloader import GitHubDownloader
from bridge import LocalBridgeServer, BridgeDownloadTask
from collection_import import fetch_collection_as_modpack_async


@dataclass
class ModpackEntry:
    unique_id: str
    name: str = ""
    nexus_id: int | None = None
    file_id: int | None = None
    github_repo: str | None = None
    version: str | None = None
    enabled: bool = True


@dataclass
class ModpackInstallReport:
    pack_name: str
    profile_name: str
    total_mods: int = 0
    reused_from_pool: list[str] = field(default_factory=list)
    installed_from_github: list[str] = field(default_factory=list)
    installed_from_nexus: list[str] = field(default_factory=list)
    failed_mods: dict[str, str] = field(default_factory=dict)


class ModpackManager:
    """
    Seçilen bir mod paketi (.json) içindeki tüm modları:
    1) Önce yerel mod havuzunda (mods_pool) kontrol eden,
    2) Eksikleri SMAPI Web API ile zenginleştirip GitHub'da olanları doğrudan indiren,
    3) Geriye kalan Nexus modlarını Userscript + Localhost Köprüsü üzerinden
       otomatik indirip seçili profile kuran ve Symlink ile dağıtan motor.
    """

    def __init__(
        self,
        db: ModDatabase,
        profile_manager: ProfileManager,
        bridge_server: LocalBridgeServer,
        smapi_client: SmapiClient | None = None,
        gh_downloader: GitHubDownloader | None = None,
    ) -> None:
        self.db = db
        self.profile_manager = profile_manager
        self.bridge = bridge_server
        self.smapi = smapi_client or SmapiClient()
        self.gh = gh_downloader or GitHubDownloader()

    @staticmethod
    def parse_modpack_file(pack_path: Path) -> tuple[str, str, list[ModpackEntry]]:
        """
        Mod paketi JSON dosyasını okur.
        Dönüş: (pack_name, target_profile_name, entries)
        """
        raw = json.loads(pack_path.read_text(encoding="utf-8-sig"))
        pack_name = str(raw.get("name") or pack_path.stem).strip()
        raw_profile = raw.get("profile")
        if raw_profile is not None and str(raw_profile).strip():
            profile_name = validate_profile_name(str(raw_profile))
        else:
            derived = re.sub(r"[^a-zA-Z0-9._@-]+", "_", pack_name.lower()).strip("._") or "modpack"
            profile_name = validate_profile_name(sanitize_path_component(derived, fallback="modpack"))

        entries: list[ModpackEntry] = []
        for item in raw.get("mods", []):
            uid = str(item.get("unique_id") or item.get("id") or "").strip()
            if not uid:
                continue
            validate_unique_id(uid)
            entries.append(
                ModpackEntry(
                    unique_id=uid,
                    name=str(item.get("name") or uid).strip(),
                    nexus_id=int(item["nexus_id"]) if item.get("nexus_id") else None,
                    file_id=int(item["file_id"]) if item.get("file_id") else None,
                    github_repo=item.get("github_repo"),
                    version=item.get("version"),
                    enabled=bool(item.get("enabled", True)),
                )
            )

        return pack_name, profile_name, entries

    def _find_in_local_pool(
        self,
        unique_id: str,
        min_version: str | None = None,
        canonical_id: str | None = None,
        nexus_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """
        Mod zaten yerel havuzda (mods_pool) yüklüyse tekrar indirmemek için bilgilerini döndürür.
        Gerçek SMAPI UniqueID veya Nexus Collection geçici ID'leri için canonical_id/nexus_id destekler.
        """
        candidate_ids = [unique_id]
        if canonical_id and canonical_id.lower() != unique_id.lower():
            candidate_ids.append(canonical_id)

        with self.db._connect() as conn:
            for cid in candidate_ids:
                if min_version:
                    row = conn.execute(
                        "SELECT * FROM mods WHERE LOWER(unique_id) = LOWER(?) AND version = ?",
                        (cid, min_version),
                    ).fetchone()
                    if row and Path(row["pool_path"]).exists():
                        return [dict(row)]

                row = conn.execute(
                    "SELECT * FROM mods WHERE LOWER(unique_id) = LOWER(?) ORDER BY installed_at DESC LIMIT 1",
                    (cid,),
                ).fetchone()
                if row and Path(row["pool_path"]).exists():
                    return [dict(row)]

            # Eğer Nexus Collection'dan gelen geçici ID (Nexus.<file_id>...) ise ve nexus_id + sürüm eşleşiyorsa
            if nexus_id and unique_id.startswith("Nexus."):
                if min_version:
                    rows = conn.execute(
                        "SELECT * FROM mods WHERE nexus_id = ? AND version = ?",
                        (nexus_id, min_version),
                    ).fetchall()
                    valid = [dict(r) for r in rows if Path(r["pool_path"]).exists()]
                    if valid:
                        return valid

        return []

    async def install_from_nexus_collection(
        self,
        url_or_slug: str,
        target_profile: str | None = None,
        deploy_after: bool = True,
        on_status: Callable[[str], None] | None = None,
    ) -> tuple[Path, ModpackInstallReport]:
        """
        Nexus Collection URL veya slug bilgisinden koleksiyonu doğrudan GraphQL ile çeker,
        modpack.json olarak kaydeder ve hemen hedef profile kurar.
        """
        if on_status:
            on_status(f"[Nexus Koleksiyonu] '{url_or_slug}' GraphQL API üzerinden çekiliyor...")
        pack_path = await fetch_collection_as_modpack_async(url_or_slug)
        if on_status:
            on_status(f"[Nexus Koleksiyonu] Liste kaydedildi: {pack_path.name}. Kurulum başlatılıyor...")
        report = await self.install_modpack(
            pack_path=pack_path,
            target_profile=target_profile,
            deploy_after=deploy_after,
            on_status=on_status,
        )
        return pack_path, report

    async def install_modpack(
        self,
        pack_path: Path,
        target_profile: str | None = None,
        deploy_after: bool = True,
        on_status: Callable[[str], None] | None = None,
    ) -> ModpackInstallReport:
        """
        Mod paketindeki tüm modları uçtan uca otomatik indirir, kurar ve profile bağlar.
        """
        pack_name, default_profile, entries = self.parse_modpack_file(pack_path)
        profile_name = validate_profile_name(target_profile) if target_profile else default_profile
        self.db.create_profile(profile_name)

        report = ModpackInstallReport(
            pack_name=pack_name,
            profile_name=profile_name,
            total_mods=len(entries),
        )

        if not entries:
            return report

        if on_status:
            on_status(f"[{pack_name}] {len(entries)} mod için SMAPI üst verileri sorgulanıyor...")

        # Aynı nexus_id'ye sahip birden fazla dosya (örn: ana mod + opsiyonel yama) var mı?
        nexus_id_counts: dict[int, int] = {}
        for e in entries:
            if e.nexus_id:
                nexus_id_counts[e.nexus_id] = nexus_id_counts.get(e.nexus_id, 0) + 1

        # 1. SMAPI Web API üzerinden tüm modların güncel sürüm ve GitHub/Nexus kaynaklarını tek seferde öğren
        smapi_payload = []
        for e in entries:
            keys: list[str] = []
            if e.nexus_id:
                keys.append(f"Nexus:{e.nexus_id}")
            if e.github_repo:
                keys.append(f"GitHub:{e.github_repo}")
            smapi_payload.append({"id": e.unique_id, "updateKeys": keys})

        smapi_info_map = await self.smapi.check_mods_async(smapi_payload)
        smapi_lookup = {k.lower(): v for k, v in smapi_info_map.items()}

        github_queue: list[ModpackEntry] = []
        nexus_queue: list[ModpackEntry] = []

        # 2. Modları sınıflandır: Havuzda var mı? GitHub'da var mı? Nexus'ta mı?
        for entry in entries:
            info = smapi_lookup.get(entry.unique_id.lower())
            canonical_id = None
            is_single_file_for_nexus = not entry.nexus_id or nexus_id_counts.get(entry.nexus_id, 0) == 1

            if info:
                canonical_id = info.canonical_id if is_single_file_for_nexus else None
                # Eğer modun özel bir file_id'si yoksa veya tekil dosyaysa GitHub/sürüm zenginleştirmesini kullan
                if not entry.github_repo and info.github_repo and is_single_file_for_nexus:
                    entry.github_repo = info.github_repo
                if not entry.nexus_id and info.nexus_id:
                    entry.nexus_id = info.nexus_id
                if not entry.version and info.latest_version:
                    entry.version = info.latest_version

            pooled_mods = self._find_in_local_pool(
                entry.unique_id,
                min_version=entry.version,
                canonical_id=canonical_id,
                nexus_id=entry.nexus_id if is_single_file_for_nexus else None,
            )
            if pooled_mods:
                for pooled in pooled_mods:
                    self.db.set_profile_mod(
                        profile_name,
                        pooled["unique_id"],
                        pooled["version"],
                        enabled=entry.enabled,
                    )
                    report.reused_from_pool.append(f"{pooled['name']} v{pooled['version']}")
                continue

            if entry.github_repo:
                github_queue.append(entry)
            elif entry.nexus_id:
                nexus_queue.append(entry)
            else:
                report.failed_mods[entry.unique_id] = "Ne GitHub ne de Nexus ID bilgisi bulunabildi."

        # 3. GitHub kuyruğundaki modları paralel (Semaphore=4) indir ve kur
        if github_queue:
            sem = asyncio.Semaphore(4)

            async with self.gh.create_client(timeout=60.0) as gh_client:
                async def _download_gh_entry(entry: ModpackEntry) -> None:
                    assert entry.github_repo is not None
                    async with sem:
                        if on_status:
                            on_status(f"[GitHub] İndiriliyor: {entry.name} ({entry.github_repo})...")
                        try:
                            info = smapi_lookup.get(entry.unique_id.lower())
                            target_uid = (info.canonical_id if info and info.canonical_id else entry.unique_id)
                            short_name = target_uid.split(".")[-1]
                            archive_path = await self.gh.download_from_repo(
                                entry.github_repo,
                                preferred_mod_name=short_name,
                                client=gh_client,
                            )
                            installed = await asyncio.to_thread(
                                self.profile_manager.install_from_archive,
                                archive_path,
                                profile_name,
                            )
                            for m in installed:
                                self.db.set_profile_mod(profile_name, m.unique_id, m.version, enabled=entry.enabled)
                            report.installed_from_github.append(entry.name)
                        except Exception as exc:
                            # GitHub başarısız olursa ve Nexus ID varsa Nexus kuyruğuna aktar
                            if entry.nexus_id:
                                nexus_queue.append(entry)
                            else:
                                report.failed_mods[entry.unique_id] = f"GitHub hatası: {exc}"

                await asyncio.gather(*(_download_gh_entry(e) for e in github_queue))

        # 4. Nexus kuyruğundaki modları Localhost + Userscript Köprüsü ile otomatik indir
        if nexus_queue:
            if on_status:
                on_status(
                    f"[Nexus Köprüsü] {len(nexus_queue)} mod tarayıcı köprüsü üzerinden çözülüyor ve indiriliyor..."
                )

            batch_items = [
                {
                    "unique_id": e.unique_id,
                    "name": e.name,
                    "nexus_id": e.nexus_id,
                    "file_id": e.file_id,
                }
                for e in nexus_queue
                if e.nexus_id is not None
            ]
            enabled_lookup = {e.unique_id.lower(): e.enabled for e in nexus_queue}

            def _progress_cb(task: BridgeDownloadTask) -> None:
                if on_status:
                    on_status(f"[Nexus Köprüsü] {task.name} -> {task.status}")

            tasks = await self.bridge.resolve_and_download_batch(
                batch_items, on_progress=_progress_cb, open_browser=True
            )

            for task in tasks:
                if task.status == "completed" and task.local_archive and task.local_archive.exists():
                    try:
                        installed = await asyncio.to_thread(
                            self.profile_manager.install_from_archive,
                            task.local_archive,
                            profile_name,
                        )
                        is_enabled = enabled_lookup.get(task.unique_id.lower(), True)
                        for m in installed:
                            self.db.set_profile_mod(
                                profile_name, m.unique_id, m.version, enabled=is_enabled
                            )
                        report.installed_from_nexus.append(task.name)
                    except Exception as exc:
                        report.failed_mods[task.unique_id] = f"Arşiv kurulum hatası: {exc}"
                else:
                    report.failed_mods[task.unique_id] = task.error or "Nexus indirmesi tamamlanamadı."

        # 5. Profili oyunun Mods/ klasörüne Symlink olarak dağıt
        if deploy_after and self.profile_manager.game_path:
            await asyncio.to_thread(self.profile_manager.deploy_profile, profile_name)

        return report

    def export_profile_to_modpack(self, profile_name: str, output_path: Path) -> Path:
        """Mevcut bir profili tek tıkla kurulabilir modpack.json dosyası olarak dışa aktarır."""
        safe_profile = validate_profile_name(profile_name)
        mods = self.db.get_profile_mods(safe_profile)
        export_data = {
            "name": f"{safe_profile} Modpack",
            "profile": safe_profile,
            "mods": [
                {
                    "unique_id": m["unique_id"],
                    "name": m["name"],
                    "version": m["version"],
                    "nexus_id": m["nexus_id"],
                    "github_repo": m["github_repo"],
                    "enabled": bool(m["enabled"]),
                }
                for m in mods
            ],
        }
        output_path.write_text(
            json.dumps(export_data, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        return output_path
