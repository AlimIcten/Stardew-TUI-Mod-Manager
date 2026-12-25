import re
from pathlib import Path
import httpx
from config import DOWNLOADS_DIR, ensure_directories, load_settings, safe_child_path, sanitize_path_component


def _clean_match_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _extract_non_dev_zips(release_data: dict) -> list[dict]:
    assets = release_data.get("assets") or []
    return [
        a
        for a in assets
        if a.get("name", "").lower().endswith(".zip")
        and "for-developers" not in a.get("name", "").lower()
    ]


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

    def create_client(self, timeout: float = 60.0) -> httpx.AsyncClient:
        """Çoklu GitHub istekleri arasında paylaşılabilecek bir httpx.AsyncClient oluşturur."""
        return httpx.AsyncClient(
            headers=self._build_headers(),
            follow_redirects=True,
            timeout=timeout,
        )

    async def resolve_release_asset_url(
        self,
        repo: str,
        preferred_mod_name: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[str, str]:
        """
        Verilen 'Owner/Repo' (örn: 'Pathoschild/StardewMods' veya 'spacechase0/SpaceCore')
        için uygun GitHub Release içindeki derlenmiş .zip paketinin indirme adresini bulur.
        Çoklu mod barındıran monorepo'larda yanlış modun indirilmesini engeller.
        Dönüş: (download_url, filename)
        """
        owns_client = client is None
        http_client = client if client is not None else self.create_client(timeout=20.0)

        try:
            if preferred_mod_name and preferred_mod_name.strip():
                clean_target = _clean_match_name(preferred_mod_name)
                api_url = f"https://api.github.com/repos/{repo}/releases?per_page=30"
                resp = await http_client.get(api_url)
                resp.raise_for_status()
                raw_releases = resp.json()
                releases = [
                    r
                    for r in (raw_releases if isinstance(raw_releases, list) else [])
                    if not r.get("draft") and not r.get("prerelease")
                ]

                if not releases:
                    raise ValueError(
                        f"GitHub deposunda ({repo}) kararlı sürüm (release) bulunamadı."
                    )

                # 1. Geçiş: 'for-developers' hariç .zip asset adında doğrudan eşleşme ara
                for rel in releases:
                    zip_assets = _extract_non_dev_zips(rel)
                    for asset in zip_assets:
                        if clean_target and clean_target in _clean_match_name(asset["name"]):
                            return asset["browser_download_url"], asset["name"]

                # 2. Geçiş: Tekil .zip içeren sürümün tag veya başlık adında eşleşme ara
                for rel in releases:
                    zip_assets = _extract_non_dev_zips(rel)
                    if len(zip_assets) != 1:
                        continue
                    tag_clean = _clean_match_name(str(rel.get("tag_name") or ""))
                    rel_name_clean = _clean_match_name(str(rel.get("name") or ""))
                    if clean_target and (clean_target in tag_clean or clean_target in rel_name_clean):
                        chosen = zip_assets[0]
                        return chosen["browser_download_url"], chosen["name"]

                # 3. Geçiş: Yalnızca tek-modlu depo (repo adı eşleşiyorsa ve sürüm tek .zip içeriyorsa)
                repo_short = _clean_match_name(repo.split("/")[-1])
                latest_zips = _extract_non_dev_zips(releases[0])
                if (
                    clean_target
                    and repo_short
                    and (clean_target in repo_short or repo_short in clean_target)
                    and len(latest_zips) == 1
                ):
                    # Birden fazla farklı mod adına sahip monorepo olmadığından emin ol
                    distinct_prefixes = set()
                    for rel in releases[:5]:
                        for a in _extract_non_dev_zips(rel):
                            prefix = re.split(r"[-_.\s]\d", a["name"], maxsplit=1)[0]
                            cleaned_prefix = _clean_match_name(prefix)
                            if cleaned_prefix:
                                distinct_prefixes.add(cleaned_prefix)
                    if len(distinct_prefixes) <= 1:
                        chosen = latest_zips[0]
                        return chosen["browser_download_url"], chosen["name"]

                raise ValueError(
                    f"GitHub deposunda ({repo}) '{preferred_mod_name}' ile eşleşen bir .zip sürüm paketi bulunamadı."
                )

            # preferred_mod_name belirtilmediyse en güncel sürümün ilk non-dev .zip paketini seç
            api_url = f"https://api.github.com/repos/{repo}/releases/latest"
            resp = await http_client.get(api_url)
            resp.raise_for_status()
            release_data = resp.json()

            non_dev_zips = _extract_non_dev_zips(release_data)
            if non_dev_zips:
                chosen = non_dev_zips[0]
                return chosen["browser_download_url"], chosen["name"]

            all_zips = [
                a for a in (release_data.get("assets") or []) if a.get("name", "").lower().endswith(".zip")
            ]
            if not all_zips:
                raise ValueError(
                    f"GitHub deposunda ({repo}) indirilebilir bir .zip sürüm paketi bulunamadı."
                )
            chosen = all_zips[0]
            return chosen["browser_download_url"], chosen["name"]
        finally:
            if owns_client:
                await http_client.aclose()

    async def download_file(
        self,
        url: str,
        filename: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> Path:
        """Verilen doğrudan URL'yi ~/.cache/stardew-tui/downloads/ altına akışlı (stream) indirir."""
        ensure_directories()
        if not filename:
            filename = url.split("/")[-1].split("?")[0] or "mod_archive.zip"
            if not filename.endswith(".zip"):
                filename += ".zip"

        safe_name = sanitize_path_component(Path(filename).name, fallback="mod_archive.zip")
        dest_path = safe_child_path(DOWNLOADS_DIR, safe_name)

        owns_client = client is None
        http_client = client if client is not None else self.create_client(timeout=60.0)
        try:
            async with http_client.stream("GET", url) as response:
                response.raise_for_status()
                with dest_path.open("wb") as f:
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        f.write(chunk)
        finally:
            if owns_client:
                await http_client.aclose()

        return dest_path

    async def download_from_repo(
        self,
        repo: str,
        preferred_mod_name: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> Path:
        """GitHub 'Owner/Repo' bilgisinden en güncel sürümü bulup indirir."""
        owns_client = client is None
        http_client = client if client is not None else self.create_client(timeout=60.0)
        try:
            download_url, filename = await self.resolve_release_asset_url(
                repo, preferred_mod_name=preferred_mod_name, client=http_client
            )
            return await self.download_file(download_url, filename, client=http_client)
        finally:
            if owns_client:
                await http_client.aclose()
