import re
import sys
import json
from pathlib import Path
import httpx

GQL_URL = "https://api-router.nexusmods.com/graphql"

COLLECTION_QUERY = """
query CollectionRevisionMods ($revision: Int, $slug: String!, $viewAdultContent: Boolean) {
  collectionRevision (revision: $revision, slug: $slug, viewAdultContent: $viewAdultContent) {
    externalResources { id, name, resourceType, resourceUrl }
    modFiles {
      fileId
      optional
      file {
        fileId
        name
        uri
        size
        version
        date
        mod {
          adult
          modId
          name
          version
          game {
            domainName
            id
          }
        }
      }
    }
  }
}
"""


def extract_slug(url_or_slug: str) -> str:
    match = re.search(r"/collections/([a-zA-Z0-9_-]+)", url_or_slug)
    slug = match.group(1) if match else url_or_slug.strip()
    if not slug or not re.fullmatch(r"[a-zA-Z0-9_-]+", slug):
        raise ValueError(f"Geçersiz Nexus Collection slug değeri: {url_or_slug!r}")
    return slug


def _parse_collection_response(slug: str, data: dict) -> tuple[dict, bool]:
    revision = (data.get("data") or {}).get("collectionRevision")
    if not revision or not revision.get("modFiles"):
        raise RuntimeError(f"Koleksiyon bulunamadı veya mod listesi boş: {slug}")

    mods_list = []
    skipped_smapi = False

    for item in revision["modFiles"]:
        file_obj = item.get("file") or {}
        mod_obj = file_obj.get("mod") or {}
        mod_id = mod_obj.get("modId")
        file_id = item.get("fileId") or file_obj.get("fileId")
        mod_name = mod_obj.get("name") or file_obj.get("name") or f"Mod_{mod_id}"
        is_optional = bool(item.get("optional", False))

        if not mod_id or not file_id:
            continue

        # SMAPI (modId: 2400) bir mod değil, ana oyun dizinine kurulan mod yükleyicidir
        if int(mod_id) == 2400:
            skipped_smapi = True
            continue

        clean_key = re.sub(r"[^a-zA-Z0-9]", "", mod_name) or f"Mod{mod_id}"
        # GitHub eşleşmesi ve tekillik için Nexus.<file_id>.<TemizModAdı> formatı
        temp_uid = f"Nexus.{file_id}.{clean_key}"

        mods_list.append(
            {
                "unique_id": temp_uid,
                "name": f"{mod_name} ({file_obj.get('name', '')})".strip(),
                "nexus_id": int(mod_id),
                "file_id": int(file_id),
                "version": str(file_obj.get("version") or mod_obj.get("version") or "1.0.0"),
                "enabled": not is_optional,
            }
        )

    modpack_data = {
        "name": f"Nexus Collection ({slug})",
        "profile": f"collection_{slug}",
        "mods": mods_list,
    }
    return modpack_data, skipped_smapi


async def fetch_collection_as_modpack_async(
    url_or_slug: str, output_dir: Path | None = None
) -> Path:
    """
    Verilen Nexus Collection URL veya slug bilgisini asenkron olarak GraphQL API'den çeker
    ve doğrudan kurulabilir modpack JSON dosyası olarak kaydedip yolunu döndürür.
    """
    slug = extract_slug(url_or_slug)
    if not slug:
        raise ValueError("Geçerli bir Nexus Collection URL'si veya slug kodu girilmedi.")

    payload = {
        "query": COLLECTION_QUERY,
        "variables": {"slug": slug, "viewAdultContent": True, "revision": None},
        "operationName": "CollectionRevisionMods",
    }
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Stardew-TUI/1.0",
    }

    async with httpx.AsyncClient(headers=headers, timeout=30.0) as client:
        resp = await client.post(GQL_URL, json=payload)
        resp.raise_for_status()
        data = resp.json()

    modpack_data, _ = _parse_collection_response(slug, data)
    base_dir = output_dir if output_dir else Path.cwd()
    out_path = (base_dir / f"collection_{slug}.json").resolve()
    out_path.write_text(
        json.dumps(modpack_data, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return out_path


def fetch_collection_as_modpack(url_or_slug: str) -> Path:
    slug = extract_slug(url_or_slug)
    print(f"[*] '{slug}' koleksiyonu Nexus GraphQL API üzerinden çekiliyor...")

    payload = {
        "query": COLLECTION_QUERY,
        "variables": {"slug": slug, "viewAdultContent": True, "revision": None},
        "operationName": "CollectionRevisionMods",
    }
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Stardew-TUI/1.0",
    }

    with httpx.Client(headers=headers, timeout=30.0) as client:
        resp = client.post(GQL_URL, json=payload)
        resp.raise_for_status()
        data = resp.json()

    modpack_data, skipped_smapi = _parse_collection_response(slug, data)
    out_path = Path(f"collection_{slug}.json").resolve()
    out_path.write_text(json.dumps(modpack_data, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"[OK] Toplam {len(modpack_data['mods'])} mod '{out_path.name}' dosyasına kaydedildi.")
    if skipped_smapi:
        print("[NOT] Koleksiyondaki 'SMAPI' (Mod #2400) mod yükleyici olduğu için listeden hariç tutuldu.")
    return out_path


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "https://www.nexusmods.com/games/stardewvalley/collections/tckf0m"
    fetch_collection_as_modpack(target)
