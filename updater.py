import asyncio
import json
from dataclasses import dataclass, field
from typing import Any
from database import ModDatabase
from profile_manager import ProfileManager
from smapi_client import SmapiClient, ModUpdateInfo
from github_downloader import GitHubDownloader


@dataclass
class PendingNexusDownload:
    """Faz 3'teki Userscript + Localhost köprüsüne iletilecek Nexus indirme görevi."""
    unique_id: str
    name: str
    nexus_id: int
    installed_version: str | None
    target_version: str | None
    update_url: str | None


@dataclass
class UpdateSummary:
    checked_count: int = 0
    up_to_date_count: int = 0
    updated_via_github: list[str] = field(default_factory=list)
    pending_nexus_queue: list[PendingNexusDownload] = field(default_factory=list)
    failed_mods: dict[str, str] = field(default_factory=dict)


class ModUpdater:
    """
    Profildeki modları SMAPI Web API ile topluca kontrol eden,
    GitHub'da olanları sıfır etkileşimle güncelleyen ve Nexus'ta olanları
    Faz 3 yerel köprüsü için kuyruğa hazırlayan orkestrasyon sınıfı.
    """

    def __init__(
        self,
        db: ModDatabase,
        profile_manager: ProfileManager,
        smapi_client: SmapiClient | None = None,
        gh_downloader: GitHubDownloader | None = None,
    ) -> None:
        self.db = db
        self.profile_manager = profile_manager
        self.smapi = smapi_client or SmapiClient()
        self.gh = gh_downloader or GitHubDownloader()

    async def check_profile_updates(self, profile_name: str) -> dict[str, ModUpdateInfo]:
        """Seçili profildeki tüm modları tek bir SMAPI API isteğiyle sorgular."""
        db_mods = self.db.get_profile_mods(profile_name)
        if not db_mods:
            return {}

        payload: list[dict[str, Any]] = []
        for mod in db_mods:
            update_keys: list[str] = []
            if mod.get("update_keys_json"):
                try:
                    update_keys = json.loads(mod["update_keys_json"])
                except Exception:
                    update_keys = []

            payload.append(
                {
                    "id": mod["unique_id"],
                    "installedVersion": mod["version"],
                    "updateKeys": update_keys,
                }
            )

        return await self.smapi.check_mods_async(payload)

    async def auto_update_profile(self, profile_name: str, redeploy: bool = True) -> UpdateSummary:
        """
        Profildeki güncellemeleri kontrol eder:
        1. GitHub deposu bulunan modları doğrudan indirir, havuza kurar ve profili yeni sürüme geçirir.
        2. Sadece Nexus üzerinde bulunan modları Faz 3 köprüsü için kuyruğa (`pending_nexus_queue`) ekler.
        """
        summary = UpdateSummary()
        db_mods = self.db.get_profile_mods(profile_name)
        if not db_mods:
            return summary

        mod_lookup = {m["unique_id"].lower(): m for m in db_mods}
        update_map = await self.check_profile_updates(profile_name)
        summary.checked_count = len(update_map)

        async with self.gh.create_client(timeout=60.0) as gh_client:
            for unique_id, info in update_map.items():
                local_mod = mod_lookup.get(unique_id.lower())
                if not local_mod:
                    continue

                if not info.has_update:
                    summary.up_to_date_count += 1
                    continue

                # Öncelik 1: GitHub üzerinden doğrudan, beklemesiz güncelleme
                gh_repo = info.github_repo or local_mod.get("github_repo")
                if gh_repo:
                    try:
                        short_name = unique_id.split(".")[-1]
                        archive_path = await self.gh.download_from_repo(
                            gh_repo,
                            preferred_mod_name=short_name,
                            client=gh_client,
                        )
                        was_enabled = bool(local_mod.get("enabled", 1))
                        installed_manifests = await asyncio.to_thread(
                            self.profile_manager.install_from_archive,
                            archive_path,
                            profile_name,
                        )
                        # Modun etkin/pasif durumunu koru
                        for m in installed_manifests:
                            self.db.set_profile_mod(
                                profile_name, m.unique_id, m.version, enabled=was_enabled
                            )
                        summary.updated_via_github.append(
                            f"{local_mod['name']} ({info.installed_version} -> {info.latest_version})"
                        )
                        continue
                    except Exception as exc:
                        # GitHub indirmesi başarısız olursa ve Nexus ID varsa Nexus kuyruğuna düşür
                        if not (info.nexus_id or local_mod.get("nexus_id")):
                            summary.failed_mods[unique_id] = str(exc)
                            continue

                # Öncelik 2: Nexus Mods kuyruğuna ekle (Faz 3 Userscript Köprüsü için)
                nexus_id = info.nexus_id or local_mod.get("nexus_id")
                if nexus_id:
                    summary.pending_nexus_queue.append(
                        PendingNexusDownload(
                            unique_id=local_mod["unique_id"],
                            name=local_mod["name"],
                            nexus_id=int(nexus_id),
                            installed_version=info.installed_version,
                            target_version=info.latest_version,
                            update_url=info.update_url
                            or f"https://www.nexusmods.com/stardewvalley/mods/{nexus_id}?tab=files",
                        )
                    )
                else:
                    summary.failed_mods[unique_id] = "Geçerli bir GitHub veya Nexus indirme kaynağı bulunamadı."

        # GitHub'dan güncellenen mod varsa ve oyun dizini tanımlıysa Symlink'leri yenile
        if summary.updated_via_github and redeploy and self.profile_manager.game_path:
            await asyncio.to_thread(self.profile_manager.deploy_profile, profile_name)

        return summary
