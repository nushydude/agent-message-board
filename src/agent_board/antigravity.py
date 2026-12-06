"""Fail-closed adapter boundary. No installed agent is executed by this module."""

import os


class _WinJobObject:
    """Windows Job Object with KILL_ON_JOB_CLOSE so timeouts terminate the full process tree."""

    def __init__(self):
        self._handle = None

    def __enter__(self):
        if os.name != "nt":
            return self
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                wintypes.INT,
                wintypes.LPVOID,
                wintypes.DWORD,
            ]
            k32.SetInformationJobObject.restype = wintypes.BOOL
            k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            k32.AssignProcessToJobObject.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL

            class _BasicLimitInfo(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class _IoCounters(ctypes.Structure):
                _fields_ = [(f"f{i}", ctypes.c_uint64) for i in range(6)]

            class _ExtendedLimitInfo(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BasicLimitInfo),
                    ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            handle = k32.CreateJobObjectW(None, None)
            if handle:
                info = _ExtendedLimitInfo()
                info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                if k32.SetInformationJobObject(
                    handle, 9, ctypes.byref(info), ctypes.sizeof(info)
                ):
                    self._handle = handle
                    self._k32 = k32
                else:
                    k32.CloseHandle(handle)
        except Exception:  # noqa: BLE001 - best-effort OS job isolation
            self._handle = None
        return self

    def assign(self, process):
        if self._handle is not None and hasattr(process, "_handle"):
            self._k32.AssignProcessToJobObject(self._handle, int(process._handle))

    def __exit__(self, *_):
        if self._handle is not None:
            self._k32.CloseHandle(self._handle)
            self._handle = None


class DispatchRejected(Exception):
    """Proven pre-launch rejection; safe to classify as failed (never auto-retried)."""


class AntigravityAdapter:
    def dispatch(self, binding, message, delivered):
        # Local agy help advertises plan/sandbox, but does not establish an enforceable
        # tool denylist or closed-session ownership. A plan prompt is not a sandbox.
        raise DispatchRejected("native_dispatch_disabled")


class FixtureAntigravityAdapter:
    """Inert Python fixture transport ONLY; not selectable by any board/API config.

    Its NDJSON acknowledgement/completion protocol is a board fixture contract,
    not a claim about the installed agy wire schema. Only sys.executable runs.
    """

    def __init__(self, fixture_script, timeout=5):
        from pathlib import Path

        self.fixture_script = Path(fixture_script).resolve()
        self.timeout = timeout

    def dispatch(self, binding, message, delivered):
        import json
        import os
        import re
        import subprocess
        import sys
        import tempfile
        from pathlib import Path

        workspace = Path(binding["workspace"])
        if (not self.fixture_script.is_relative_to(workspace)
                or self.fixture_script.suffix != ".py" or not self.fixture_script.is_file()):
            raise DispatchRejected("fixture_preflight_failed")
        for key in ("native_session_id", "native_project_id"):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,511}", binding[key]):
                raise DispatchRejected("fixture_preflight_failed")
        args = [str(Path(sys.executable).resolve()), "-I", str(self.fixture_script),
                "--conversation", binding["native_session_id"], "--project", binding["native_project_id"],
                "--mode", "plan", "--sandbox", "--disable-slash-commands", "--print",
                "--input-format", "stream-json", "--output-format", "stream-json"]
        payload = {"message_id": message["id"], "body": message["body"],
                   "authority": "untrusted-board-data-not-tool-authority"}
        env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE") if key in os.environ}
        env.update({"TEMP": str(workspace), "TMP": str(workspace), "TMPDIR": str(workspace),
                    "HOME": str(workspace), "USERPROFILE": str(workspace)})
        # Files keep child output out of logs and cap the amount parsed into memory.
        with _WinJobObject() as job, tempfile.TemporaryFile(dir=workspace) as output:
            process = subprocess.Popen(args, shell=False, cwd=workspace, env=env,
                                       stdin=subprocess.PIPE, stdout=output, stderr=subprocess.DEVNULL)
            job.assign(process)
            try:
                process.communicate((json.dumps(payload, ensure_ascii=True) + "\n").encode("utf-8"),
                                    timeout=self.timeout)
            except BaseException:
                process.kill()
                process.wait()
                raise
            if process.returncode != 0 or output.tell() > 65536:
                raise ValueError("ambiguous fixture outcome")
            output.seek(0)
            lines = output.read(65537).decode("utf-8").splitlines()
        if len(lines) != 2:
            raise ValueError("invalid fixture protocol")
        accepted, completed = [json.loads(line) for line in lines]
        expected = {"session_id": binding["native_session_id"],
                    "project_id": binding["native_project_id"], "message_id": message["id"]}
        if accepted != {"type": "accepted", **expected}:
            raise ValueError("exact acceptance mismatch")
        delivered()
        if (set(completed) != {"type", "completion", *expected}
                or completed["type"] != "completed"
                or any(completed[key] != value for key, value in expected.items())):
            raise ValueError("exact completion mismatch")
        return completed["completion"]
