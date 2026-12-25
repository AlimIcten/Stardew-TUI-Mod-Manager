import asyncio
import http.client
import importlib
import io
import json
import os
import sqlite3
import stat
import tarfile
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import httpx

import config
from manifest_parser import ModManifest


def _make_mod_zip(zip_path: Path, unique_id: str, name: str, version: str, extra_files: dict[str, str] | None = None) -> None:
    manifest = {
        "Name": name,
        "Author": "TestAuthor",
        "Version": version,
        "Description": f"Description for {name}",
        "UniqueID": unique_id,
    }
    folder = unique_id.split(".")[-1]
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(f"{folder}/manifest.json", json.dumps(manifest))
        if extra_files:
            for rel, content in extra_files.items():
                zf.writestr(f"{folder}/{rel}", content)


class IsolatedEnvMixin:
    def _setup_isolated_env(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="stardew_audit_test_")
        self.base = Path(self._tmp.name)
        self._old_env = {
            k: os.environ.get(k)
            for k in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME")
        }
        os.environ["XDG_DATA_HOME"] = str(self.base / "data")
        os.environ["XDG_CONFIG_HOME"] = str(self.base / "config")
        os.environ["XDG_CACHE_HOME"] = str(self.base / "cache")

        importlib.reload(config)
        import database
        import profile_manager
        import bridge
        import github_downloader
        import modpack
        import updater

        importlib.reload(database)
        importlib.reload(profile_manager)
        importlib.reload(bridge)
        importlib.reload(github_downloader)
        importlib.reload(modpack)
        importlib.reload(updater)

        self.config = config
        self.database = database
        self.profile_manager_mod = profile_manager
        self.bridge_mod = bridge
        self.github_mod = github_downloader
        self.modpack_mod = modpack
        self.updater_mod = updater

        self.game_dir = self.base / "Stardew Valley"
        (self.game_dir / "Mods").mkdir(parents=True, exist_ok=True)
        self.db = database.ModDatabase(db_path=config.DB_PATH)
        self.pm = profile_manager.ProfileManager(db=self.db, game_path=self.game_dir)

    def _teardown_isolated_env(self) -> None:
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()


class SyncAuditRemediationTests(IsolatedEnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_isolated_env()

    def tearDown(self) -> None:
        self._teardown_isolated_env()

    # --- Finding 1: Path Traversal & Symlink Overwrite ---
    def test_profile_name_and_unique_id_traversal_rejected(self) -> None:
        bad_names = ["", "   ", ".", "..", "../victim", "a/b", r"a\b", "foo\x00bar", ".hidden", "trail."]
        for bad in bad_names:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.config.validate_profile_name(bad)
                with self.assertRaises(ValueError):
                    self.db.create_profile(bad)
                with self.assertRaises(ValueError):
                    self.pm.delete_profile_completely(bad)
                with self.assertRaises(ValueError):
                    self.pm.deploy_profile(bad)

        for bad_uid in ("", "../escape", "a/b", r"a\b", "x\x00y", ".."):
            with self.subTest(bad_uid=bad_uid):
                with self.assertRaises(ValueError):
                    self.config.validate_unique_id(bad_uid)
                with self.assertRaises(ValueError):
                    self.pm.remove_mod_from_profile("default", bad_uid)

        # Modpack JSON with malicious profile name must be rejected
        evil_pack = self.base / "evil_pack.json"
        evil_pack.write_text(json.dumps({"name": "Evil", "profile": "../../victim", "mods": []}), encoding="utf-8")
        with self.assertRaises(ValueError):
            self.modpack_mod.ModpackManager.parse_modpack_file(evil_pack)

    def test_safe_child_path_blocks_leaf_symlink_and_protects_outside_dirs(self) -> None:
        victim = self.base / "victim_dir"
        victim.mkdir()
        (victim / "important.txt").write_text("do not delete", encoding="utf-8")

        self.db.create_profile("symlinked_prof")
        symlink_profile_dir = self.config.PROFILES_DIR / "symlinked_prof"
        symlink_profile_dir.symlink_to(victim, target_is_directory=True)

        with self.assertRaises(ValueError):
            self.pm.delete_profile_completely("symlinked_prof")
        self.assertTrue((victim / "important.txt").exists())

        # Poisoned pool_path outside MODS_POOL_DIR must NOT be rmtree'd
        manifest = ModManifest(unique_id="Test.Outside", name="Outside", version="1.0.0")
        self.db.register_mod(manifest, victim)
        self.pm.delete_mod_completely("Test.Outside", "1.0.0", victim)
        self.assertTrue((victim / "important.txt").exists())

    # --- Finding 3: SQLite UPSERT Preserves Other Profiles ---
    def test_register_mod_upsert_preserves_all_profiles(self) -> None:
        self.db.create_profile("coop")
        pool_dir = self.config.MODS_POOL_DIR / "Test.Shared@1.0.0"
        pool_dir.mkdir(parents=True, exist_ok=True)

        m1 = ModManifest(unique_id="Test.Shared", name="Shared v1", version="1.0.0", description="old")
        self.db.register_mod(m1, pool_dir)
        self.db.set_profile_mod("default", "Test.Shared", "1.0.0", enabled=True)
        self.db.set_profile_mod("coop", "Test.Shared", "1.0.0", enabled=False)

        # Re-register the same (unique_id, version) — must NOT trigger ON DELETE CASCADE
        m2 = ModManifest(unique_id="Test.Shared", name="Shared Updated", version="1.0.0", description="new")
        self.db.register_mod(m2, pool_dir)

        default_mods = self.db.get_profile_mods("default")
        coop_mods = self.db.get_profile_mods("coop")
        self.assertEqual(len(default_mods), 1)
        self.assertEqual(len(coop_mods), 1)
        self.assertEqual(default_mods[0]["name"], "Shared Updated")
        self.assertEqual(default_mods[0]["enabled"], 1)
        self.assertEqual(coop_mods[0]["name"], "Shared Updated")
        self.assertEqual(coop_mods[0]["enabled"], 0)

    # --- Finding 5: Profile config.json Isolation ---
    def test_profile_config_harvested_on_switch_not_stolen_or_deleted(self) -> None:
        self.db.create_profile("profile_a")
        self.db.create_profile("profile_b")

        mod_zip = self.base / "mod.zip"
        _make_mod_zip(mod_zip, "Test.CfgMod", "CfgMod", "1.0.0")
        installed = self.pm.install_from_archive(mod_zip, profile_name="profile_a")
        pool_path = installed[0].source_path
        assert pool_path is not None
        self.db.set_profile_mod("profile_b", "Test.CfgMod", "1.0.0", enabled=True)

        # Deploy profile_a (no config yet), simulate SMAPI creating config.json while playing
        self.pm.deploy_profile("profile_a")
        pool_cfg = pool_path / "config.json"
        self.assertFalse(pool_cfg.exists())
        pool_cfg.write_text('{"mode": "from_a"}', encoding="utf-8")

        # Switch to profile_b (which has no config yet): must harvest into profile_a, NOT steal into profile_b!
        self.pm.deploy_profile("profile_b")
        cfg_a = self.config.PROFILES_DIR / "profile_a" / "configs" / "Test.CfgMod" / "config.json"
        cfg_b = self.config.PROFILES_DIR / "profile_b" / "configs" / "Test.CfgMod" / "config.json"
        self.assertTrue(cfg_a.exists())
        self.assertEqual(json.loads(cfg_a.read_text(encoding="utf-8")), {"mode": "from_a"})
        self.assertFalse(cfg_b.exists())
        self.assertFalse(pool_cfg.exists())

        # Now create config for profile_b, then switch back to profile_a, create new file on profile_b, etc.
        pool_cfg.write_text('{"mode": "from_b"}', encoding="utf-8")
        self.pm.deploy_profile("profile_a")
        # profile_b's new config must be harvested into profile_b (NOT deleted!)
        self.assertTrue(cfg_b.exists())
        self.assertEqual(json.loads(cfg_b.read_text(encoding="utf-8")), {"mode": "from_b"})
        # pool_cfg must now symlink to profile_a's config
        self.assertTrue(pool_cfg.is_symlink())
        self.assertEqual(pool_cfg.resolve(), cfg_a.resolve())

    def test_get_or_prepare_mod_config_does_not_overwrite_deployed_profile_symlink(self) -> None:
        self.db.create_profile("profile_a")
        self.db.create_profile("profile_b")

        mod_zip = self.base / "mod2.zip"
        _make_mod_zip(mod_zip, "Test.EditCfg", "EditCfg", "1.0.0")
        installed = self.pm.install_from_archive(mod_zip, profile_name="profile_a")
        pool_path = installed[0].source_path
        assert pool_path is not None
        self.db.set_profile_mod("profile_b", "Test.EditCfg", "1.0.0", enabled=True)

        self.pm.deploy_profile("profile_a")
        cfg_a = self.pm.get_or_prepare_mod_config("profile_a", "Test.EditCfg", pool_path)
        cfg_a.write_text('{"owner": "a"}', encoding="utf-8")
        pool_cfg = pool_path / "config.json"
        self.assertTrue(pool_cfg.is_symlink())
        self.assertEqual(pool_cfg.resolve(), cfg_a.resolve())

        # Editing profile_b while profile_a is deployed must NOT retarget pool_cfg!
        cfg_b = self.pm.get_or_prepare_mod_config("profile_b", "Test.EditCfg", pool_path)
        self.assertTrue(cfg_b.exists())
        self.assertNotEqual(cfg_b.resolve(), cfg_a.resolve())
        self.assertTrue(pool_cfg.is_symlink())
        self.assertEqual(pool_cfg.resolve(), cfg_a.resolve())

    # --- Finding 7: Archive Symlink Extraction Bypass & Fallback Cleanup ---
    def test_zip_and_tar_symlink_entries_blocked(self) -> None:
        # ZIP with Unix symlink entry
        bad_zip = self.base / "symlink.zip"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zi = zipfile.ZipInfo("Mod/evil_link")
            zi.create_system = 3  # Unix
            zi.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(zi, "/etc/passwd")

        dest_zip = self.base / "extract_zip"
        dest_zip.mkdir()
        with self.assertRaises(ValueError):
            self.pm._safe_extract_archive(bad_zip, dest_zip)

        # TAR with symlink entry
        bad_tar = self.base / "symlink.tar.gz"
        with tarfile.open(bad_tar, "w:gz") as tf:
            ti = tarfile.TarInfo(name="Mod/evil_link")
            ti.type = tarfile.SYMTYPE
            ti.linkname = "/etc/passwd"
            tf.addfile(ti)

        dest_tar = self.base / "extract_tar"
        dest_tar.mkdir()
        with self.assertRaises(ValueError):
            self.pm._safe_extract_archive(bad_tar, dest_tar)

    def test_external_extractor_symlink_blocked_and_unrar_flags(self) -> None:
        fake_rar = self.base / "archive.rar"
        fake_rar.write_bytes(b"Rar!not_a_zip_or_tar")
        dest = self.base / "extract_rar"
        dest.mkdir()

        seen_cmds: list[list[str]] = []

        def _fake_run(cmd: list[str], capture_output: bool = True, text: bool = True):
            seen_cmds.append(cmd)
            if cmd[0] == "7z":
                # Leave partial trash and fail
                (dest / "partial.txt").write_text("trash", encoding="utf-8")
                return mock.Mock(returncode=1)
            if cmd[0] == "bsdtar":
                # Verify dest was cleaned before fallback
                self.assertFalse((dest / "partial.txt").exists())
                # Simulate extractor creating a symlink
                (dest / "evil_link").symlink_to("/etc/passwd")
                return mock.Mock(returncode=0)
            return mock.Mock(returncode=1)

        with mock.patch("shutil.which", side_effect=lambda tool: f"/usr/bin/{tool}"):
            with mock.patch("subprocess.run", side_effect=_fake_run):
                with self.assertRaises(ValueError):
                    self.pm._safe_extract_archive(fake_rar, dest)

        # Dest must be cleaned after symlink rejection
        self.assertEqual(list(dest.iterdir()), [])

        # Also verify unrar invocation uses -ol- and -op<dest>
        seen_unrar_cmds: list[list[str]] = []

        def _fake_unrar_run(cmd: list[str], capture_output: bool = True, text: bool = True):
            seen_unrar_cmds.append(cmd)
            (dest / "ok.txt").write_text("clean", encoding="utf-8")
            return mock.Mock(returncode=0)

        with mock.patch("shutil.which", side_effect=lambda tool: "/usr/bin/unrar" if tool == "unrar" else None):
            with mock.patch("subprocess.run", side_effect=_fake_unrar_run):
                self.pm._safe_extract_archive(fake_rar, dest)

        self.assertEqual(len(seen_unrar_cmds), 1)
        self.assertIn("-ol-", seen_unrar_cmds[0])
        self.assertIn(f"-op{dest.resolve()}", seen_unrar_cmds[0])

    # --- Finding 2 & 10: Bridge HTTP Security & State Machine ---
    def test_bridge_http_host_origin_token_and_state_checks(self) -> None:
        server = self.bridge_mod.LocalBridgeServer(port=0)
        self.assertTrue(server.start())
        try:
            port = server.port
            self.assertIsInstance(server._server, self.bridge_mod.ThreadingHTTPServer)

            def _req(method: str, path: str, headers: dict[str, str], body: bytes | None = None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request(method, path, body=body, headers=headers)
                    resp = conn.getresponse()
                    data = resp.read().decode("utf-8", errors="replace")
                    return resp.status, dict(resp.getheaders()), data
                finally:
                    conn.close()

            # 1. DNS rebinding / bad Host header -> 403
            st, hdrs, _ = _req("GET", "/api/status", {"Host": f"evil.com:{port}", "X-Bridge-Token": server.token})
            self.assertEqual(st, 403)
            self.assertNotIn("Access-Control-Allow-Origin", hdrs)

            # 2. Bad Origin header -> 403
            st, hdrs, _ = _req(
                "GET",
                "/api/status",
                {"Host": f"127.0.0.1:{port}", "Origin": "https://evil.example", "X-Bridge-Token": server.token},
            )
            self.assertEqual(st, 403)
            self.assertNotIn("Access-Control-Allow-Origin", hdrs)

            # 3. Missing / invalid X-Bridge-Token -> 401
            st, hdrs, _ = _req(
                "GET",
                "/api/status",
                {"Host": f"127.0.0.1:{port}", "Origin": "https://www.nexusmods.com"},
            )
            self.assertEqual(st, 401)
            self.assertEqual(hdrs.get("Access-Control-Allow-Origin"), "https://www.nexusmods.com")

            st, _, _ = _req(
                "GET",
                "/api/status",
                {"Host": f"127.0.0.1:{port}", "X-Bridge-Token": "wrong-token"},
            )
            self.assertEqual(st, 401)

            # 4. Valid OPTIONS preflight for next.nexusmods.com
            st, hdrs, _ = _req(
                "OPTIONS",
                "/api/resolve-task",
                {"Host": f"localhost:{port}", "Origin": "https://next.nexusmods.com"},
            )
            self.assertEqual(st, 204)
            self.assertEqual(hdrs.get("Access-Control-Allow-Origin"), "https://next.nexusmods.com")
            self.assertIn("X-Bridge-Token", hdrs.get("Access-Control-Allow-Headers", ""))

            # 5. Valid GET /api/status with token and no Origin (no wildcard ACAO)
            st, hdrs, data = _req(
                "GET",
                "/api/status",
                {"Host": f"127.0.0.1:{port}", "X-Bridge-Token": server.token},
            )
            self.assertEqual(st, 200)
            self.assertNotIn("Access-Control-Allow-Origin", hdrs)
            self.assertTrue(json.loads(data)["running"])

            # 6. Add task; resolving while still 'pending' (not popped) -> 409
            task = server.state.add_task("Test.Mod", "Test Mod", nexus_id=1915)
            payload = json.dumps({
                "task_id": task.task_id,
                "success": True,
                "download_url": "https://cf-files.nexusmods.com/cdn/1303/1915/mod.zip",
            }).encode("utf-8")
            st, _, _ = _req(
                "POST",
                "/api/resolve-task",
                {
                    "Host": f"127.0.0.1:{port}",
                    "X-Bridge-Token": server.token,
                    "Content-Type": "application/json",
                },
                body=payload,
            )
            self.assertEqual(st, 409)

            # 7. Pop task -> transitions to 'processing'
            st, _, data = _req(
                "GET",
                "/api/next-task",
                {"Host": f"127.0.0.1:{port}", "X-Bridge-Token": server.token},
            )
            self.assertEqual(st, 200)
            self.assertTrue(json.loads(data)["has_task"])

            # 8. Untrusted download_url -> 400
            bad_url_payload = json.dumps({
                "task_id": task.task_id,
                "success": True,
                "download_url": "https://evil.attacker.com/rce.zip",
            }).encode("utf-8")
            st, _, _ = _req(
                "POST",
                "/api/resolve-task",
                {
                    "Host": f"127.0.0.1:{port}",
                    "X-Bridge-Token": server.token,
                    "Content-Type": "application/json",
                },
                body=bad_url_payload,
            )
            self.assertEqual(st, 400)
            self.assertEqual(server.state.get_status(task.task_id), "processing")

            # 9. Valid trusted Nexus CDN URL -> 200
            st, _, _ = _req(
                "POST",
                "/api/resolve-task",
                {
                    "Host": f"127.0.0.1:{port}",
                    "X-Bridge-Token": server.token,
                    "Content-Type": "application/json",
                },
                body=payload,
            )
            self.assertEqual(st, 200)
            self.assertEqual(server.state.get_status(task.task_id), "resolved")

            # 10. Second resolve attempt on already-resolved task -> 409
            st, _, _ = _req(
                "POST",
                "/api/resolve-task",
                {
                    "Host": f"127.0.0.1:{port}",
                    "X-Bridge-Token": server.token,
                    "Content-Type": "application/json",
                },
                body=payload,
            )
            self.assertEqual(st, 409)
        finally:
            server.stop()

    # --- Finding 11: Deterministic SQLite Connection Closing ---
    def test_database_connect_closes_connection_deterministically(self) -> None:
        with self.db._connect() as conn:
            row = conn.execute("SELECT 1 AS v;").fetchone()
            self.assertEqual(row["v"], 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1;")


class AsyncAuditRemediationTests(IsolatedEnvMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._setup_isolated_env()

    def tearDown(self) -> None:
        self._teardown_isolated_env()

    # --- Finding 2: Bridge Redirect Validation ---
    async def test_bridge_redirect_validation_blocks_untrusted_hop(self) -> None:
        server = self.bridge_mod.LocalBridgeServer(port=0)

        def _evil_redirect_handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "www.nexusmods.com":
                return httpx.Response(302, headers={"Location": "https://evil.example/payload.zip"})
            return httpx.Response(200, content=b"evil")

        task = self.bridge_mod.BridgeDownloadTask(
            task_id="t1",
            unique_id="Test.Mod",
            name="Test Mod",
            nexus_id=1915,
            download_url="https://www.nexusmods.com/download/123",
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(_evil_redirect_handler)) as client:
            with self.assertRaises(ValueError):
                await server._download_cdn_stream(task, client=client)

        # Valid Nexus -> Nexus CDN redirect succeeds
        def _valid_redirect_handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "www.nexusmods.com":
                return httpx.Response(302, headers={"Location": "https://cf-files.nexus-cdn.com/mod.zip"})
            return httpx.Response(200, content=b"PK\x05\x06" + b"\x00" * 18)

        async with httpx.AsyncClient(transport=httpx.MockTransport(_valid_redirect_handler)) as client:
            out = await server._download_cdn_stream(task, client=client)
            self.assertTrue(out.exists())
            self.assertEqual(out.read_bytes(), b"PK\x05\x06" + b"\x00" * 18)

        # Excessive redirects (> MAX_REDIRECT_HOPS) must raise ValueError
        def _loop_redirect_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"Location": "https://cf-files.nexus-cdn.com/loop.zip"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_loop_redirect_handler)) as client:
            with self.assertRaises(ValueError):
                await server._download_cdn_stream(task, client=client)

    # --- Finding 4: GitHub Monorepo Asset Matching ---
    async def test_github_monorepo_filters_dev_zips_and_prevents_wrong_mod(self) -> None:
        releases_payload = [
            {
                "draft": True,
                "prerelease": False,
                "tag_name": "ContentPatcher/9.9.9",
                "name": "ContentPatcher 9.9.9",
                "assets": [
                    {"name": "ContentPatcher-9.9.9.zip", "browser_download_url": "https://example/draft.zip"}
                ],
            },
            {
                "draft": False,
                "prerelease": False,
                "tag_name": "TractorMod/4.19.0",
                "name": "TractorMod 4.19.0",
                "assets": [
                    {"name": "TractorMod-4.19.0-for-developers.zip", "browser_download_url": "https://example/tractor-dev.zip"},
                    {"name": "TractorMod-4.19.0.zip", "browser_download_url": "https://example/tractor.zip"},
                ],
            },
            {
                "draft": False,
                "prerelease": False,
                "tag_name": "ContentPatcher/2.5.0",
                "name": "ContentPatcher 2.5.0",
                "assets": [
                    {"name": "ContentPatcher-2.5.0-for-developers.zip", "browser_download_url": "https://example/cp-dev.zip"},
                    {"name": "ContentPatcher-2.5.0.zip", "browser_download_url": "https://example/cp.zip"},
                ],
            },
        ]

        def _gh_handler(request: httpx.Request) -> httpx.Response:
            self.assertIn("/releases", str(request.url))
            return httpx.Response(200, json=releases_payload)

        gh = self.github_mod.GitHubDownloader(github_token="test")
        async with httpx.AsyncClient(transport=httpx.MockTransport(_gh_handler)) as client:
            url, filename = await gh.resolve_release_asset_url(
                "Pathoschild/StardewMods",
                preferred_mod_name="ContentPatcher",
                client=client,
            )
            self.assertEqual(url, "https://example/cp.zip")
            self.assertEqual(filename, "ContentPatcher-2.5.0.zip")

            # Unmatched mod on monorepo must raise ValueError, NOT download TractorMod!
            with self.assertRaises(ValueError):
                await gh.resolve_release_asset_url(
                    "Pathoschild/StardewMods",
                    preferred_mod_name="LookupAnything",
                    client=client,
                )

    # --- Finding 10 & 11: Timeout Preserves Downloading Tasks & Reuses Single AsyncClient ---
    async def test_bridge_timeout_preserves_downloading_and_reuses_client(self) -> None:
        server = self.bridge_mod.LocalBridgeServer(port=0)
        seen_clients: list[int] = []

        async def _slow_download(task, client=None):
            seen_clients.append(id(client))
            await asyncio.sleep(0.35)
            out = self.config.DOWNLOADS_DIR / f"{task.task_id}.zip"
            out.write_bytes(b"ok")
            return out

        server._download_cdn_stream = _slow_download  # type: ignore[method-assign]

        async def _resolve_first_only():
            await asyncio.sleep(0.05)
            popped = server.state.pop_next_pending()
            assert popped is not None
            server.state.mark_resolved(
                popped["task_id"],
                success=True,
                download_url="https://cf-files.nexusmods.com/mod1.zip",
            )

        resolver_task = asyncio.create_task(_resolve_first_only())
        try:
            tasks = await server.resolve_and_download_batch(
                [
                    {"unique_id": "Test.Fast", "name": "Fast", "nexus_id": 100},
                    {"unique_id": "Test.Stuck", "name": "Stuck", "nexus_id": 200},
                ],
                timeout_per_mod=0.1,
                open_browser=False,
            )
        finally:
            await resolver_task
            server.stop()

        by_uid = {t.unique_id: t for t in tasks}
        self.assertEqual(by_uid["Test.Fast"].status, "completed")
        self.assertEqual(by_uid["Test.Stuck"].status, "failed")
        self.assertEqual(len(seen_clients), 1)

        # Verify shared client across 2 completed downloads in one batch
        seen_clients.clear()

        async def _resolve_both():
            await asyncio.sleep(0.05)
            for _ in range(2):
                popped = server.state.pop_next_pending()
                assert popped is not None
                server.state.mark_resolved(
                    popped["task_id"],
                    success=True,
                    download_url=f"https://cf-files.nexusmods.com/{popped['task_id']}.zip",
                )

        resolver_task2 = asyncio.create_task(_resolve_both())
        try:
            tasks2 = await server.resolve_and_download_batch(
                [
                    {"unique_id": "Test.A", "name": "A", "nexus_id": 1},
                    {"unique_id": "Test.B", "name": "B", "nexus_id": 2},
                ],
                timeout_per_mod=2.0,
                open_browser=False,
            )
        finally:
            await resolver_task2
            server.stop()

        self.assertTrue(all(t.status == "completed" for t in tasks2))
        self.assertEqual(len(seen_clients), 2)
        self.assertEqual(seen_clients[0], seen_clients[1])

    # --- Finding 6: Offloading Blocking Extraction/Deploy to Thread ---
    async def test_updater_offloads_install_and_deploy_to_thread(self) -> None:
        mod_zip_v1 = self.base / "gh_v1.zip"
        mod_zip_v2 = self.base / "gh_v2.zip"
        _make_mod_zip(mod_zip_v1, "Test.GHMod", "GHMod", "1.0.0")
        _make_mod_zip(mod_zip_v2, "Test.GHMod", "GHMod", "2.0.0")
        self.pm.install_from_archive(mod_zip_v1, profile_name="default")

        loop_thread = threading.get_ident()
        install_threads: list[int] = []
        deploy_threads: list[int] = []

        orig_install = self.pm.install_from_archive
        orig_deploy = self.pm.deploy_profile

        def _wrapped_install(*args, **kwargs):
            install_threads.append(threading.get_ident())
            return orig_install(*args, **kwargs)

        def _wrapped_deploy(*args, **kwargs):
            deploy_threads.append(threading.get_ident())
            return orig_deploy(*args, **kwargs)

        self.pm.install_from_archive = _wrapped_install  # type: ignore[method-assign]
        self.pm.deploy_profile = _wrapped_deploy  # type: ignore[method-assign]

        from smapi_client import ModUpdateInfo

        fake_smapi = mock.AsyncMock()
        fake_smapi.check_mods_async.return_value = {
            "Test.GHMod": ModUpdateInfo(
                unique_id="Test.GHMod",
                installed_version="1.0.0",
                latest_version="2.0.0",
                has_update=True,
                github_repo="Owner/GHMod",
            )
        }
        fake_gh = mock.MagicMock()
        fake_gh.create_client.return_value = httpx.AsyncClient()
        fake_gh.download_from_repo = mock.AsyncMock(return_value=mod_zip_v2)

        upd = self.updater_mod.ModUpdater(
            db=self.db,
            profile_manager=self.pm,
            smapi_client=fake_smapi,
            gh_downloader=fake_gh,
        )
        summary = await upd.auto_update_profile("default", redeploy=True)
        self.assertEqual(len(summary.updated_via_github), 1)
        self.assertEqual(len(install_threads), 1)
        self.assertEqual(len(deploy_threads), 1)
        self.assertNotEqual(install_threads[0], loop_thread)
        self.assertNotEqual(deploy_threads[0], loop_thread)

    # --- Finding 8, 9, 11: Textual TUI Regression Tests ---
    async def test_tui_rich_escaping_search_cache_and_bulk_update_resilience(self) -> None:
        self.config.save_settings({
            "game_path": str(self.game_dir),
            "active_profile": "default",
            "bridge_port": 0,
            "github_token": "",
            "smapi_version": "4.1.0",
            "game_version": "1.6.14",
        })

        import app as app_mod
        importlib.reload(app_mod)

        # Install mods with hostile Rich markup in name/description and a disabled mod
        hostile_zip = self.base / "hostile.zip"
        _make_mod_zip(hostile_zip, "Test.Hostile", "[CP] Evil [/] [bold red]Mod[/]", "1.0.0")
        disabled_zip_v1 = self.base / "disabled_v1.zip"
        _make_mod_zip(disabled_zip_v1, "Test.Disabled", "Disabled Mod", "1.0.0")
        disabled_zip_v2 = self.base / "disabled_v2.zip"
        _make_mod_zip(disabled_zip_v2, "Test.Disabled", "Disabled Mod", "2.0.0")
        corrupt_zip = self.base / "corrupt.zip"
        corrupt_zip.write_bytes(b"not a valid archive at all")

        self.pm.install_from_archive(hostile_zip, profile_name="default")
        self.pm.install_from_archive(disabled_zip_v1, profile_name="default")
        self.db.set_profile_mod("default", "Test.Disabled", "1.0.0", enabled=False)

        tui = app_mod.StardewTUIApp()
        try:
            async with tui.run_test(size=(140, 45)) as pilot:
                await pilot.pause()

                # Finding 9: Hostile Rich markup rendered cleanly in table, detail bar, and modals without MarkupError
                table = tui.query_one("#mods_table", app_mod.DataTable)
                self.assertEqual(table.row_count, 2)
                tui._update_selected_mod_detail()

                # Open DeleteModModal and ConfigEditorModal for the hostile-markup mod
                tui.push_screen(
                    app_mod.DeleteModModal(
                        mod_name="[CP] Evil [/] [bold red]Mod[/]",
                        unique_id="Test.Hostile",
                        version="1.0.0",
                        active_profile="default",
                        used_profiles=["default", "coop"],
                    )
                )
                await pilot.pause()
                tui.pop_screen()
                await pilot.pause()

                cfg_file = self.base / "hostile_cfg.json"
                cfg_file.write_text("{}", encoding="utf-8")
                tui.push_screen(
                    app_mod.ConfigEditorModal("[CP] Evil [/] [bold red]Mod[/]", cfg_file)
                )
                await pilot.pause()
                tui.pop_screen()
                await pilot.pause()

                # Finding 1 in TUI: creating a traversal profile name is rejected cleanly
                quick_inp = tui.query_one("#input_quick_action", app_mod.Input)
                quick_inp.value = "../../evil_profile"
                await pilot.click("#btn_new_profile")
                await pilot.pause()
                self.assertEqual(tui.active_profile, "default")
                self.assertNotIn("../../evil_profile", tui.db.list_profiles())

                # Finding 11: Typing in search input filters cached mods WITHOUT hitting SQLite
                with mock.patch.object(tui.db, "get_profile_mods", wraps=tui.db.get_profile_mods) as spy_db:
                    search_input = tui.query_one("#input_search", app_mod.Input)
                    search_input.value = "Disabled"
                    await pilot.pause()
                    self.assertEqual(table.row_count, 1)
                    search_input.value = ""
                    await pilot.pause()
                    self.assertEqual(table.row_count, 2)
                    self.assertEqual(spy_db.call_count, 0)

                # Finding 8: Bulk update survives corrupt archive & preserves disabled state
                from updater import PendingNexusDownload, UpdateSummary
                from bridge import BridgeDownloadTask

                fake_summary = UpdateSummary(
                    checked_count=2,
                    up_to_date_count=0,
                    pending_nexus_queue=[
                        PendingNexusDownload("Test.Hostile", "[CP] Evil [/]", 111, "1.0.0", "2.0.0", None),
                        PendingNexusDownload("Test.Disabled", "Disabled Mod", 222, "1.0.0", "2.0.0", None),
                    ],
                )
                tui.updater.auto_update_profile = mock.AsyncMock(return_value=fake_summary)  # type: ignore[method-assign]
                tui.bridge_server.resolve_and_download_batch = mock.AsyncMock(  # type: ignore[method-assign]
                    return_value=[
                        BridgeDownloadTask(
                            task_id="t_bad",
                            unique_id="Test.Hostile",
                            name="[CP] Evil [/]",
                            nexus_id=111,
                            status="completed",
                            local_archive=corrupt_zip,
                        ),
                        BridgeDownloadTask(
                            task_id="t_good",
                            unique_id="Test.Disabled",
                            name="Disabled Mod",
                            nexus_id=222,
                            status="completed",
                            local_archive=disabled_zip_v2,
                        ),
                    ]
                )

                await tui._run_full_update_workflow()
                await pilot.pause()

                mods_after = {m["unique_id"]: m for m in tui.db.get_profile_mods("default")}
                # Disabled mod updated to v2.0.0 AND stayed disabled!
                self.assertEqual(mods_after["Test.Disabled"]["version"], "2.0.0")
                self.assertEqual(mods_after["Test.Disabled"]["enabled"], 0)
                # Hostile mod stayed at 1.0.0 and didn't crash the loop
                self.assertEqual(mods_after["Test.Hostile"]["version"], "1.0.0")
                # Deploy ran (Hostile is enabled so symlink exists; Disabled is disabled so no symlink)
                self.assertTrue((self.game_dir / "Mods" / "Test.Hostile").is_symlink())
                self.assertFalse((self.game_dir / "Mods" / "Test.Disabled").exists())
        finally:
            tui.bridge_server.stop()


if __name__ == "__main__":
    unittest.main()
