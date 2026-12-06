"""Explicit, offline-selectable Windows releases; no services or global restarts."""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRATCH = Path.home() / "AppData/Local/hermes/cache/scratch"


def release_path(root, name):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name):
        raise ValueError("release ID must be 1-64 ASCII letters, digits, underscores or hyphens")
    return Path(root) / "releases" / name


def digest(path):
    with Path(path).open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def run(*args, cwd=None, env=None):
    subprocess.run([str(arg) for arg in args], check=True, cwd=cwd, env=env)


def regular_kind(path):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"release links/reparse points are not allowed: {path}")
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise ValueError(f"release contains a non-regular path: {path}")
    return info.st_mode


def release_directory(release):
    release = Path(release).absolute()
    # Check before resolving or traversing: junctions may hide in parent paths too.
    for path in reversed((release, *release.parents)):
        if not stat.S_ISDIR(regular_kind(path)):
            raise ValueError(f"release directory is not a directory: {path}")
    return release


def release_inventory(release):
    """Hash all payload files, including executable bytecode and cache contents.

    Only the root manifest excludes itself. -B prevents bytecode writes, not reads;
    ignoring .pyc or __pycache__ would therefore hide executable runtime drift.
    Empty directories are not payload. Releases must remain stopped/immutable while
    checked; this is drift detection, not authentication or a concurrent-write lock.
    """
    release = release_directory(release)
    files, seen = {}, set()
    pending = [release]
    while pending:
        directory = pending.pop()
        for path in sorted(directory.iterdir()):
            mode = regular_kind(path)
            relative = path.relative_to(release).as_posix()
            normalized = inventory_name(relative)
            if normalized in seen:
                raise ValueError(f"ambiguous release path: {relative}")
            seen.add(normalized)
            if stat.S_ISDIR(mode):
                if normalized == "manifest.json":
                    raise ValueError("manifest.json must be a regular file")
                pending.append(path)
            elif relative != "manifest.json":
                files[relative] = path
    return {relative: digest(files[relative]) for relative in sorted(files)}


def inventory_name(relative):
    """Require one canonical, portable Windows-relative spelling per file."""
    parts = relative.split("/") if isinstance(relative, str) else []
    if (not parts or any(not part or part in (".", "..") or part.endswith((".", " "))
                         or re.search(r'[\\\\:<>"|?*\x00-\x1f]', part)
                         or re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?",
                                         part)
                         for part in parts)):
        raise ValueError(f"invalid release inventory path: {relative!r}")
    return relative.casefold()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate manifest key: {key}")
        result[key] = value
    return result


def verify_release(release):
    """Legacy sha256 manifests remain valid only with complete exact coverage.

    Old manifests that omitted bytecode fail closed: restage from trusted source;
    do not bless a changed tree by regenerating its manifest during promotion.
    Activation and rollback intentionally use the identical policy.
    """
    release = release_directory(release)
    if not stat.S_ISREG(regular_kind(release / "manifest.json")):
        raise ValueError("manifest.json must be a regular file")
    manifest = json.loads((release / "manifest.json").read_text(encoding="utf-8"),
                          object_pairs_hook=unique_object)
    if not isinstance(manifest, dict) or manifest.get("status") != "ready":
        raise ValueError("release is not ready")
    hashes = manifest.get("sha256")
    if not isinstance(hashes, dict) or not hashes:
        raise ValueError("release inventory must be a nonempty object")
    seen = {"manifest.json"}
    for relative, expected in hashes.items():
        normalized = inventory_name(relative)
        if normalized in seen or not isinstance(expected, str) or not re.fullmatch(
                r"[0-9a-f]{64}", expected):
            raise ValueError(f"invalid release inventory entry: {relative}")
        seen.add(normalized)
    if hashes != release_inventory(release):
        raise ValueError("release inventory or file integrity failed")
    return manifest


def smoke(release):
    run(release / "venv/Scripts/python.exe", "-I", "-B", release / "smoke.py",
        cwd=SCRATCH)


def remove_uv_alias(release, managed, python):
    """Remove only uv's verified minor-version alias, before a venv can depend on it.

    This is staging normalization, never a verifier exception or retained-release repair.
    Later uv commands receive the exact patch interpreter path, not alias discovery.
    """
    release = release_directory(release)
    expected = release / f"python/cpython-{python}-windows-x86_64-none/python.exe"
    if managed != expected or os.path.lexists(release / "venv"):
        raise ValueError("alias normalization requires the exact interpreter and no runtime yet")
    release_directory(managed.parent)
    if not stat.S_ISREG(regular_kind(managed)):
        raise ValueError("managed interpreter must be a regular file")
    alias = release / "python/cpython-3.14-windows-x86_64-none"
    if not os.path.lexists(alias):
        return
    # Do not traverse or recursively delete a reparse point. Accept only known
    # directory junction/symlink tags, with the exact in-release patch target.
    info = alias.lstat()
    if (getattr(info, "st_reparse_tag", None) not in
            (stat.IO_REPARSE_TAG_MOUNT_POINT, stat.IO_REPARSE_TAG_SYMLINK)
            or alias.resolve(strict=True) != managed.parent):
        raise ValueError("unexpected uv alias type or target; refusing removal")
    if alias.is_junction():
        alias.rmdir()
    else:
        alias.unlink()
    if os.path.lexists(alias):
        raise RuntimeError("uv alias removal readback failed")


def stage(root, source, name, *, python="3.14.7"):
    root, source = Path(root).resolve(), Path(source).resolve()
    if root.is_relative_to(source) or source.is_relative_to(root):
        raise ValueError("runtime and source must be separate directories")
    if not re.fullmatch(r"3\.14\.[0-9]+", python):
        raise ValueError("supply an exact supported CPython 3.14 patch version")
    for required in ("pyproject.toml", "uv.lock", "src/agent_board"):
        if not (source / required).exists():
            raise FileNotFoundError(source / required)
    release = release_path(root, name)
    release.mkdir(parents=True, exist_ok=False)
    # A failed stage stays unselectable. Never move an installed venv or reuse an ID.
    artifacts = release / "artifacts"
    artifacts.mkdir()
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("UV_", "PYTHON")) and key != "VIRTUAL_ENV"}
    env.update({key: str(SCRATCH) for key in ("TEMP", "TMP", "TMPDIR")})
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("uv is required for staging")
    SCRATCH.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="amb-", dir=SCRATCH, ignore_cleanup_errors=True) as temp:
        snapshot = Path(temp) / "source"
        snapshot.mkdir()
        for file in source.iterdir():
            if file.is_file() and (file.name in ("pyproject.toml", "uv.lock")
                                   or file.name.lower().startswith(("readme", "license"))):
                shutil.copy2(file, snapshot / file.name)
        shutil.copytree(source / "src", snapshot / "src",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        run(uv, "--no-config", "python", "install", python, "--install-dir", release / "python",
            "--no-bin", "--no-registry", cwd=snapshot, env=env)
        interpreters = list((release / "python").glob(f"cpython-{python}-*/python.exe"))
        if len(interpreters) != 1:
            raise RuntimeError("expected one release-local managed interpreter")
        managed = interpreters[0]
        remove_uv_alias(release, managed, python)
        run(uv, "--no-config", "venv", release / "venv", "--python", managed,
            "--no-python-downloads", cwd=snapshot, env=env)
        interpreter = release / "venv/Scripts/python.exe"
        requirements = artifacts / "requirements.lock"
        run(uv, "--no-config", "export", "--quiet", "--locked", "--no-default-groups", "--no-emit-project",
            "--output-file", requirements, "--python", managed, cwd=snapshot, env=env)
        shutil.copy2(snapshot / "uv.lock", artifacts / "uv.lock")
        shutil.copy2(snapshot / "pyproject.toml", artifacts / "pyproject.toml")
        run(uv, "--no-config", "build", "--wheel", "--out-dir", artifacts,
            "--python", managed, cwd=snapshot, env=env)
        wheels = list(artifacts.glob("*.whl"))
        if len(wheels) != 1:
            raise RuntimeError("expected exactly one application wheel")
        wheel = wheels[0]
        app_lock = artifacts / "application.lock"
        app_lock.write_text(f"{wheel.as_uri()} --hash=sha256:{digest(wheel)}\n", encoding="utf-8")
        run(uv, "--no-config", "pip", "install", "--python", interpreter,
            "--link-mode", "copy", "--require-hashes", "--only-binary", ":all:",
            "-r", requirements, cwd=snapshot, env=env)
        run(uv, "--no-config", "pip", "install", "--python", interpreter,
            "--link-mode", "copy", "--require-hashes", "--no-deps", "-r", app_lock,
            cwd=snapshot, env=env)
        run(uv, "--no-config", "pip", "check", "--python", interpreter, cwd=snapshot, env=env)
    for file in ("launch.cmd", "runtime.py", "smoke.py"):
        shutil.copy2(HERE / file, release / file)
    smoke(release)
    # Use the verifier's exact inventory policy for newly staged releases too.
    hashes = release_inventory(release)
    manifest = {"status": "ready", "release": name, "python": python,
                "source": str(source), "created_utc": datetime.now(UTC).isoformat(),
                "sha256": hashes}
    (release / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    verify_release(release)
    print(f"Staged {release}; current selector and durable state were not changed.")
    return release


def select_release(root, name, *, stopped=False):
    if not stopped:
        raise ValueError("stop only this app and its bridge clients; pass --stopped to confirm")
    root = Path(root).resolve()
    release = release_path(root, name)
    verify_release(release)
    smoke(release)
    launcher = (release / "launch.cmd").read_bytes()
    target = root / "launch.cmd"
    if target.exists() and target.read_bytes() != launcher:
        raise ValueError("existing launcher differs; refusing to overwrite it")
    if not target.exists():
        with target.open("xb") as handle:
            handle.write(launcher)
    pointer = root / ("current-" + uuid.uuid4().hex + ".tmp")
    try:
        with pointer.open("x", encoding="ascii", newline="\r\n") as handle:
            handle.write(name + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(pointer, root / "current.txt")
    finally:
        pointer.unlink(missing_ok=True)
    if (root / "current.txt").read_text(encoding="ascii").strip() != name:
        raise RuntimeError("selector readback failed")
    print(f"Selected {name}. Start this app manually; no processes were stopped or started.")


def backup(root, *, stopped=False):
    if not stopped:
        raise ValueError("stop this app and freeze config edits; pass --stopped to confirm")
    root = Path(root).resolve()
    database, config = root / "state/board.sqlite3", root / "config/board.json"
    if not config.is_file():
        raise FileNotFoundError(config)
    destination = root / "backups" / (datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
                                     + "-" + uuid.uuid4().hex[:8])
    destination.mkdir(parents=True, exist_ok=False)
    shutil.copy2(config, destination / "board.json")
    if database.exists():
        source = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        target = sqlite3.connect(destination / "board.sqlite3")
        try:
            source.backup(target)
            if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("backup failed SQLite integrity check")
        finally:
            target.close()
            source.close()
    metadata = {"database_present": database.exists(),
                "sha256": {file.name: digest(file) for file in destination.iterdir()}}
    (destination / "backup.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    for name, expected in metadata["sha256"].items():
        if digest(destination / name) != expected:
            raise RuntimeError("backup readback failed")
    print(f"Backup verified: {destination}; originals unchanged")
    return destination


def _release_ready_key(path):
    manifest = path / "manifest.json"
    if not manifest.is_file():
        return None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("status") != "ready":
        return None
    stamp = data.get("created_at") or data.get("staged_at") or ""
    return (stamp if isinstance(stamp, str) else "", manifest.stat().st_mtime, path.name)


def prune(root, *, keep=5, delete_failed=False, dry_run=False):
    """Keep the active release and newest N ready releases; optionally delete failed ones."""
    if keep < 1:
        raise ValueError("--keep must be at least 1")
    root = Path(root).resolve()
    releases_dir = root / "releases"
    current_file = root / "current.txt"
    active = current_file.read_text(encoding="utf-8").strip() if current_file.is_file() else None
    ready = []
    failed = []
    if releases_dir.is_dir():
        for entry in sorted(releases_dir.iterdir(), key=lambda p: p.name):
            if entry.is_symlink() or not entry.is_dir():
                continue
            key = _release_ready_key(entry)
            if key is not None:
                ready.append((key, entry))
            else:
                failed.append(entry)
    ready.sort(key=lambda item: item[0], reverse=True)
    kept_ready = [entry for _, entry in ready[:keep]]
    to_remove_ready = [entry for _, entry in ready[keep:] if entry.name != active]
    if active and all(entry.name != active for entry in kept_ready):
        active_entry = next((entry for _, entry in ready if entry.name == active), None)
        if active_entry is not None:
            kept_ready.append(active_entry)
    to_remove_failed = [entry for entry in failed if delete_failed and entry.name != active]
    retained_failed = [entry for entry in failed if entry not in to_remove_failed]
    removed_ready = []
    removed_failed = []
    skipped_in_use = []
    if dry_run:
        removed_ready = [entry.name for entry in to_remove_ready]
        removed_failed = [entry.name for entry in to_remove_failed]
    else:
        for entry in to_remove_ready:
            try:
                shutil.rmtree(entry)
                removed_ready.append(entry.name)
            except OSError:
                skipped_in_use.append(entry.name)
        for entry in to_remove_failed:
            try:
                shutil.rmtree(entry)
                removed_failed.append(entry.name)
            except OSError:
                skipped_in_use.append(entry.name)
    summary = {
        "active": active,
        "dry_run": dry_run,
        "kept": [entry.name for entry in kept_ready],
        "removed_ready": removed_ready,
        "removed_failed": removed_failed,
        "retained_failed": [entry.name for entry in retained_failed],
        "skipped_in_use": skipped_in_use,
    }
    print(json.dumps(summary, indent=2))
    return summary


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    stage_parser = commands.add_parser("stage", help="Build a new unselected immutable release")
    stage_parser.add_argument("--root", type=Path, required=True)
    stage_parser.add_argument("--source", type=Path, required=True)
    stage_parser.add_argument("--release", required=True)
    stage_parser.add_argument("--python", default="3.14.7")
    for command in ("activate", "rollback", "smoke", "backup"):
        child = commands.add_parser(command)
        child.add_argument("--root", type=Path, required=True)
        if command != "backup":
            child.add_argument("--release", required=True)
        if command in ("activate", "rollback", "backup"):
            child.add_argument("--stopped", action="store_true")
    prune_parser = commands.add_parser(
        "prune", help="Remove old releases beyond --keep and optionally failed/incomplete ones"
    )
    prune_parser.add_argument("--root", type=Path, required=True)
    prune_parser.add_argument("--keep", type=int, default=5)
    prune_parser.add_argument("--delete-failed", action="store_true")
    prune_parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not args.root.is_absolute():
        parser.error("--root must be an absolute path")
    if args.command == "stage":
        stage(args.root, args.source, args.release, python=args.python)
    elif args.command == "backup":
        backup(args.root, stopped=args.stopped)
    elif args.command == "prune":
        prune(
            args.root,
            keep=args.keep,
            delete_failed=args.delete_failed,
            dry_run=args.dry_run,
        )
    elif args.command == "smoke":
        release = release_path(args.root.resolve(), args.release)
        verify_release(release)
        smoke(release)
    else:
        select_release(args.root, args.release, stopped=args.stopped)


if __name__ == "__main__":
    main()
