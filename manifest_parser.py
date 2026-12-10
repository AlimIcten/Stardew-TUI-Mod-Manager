import re
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import json5
except ImportError:
    json5 = None


@dataclass
class ModManifest:
    unique_id: str
    name: str
    version: str
    author: str = "Bilinmiyor"
    description: str = ""
    minimum_api_version: str = ""
    entry_dll: str | None = None
    content_pack_for: str | None = None
    dependencies: list[dict[str, Any]] = field(default_factory=list)
    update_keys: list[str] = field(default_factory=list)
    source_path: Path | None = None

    @property
    def nexus_id(self) -> int | None:
        """UpdateKeys içerisinden Nexus mod ID'sini ayıklar (örn: 'Nexus:1915')."""
        for key in self.update_keys:
            match = re.match(r"(?i)^nexus:\s*(\d+)", str(key).strip())
            if match:
                return int(match.group(1))
        return None

    @property
    def github_repo(self) -> str | None:
        """UpdateKeys içerisinden GitHub repo bilgisini ayıklar (örn: 'GitHub:Pathoschild/SMAPI')."""
        for key in self.update_keys:
            match = re.match(r"(?i)^github:\s*([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)", str(key).strip())
            if match:
                return match.group(1)
        return None


def _clean_smapi_json(raw_text: str) -> str:
    """
    Stardew Valley modlarındaki standart dışı JSON yapılarını temizler:
    - UTF-8 BOM karakterleri
    - // tek satır ve /* */ çok satırlı yorumlar
    - Fazladan virgüller (trailing commas)
    """
    text = raw_text.lstrip("\ufeff")
    # String içindeki // ifadelerine dokunmadan yorumları temizle
    pattern = r'("(?:\\.|[^"\\])*")|//[^\r\n]*|/\*[\s\S]*?\*/'
    text = re.sub(pattern, lambda m: m.group(1) if m.group(1) else "", text)
    # Kapanış parantezlerinden önceki fazladan virgülleri kaldır
    text = re.sub(r",\s*([\]}])", r"\1", text)
    return text


def parse_manifest_file(manifest_path: Path) -> ModManifest:
    """Tek bir manifest.json dosyasını hata toleranslı olarak ayrıştırır."""
    raw_text = manifest_path.read_text(encoding="utf-8-sig", errors="replace")

    if json5 is not None:
        data = json5.loads(raw_text)
    else:
        cleaned = _clean_smapi_json(raw_text)
        data = json.loads(cleaned, strict=False)

    # Büyük-küçük harf duyarsız anahtar erişimi (bazı eski modlar 'uniqueID' veya 'UniqueId' kullanır)
    normalized = {k.lower(): v for k, v in data.items()}

    unique_id = normalized.get("uniqueid")
    name = normalized.get("name")
    version = normalized.get("version")

    if not unique_id or not name or not version:
        raise ValueError(f"Geçersiz manifest dosyası (UniqueID/Name/Version eksik): {manifest_path}")

    # Version bazen sözlük (MajorVersion, MinorVersion...) olarak tanımlanabilir
    if isinstance(version, dict):
        major = version.get("MajorVersion", 0)
        minor = version.get("MinorVersion", 0)
        patch = version.get("PatchVersion", 0)
        version = f"{major}.{minor}.{patch}"

    content_pack = normalized.get("contentpackfor")
    content_pack_id = None
    if isinstance(content_pack, dict):
        cp_norm = {str(k).lower(): v for k, v in content_pack.items()}
        raw_cp_id = cp_norm.get("uniqueid")
        if raw_cp_id:
            content_pack_id = str(raw_cp_id).strip()

    raw_deps = normalized.get("dependencies") or []
    clean_deps: list[dict[str, Any]] = []
    if isinstance(raw_deps, list):
        for dep in raw_deps:
            if isinstance(dep, dict):
                dep_norm = {str(k).lower(): v for k, v in dep.items()}
                dep_uid = dep_norm.get("uniqueid")
                if dep_uid:
                    clean_deps.append(
                        {
                            "UniqueID": str(dep_uid).strip(),
                            "IsRequired": bool(dep_norm.get("isrequired", True)),
                            "MinimumVersion": str(dep_norm.get("minimumversion") or "").strip() or None,
                        }
                    )

    raw_keys = normalized.get("updatekeys") or []
    clean_keys = [str(k).strip() for k in raw_keys if k] if isinstance(raw_keys, list) else []

    return ModManifest(
        unique_id=str(unique_id).strip(),
        name=str(name).strip(),
        version=str(version).strip(),
        author=str(normalized.get("author", "Bilinmiyor")).strip(),
        description=str(normalized.get("description", "")).strip(),
        minimum_api_version=str(normalized.get("minimumapiversion", "")).strip(),
        entry_dll=normalized.get("entrydll"),
        content_pack_for=content_pack_id,
        dependencies=clean_deps,
        update_keys=clean_keys,
        source_path=manifest_path.parent,
    )


def discover_manifests_in_directory(root_dir: Path) -> list[ModManifest]:
    """
    Bir klasör (veya açılmış arşiv) içindeki tüm alt modları özyinelemeli olarak bulur.
    Çoklu mod paketlerini ([CP], [FTM] vb. alt klasörleri) otomatik tespit eder.
    SMAPI davranışına uygun olarak, geçerli bir manifest.json bulunan klasörün
    alt dizinlerindeki iç içe manifest dosyalarını mükerrer kopyalamayı önlemek için atlar.
    """
    manifests: list[ModManifest] = []
    accepted_roots: list[Path] = []

    candidate_files = sorted(root_dir.rglob("manifest.json"), key=lambda p: len(p.parts))
    for manifest_file in candidate_files:
        # macOS __MACOSX kalıntılarını atla
        if "__MACOSX" in manifest_file.parts:
            continue

        parent_dir = manifest_file.parent.resolve()
        # Üst klasörlerden birinde zaten geçerli bir mod kökü bulunduysa iç içe kopyalamayı atla
        if any(parent_dir.is_relative_to(root) for root in accepted_roots):
            continue

        try:
            parsed = parse_manifest_file(manifest_file)
            manifests.append(parsed)
            accepted_roots.append(parent_dir)
        except Exception as exc:
            print(f"[UYARI] {manifest_file} okunamadı: {exc}")
    return manifests
