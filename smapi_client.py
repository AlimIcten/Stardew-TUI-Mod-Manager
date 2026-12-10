import json
from dataclasses import dataclass, field
from typing import Any
import httpx

SMAPI_API_URL = "https://smapi.io/api/v3.0/mods"


@dataclass
class ModUpdateInfo:
    unique_id: str
    installed_version: str | None
    canonical_id: str | None = None
    latest_version: str | None = None
    update_url: str | None = None
    has_update: bool = False
    github_repo: str | None = None
    nexus_id: int | None = None
    compatibility_status: str | None = None
    compatibility_summary: str | None = None
    errors: list[str] = field(default_factory=list)


class SmapiClient:
    """
    SMAPI Resmi Web API (https://smapi.io/api/v3.0/mods) istemcisi.
    API anahtarı gerektirmeden tek bir POST isteğiyle yüzlerce modun
    güncel sürümünü, uyumluluk durumunu ve GitHub/Nexus kaynaklarını sorgular.
    """

    def __init__(self, api_version: str | None = None, game_version: str | None = None) -> None:
        from config import load_settings

        settings = load_settings()
        self.api_version = api_version or str(settings.get("smapi_version") or "4.1.0")
        self.game_version = game_version or str(settings.get("game_version") or "1.6.14")

    async def check_mods_async(self, mods_payload: list[dict[str, Any]]) -> dict[str, ModUpdateInfo]:
        """
        Verilen mod listesini SMAPI API'sine gönderir ve sonuçları UniqueID bazlı döndürür.
        mods_payload elemanları:
        {
            "id": "Pathoschild.ContentPatcher",
            "installedVersion": "2.4.0",  # Opsiyonel
            "updateKeys": ["Nexus:1915", "GitHub:Pathoschild/StardewMods"]  # Opsiyonel
        }
        """
        if not mods_payload:
            return {}

        request_body = {
            "mods": mods_payload,
            "apiVersion": self.api_version,
            "gameVersion": self.game_version,
            "platform": "Linux",
            "includeExtendedMetadata": True,
        }

        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.post(SMAPI_API_URL, json=request_body)
            response.raise_for_status()
            raw_results = response.json()

        results: dict[str, ModUpdateInfo] = {}
        installed_map = {m["id"].lower(): m.get("installedVersion") for m in mods_payload}

        for item in raw_results:
            mod_id = item.get("id", "")
            installed_ver = installed_map.get(mod_id.lower())
            suggested = item.get("suggestedUpdate") or {}
            metadata = item.get("metadata") or {}
            compat = metadata.get("compatibility") or {}

            latest_ver = suggested.get("version")
            update_url = suggested.get("url")

            # Eğer installedVersion verilmemişse (yeni kurulacak mod paketi sorgusu),
            # metadata içindeki main sürüm bilgisini yedek olarak al
            if not latest_ver and metadata.get("main"):
                latest_ver = metadata["main"].get("version")
                update_url = metadata["main"].get("url")

            meta_ids = metadata.get("id") or []
            canonical_id = str(meta_ids[0]).strip() if isinstance(meta_ids, list) and meta_ids else None

            results[mod_id] = ModUpdateInfo(
                unique_id=mod_id,
                installed_version=installed_ver,
                canonical_id=canonical_id,
                latest_version=latest_ver,
                update_url=update_url,
                has_update=bool(suggested.get("version")),
                github_repo=metadata.get("gitHubRepo"),
                nexus_id=metadata.get("nexusID"),
                compatibility_status=compat.get("status"),
                compatibility_summary=compat.get("summary"),
                errors=item.get("errors", []),
            )

        return results

    def check_profile_mods_sync(self, db_mods: list[dict[str, Any]]) -> dict[str, ModUpdateInfo]:
        """Veritabanından gelen profil mod listesini senkron olarak sorgular."""
        import asyncio

        payload = []
        for mod in db_mods:
            update_keys = []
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

        return asyncio.run(self.check_mods_async(payload))
