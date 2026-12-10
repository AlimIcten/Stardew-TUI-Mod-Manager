import io
import json
import os
import stat
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path


class SecurityHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="stardew_sec_test_")
        base = Path(self._tmp.name)
        os.environ["XDG_DATA_HOME"] = str(base / "data")
        os.environ["XDG_CONFIG_HOME"] = str(base / "config")
        os.environ["XDG_CACHE_HOME"] = str(base / "cache")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_sanitize_path_component_blocks_traversal(self) -> None:
        from profile_manager import _sanitize_path_component

        self.assertEqual(_sanitize_path_component("Pathoschild.ContentPatcher"), "Pathoschild.ContentPatcher")
        with self.assertRaises(ValueError):
            _sanitize_path_component("../../etc/passwd")
        with self.assertRaises(ValueError):
            _sanitize_path_component("..")

    def test_zip_slip_blocked(self) -> None:
        from profile_manager import ProfileManager

        base = Path(self._tmp.name)
        bad_zip = base / "evil.zip"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("../../escaped.txt", "pwned")

        dest = base / "out_zip"
        dest.mkdir()
        with self.assertRaises(ValueError):
            ProfileManager._safe_extract_archive(bad_zip, dest)

    def test_tar_slip_blocked(self) -> None:
        from profile_manager import ProfileManager

        base = Path(self._tmp.name)
        bad_tar = base / "evil.tar.gz"
        with tarfile.open(bad_tar, "w:gz") as tf:
            info = tarfile.TarInfo(name="../../escaped.txt")
            data = b"pwned"
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

        dest = base / "out_tar"
        dest.mkdir()
        with self.assertRaises(ValueError):
            ProfileManager._safe_extract_archive(bad_tar, dest)

    def test_settings_file_permissions_0600(self) -> None:
        import importlib
        import config

        importlib.reload(config)
        config.save_settings({"game_path": "", "active_profile": "default", "github_token": ""})
        mode = stat.S_IMODE(config.SETTINGS_FILE.stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_manifest_parser_handles_comments_and_bom(self) -> None:
        from manifest_parser import parse_manifest_file

        base = Path(self._tmp.name)
        mf = base / "manifest.json"
        mf.write_text(
            "\ufeff{\n"
            '  // SMAPI comment\n'
            '  "Name": "Test Mod",\n'
            '  "Author": "Tester",\n'
            '  "Version": "1.0.0",\n'
            '  "UniqueID": "Tester.TestMod",\n'
            '  "UpdateKeys": ["Nexus:1234",],\n'
            "}\n",
            encoding="utf-8",
        )
        parsed = parse_manifest_file(mf)
        self.assertEqual(parsed.unique_id, "Tester.TestMod")
        self.assertEqual(parsed.nexus_id, 1234)


if __name__ == "__main__":
    unittest.main()
