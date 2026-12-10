import json
import re
import shutil
import subprocess
import tarfile
import zipfile
import tempfile
from pathlib import Path
from config import MODS_POOL_DIR, PROFILES_DIR, PROTECTED_SMAPI_MODS, ensure_directories
from manifest_parser import ModManifest, discover_manifests_in_directory
from database import ModDatabase


def _sanitize_path_component(value: str, fallback: str = "mod") -> str:
    """Klasör/dosya adı olarak kullanılacak metinden path traversal karakterlerini temizler."""
    cleaned = re.sub(r"[^a-zA-Z0-9._@-]", "_", value.strip())
    cleaned = cleaned.strip(".")
    if not cleaned or ".." in cleaned:
        raise ValueError(f"Geçersiz dosya/klasör kimliği: {value!r}")
    return cleaned or fallback


class ProfileManager:
    """
    Merkezi mod havuzu (mods_pool), Symlink dağıtımı, bağımlılık doğrulaması ve
    profil bazlı config.json yalıtımını yöneten çekirdek sınıf.
    """

    def __init__(self, db: ModDatabase, game_path: Path | None = None) -> None:
        ensure_directories()
        self.db = db
        self.game_path = game_path

    @property
    def game_mods_dir(self) -> Path:
        if not self.game_path:
            raise RuntimeError("Stardew Valley oyun dizini tanımlanmamış!")
        mods_dir = self.game_path / "Mods"
        mods_dir.mkdir(parents=True, exist_ok=True)
        return mods_dir

    @staticmethod
    def _safe_extract_archive(archive_path: Path, dest_dir: Path) -> None:
        """
        Arşivi Path Traversal (Zip Slip) saldırılarına karşı güvenli biçimde açar.
        ZIP haricinde .7z / .rar / .tar arşivleri için sistem araçlarına yedeklenir.
        """
        dest_resolved = dest_dir.resolve()

        if zipfile.is_zipfile(archive_path):
            with zipfile.ZipFile(archive_path, "r") as zf:
                for member in zf.infolist():
                    target_path = (dest_resolved / member.filename).resolve()
                    if not target_path.is_relative_to(dest_resolved):
                        raise ValueError(
                            f"Güvenlik hatası: Arşiv içinde geçersiz dosya yolu tespit edildi ({member.filename})"
                        )
                zf.extractall(dest_resolved)
            return

        if tarfile.is_tarfile(archive_path):
            with tarfile.open(archive_path, "r:*") as tf:
                for member in tf.getmembers():
                    target_path = (dest_resolved / member.name).resolve()
                    if not target_path.is_relative_to(dest_resolved):
                        raise ValueError(
                            f"Güvenlik hatası: Tar arşivi içinde geçersiz dosya yolu ({member.name})"
                        )
                tf.extractall(dest_resolved, filter="data")
            return

        # .7z veya .rar için sistemdeki 7z / bsdtar / unrar araçlarını dene
        for cmd in (
            ["7z", "x", "-y", f"-o{dest_resolved}", str(archive_path)],
            ["bsdtar", "-xf", str(archive_path), "-C", str(dest_resolved)],
            ["unrar", "x", "-y", str(archive_path), str(dest_resolved)],
        ):
            if shutil.which(cmd[0]):
                res = subprocess.run(cmd, capture_output=True, text=True)
                if res.returncode == 0:
                    return

        raise ValueError(f"Desteklenmeyen veya bozuk arşiv formatı: {archive_path.name}")

    def install_from_archive(self, archive_path: Path, profile_name: str = "default") -> list[ModManifest]:
        """
        İndirilen bir arşivi açar, içindeki tüm alt modları (manifest.json) bulur,
        merkezi havuza taşır ve seçili profile kaydeder.
        """
        installed_manifests: list[ModManifest] = []

        with tempfile.TemporaryDirectory(prefix="stardew_mod_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            self._safe_extract_archive(archive_path, tmp_path)

            manifests = discover_manifests_in_directory(tmp_path)
            if not manifests:
                raise ValueError(f"Arşiv içinde geçerli bir manifest.json bulunamadı: {archive_path.name}")

            for manifest in manifests:
                assert manifest.source_path is not None
                safe_uid = _sanitize_path_component(manifest.unique_id)
                safe_ver = _sanitize_path_component(manifest.version)
                safe_folder_name = f"{safe_uid}@{safe_ver}"
                dest_pool_path = (MODS_POOL_DIR / safe_folder_name).resolve()
                if not dest_pool_path.is_relative_to(MODS_POOL_DIR.resolve()):
                    raise ValueError(f"Güvenlik hatası: Havuz dışına yazma engellendi ({safe_folder_name})")

                if dest_pool_path.exists():
                    shutil.rmtree(dest_pool_path)

                shutil.copytree(manifest.source_path, dest_pool_path)
                manifest.source_path = dest_pool_path

                self.db.register_mod(manifest, dest_pool_path)
                self.db.set_profile_mod(profile_name, manifest.unique_id, manifest.version, enabled=True)
                installed_manifests.append(manifest)

        return installed_manifests

    def _sync_profile_config(self, profile_name: str, unique_id: str, pool_path: Path) -> Path:
        """
        Her profilin kendi config.json dosyasını yalıtır.
        Mod klasörü içindeki config.json'ı profile özel saklama alanına yönlendirir.
        """
        safe_profile = _sanitize_path_component(profile_name, fallback="default")
        safe_uid = _sanitize_path_component(unique_id)
        profile_cfg_dir = (PROFILES_DIR / safe_profile / "configs" / safe_uid).resolve()
        if not profile_cfg_dir.is_relative_to(PROFILES_DIR.resolve()):
            raise ValueError(f"Güvenlik hatası: Profil dizini dışına erişim engellendi ({profile_name})")
        profile_cfg_dir.mkdir(parents=True, exist_ok=True)
        profile_cfg_file = profile_cfg_dir / "config.json"

        mod_cfg_file = pool_path / "config.json"

        # Eğer modun içinde gerçek bir config.json oluşmuşsa ve profilde henüz yoksa, profile taşı
        if mod_cfg_file.exists() and not mod_cfg_file.is_symlink():
            if not profile_cfg_file.exists():
                shutil.move(str(mod_cfg_file), str(profile_cfg_file))
            else:
                mod_cfg_file.unlink()

        # Eğer mod klasöründe eski bir symlink varsa temizle
        if mod_cfg_file.is_symlink():
            mod_cfg_file.unlink()

        # Profilde bu mod için config.json varsa, mod klasörüne symlink olarak bağla
        if profile_cfg_file.exists():
            mod_cfg_file.symlink_to(profile_cfg_file)

        return profile_cfg_file

    def get_or_prepare_mod_config(self, profile_name: str, unique_id: str, pool_path: Path) -> Path:
        """
        Seçili modun profile özel config.json yolunu döndürür.
        Henüz oluşmamışsa varsayılan boş bir JSON oluşturup Symlink'ini bağlar.
        """
        cfg_file = self._sync_profile_config(profile_name, unique_id, pool_path)
        if not cfg_file.exists():
            cfg_file.write_text("{\n}\n", encoding="utf-8")
            self._sync_profile_config(profile_name, unique_id, pool_path)
        return cfg_file

    def validate_profile_dependencies(self, profile_name: str) -> list[str]:
        """
        Profildeki etkin modların zorunlu bağımlılıklarını (Dependencies ve ContentPackFor)
        kontrol eder ve eksik/pasif olanları uyarı listesi olarak döndürür.
        """
        profile_mods = self.db.get_profile_mods(profile_name)
        all_by_id = {m["unique_id"].lower(): m for m in profile_mods}
        enabled_ids = {
            m["unique_id"].lower() for m in profile_mods if m.get("enabled")
        } | {p.lower() for p in PROTECTED_SMAPI_MODS}

        warnings: list[str] = []
        for mod in profile_mods:
            if not mod.get("enabled"):
                continue

            mod_name = mod["name"]
            cp_target = mod.get("content_pack_for")
            if cp_target and cp_target.lower() not in enabled_ids:
                state = "pasif durumda" if cp_target.lower() in all_by_id else "kurulu değil"
                warnings.append(f"'{mod_name}' için gereken ana paket ({cp_target}) {state}.")

            deps_raw = mod.get("dependencies_json")
            if deps_raw:
                try:
                    deps = json.loads(deps_raw)
                except Exception:
                    deps = []
                for dep in deps:
                    if not isinstance(dep, dict):
                        continue
                    dep_norm = {str(k).lower(): v for k, v in dep.items()}
                    dep_id = str(dep_norm.get("uniqueid") or "").strip()
                    is_req = bool(dep_norm.get("isrequired", True))
                    if dep_id and is_req and dep_id.lower() not in enabled_ids:
                        state = "pasif durumda" if dep_id.lower() in all_by_id else "kurulu değil"
                        warnings.append(f"'{mod_name}' zorunlu bağımlılığı ({dep_id}) {state}.")

        return warnings

    def deploy_profile(self, profile_name: str) -> dict[str, int]:
        """
        Seçilen profildeki etkin modları oyunun gerçek 'Mods/' klasörüne Symlink ile bağlar.
        SMAPI'nin yerleşik modlarına (ConsoleCommands, SaveBackup) dokunmaz.
        """
        mods_dir = self.game_mods_dir
        removed_links = 0
        created_links = 0

        # 1. Mevcut Mods/ dizinindeki önceki sembolik linkleri temizle
        for item in mods_dir.iterdir():
            if item.name in PROTECTED_SMAPI_MODS:
                continue
            if item.is_symlink():
                item.unlink()
                removed_links += 1

        # 2. Aktif profildeki etkin modları bağla
        profile_mods = self.db.get_profile_mods(profile_name)
        for mod in profile_mods:
            if not mod["enabled"]:
                continue

            pool_path = Path(mod["pool_path"])
            if not pool_path.exists():
                continue

            unique_id = mod["unique_id"]
            self._sync_profile_config(profile_name, unique_id, pool_path)

            link_path = mods_dir / unique_id
            if link_path.exists() or link_path.is_symlink():
                if link_path.is_symlink():
                    link_path.unlink()
                else:
                    # Kullanıcının elle attığı gerçek klasör varsa ezme
                    continue

            link_path.symlink_to(pool_path, target_is_directory=True)
            created_links += 1

        return {"removed": removed_links, "deployed": created_links}

    def remove_mod_from_profile(self, profile_name: str, unique_id: str) -> None:
        """
        Modu belirtilen profilden kaldırır ve oyun Mods/ klasöründeki sembolik bağını (varsa) temizler.
        Modun havuzdaki dosyası korunur.
        """
        self.db.remove_profile_mod(profile_name, unique_id)
        if self.game_path:
            link_path = self.game_path / "Mods" / unique_id
            if link_path.is_symlink():
                try:
                    link_path.unlink()
                except OSError:
                    pass

    def delete_mod_completely(self, unique_id: str, version: str, pool_path: Path) -> None:
        """
        Modu veritabanından (tüm profillerden), merkezi havuzdan (diskten)
        ve oyun Mods/ klasöründeki sembolik bağından kalıcı olarak siler.
        """
        self.db.delete_pool_mod(unique_id, version)
        if pool_path.exists():
            shutil.rmtree(pool_path, ignore_errors=True)
        if self.game_path:
            link_path = self.game_path / "Mods" / unique_id
            if link_path.is_symlink():
                try:
                    link_path.unlink()
                except OSError:
                    pass

    def delete_profile_completely(self, profile_name: str) -> bool:
        """Profili veritabanından ve profil yapılandırma dizininden siler."""
        if not self.db.delete_profile(profile_name):
            return False
        profile_dir = PROFILES_DIR / profile_name
        if profile_dir.exists():
            shutil.rmtree(profile_dir, ignore_errors=True)
        return True

    def cleanup_unused_pool_mods(self) -> tuple[int, int]:
        """
        Hiçbir profilde kullanılmayan havuz modlarını diskten ve veritabanından temizler.
        Dönüş: (silinen_mod_sayısı, kazanılan_bayt)
        """
        unused = self.db.get_unused_pool_mods()
        removed_count = 0
        freed_bytes = 0

        for mod in unused:
            pool_path = Path(mod["pool_path"])
            if pool_path.exists():
                for f in pool_path.rglob("*"):
                    if f.is_file() and not f.is_symlink():
                        try:
                            freed_bytes += f.stat().st_size
                        except OSError:
                            pass
                shutil.rmtree(pool_path, ignore_errors=True)
            self.db.delete_pool_mod(mod["unique_id"], mod["version"])
            removed_count += 1

        return removed_count, freed_bytes
