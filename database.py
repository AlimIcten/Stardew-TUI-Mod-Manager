import contextlib
import sqlite3
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from config import DB_PATH, ensure_directories, validate_profile_name, validate_unique_id
from manifest_parser import ModManifest


class ModDatabase:
    """Yüklü modları, versiyonları ve profilleri yöneten yerel SQLite katmanı."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        ensure_directories()
        self.db_path = db_path
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS mods (
                    unique_id TEXT NOT NULL,
                    version TEXT NOT NULL,
                    name TEXT NOT NULL,
                    author TEXT,
                    description TEXT,
                    nexus_id INTEGER,
                    github_repo TEXT,
                    content_pack_for TEXT,
                    minimum_api_version TEXT,
                    update_keys_json TEXT,
                    dependencies_json TEXT,
                    pool_path TEXT NOT NULL,
                    installed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (unique_id, version)
                );

                CREATE TABLE IF NOT EXISTS profiles (
                    name TEXT PRIMARY KEY,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS profile_mods (
                    profile_name TEXT NOT NULL,
                    unique_id TEXT NOT NULL,
                    version TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (profile_name, unique_id),
                    FOREIGN KEY (profile_name) REFERENCES profiles(name) ON DELETE CASCADE,
                    FOREIGN KEY (unique_id, version) REFERENCES mods(unique_id, version) ON DELETE CASCADE
                );
                """
            )
            # Mevcut veritabanları için eksik sütun göçü (migration)
            existing_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(mods);").fetchall()
            }
            if "content_pack_for" not in existing_cols:
                conn.execute("ALTER TABLE mods ADD COLUMN content_pack_for TEXT;")
            if "minimum_api_version" not in existing_cols:
                conn.execute("ALTER TABLE mods ADD COLUMN minimum_api_version TEXT;")

            # Varsayılan profili garanti altına al
            conn.execute("INSERT OR IGNORE INTO profiles (name) VALUES ('default');")

    def register_mod(self, manifest: ModManifest, pool_path: Path) -> None:
        """Havuzdaki bir modu veritabanına kaydeder veya günceller (ON DELETE CASCADE tetiklemeden)."""
        uid = validate_unique_id(manifest.unique_id)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO mods (
                    unique_id, version, name, author, description,
                    nexus_id, github_repo, content_pack_for, minimum_api_version,
                    update_keys_json, dependencies_json, pool_path
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(unique_id, version) DO UPDATE SET
                    name = excluded.name,
                    author = excluded.author,
                    description = excluded.description,
                    nexus_id = excluded.nexus_id,
                    github_repo = excluded.github_repo,
                    content_pack_for = excluded.content_pack_for,
                    minimum_api_version = excluded.minimum_api_version,
                    update_keys_json = excluded.update_keys_json,
                    dependencies_json = excluded.dependencies_json,
                    pool_path = excluded.pool_path
                """,
                (
                    uid,
                    manifest.version,
                    manifest.name,
                    manifest.author,
                    manifest.description,
                    manifest.nexus_id,
                    manifest.github_repo,
                    manifest.content_pack_for,
                    manifest.minimum_api_version,
                    json.dumps(manifest.update_keys),
                    json.dumps(manifest.dependencies),
                    str(pool_path),
                ),
            )

    def create_profile(self, name: str) -> None:
        safe_name = validate_profile_name(name)
        with self._connect() as conn:
            conn.execute("INSERT OR IGNORE INTO profiles (name) VALUES (?);", (safe_name,))

    def delete_profile(self, name: str) -> bool:
        """'default' dışındaki bir profili ve mod eşleşmelerini siler."""
        safe_name = validate_profile_name(name)
        if safe_name == "default":
            return False
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM profiles WHERE name = ?;", (safe_name,))
            return cur.rowcount > 0

    def list_profiles(self) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT name FROM profiles ORDER BY name;").fetchall()
            return [r["name"] for r in rows]

    def set_profile_mod(self, profile_name: str, unique_id: str, version: str, enabled: bool = True) -> None:
        """Bir modu belirtilen profile ekler veya etkin/pasif durumunu değiştirir."""
        safe_profile = validate_profile_name(profile_name)
        safe_uid = validate_unique_id(unique_id)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO profile_mods (profile_name, unique_id, version, enabled)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(profile_name, unique_id) DO UPDATE SET
                    version = excluded.version,
                    enabled = excluded.enabled
                """,
                (safe_profile, safe_uid, version, 1 if enabled else 0),
            )

    def remove_profile_mod(self, profile_name: str, unique_id: str) -> None:
        """Bir modu belirtilen profilden kaldırır (havuzdaki dosyayı silmez)."""
        safe_profile = validate_profile_name(profile_name)
        safe_uid = validate_unique_id(unique_id)
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM profile_mods WHERE profile_name = ? AND unique_id = ?;",
                (safe_profile, safe_uid),
            )

    def get_profile_mods(self, profile_name: str) -> list[dict[str, Any]]:
        """Bir profildeki tüm modları detaylarıyla döndürür."""
        safe_profile = validate_profile_name(profile_name)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT m.*, pm.enabled
                FROM profile_mods pm
                JOIN mods m ON pm.unique_id = m.unique_id AND pm.version = m.version
                WHERE pm.profile_name = ?
                ORDER BY m.name ASC
                """,
                (safe_profile,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_unused_pool_mods(self) -> list[dict[str, Any]]:
        """Hiçbir profilde referans verilmeyen (boşta kalan) havuz modlarını döndürür."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT m.*
                FROM mods m
                LEFT JOIN profile_mods pm
                    ON m.unique_id = pm.unique_id AND m.version = pm.version
                WHERE pm.profile_name IS NULL
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_pool_mod(self, unique_id: str, version: str) -> None:
        """Havuzdan silinen bir mod kaydını veritabanından kaldırır."""
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM mods WHERE unique_id = ? AND version = ?;",
                (unique_id, version),
            )

    def get_mod_profiles(self, unique_id: str, version: str) -> list[str]:
        """Belirtilen mod sürümünün hangi profillerde kullanıldığını döndürür."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT profile_name FROM profile_mods
                WHERE unique_id = ? AND version = ?
                ORDER BY profile_name ASC;
                """,
                (unique_id, version),
            ).fetchall()
            return [r["profile_name"] for r in rows]
