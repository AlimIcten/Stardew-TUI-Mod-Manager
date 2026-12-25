from pathlib import Path
import os
import json
import re

APP_NAME = "stardew-tui"

# XDG Base Directory standartlarına uygun veri ve yapılandırma yolları
XDG_DATA_HOME = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
XDG_CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
XDG_CACHE_HOME = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))

APP_DATA_DIR = XDG_DATA_HOME / APP_NAME
APP_CONFIG_DIR = XDG_CONFIG_HOME / APP_NAME
APP_CACHE_DIR = XDG_CACHE_HOME / APP_NAME

MODS_POOL_DIR = APP_DATA_DIR / "mods_pool"
PROFILES_DIR = APP_DATA_DIR / "profiles"
DOWNLOADS_DIR = APP_CACHE_DIR / "downloads"
DB_PATH = APP_DATA_DIR / "mods.db"
SETTINGS_FILE = APP_CONFIG_DIR / "settings.json"

# Linux'ta olası varsayılan Stardew Valley kurulum dizinleri (Steam & Flatpak & GOG)
DEFAULT_GAME_PATHS = [
    Path.home() / ".local" / "share" / "Steam" / "steamapps" / "common" / "Stardew Valley",
    Path.home() / ".steam" / "steam" / "steamapps" / "common" / "Stardew Valley",
    Path.home() / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam" / "steamapps" / "common" / "Stardew Valley",
    Path.home() / "GOG Games" / "Stardew Valley" / "game",
]

# SMAPI ile birlikte gelen ve silinmemesi/dokunulmaması gereken yerleşik modlar
PROTECTED_SMAPI_MODS = {"ConsoleCommands", "SaveBackup"}


def ensure_directories() -> None:
    """Uygulama için gerekli tüm yerel dizinleri oluşturur."""
    for directory in (APP_DATA_DIR, APP_CONFIG_DIR, APP_CACHE_DIR, MODS_POOL_DIR, PROFILES_DIR, DOWNLOADS_DIR):
        directory.mkdir(parents=True, exist_ok=True)


def detect_game_path() -> Path | None:
    """Sistemdeki Stardew Valley kurulum dizinini otomatik tespit eder."""
    for path in DEFAULT_GAME_PATHS:
        if path.exists() and (
            (path / "StardewValley").exists() or (path / "Stardew Valley.dll").exists()
        ):
            return path
    return None


def load_settings() -> dict:
    """Ayarları diskten okur, yoksa varsayılanları oluşturur."""
    ensure_directories()
    detected_path = detect_game_path()
    default_settings = {
        "game_path": str(detected_path) if detected_path else "",
        "active_profile": "default",
        "bridge_port": 19230,
        "github_token": "",
        "smapi_version": "4.1.0",
        "game_version": "1.6.14",
    }

    if SETTINGS_FILE.exists():
        try:
            loaded = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            merged = {**default_settings, **loaded}
            return merged
        except Exception:
            pass

    save_settings(default_settings)
    return default_settings


def save_settings(settings: dict) -> None:
    """Ayarları diske kaydeder ve dosya izinlerini yalnızca kullanıcıya özel (0600) yapar."""
    ensure_directories()
    SETTINGS_FILE.write_text(json.dumps(settings, indent=2, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(SETTINGS_FILE, 0o600)
    except OSError:
        pass


def sanitize_path_component(value: str, fallback: str = "mod") -> str:
    """Klasör/dosya adı olarak kullanılacak metinden path traversal karakterlerini doğrular ve temizler."""
    if not isinstance(value, str):
        raise ValueError(f"Geçersiz dosya/klasör kimliği: {value!r}")
    raw = value.strip()
    if (
        not raw
        or raw in (".", "..")
        or "/" in raw
        or "\\" in raw
        or "\x00" in raw
        or ".." in raw
    ):
        raise ValueError(f"Geçersiz dosya/klasör kimliği: {value!r}")

    cleaned = re.sub(r"[^a-zA-Z0-9._@-]", "_", raw)
    cleaned = cleaned.strip(".")
    if not cleaned or cleaned in (".", "..") or ".." in cleaned:
        raise ValueError(f"Geçersiz dosya/klasör kimliği: {value!r}")
    return cleaned or fallback


def validate_profile_name(profile_name: str) -> str:
    """Profil adında path traversal veya geçersiz karakter olmamasını garanti eder."""
    if not isinstance(profile_name, str):
        raise ValueError(f"Geçersiz profil adı: {profile_name!r}")
    stripped = profile_name.strip()
    if (
        not stripped
        or stripped in (".", "..")
        or stripped.startswith(".")
        or stripped.endswith(".")
        or "/" in stripped
        or "\\" in stripped
        or "\x00" in stripped
        or ".." in stripped
    ):
        raise ValueError(f"Geçersiz profil adı: {profile_name!r}")
    # Diskte güvenli tek bir yol bileşeni üretebildiğini de doğrula
    sanitize_path_component(stripped)
    return stripped


def validate_unique_id(unique_id: str) -> str:
    """Mod UniqueID değerinde path traversal karakterleri bulunmadığını doğrular."""
    if not isinstance(unique_id, str):
        raise ValueError(f"Geçersiz mod UniqueID: {unique_id!r}")
    stripped = unique_id.strip()
    if (
        not stripped
        or stripped in (".", "..")
        or "/" in stripped
        or "\\" in stripped
        or "\x00" in stripped
        or ".." in stripped
    ):
        raise ValueError(f"Geçersiz mod UniqueID: {unique_id!r}")
    sanitize_path_component(stripped)
    return stripped


def safe_child_path(base_dir: Path, name: str, *, allow_leaf_symlink: bool = False) -> Path:
    """
    base_dir altında güvenli bir alt yol oluşturur ve parent+basename + resolve kontrolleriyle
    dizin dışına çıkmayı (path traversal / symlink escape) engeller.
    """
    safe = sanitize_path_component(name)
    base_resolved = base_dir.resolve()
    candidate = base_resolved / safe
    normalized = Path(os.path.normpath(str(candidate)))

    if (
        normalized.parent != base_resolved
        or os.path.commonpath([str(base_resolved), str(normalized)]) != str(base_resolved)
        or not normalized.is_relative_to(base_resolved)
    ):
        raise ValueError(f"Güvenlik hatası: Hedef dizin dışına erişim engellendi ({name!r})")

    if not allow_leaf_symlink:
        if candidate.is_symlink():
            raise ValueError(f"Güvenlik hatası: Hedef yol sembolik bağ olamaz ({name!r})")
        resolved = candidate.resolve()
        if (
            os.path.commonpath([str(base_resolved), str(resolved)]) != str(base_resolved)
            or not resolved.is_relative_to(base_resolved)
        ):
            raise ValueError(f"Güvenlik hatası: Hedef dizin dışına erişim engellendi ({name!r})")

    return candidate
