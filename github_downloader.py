import re
from pathlib import Path
import httpx
from config import DOWNLOADS_DIR, ensure_directories, load_settings


class GitHubDownloader:
    """
    Açık kaynaklı Stardew Valley modlarını (GitHub Releases) Nexus'a uğramadan,
    bekleme süresi ve reklam olmadan doğrudan indiren motor.
    """

    def __init__(self, github_token: str | None = None) -> None:
        ensure_directories()
        self._explicit_token = github_token

    def _build_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "Stardew-TUI-Mod-Manager/0.3.0 (Linux)",
        }
        token = self._explicit_token or str(load_settings().get("github_token") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def resolve_release_asset_url(
        self, repo: str, preferred_mod_name: str | None = None
    ) -> tuple[str, str]:
        """
        Verilen 'Owner/Repo' (örn: 'Pathoschild/StardewMods' veya 'spacechase0/SpaceCore')
        için en son GitHub Release içindeki derlenmiş .zip paketinin indirme adresini bulur.
        Dönüş: (download_url, filename)
        """
        api_url = f"https://api.github.com/repos/{repo}/releases/latest"
        async with httpx.AsyncClient(headers=self._build_headers(), follow_redirects=True, timeout=20.0) as client:
            resp = await client.get(api_url)
            resp.raise_for_status()
            release_data = resp.json()

        assets = release_data.get("assets", [])
        zip_assets = [
            a for a in assets if a.get("name", "").lower().endswith(".zip")
        ]

        if not zip_assets:
            raise ValueError(f"GitHub deposunda ({repo}) indirilebilir bir .zip sürüm paketi bulunamadı.")

        # Eğer tek bir repo içinde birden fazla mod yayınlanıyorsa (örn: Pathoschild/StardewMods),
        # mod adına veya UniqueID'nin son kısmına uyan .zip dosyasını seç
        if preferred_mod_name and len(zip_assets) > 1:
            clean_target = re.sub(r"[^a-z0-9]", "", preferred_mod_name.lower())
            for asset in zip_assets:
                clean_asset = re.sub(r"[^a-z0-9]", "", asset["name"].lower())
                if clean_target in clean_asset:
                    return asset["browser_download_url"], asset["name"]

        # Aksi halde ilk .zip asset'ini döndür (SMAPI için 'for-developers' olmayanı tercih et)
        for asset in zip_assets:
            if "for-developers" not in asset["name"].lower():
                return asset["browser_download_url"], asset["name"]

        chosen = zip_assets[0]
        return chosen["browser_download_url"], chosen["name"]

    async def download_file(self, url: str, filename: str | None = None) -> Path:
        """Verilen doğrudan URL'yi ~/.cache/stardew-tui/downloads/ altına akışlı (stream) indirir."""
        ensure_directories()
        if not filename:
            filename = url.split("/")[-1].split("?")[0] or "mod_archive.zip"
            if not filename.endswith(".zip"):
                filename += ".zip"

        dest_path = DOWNLOADS_DIR / filename

        async with httpx.AsyncClient(headers=self._build_headers(), follow_redirects=True, timeout=60.0) as client:
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                with dest_path.open("wb") as f:
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        f.write(chunk)

        return dest_path

    async def download_from_repo(
        self, repo: str, preferred_mod_name: str | None = None
    ) -> Path:
        """GitHub 'Owner/Repo' bilgisinden en güncel sürümü bulup indirir."""
        download_url, filename = await self.resolve_release_asset_url(repo, preferred_mod_name)
        return await self.download_file(download_url, filename)
