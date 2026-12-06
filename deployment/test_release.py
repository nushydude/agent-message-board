"""Release tooling tests; run with python -m unittest discover -s deployment."""
import importlib.util
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
SCRATCH = Path.home() / "AppData/Local/hermes/cache/scratch"
SCRATCH.mkdir(parents=True, exist_ok=True)


class ReleaseInventoryTests(unittest.TestCase):
    """Inert scratch files only: never execute a release or install a runtime."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location("release_tool", HERE / "release.py")
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)
        temporary = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.release = self.root / "releases/fixture"
        self.release.mkdir(parents=True)
        for name in ("runtime.py", "launch.cmd", "venv/Lib/package.py"):
            path = self.release / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"inert fixture, never executed\n")
        self.manifest = {"status": "ready", "sha256": {
            path.relative_to(self.release).as_posix(): self.tool.digest(path)
            for path in self.release.rglob("*") if path.is_file()}}
        self.write_manifest()
        (self.root / "current.txt").write_bytes(b"previous\r\n")
        (self.root / "launch.cmd").write_bytes(b"existing launcher\r\n")

    def write_manifest(self):
        (self.release / "manifest.json").write_text(
            json.dumps(self.manifest), encoding="utf-8")

    def assert_rejected_before_smoke(self):
        before = {name: (self.root / name).read_bytes()
                  for name in ("current.txt", "launch.cmd")}
        with patch.object(self.tool, "smoke") as smoke:
            with self.assertRaises(ValueError):
                self.tool.select_release(self.root, "fixture", stopped=True)
            smoke.assert_not_called()
        for name, contents in before.items():
            self.assertEqual((self.root / name).read_bytes(), contents)
        self.assertEqual(list(self.root.glob("current-*.tmp")), [])

    def test_invalid_manifest_structure_rejected_before_smoke(self):
        for value in (None, [], "ready", {}, {"status": "ready"},
                      {"status": "ready", "sha256": None},
                      {"status": "ready", "sha256": []},
                      {"status": "ready", "sha256": {}}):
            with self.subTest(value=value):
                self.manifest = value
                self.write_manifest()
                self.assert_rejected_before_smoke()

    def test_duplicate_json_keys_rejected_before_smoke(self):
        valid = json.dumps(self.manifest)
        texts = ('{"status":"not-ready",' + valid[1:],
                 valid.replace('"runtime.py":', '"runtime.py":"' + '0' * 64
                               + '","runtime.py":'), '{not json')
        for text in texts:
            with self.subTest(text=text):
                (self.release / "manifest.json").write_text(text, encoding="utf-8")
                self.assert_rejected_before_smoke()

    def test_invalid_inventory_entries_rejected_before_smoke(self):
        original = self.manifest["sha256"].copy()
        for key in ("../outside", "/outside", "C:/outside", "C:outside", "//host/share",
                    "venv\\package.py", "venv/../runtime.py", "./runtime.py",
                    "venv//package.py", "", "runtime.py/", "runtime.py.",
                    "runtime.py ", "runtime.py:stream", "manifest.json", "RUNTIME.PY"):
            with self.subTest(key=key):
                self.manifest["sha256"] = {**original, key: "0" * 64}
                self.write_manifest()
                self.assert_rejected_before_smoke()
        for value in (None, 1, [], {}, "", "0" * 63, "g" * 64):
            with self.subTest(value=value):
                self.manifest["sha256"] = {**original, "runtime.py": value}
                self.write_manifest()
                self.assert_rejected_before_smoke()

    def test_missing_or_changed_payload_rejected_before_smoke(self):
        path = self.release / "runtime.py"
        original = path.read_bytes()
        path.unlink()
        self.assert_rejected_before_smoke()
        path.write_bytes(original + b"changed")
        self.assert_rejected_before_smoke()

    def test_existing_manifest_format_and_complete_bytecode_inventory(self):
        self.assertEqual(self.tool.verify_release(self.release), self.manifest)
        for name in ("legacy.pyc", "venv/__pycache__/package.cpython-314.pyc"):
            path = self.release / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"inert bytecode placeholder")
            self.manifest["sha256"][name] = self.tool.digest(path)
        self.write_manifest()
        self.assertEqual(self.tool.verify_release(self.release), self.manifest)
        self.assertEqual(self.tool.release_inventory(self.release), self.manifest["sha256"])

    def test_empty_inventory_is_never_ready(self):
        for path in self.release.rglob("*"):
            if path.is_file():
                path.unlink()
        self.manifest = {"status": "ready", "sha256": {}}
        self.write_manifest()
        self.assert_rejected_before_smoke()

    def test_reparse_paths_rejected_before_smoke(self):
        # Inject only filesystem metadata; do not create links or touch outside roots.
        original_lstat = Path.lstat
        for path in (self.release, self.release.parent, self.release / "manifest.json",
                     self.release / "runtime.py", self.release / "venv"):
            def lstat(candidate, *, _target=path):
                result = original_lstat(candidate)
                if candidate == _target:
                    return SimpleNamespace(st_mode=result.st_mode,
                                           st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return result
            with self.subTest(path=path), patch.object(Path, "lstat", lstat):
                self.assert_rejected_before_smoke()

    def test_symlink_metadata_rejected_before_hashing(self):
        original_lstat = Path.lstat
        target = self.release / "runtime.py"

        def lstat(candidate):
            result = original_lstat(candidate)
            if candidate == target:
                return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_file_attributes=0)
            return result

        with patch.object(Path, "lstat", lstat), patch.object(self.tool, "digest") as digest:
            self.assert_rejected_before_smoke()
            self.assertNotIn(unittest.mock.call(target), digest.call_args_list)

    def test_non_regular_payload_rejected(self):
        original_lstat = Path.lstat
        target = self.release / "runtime.py"

        def lstat(candidate):
            result = original_lstat(candidate)
            if candidate == target:
                return SimpleNamespace(st_mode=stat.S_IFIFO | 0o600, st_file_attributes=0)
            return result

        with patch.object(Path, "lstat", lstat):
            self.assert_rejected_before_smoke()

    def test_fixture_activation_and_rollback_share_verification(self):
        # Exercise selector writes only inside this disposable fixture. No interpreter
        # is present and smoke is mocked, so nothing in either tree is executable.
        (self.root / "launch.cmd").write_bytes((self.release / "launch.cmd").read_bytes())
        second = self.root / "releases/second"
        shutil.copytree(self.release, second)
        with patch.object(self.tool, "smoke") as smoke:
            self.tool.select_release(self.root, "second", stopped=True)
            self.assertEqual((self.root / "current.txt").read_bytes(), b"second\r\n")
            self.tool.select_release(self.root, "fixture", stopped=True)
            self.assertEqual((self.root / "current.txt").read_bytes(), b"fixture\r\n")
            self.assertEqual(smoke.call_count, 2)
            (second / "unlisted.txt").write_bytes(b"inert extra")
            with self.assertRaises(ValueError):
                self.tool.select_release(self.root, "second", stopped=True)
            self.assertEqual(smoke.call_count, 2)
            self.assertEqual((self.root / "current.txt").read_bytes(), b"fixture\r\n")

    def test_unlisted_files_rejected_before_smoke(self):
        for name in ("extra.py", "venv/extra.pth", "venv/plugin.dll", "extra.pyc",
                     "venv/__pycache__/package.cpython-314.pyc",
                     "venv/__pycache__/data.txt", "venv/manifest.json"):
            with self.subTest(name=name):
                path = self.release / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"inert extra fixture")
                try:
                    self.assert_rejected_before_smoke()
                finally:
                    path.unlink()


@unittest.skipUnless(os.name == "nt", "Windows uv junction policy")
class ManagedAliasTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("release_tool", HERE / "release.py")
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)
        temporary = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(temporary.cleanup)
        self.release = Path(temporary.name)
        self.managed = self.release / "python/cpython-3.14.7-windows-x86_64-none/python.exe"
        self.managed.parent.mkdir(parents=True)
        self.managed.write_bytes(b"inert interpreter fixture")
        self.alias = self.release / "python/cpython-3.14-windows-x86_64-none"

    def junction(self, target):
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(self.alias), str(target)],
                       check=True, capture_output=True)

    def test_only_exact_uv_alias_is_removed_before_runtime_creation(self):
        self.junction(self.managed.parent)
        self.tool.remove_uv_alias(self.release, self.managed, "3.14.7")
        self.assertFalse(os.path.lexists(self.alias))
        self.assertEqual(self.managed.read_bytes(), b"inert interpreter fixture")
        self.tool.release_inventory(self.release)
        self.tool.remove_uv_alias(self.release, self.managed, "3.14.7")  # no alias is fine

    def test_wrong_target_and_regular_alias_fail_closed(self):
        other = self.release / "other"
        other.mkdir()
        self.junction(other)
        with self.assertRaises(ValueError):
            self.tool.remove_uv_alias(self.release, self.managed, "3.14.7")
        self.assertTrue(self.alias.is_junction())
        self.alias.rmdir()
        self.alias.mkdir()
        with self.assertRaises(ValueError):
            self.tool.remove_uv_alias(self.release, self.managed, "3.14.7")
        self.assertTrue(self.alias.is_dir())

    def test_unknown_junction_remains_rejected_by_strict_inventory(self):
        self.junction(self.managed.parent)
        self.tool.remove_uv_alias(self.release, self.managed, "3.14.7")
        unexpected = self.release / "unexpected"
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(unexpected),
                        str(self.managed.parent)], check=True, capture_output=True)
        with self.assertRaises(ValueError):
            self.tool.release_inventory(self.release)
        self.assertTrue(unexpected.is_junction())

    def test_wrong_interpreter_identity_prevents_alias_removal(self):
        self.junction(self.managed.parent)
        with self.assertRaises(ValueError):
            self.tool.remove_uv_alias(self.release, self.managed, "3.14.8")
        self.assertTrue(self.alias.is_junction())

    def test_existing_runtime_prevents_alias_removal(self):
        self.junction(self.managed.parent)
        (self.release / "venv").mkdir()
        with self.assertRaises(ValueError):
            self.tool.remove_uv_alias(self.release, self.managed, "3.14.7")
        self.assertTrue(self.alias.is_junction())


class ReleaseSafetyTests(unittest.TestCase):
    def test_release_identifiers_cannot_escape_root(self):
        tool = HERE / "release.py"
        self.assertTrue(tool.is_file(), "release tool has not been implemented")
        spec = importlib.util.spec_from_file_location("release_tool", tool)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            root = Path(directory)
            for value in ("..", "../escape", "a/b", "a\\b", "C:", "", "a b"):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    module.release_path(root, value)
            self.assertEqual(module.release_path(root, "20261206-1"), root / "releases" / "20261206-1")

    def test_selection_is_explicit_and_requires_ready_release(self):
        spec = importlib.util.spec_from_file_location("release_tool", HERE / "release.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertTrue(hasattr(module, "select_release"), "selection is not implemented")
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            root = Path(directory)
            with self.assertRaises((ValueError, FileNotFoundError)):
                module.select_release(root, "missing", stopped=True)
            self.assertFalse((root / "current.txt").exists())
            with self.assertRaises(ValueError):
                module.select_release(root, "missing", stopped=False)

    def test_backup_is_consistent_and_preserves_originals(self):
        spec = importlib.util.spec_from_file_location("release_tool", HERE / "release.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertTrue(hasattr(module, "backup"), "backup is not implemented")
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            root = Path(directory)
            (root / "state").mkdir()
            (root / "config").mkdir()
            config = root / "config/board.json"
            config.write_text('{"private": "fixture-only"}', encoding="utf-8")
            database = root / "state/board.sqlite3"
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute("CREATE TABLE evidence (value TEXT)")
                connection.execute("INSERT INTO evidence VALUES ('kept')")
            original = (database.read_bytes(), config.read_bytes())
            with self.assertRaises(ValueError):
                module.backup(root, stopped=False)
            result = module.backup(root, stopped=True)
            with closing(sqlite3.connect(result / "board.sqlite3")) as connection:
                self.assertEqual(connection.execute("SELECT value FROM evidence").fetchone()[0], "kept")
            self.assertEqual((result / "board.json").read_bytes(), original[1])
            self.assertEqual((database.read_bytes(), config.read_bytes()), original)

    def test_modified_release_is_not_selectable(self):
        import json
        spec = importlib.util.spec_from_file_location("release_tool", HERE / "release.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            root = Path(directory)
            release = root / "releases/r1"
            release.mkdir(parents=True)
            artifact = release / "runtime.py"
            artifact.write_text("original", encoding="utf-8")
            manifest = {"status": "ready", "sha256": {"runtime.py": module.digest(artifact)}}
            (release / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            module.verify_release(release)
            artifact.write_text("modified", encoding="utf-8")
            with self.assertRaises(ValueError):
                module.select_release(root, "r1", stopped=True)
            self.assertFalse((root / "current.txt").exists())

    @unittest.skipUnless(os.environ.get("AMB_RELEASE_INTEGRATION") == "1", "downloads two managed runtimes")
    def test_fixture_stage_activate_and_rollback(self):
        spec = importlib.util.spec_from_file_location("release_tool", HERE / "release.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertTrue(hasattr(module, "stage"), "staging is not implemented")
        scratch = Path.home() / "AppData/Local/hermes/cache/scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        # Keep final runtime paths short; retain evidence for inspection.
        root = Path(tempfile.mkdtemp(prefix="abr-", dir=scratch))
        source = root / "synthetic-source"
        source.mkdir(parents=True)
        for name in ("pyproject.toml", "uv.lock"):
            shutil.copy2(HERE.parent / name, source / name)
        # The writer may still be changing metadata/lock independently. Resolve only
        # this disposable fixture; real stage always uses --locked and fails closed.
        subprocess.run(["uv", "lock", "--project", str(source)], check=True)
        package = source / "src/agent_board"
        shutil.copytree(HERE.parent / "src/agent_board", package,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (package / "cli.py").write_text(
            'import argparse\ndef main():\n    argparse.ArgumentParser(description="SYNTHETIC FIXTURE ONLY").parse_args()\n',
            encoding="utf-8")
        app = root / "app with spaces"
        module.stage(app, source, "r1", python="3.14.7")
        self.assertFalse((app / "current.txt").exists())
        with self.assertRaises(FileExistsError):
            module.stage(app, source, "r1", python="3.14.7")
        module.select_release(app, "r1", stopped=True)
        module.stage(app, source, "r2", python="3.14.7")
        module.select_release(app, "r2", stopped=True)
        module.select_release(app, "r1", stopped=True)
        self.assertEqual((app / "current.txt").read_text().strip(), "r1")
        first = app / "releases/r1/venv/Lib/site-packages/httpx/__init__.py"
        second = app / "releases/r2/venv/Lib/site-packages/httpx/__init__.py"
        self.assertFalse(os.path.samefile(first, second))
        development = HERE.parent / ".venv/Lib/site-packages/httpx/__init__.py"
        if development.exists():
            self.assertFalse(os.path.samefile(first, development))
        # Actual CMD wrapper with an unrelated cwd and polluted selector/Python env.
        env = {**os.environ, "AMB_RELEASE": "outside", "PYTHONPATH": str(source / "src")}
        result = subprocess.run(["cmd.exe", "/d", "/c", str(app / "launch.cmd"), "--help"],
                                check=False, cwd=scratch, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SYNTHETIC FIXTURE ONLY", result.stdout)
        (app / "current.txt").unlink()
        result = subprocess.run(["cmd.exe", "/d", "/c", str(app / "launch.cmd"), "--help"],
                                check=False, cwd=scratch, env=env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        module.select_release(app, "r1", stopped=True)
        print(f"Synthetic rehearsal retained at {root}")


class PruneReleaseTests(unittest.TestCase):
    def test_prune_keeps_newest_and_active_and_handles_failed(self):
        spec = importlib.util.spec_from_file_location("release_tool", HERE / "release.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            releases = root / "releases"
            releases.mkdir()
            for idx in range(1, 8):
                rel = releases / f"20261206-{idx}"
                rel.mkdir()
                (rel / "manifest.json").write_text(
                    json.dumps({"status": "ready", "created_at": f"2026-12-06T0{idx}:00:00+00:00"}),
                    encoding="utf-8",
                )
            failed = releases / "20261206-bad"
            failed.mkdir()
            # Active release is the oldest one — must never be deleted even when keep=5.
            (root / "current.txt").write_text("20261206-1\r\n", encoding="utf-8")

            dry = module.prune(root, keep=5, delete_failed=True, dry_run=True)
            self.assertEqual(dry["removed_ready"], ["20261206-2"])
            self.assertEqual(dry["removed_failed"], ["20261206-bad"])
            self.assertTrue((releases / "20261206-2").exists())
            self.assertTrue(failed.exists())

            keep_failed = module.prune(root, keep=5, delete_failed=False, dry_run=False)
            self.assertEqual(keep_failed["removed_ready"], ["20261206-2"])
            self.assertEqual(keep_failed["removed_failed"], [])
            self.assertEqual(keep_failed["retained_failed"], ["20261206-bad"])
            self.assertFalse((releases / "20261206-2").exists())
            self.assertTrue((releases / "20261206-1").exists())
            self.assertTrue(failed.exists())

            final = module.prune(root, keep=5, delete_failed=True, dry_run=False)
            self.assertEqual(final["removed_failed"], ["20261206-bad"])
            self.assertFalse(failed.exists())
            self.assertTrue((releases / "20261206-1").exists())
            self.assertTrue((releases / "20261206-7").exists())


if __name__ == "__main__":
    unittest.main()
