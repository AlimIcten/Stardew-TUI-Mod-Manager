import json
import os
import shutil
import stat
import subprocess
import tarfile
import zipfile
import tempfile
from pathlib import Path
from config import (
    APP_DATA_DIR,
    MODS_POOL_DIR,
    PROFILES_DIR,
    PROTECTED_SMAPI_MODS,
    ensure_directories,
    safe_child_path as _safe_child_path,
    sanitize_path_component as _sanitize_path_component,
    validate_profile_name,
    validate_unique_id,
)
from manifest_parser import ModManifest, discover_manifests_in_directory
from database import ModDatabase


def _clear_directory(directory: Path) -> None:
    """Bir geçici açma dizininin tüm içeriğini sembolik bağları takip etmeden temizler."""
    if not directory.exists():
        return
    for entry in directory.iterdir():
        if entry.is_symlink() or entry.is_file():
            entry.unlink(missing_ok=True)
        elif entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)


def _validate_extracted_tree(dest_resolved: Path) -> None:
    """
    Açılan arşiv içeriğinde sembolik bağ (symlink) veya hedef dizin dışına çıkan
    herhangi bir dosya/dizin olup olmadığını doğrular.
    """
    for root, dirs, files in os.walk(dest_resolved, followlinks=False):
        root_path = Path(root)
        for entry_name in (*dirs, *files):
            entry_path = root_path / entry_name
            if entry_path.is_symlink():
                raise ValueError(
                    f"Güvenlik hatası: Arşiv içinde sembolik bağ (symlink) yasaktır ({entry_name})"
                )
            resolved = entry_path.resolve()
            if not resolved.is_relative_to(dest_resolved):
                raise ValueError(
                    f"Güvenlik hatası: Arşiv dışına çıkan yol tespit edildi ({entry_name})"
                )


def _is_safe_pool_entry(pool_path: Path) -> bool:
    """Bir pool_path'in gerçekten MODS_POOL_DIR altında ve symlink olmayan bir dizin olduğunu doğrular."""
    if pool_path.is_symlink():
        return False
    pool_root = MODS_POOL_DIR.resolve()
    resolved = pool_path.resolve()
    return resolved != pool_root and resolved.is_relative_to(pool_root)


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
    def _last_deployed_file(self) -> Path:
        return APP_DATA_DIR / "last_deployed_profile.txt"

    def get_last_deployed_profile(self) -> str | None:
        """Oyunun Mods/ dizinine en son dağıtılan profil adını döndürür."""
        marker = self._last_deployed_file
        if not marker.exists():
            return None
        try:
            raw = marker.read_text(encoding="utf-8").strip()
            if not raw:
                return None
            return validate_profile_name(raw)
        except (OSError, ValueError):
            return None

    def _set_last_deployed_profile(self, profile_name: str) -> None:
        safe_profile = validate_profile_name(profile_name)
        ensure_directories()
        self._last_deployed_file.write_text(safe_profile, encoding="utf-8")

    def _clear_last_deployed_profile(self) -> None:
        try:
            self._last_deployed_file.unlink(missing_ok=True)
        except OSError:
            pass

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
        Arşivi Path Traversal (Zip Slip) ve Symlink saldırılarına karşı güvenli biçimde açar.
        ZIP haricinde .7z / .rar / .tar arşivleri için sistem araçlarına yedeklenir.
        """
        dest_resolved = dest_dir.resolve()

        if zipfile.is_zipfile(archive_path):
            with zipfile.ZipFile(archive_path, "r") as zf:
                for member in zf.infolist():
                    if stat.S_ISLNK(member.external_attr >> 16):
                        raise ValueError(
                            f"Güvenlik hatası: ZIP arşivi içinde sembolik bağ tespit edildi ({member.filename})"
                        )
                    target_path = (dest_resolved / member.filename).resolve()
                    if not target_path.is_relative_to(dest_resolved):
                        raise ValueError(
                            f"Güvenlik hatası: Arşiv içinde geçersiz dosya yolu tespit edildi ({member.filename})"
                        )
                zf.extractall(dest_resolved)
            _validate_extracted_tree(dest_resolved)
            return

        if tarfile.is_tarfile(archive_path):
            with tarfile.open(archive_path, "r:*") as tf:
                for member in tf.getmembers():
                    if member.issym() or member.islnk():
                        raise ValueError(
                            f"Güvenlik hatası: Tar arşivi içinde sembolik/sabit bağ tespit edildi ({member.name})"
                        )
                    target_path = (dest_resolved / member.name).resolve()
                    if not target_path.is_relative_to(dest_resolved):
                        raise ValueError(
                            f"Güvenlik hatası: Tar arşivi içinde geçersiz dosya yolu ({member.name})"
                        )
                tf.extractall(dest_resolved, filter="data")
            _validate_extracted_tree(dest_resolved)
            return

        # .7z veya .rar için sistemdeki 7z / bsdtar / unrar araçlarını dene
        for cmd in (
            ["7z", "x", "-y", f"-o{dest_resolved}", str(archive_path)],
            ["bsdtar", "-xf", str(archive_path), "-C", str(dest_resolved)],
            ["unrar", "x", "-y", "-ol-", f"-op{dest_resolved}", str(archive_path)],
        ):
            if shutil.which(cmd[0]):
                _clear_directory(dest_resolved)
                res = subprocess.run(cmd, capture_output=True, text=True)
                if res.returncode == 0:
                    try:
                        _validate_extracted_tree(dest_resolved)
                    except ValueError:
                        _clear_directory(dest_resolved)
                        raise
                    return
                _clear_directory(dest_resolved)

        raise ValueError(f"Desteklenmeyen veya bozuk arşiv formatı: {archive_path.name}")

    def install_from_archive(self, archive_path: Path, profile_name: str = "default") -> list[ModManifest]:
        """
        İndirilen bir arşivi açar, içindeki tüm alt modları (manifest.json) bulur,
        merkezi havuza taşır ve seçili profile kaydeder.
        """
        safe_profile = validate_profile_name(profile_name)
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
                dest_pool_path = _safe_child_path(MODS_POOL_DIR, safe_folder_name)

                if dest_pool_path.exists():
                    if dest_pool_path.is_symlink():
                        raise ValueError(f"Güvenlik hatası: Havuz hedefi sembolik bağ olamaz ({safe_folder_name})")
                    shutil.rmtree(dest_pool_path)

                shutil.copytree(manifest.source_path, dest_pool_path, symlinks=False)
                manifest.source_path = dest_pool_path

                self.db.register_mod(manifest, dest_pool_path)
                self.db.set_profile_mod(safe_profile, manifest.unique_id, manifest.version, enabled=True)
                installed_manifests.append(manifest)

        return installed_manifests

    def _profile_config_dir(self, profile_name: str, unique_id: str) -> Path:
        safe_profile = validate_profile_name(profile_name)
        validate_unique_id(unique_id)
        profile_root = _safe_child_path(PROFILES_DIR, safe_profile)
        configs_root = profile_root / "configs"
        configs_root.mkdir(parents=True, exist_ok=True)
        return _safe_child_path(configs_root, unique_id)

    def _harvest_profile_configs(self, profile_name: str) -> None:
        """
        Önceden dağıtılmış bir profilin modları için oyun çalışırken yeni oluşturulan
        (symlink olmayan) config.json dosyalarını o profilin kendi dizinine taşır.
        Böylece yeni profile geçişte önceki profilin ayarları çalınmaz veya silinmez.
        """
        safe_profile = validate_profile_name(profile_name)
        profile_mods = self.db.get_profile_mods(safe_profile)
        for mod in profile_mods:
            pool_path = Path(mod["pool_path"])
            if not pool_path.exists():
                continue
            mod_cfg_file = pool_path / "config.json"
            if mod_cfg_file.exists() and not mod_cfg_file.is_symlink():
                profile_cfg_dir = self._profile_config_dir(safe_profile, mod["unique_id"])
                profile_cfg_dir.mkdir(parents=True, exist_ok=True)
                profile_cfg_file = profile_cfg_dir / "config.json"
                shutil.move(str(mod_cfg_file), str(profile_cfg_file))

    def _sync_profile_config(
        self,
        profile_name: str,
        unique_id: str,
        pool_path: Path,
        *,
        update_pool_symlink: bool = True,
    ) -> Path:
        """
        Her profilin kendi config.json dosyasını yalıtır.
        Mod klasörü içindeki config.json'ı profile özel saklama alanına yönlendirir.
        """
        profile_cfg_dir = self._profile_config_dir(profile_name, unique_id)
        profile_cfg_dir.mkdir(parents=True, exist_ok=True)
        profile_cfg_file = profile_cfg_dir / "config.json"

        if not update_pool_symlink:
            return profile_cfg_file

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
        Henüz oluşmamışsa varsayılan boş bir JSON oluşturur; yalnızca profile_name
        şu an dağıtılmış aktif profil ise havuzdaki config.json symlink'ini günceller.
        """
        safe_profile = validate_profile_name(profile_name)
        is_deployed = self.get_last_deployed_profile() == safe_profile
        cfg_file = self._sync_profile_config(
            safe_profile,
            unique_id,
            pool_path,
            update_pool_symlink=is_deployed,
        )
        if not cfg_file.exists():
            cfg_file.write_text("{\n}\n", encoding="utf-8")
            if is_deployed:
                self._sync_profile_config(
                    safe_profile,
                    unique_id,
                    pool_path,
                    update_pool_symlink=True,
                )
        return cfg_file

    def validate_profile_dependencies(self, profile_name: str) -> list[str]:
        """
        Profildeki etkin modların zorunlu bağımlılıklarını (Dependencies ve ContentPackFor)
        kontrol eder ve eksik/pasif olanları uyarı listesi olarak döndürür.
        """
        safe_profile = validate_profile_name(profile_name)
        profile_mods = self.db.get_profile_mods(safe_profile)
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
        safe_profile = validate_profile_name(profile_name)
        mods_dir = self.game_mods_dir
        removed_links = 0
        created_links = 0

        # 0. Farklı bir profilden geçiliyorsa, önceki profilin yeni oluşan config.json dosyalarını topla
        prev_profile = self.get_last_deployed_profile()
        if prev_profile and prev_profile != safe_profile:
            try:
                self._harvest_profile_configs(prev_profile)
            except ValueError:
                pass

        # 1. Mevcut Mods/ dizinindeki önceki sembolik linkleri temizle
        for item in mods_dir.iterdir():
            if item.name in PROTECTED_SMAPI_MODS:
                continue
            if item.is_symlink():
                item.unlink()
                removed_links += 1

        # 2. Aktif profildeki etkin modları bağla
        profile_mods = self.db.get_profile_mods(safe_profile)
        for mod in profile_mods:
            if not mod["enabled"]:
                continue

            pool_path = Path(mod["pool_path"])
            if not pool_path.exists():
                continue

            unique_id = mod["unique_id"]
            self._sync_profile_config(
                safe_profile, unique_id, pool_path, update_pool_symlink=True
            )

            link_path = _safe_child_path(mods_dir, unique_id, allow_leaf_symlink=True)
            if link_path.exists() or link_path.is_symlink():
                if link_path.is_symlink():
                    link_path.unlink()
                else:
                    # Kullanıcının elle attığı gerçek klasör varsa ezme
                    continue

            link_path.symlink_to(pool_path, target_is_directory=True)
            created_links += 1

        self._set_last_deployed_profile(safe_profile)
        return {"removed": removed_links, "deployed": created_links}

    def remove_mod_from_profile(self, profile_name: str, unique_id: str) -> None:
        """
        Modu belirtilen profilden kaldırır ve oyun Mods/ klasöründeki sembolik bağını (varsa) temizler.
        Modun havuzdaki dosyası korunur.
        """
        safe_profile = validate_profile_name(profile_name)
        safe_uid = validate_unique_id(unique_id)
        self.db.remove_profile_mod(safe_profile, safe_uid)
        if self.game_path:
            mods_dir = self.game_path / "Mods"
            if mods_dir.exists():
                link_path = _safe_child_path(mods_dir, safe_uid, allow_leaf_symlink=True)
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
        safe_uid = validate_unique_id(unique_id)
        self.db.delete_pool_mod(safe_uid, version)
        if pool_path.exists() and _is_safe_pool_entry(pool_path):
            shutil.rmtree(pool_path, ignore_errors=True)
        if self.game_path:
            mods_dir = self.game_path / "Mods"
            if mods_dir.exists():
                link_path = _safe_child_path(mods_dir, safe_uid, allow_leaf_symlink=True)
                if link_path.is_symlink():
                    try:
                        link_path.unlink()
                    except OSError:
                        pass

    def delete_profile_completely(self, profile_name: str) -> bool:
        """Profili veritabanından ve profil yapılandırma dizininden siler."""
        safe_profile = validate_profile_name(profile_name)
        profile_dir = _safe_child_path(PROFILES_DIR, safe_profile)
        if not self.db.delete_profile(safe_profile):
            return False
        if profile_dir.exists() and not profile_dir.is_symlink():
            shutil.rmtree(profile_dir, ignore_errors=True)
        if self.get_last_deployed_profile() == safe_profile:
            self._clear_last_deployed_profile()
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
            if pool_path.exists() and _is_safe_pool_entry(pool_path):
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
