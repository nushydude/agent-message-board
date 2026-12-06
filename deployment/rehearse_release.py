"""Opt-in two-real-release rehearsal. Writes only a new Hermes scratch root."""
import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path

import release as tool


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parent.parent)
    args = parser.parse_args()
    tool.SCRATCH.mkdir(parents=True, exist_ok=True)
    evidence = Path(tempfile.mkdtemp(prefix="aba-", dir=tool.SCRATCH))
    root = evidence / "app with spaces"
    print(f"Real application rehearsal: {root}", flush=True)
    report = {"root": str(root), "releases": {}, "checks": []}
    for name in ("r1", "r2"):
        release = tool.stage(root, args.source, name)
        manifest = tool.verify_release(release)
        interpreter = release / "venv/Scripts/python.exe"
        probe = json.loads(subprocess.check_output([
            str(interpreter), "-I", "-B", "-c",
            "import json,sys; print(json.dumps({'base':sys.base_prefix,'exe':sys.executable,'version':list(sys.version_info[:3])}))"
        ], text=True))
        expected_base = release / "python/cpython-3.14.7-windows-x86_64-none"
        assert Path(probe["base"]) == expected_base, probe
        assert probe["version"] == [3, 14, 7], probe
        assert not os.path.lexists(release / "python/cpython-3.14-windows-x86_64-none")
        report["releases"][name] = {"payload_files": len(manifest["sha256"]),
                                     "python": probe, "exact_inventory": True}
        if name == "r1":
            assert not (root / "current.txt").exists()
            tool.select_release(root, name, stopped=True)
            assert (root / "current.txt").read_bytes() == b"r1\r\n"
    # Stage r2 must not change the r1 selector.
    assert (root / "current.txt").read_bytes() == b"r1\r\n"
    first = root / "releases/r1/venv/Lib/site-packages/httpx/__init__.py"
    second = root / "releases/r2/venv/Lib/site-packages/httpx/__init__.py"
    assert not os.path.samefile(first, second)
    development = args.source / ".venv/Lib/site-packages/httpx/__init__.py"
    if development.exists():
        assert not os.path.samefile(first, development)
    report["checks"].append("independent copied dependencies")
    for name in ("r2", "r1"):
        tool.select_release(root, name, stopped=True)
        assert (root / "current.txt").read_bytes() == (name + "\r\n").encode("ascii")
        env = {**os.environ, "AMB_RELEASE": "invalid", "PYTHONPATH": "C:/does-not-exist"}
        result = subprocess.run(["cmd.exe", "/d", "/c", str(root / "launch.cmd"), "--help"],
                                cwd=tool.SCRATCH, env=env, text=True, capture_output=True, check=True)
        assert "serve" in result.stdout and "mcp" in result.stdout
        tool.run(root / f"releases/{name}/venv/Scripts/python.exe", "-I", "-B",
                 tool.HERE / "rehearse_runtime.py", "--root", root, cwd=tool.SCRATCH)
        for release_name in ("r1", "r2"):
            tool.verify_release(root / "releases" / release_name)
        report["checks"].append(f"selected {name}: real CMD help/MCP and unchanged exact inventories")
    # Legacy schema is already verified above; incomplete bytecode inventories are
    # intentionally incompatible. Only this disposable r2 manifest is changed, then restored.
    release = root / "releases/r2"
    path = release / "manifest.json"
    original = path.read_bytes()
    manifest = json.loads(original)
    bytecode = [name for name in manifest["sha256"] if name.endswith(".pyc")]
    assert bytecode, "rehearsal must exercise a real bytecode omission"
    del manifest["sha256"][bytecode[0]]
    try:
        path.write_text(json.dumps(manifest), encoding="utf-8")
        try:
            tool.select_release(root, "r2", stopped=True)
        except ValueError:
            pass
        else:
            raise AssertionError("incomplete legacy inventory was selectable")
        assert (root / "current.txt").read_bytes() == b"r1\r\n"
    finally:
        path.write_bytes(original)
    tool.verify_release(release)
    report["checks"].append("legacy complete manifest accepted; omitted bytecode rejected without selector change")
    report["result"] = "PASS"
    (evidence / "result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2), flush=True)


if __name__ == "__main__":
    main()
