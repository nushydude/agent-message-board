"""Windows system tray host for Agent Message Board (zero extra dependencies)."""

import ctypes
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import uuid
import webbrowser
from ctypes import wintypes
from datetime import UTC, datetime
from pathlib import Path

from . import runtime_version
from .delivery import DeliveryWorker
from .http import bind_server, make_server
from .operator import doctor
from .ownership import DatabaseOwnership
from .store import Board

RELEASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")


class TraySingleInstance:
    """Named Win32 mutex preventing duplicate tray icons for the same board database."""

    def __init__(self, db_path):
        digest = hashlib.sha256(str(Path(db_path).resolve()).lower().encode("utf-8")).hexdigest()[:16]
        self.name = f"Local\\AgentMessageBoardTray_{digest}"
        self._handle = None
        self._k32 = None

    def acquire(self):
        if os.name != "nt":
            return True
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        handle = k32.CreateMutexW(None, False, self.name)
        err = ctypes.get_last_error()
        if not handle:
            return True
        if err == 183:  # ERROR_ALREADY_EXISTS
            k32.CloseHandle(handle)
            return False
        self._handle = handle
        self._k32 = k32
        return True

    def release(self):
        if self._handle is not None and self._k32 is not None:
            self._k32.CloseHandle(self._handle)
            self._handle = None


def _ready_release_key(entry):
    manifest = entry / "manifest.json"
    pythonw = entry / "venv" / "Scripts" / "pythonw.exe"
    runtime_py = entry / "runtime.py"
    if not manifest.is_file() or not runtime_py.is_file() or (os.name == "nt" and not pythonw.is_file()):
        return None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("status") != "ready":
        return None
    stamp = data.get("created_at") or data.get("staged_at") or ""
    return (stamp if isinstance(stamp, str) else "", manifest.stat().st_mtime, entry.name)


def find_staged_update(app_root, current_release):
    """Return the newest ready release ID in app_root/releases if different from current_release."""
    if not app_root:
        return None
    releases_dir = Path(app_root) / "releases"
    if not releases_dir.is_dir():
        return None
    ready = []
    for entry in releases_dir.iterdir():
        if entry.is_symlink() or not entry.is_dir() or not RELEASE_ID_RE.fullmatch(entry.name):
            continue
        key = _ready_release_key(entry)
        if key is not None:
            ready.append((key, entry.name))
    if not ready:
        return None
    ready.sort(key=lambda item: item[0], reverse=True)
    newest = ready[0][1]
    return newest if newest != current_release else None


def backup_and_switch_release(app_root, config_path, db_path, target_release):
    """Verify target release, take a consistent SQLite/config backup, and atomically update current.txt."""
    if not RELEASE_ID_RE.fullmatch(target_release):
        raise ValueError("invalid release identifier")
    root = Path(app_root).resolve()
    target_dir = root / "releases" / target_release
    if _ready_release_key(target_dir) is None:
        raise ValueError(f"release {target_release} is not ready")

    config_file = Path(config_path).resolve()
    db_file = Path(db_path).resolve()
    backup_dir = root / "backups" / (
        datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    )
    backup_dir.mkdir(parents=True, exist_ok=False)
    if config_file.is_file():
        shutil.copy2(config_file, backup_dir / "board.json")
    if db_file.exists():
        src = sqlite3.connect(db_file.as_uri() + "?mode=ro", uri=True)
        dst = sqlite3.connect(backup_dir / "board.sqlite3")
        try:
            src.backup(dst)
            if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("backup failed SQLite integrity check")
        finally:
            dst.close()
            src.close()
    hashes = {}
    for file in backup_dir.iterdir():
        if file.is_file():
            h = hashlib.sha256()
            with file.open("rb") as fh:
                for chunk in iter(lambda: fh.read(65536), b""):
                    h.update(chunk)
            hashes[file.name] = h.hexdigest()
    (backup_dir / "backup.json").write_text(
        json.dumps({"database_present": db_file.exists(), "sha256": hashes}, indent=2) + "\n",
        encoding="utf-8",
    )

    tmp_selector = root / f".current.{uuid.uuid4().hex[:8]}.tmp"
    tmp_selector.write_bytes(f"{target_release}\r\n".encode("ascii"))
    os.replace(tmp_selector, root / "current.txt")
    return {"release": target_release, "backup_dir": str(backup_dir)}


class TrayController:
    """Thread-safe lifecycle controller for the in-process board server and worker."""

    def __init__(
        self,
        config_path,
        db_path,
        host="127.0.0.1",
        port=18765,
        *,
        enable_native_dispatch=False,
        agy_bin=None,
        native_timeout=120,
        on_notify=None,
        notifications_enabled=True,
    ):
        self.config_path = Path(config_path)
        self.db_path = Path(db_path)
        self.host = host
        self.port = port
        self.enable_native_dispatch = enable_native_dispatch
        self.agy_bin = agy_bin
        self.native_timeout = native_timeout
        self.on_notify = on_notify
        self.notifications_enabled = notifications_enabled
        self._lock = threading.Lock()
        self.state = "stopped"  # running | stopped | error
        self.last_error = None
        self.bound_port = None
        self._ownership = None
        self._board = None
        self._server = None
        self._worker = None
        self._thread = None
        self._notify_stop = threading.Event()
        self._notify_thread = None
        self._server = None
        self._worker = None
        self._thread = None

    @property
    def url(self):
        port = self.bound_port or self.port
        return f"http://{self.host}:{port}/"

    def status_summary(self):
        info = runtime_version()
        if self.state == "running":
            suffix = " · Native push ON" if self.enable_native_dispatch else ""
            return f"Running on {self.host}:{self.bound_port}{suffix}"
        if self.state == "error":
            return f"Error: {self.last_error or 'failed to start'}"
        return f"Stopped ({info['release']})"

    def start(self):
        with self._lock:
            if self.state == "running":
                return True, self.url
            ownership = None
            server = None
            worker = None
            try:
                config = json.loads(self.config_path.read_text(encoding="utf-8"))
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
                ownership = DatabaseOwnership(self.db_path).acquire()
                server = bind_server(self.host, self.port)
                server.database_ownership = ownership
                board = Board(self.db_path, config, ownership=ownership)
                make_server(board, self.host, self.port, bound_server=server)
                if self.enable_native_dispatch:
                    from .providers import MultiProviderAdapter

                    adapter = MultiProviderAdapter(
                        agy_bin=self.agy_bin, timeout=self.native_timeout
                    )
                    worker = DeliveryWorker(board.deliveries, adapter, ownership=ownership)
                else:
                    worker = DeliveryWorker(board.deliveries, ownership=ownership)
                worker.start()
                thread = threading.Thread(
                    target=server.serve_forever, name="board-http", daemon=True
                )
                thread.start()
                self._ownership = ownership
                self._board = board
                self._server = server
                self._worker = worker
                self._thread = thread
                self._notify_stop = threading.Event()
                if self.on_notify is not None:
                    with board.connect() as db:
                        init_msg = db.execute(
                            "SELECT COALESCE(MAX(rowid), 0) FROM messages"
                        ).fetchone()[0]
                        init_evt = db.execute(
                            "SELECT COALESCE(MAX(id), 0) FROM delivery_events"
                        ).fetchone()[0]
                    init_rev = board.revision
                    self._notify_thread = threading.Thread(
                        target=self._watch_notifications,
                        args=(board, self._notify_stop, init_msg, init_evt, init_rev),
                        name="board-tray-notify",
                        daemon=True,
                    )
                    self._notify_thread.start()
                self.bound_port = server.server_port
                self.state = "running"
                self.last_error = None
                return True, self.url
            except Exception as exc:  # noqa: BLE001
                try:
                    if server is not None:
                        server.server_close()
                finally:
                    try:
                        if worker is not None:
                            worker.stop()
                    finally:
                        if ownership is not None:
                            ownership.close()
                self.state = "error"
                self.last_error = str(exc)
                return False, str(exc)

    def _watch_notifications(self, board, stop_event, last_msg, last_evt, last_rev):
        """Event-driven metadata-only alerts on waiting_for_owner/failed/delivery transitions."""
        while not stop_event.is_set():
            current_rev = board.wait_revision(last_rev, timeout=1.5)
            if stop_event.is_set():
                return
            if current_rev == last_rev:
                continue
            last_rev = current_rev
            try:
                with board.connect() as db:
                    msgs = db.execute(
                        "SELECT rowid, project, sender, kind FROM messages "
                        "WHERE rowid > ? ORDER BY rowid",
                        (last_msg,),
                    ).fetchall()
                    evts = db.execute(
                        "SELECT e.id, d.project, e.state, e.reason "
                        "FROM delivery_events e JOIN deliveries d ON d.id = e.delivery_id "
                        "WHERE e.id > ? ORDER BY e.id",
                        (last_evt,),
                    ).fetchall()
            except sqlite3.Error:
                continue
            for row in msgs:
                last_msg = row["rowid"]
                if self.notifications_enabled and row["kind"] in ("waiting_for_owner", "failed"):
                    title = (
                        "Board: Action Needed"
                        if row["kind"] == "waiting_for_owner"
                        else "Board: Agent Failed"
                    )
                    label = row["kind"].replace("_", " ")
                    self.on_notify(title, f"{row['project']} · {row['sender']} ({label})")
            for row in evts:
                last_evt = row["id"]
                if (
                    self.notifications_enabled
                    and row["state"] in ("completed", "uncertain", "failed")
                    and row["reason"] != "cancelled_by_owner"
                ):
                    self.on_notify(
                        f"Board: Delivery {row['state']}",
                        f"{row['project']} · delivery {row['state']}",
                    )

    def stop(self):
        with self._lock:
            board = self._board
            notify_stop = self._notify_stop
            notify_thread = self._notify_thread
            server = self._server
            worker = self._worker
            thread = self._thread
            ownership = self._ownership
            self._board = None
            self._notify_thread = None
            self._server = None
            self._worker = None
            self._thread = None
            self._ownership = None
            self.bound_port = None
            if notify_stop is not None:
                notify_stop.set()
            if board is not None:
                board.bump_revision()
            if notify_thread is not None:
                notify_thread.join(5)
            if server is None and worker is None and ownership is None:
                self.state = "stopped"
                return True
            requests_stopped = False
            try:
                if server is not None:
                    server.shutdown()
                    server.server_close()
                if thread is not None:
                    thread.join(10)
                requests_stopped = thread is None or not thread.is_alive()
            finally:
                try:
                    if worker is not None:
                        worker.stop()
                finally:
                    worker_stopped = (
                        worker is None or worker.thread is None or not worker.thread.is_alive()
                    )
                    if ownership is not None and requests_stopped and worker_stopped:
                        ownership.close()
            self.state = "stopped"
            self.last_error = None
            return True

    def restart(self):
        self.stop()
        return self.start()

    def run_doctor(self):
        return doctor(self.config_path, self.db_path)

    @property
    def app_root(self):
        candidate = self.db_path.resolve().parent.parent
        return candidate if (candidate / "releases").is_dir() else None

    def staged_update(self):
        return find_staged_update(self.app_root, runtime_version()["release"])

    def toggle_native_dispatch(self):
        self.enable_native_dispatch = not self.enable_native_dispatch
        if self.state == "running":
            return self.restart()
        return True, self.status_summary()

    def prune_old_releases(self, *, keep=5, delete_failed=True):
        """Prune old releases beyond keep (and failed ones), gracefully skipping in-use dirs."""
        root = self.app_root
        if root is None:
            return None
        releases_dir = root / "releases"
        current_file = root / "current.txt"
        active = current_file.read_text(encoding="utf-8").strip() if current_file.is_file() else None
        running_rel = runtime_version()["release"]
        protected = {r for r in (active, running_rel) if r and r != "dev"}
        ready = []
        failed = []
        for entry in sorted(releases_dir.iterdir(), key=lambda p: p.name):
            if entry.is_symlink() or not entry.is_dir():
                continue
            key = _ready_release_key(entry)
            if key is not None:
                ready.append((key, entry))
            else:
                failed.append(entry)
        ready.sort(key=lambda item: item[0], reverse=True)
        kept = [entry.name for _, entry in ready[:keep]]
        to_remove_ready = [entry for _, entry in ready[keep:] if entry.name not in protected]
        for prot in protected:
            if prot not in kept and any(entry.name == prot for _, entry in ready):
                kept.append(prot)
        to_remove_failed = [
            entry for entry in failed if delete_failed and entry.name not in protected
        ]
        removed_ready = []
        removed_failed = []
        skipped_in_use = []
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
        return {
            "kept": kept,
            "removed_ready": removed_ready,
            "removed_failed": removed_failed,
            "skipped_in_use": skipped_in_use,
        }

    def upgrade_to(self, target_release, *, relaunch=True):
        """Stop server, take consistent backup, switch current.txt, and optionally relaunch new tray."""
        root = self.app_root
        if root is None:
            return False, "No managed releases directory found."
        was_running = self.state == "running"
        self.stop()
        try:
            result = backup_and_switch_release(root, self.config_path, self.db_path, target_release)
        except Exception as exc:  # noqa: BLE001
            if was_running:
                self.start()
            return False, str(exc)
        if relaunch:
            rel_dir = root / "releases" / target_release
            exe = rel_dir / "venv" / "Scripts" / "pythonw.exe"
            cmd = [
                str(exe),
                "-I",
                "-B",
                str(rel_dir / "runtime.py"),
                "tray",
                "--config",
                str(self.config_path),
                "--db",
                str(self.db_path),
                "--host",
                self.host,
                "--port",
                str(self.port),
            ]
            if self.enable_native_dispatch:
                cmd.append("--enable-native-dispatch")
            if self.agy_bin:
                cmd.extend(["--agy-bin", str(self.agy_bin)])
            if self.native_timeout != 120:
                cmd.extend(["--native-timeout", str(self.native_timeout)])
            env = {**os.environ, "AMB_RELEASE": target_release}
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
            subprocess.Popen(cmd, cwd=str(root), env=env, creationflags=flags)
        return True, result


# --- Win32 System Tray Implementation ---

WM_DESTROY = 0x0002
WM_COMMAND = 0x0111
WM_USER = 0x0400
WM_TRAY = WM_USER + 20
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010

MF_STRING = 0x0000
MF_SEPARATOR = 0x0800
MF_GRAYED = 0x0001
TPM_LEFTALIGN = 0x0000
TPM_BOTTOMALIGN = 0x0020
TPM_RIGHTBUTTON = 0x0002

ID_OPEN = 1001
ID_COPY_URL = 1002
ID_START = 1003
ID_STOP = 1004
ID_RESTART = 1005
ID_DOCTOR = 1006
ID_FOLDER = 1007
ID_EXIT = 1008
ID_UPGRADE = 1009
ID_TOGGLE_NOTIFY = 1010
ID_PRUNE = 1011
ID_TOGGLE_NATIVE = 1012


def _make_colored_icon(rgb_hex):
    """Create a crisp 16x16 Win32 HICON with a colored status badge."""
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.CreateIconIndirect.argtypes = [ctypes.c_void_p]
    user32.CreateIconIndirect.restype = wintypes.HICON
    gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC,
        ctypes.c_void_p,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    gdi32.CreateBitmap.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
    ]
    gdi32.CreateBitmap.restype = wintypes.HBITMAP
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL

    class BITMAPV5HEADER(ctypes.Structure):
        _fields_ = [
            ("bV5Size", wintypes.DWORD),
            ("bV5Width", wintypes.LONG),
            ("bV5Height", wintypes.LONG),
            ("bV5Planes", wintypes.WORD),
            ("bV5BitCount", wintypes.WORD),
            ("bV5Compression", wintypes.DWORD),
            ("bV5SizeImage", wintypes.DWORD),
            ("bV5XPelsPerMeter", wintypes.LONG),
            ("bV5YPelsPerMeter", wintypes.LONG),
            ("bV5ClrUsed", wintypes.DWORD),
            ("bV5ClrImportant", wintypes.DWORD),
            ("bV5RedMask", wintypes.DWORD),
            ("bV5GreenMask", wintypes.DWORD),
            ("bV5BlueMask", wintypes.DWORD),
            ("bV5AlphaMask", wintypes.DWORD),
            ("bV5CSType", wintypes.DWORD),
            ("bV5Endpoints", ctypes.c_byte * 36),
            ("bV5GammaRed", wintypes.DWORD),
            ("bV5GammaGreen", wintypes.DWORD),
            ("bV5GammaBlue", wintypes.DWORD),
            ("bV5Intent", wintypes.DWORD),
            ("bV5ProfileData", wintypes.DWORD),
            ("bV5ProfileSize", wintypes.DWORD),
            ("bV5Reserved", wintypes.DWORD),
        ]

    class ICONINFO(ctypes.Structure):
        _fields_ = [
            ("fIcon", wintypes.BOOL),
            ("xHotspot", wintypes.DWORD),
            ("yHotspot", wintypes.DWORD),
            ("hbmMask", wintypes.HBITMAP),
            ("hbmColor", wintypes.HBITMAP),
        ]

    size = 16
    r = (rgb_hex >> 16) & 0xFF
    g = (rgb_hex >> 8) & 0xFF
    b = rgb_hex & 0xFF
    bg = (0x29, 0x2D, 0x44, 0xFF)  # dark indigo badge matching monitor UI

    hdr = BITMAPV5HEADER()
    hdr.bV5Size = ctypes.sizeof(BITMAPV5HEADER)
    hdr.bV5Width = size
    hdr.bV5Height = -size
    hdr.bV5Planes = 1
    hdr.bV5BitCount = 32
    hdr.bV5Compression = 3  # BI_BITFIELDS
    hdr.bV5RedMask = 0x00FF0000
    hdr.bV5GreenMask = 0x0000FF00
    hdr.bV5BlueMask = 0x000000FF
    hdr.bV5AlphaMask = 0xFF000000

    bits = ctypes.c_void_p()
    hdc = user32.GetDC(None)
    hbm_color = gdi32.CreateDIBSection(
        hdc, ctypes.byref(hdr), 0, ctypes.byref(bits), None, 0
    )
    user32.ReleaseDC(None, hdc)

    buf = (ctypes.c_uint32 * (size * size)).from_address(bits.value)
    cx = cy = (size - 1) / 2.0
    for y in range(size):
        for x in range(size):
            dx, dy = x - cx, y - cy
            dist = (dx * dx + dy * dy) ** 0.5
            if dist <= 4.2:
                # Inner status dot
                pixel = (0xFF << 24) | (r << 16) | (g << 8) | b
            elif dist <= 7.2:
                # Outer ring
                pixel = (bg[3] << 24) | (bg[0] << 16) | (bg[1] << 8) | bg[2]
            else:
                pixel = 0
            buf[y * size + x] = pixel

    hbm_mask = gdi32.CreateBitmap(size, size, 1, 1, None)
    info = ICONINFO(True, 0, 0, hbm_mask, hbm_color)
    hicon = user32.CreateIconIndirect(ctypes.byref(info))
    gdi32.DeleteObject(hbm_color)
    gdi32.DeleteObject(hbm_mask)
    return hicon


def _copy_clipboard(text):
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    data = text.encode("utf-16-le") + b"\x00\x00"
    if not user32.OpenClipboard(None):
        return
    try:
        user32.EmptyClipboard()
        hmem = kernel32.GlobalAlloc(0x0042, len(data))
        if hmem:
            ptr = kernel32.GlobalLock(hmem)
            ctypes.memmove(ptr, data, len(data))
            kernel32.GlobalUnlock(hmem)
            user32.SetClipboardData(13, hmem)  # CF_UNICODETEXT
    finally:
        user32.CloseClipboard()


def run_tray(
    config_path,
    db_path,
    host="127.0.0.1",
    port=18765,
    *,
    enable_native_dispatch=False,
    agy_bin=None,
    native_timeout=120,
):
    """Run the Windows system tray icon and in-process board server."""
    if os.name != "nt":
        raise RuntimeError("system tray is only supported on Windows")

    single = TraySingleInstance(db_path)
    if not single.acquire():
        return

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
    user32.RegisterClassW.argtypes = [ctypes.c_void_p]
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.DestroyIcon.restype = wintypes.BOOL
    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.AppendMenuW.restype = wintypes.BOOL
    user32.TrackPopupMenu.argtypes = [
        wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, wintypes.HWND, ctypes.c_void_p,
    ]
    user32.TrackPopupMenu.restype = wintypes.BOOL
    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.DestroyMenu.restype = wintypes.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    user32.MessageBoxW.restype = ctypes.c_int
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = ctypes.c_ssize_t
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None
    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.c_void_p]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL

    WNDPROCTYPE = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    )

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROCTYPE),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HICON),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uTimeoutOrVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.DWORD),
        ]

    controller = TrayController(
        config_path,
        db_path,
        host=host,
        port=port,
        enable_native_dispatch=enable_native_dispatch,
        agy_bin=agy_bin,
        native_timeout=native_timeout,
    )
    info = runtime_version()
    icons = {
        "running": _make_colored_icon(0x4ADE80),  # green
        "stopped": _make_colored_icon(0xFBBF24),  # amber
        "error": _make_colored_icon(0xF87171),  # red
    }

    hwnd_holder = [None]
    pending_upgrade = [None]

    def update_tray(balloon_title=None, balloon_text=None):
        hwnd = hwnd_holder[0]
        if not hwnd:
            return
        staged = controller.staged_update()
        update_note = f"\nUpdate ready: {staged}" if staged else ""
        tip = f"Agent Message Board v{info['version']} ({info['release']})\n{controller.status_summary()}{update_note}"
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_ICON | NIF_TIP | NIF_MESSAGE
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = icons.get(controller.state, icons["stopped"])
        nid.szTip = tip[:127]
        if balloon_title and balloon_text:
            nid.uFlags |= NIF_INFO
            nid.szInfoTitle = balloon_title[:63]
            nid.szInfo = balloon_text[:255]
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    controller.on_notify = update_tray

    def show_menu(hwnd):
        menu = user32.CreatePopupMenu()
        ver_label = f"Agent Message Board v{info['version']} ({info['release']})"
        user32.AppendMenuW(menu, MF_STRING | MF_GRAYED, 0, ver_label)
        user32.AppendMenuW(menu, MF_STRING | MF_GRAYED, 0, controller.status_summary())
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        staged = controller.staged_update()
        pending_upgrade[0] = staged
        if staged:
            user32.AppendMenuW(
                menu, MF_STRING, ID_UPGRADE, f"Upgrade to {staged} (Backup && Relaunch)"
            )
        else:
            user32.AppendMenuW(menu, MF_STRING | MF_GRAYED, 0, "Up to date (no staged release)")
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        running = controller.state == "running"
        user32.AppendMenuW(
            menu, MF_STRING | (0 if running else MF_GRAYED), ID_OPEN, "Open Monitor in Browser"
        )
        user32.AppendMenuW(menu, MF_STRING, ID_COPY_URL, f"Copy URL ({controller.url})")
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(
            menu, MF_STRING | (MF_GRAYED if running else 0), ID_START, "Start Server"
        )
        user32.AppendMenuW(
            menu, MF_STRING | (0 if running else MF_GRAYED), ID_STOP, "Stop Server"
        )
        user32.AppendMenuW(menu, MF_STRING, ID_RESTART, "Restart Server (Reload Config)")
        user32.AppendMenuW(
            menu,
            MF_STRING,
            ID_TOGGLE_NATIVE,
            f"Native Push: {'ON' if controller.enable_native_dispatch else 'OFF'} (Toggle)",
        )
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING, ID_DOCTOR, "Run Doctor Diagnostics")
        user32.AppendMenuW(
            menu,
            MF_STRING,
            ID_TOGGLE_NOTIFY,
            f"Alerts: {'ON' if controller.notifications_enabled else 'OFF'} (Toggle)",
        )
        if controller.app_root is not None:
            user32.AppendMenuW(menu, MF_STRING, ID_PRUNE, "Prune Old Releases (Keep 5)")
        user32.AppendMenuW(menu, MF_STRING, ID_FOLDER, "Open Data Folder")
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING, ID_EXIT, "Exit")

        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(hwnd)
        user32.TrackPopupMenu(
            menu, TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON, pt.x, pt.y, 0, hwnd, None
        )
        user32.DestroyMenu(menu)

    def handle_command(hwnd, cmd):
        if cmd == ID_OPEN:
            if controller.state == "running":
                webbrowser.open(controller.url)
        elif cmd == ID_COPY_URL:
            _copy_clipboard(controller.url)
            update_tray("Copied URL", controller.url)
        elif cmd == ID_START:
            ok, msg = controller.start()
            update_tray("Board Started" if ok else "Start Failed", msg)
        elif cmd == ID_STOP:
            controller.stop()
            update_tray("Board Stopped", "Server stopped cleanly.")
        elif cmd == ID_RESTART:
            ok, msg = controller.restart()
            update_tray("Board Restarted" if ok else "Restart Failed", msg)
        elif cmd == ID_DOCTOR:
            rep = controller.run_doctor()
            lines = [
                f"Overall OK: {rep['ok']}",
                f"Config valid: {rep['config_valid']} ({rep['actor_count']} actors, {rep['project_count']} projects)",
                f"DB integrity: {rep['db_integrity']} (journal: {rep['journal_mode']})",
                f"Lock held: {rep['lock_held']}",
            ]
            if rep["issues"]:
                lines.append("Issues: " + "; ".join(rep["issues"]))
            user32.MessageBoxW(hwnd, "\n".join(lines), "Agent Message Board — Doctor", 0x40)
        elif cmd == ID_TOGGLE_NOTIFY:
            controller.notifications_enabled = not controller.notifications_enabled
            state_txt = "enabled" if controller.notifications_enabled else "muted"
            update_tray("Board Alerts", f"Needs-you notifications {state_txt}.")
        elif cmd == ID_TOGGLE_NATIVE:
            ok, msg = controller.toggle_native_dispatch()
            mode_txt = "ON (plan/sandbox)" if controller.enable_native_dispatch else "OFF"
            update_tray(
                f"Native Push {mode_txt}" if ok else "Native Push Toggle Failed",
                msg if not ok else f"Server running with native push {mode_txt}.",
            )
        elif cmd == ID_PRUNE:
            res = controller.prune_old_releases(keep=5, delete_failed=True)
            if res is None:
                user32.MessageBoxW(hwnd, "No managed releases directory found.", "Prune Releases", 0x40)
            else:
                lines = [
                    f"Kept ({len(res['kept'])}): {', '.join(res['kept']) or 'none'}",
                    f"Removed old ready: {', '.join(res['removed_ready']) or 'none'}",
                    f"Removed failed: {', '.join(res['removed_failed']) or 'none'}",
                ]
                if res["skipped_in_use"]:
                    lines.append(
                        f"Skipped (in use by another process): {', '.join(res['skipped_in_use'])}"
                    )
                user32.MessageBoxW(hwnd, "\n".join(lines), "Agent Message Board — Prune Releases", 0x40)
        elif cmd == ID_FOLDER:
            target = controller.db_path.resolve().parent.parent
            if not target.exists():
                target = controller.db_path.resolve().parent
            subprocess.Popen(["explorer", str(target)])
        elif cmd == ID_UPGRADE:
            target = pending_upgrade[0] or controller.staged_update()
            if not target:
                update_tray("Up to Date", "No newer staged release found.")
                return
            single.release()
            ok, detail = controller.upgrade_to(target, relaunch=True)
            if ok:
                user32.DestroyWindow(hwnd)
            else:
                single.acquire()
                update_tray("Upgrade Failed", str(detail))
                user32.MessageBoxW(
                    hwnd,
                    f"Could not upgrade to {target}:\n{detail}",
                    "Agent Message Board — Upgrade Failed",
                    0x10,
                )
        elif cmd == ID_EXIT:
            controller.stop()
            user32.DestroyWindow(hwnd)

    def wnd_proc(hwnd, msg, wparam, lparam):
        if msg == WM_TRAY:
            if lparam == WM_RBUTTONUP:
                show_menu(hwnd)
            elif lparam == WM_LBUTTONDBLCLK and controller.state == "running":
                webbrowser.open(controller.url)
            return 0
        if msg == WM_COMMAND:
            handle_command(hwnd, wparam & 0xFFFF)
            return 0
        if msg == WM_DESTROY:
            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = 1
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    hinst = kernel32.GetModuleHandleW(None)
    cls_name = "AgentMessageBoardTrayClass"
    proc_ref = WNDPROCTYPE(wnd_proc)
    wc = WNDCLASSW()
    wc.lpfnWndProc = proc_ref
    wc.hInstance = hinst
    wc.lpszClassName = cls_name
    user32.RegisterClassW(ctypes.byref(wc))

    hwnd = user32.CreateWindowExW(
        0, cls_name, "Agent Message Board", 0, 0, 0, 0, 0, None, None, hinst, None
    )
    hwnd_holder[0] = hwnd

    nid = NOTIFYICONDATAW()
    nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
    nid.hWnd = hwnd
    nid.uID = 1
    nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
    nid.uCallbackMessage = WM_TRAY
    nid.hIcon = icons["stopped"]
    nid.szTip = f"Agent Message Board v{info['version']} ({info['release']}) — Starting..."[:127]
    shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))

    ok, detail = controller.start()
    update_tray(
        f"Agent Message Board v{info['version']}" if ok else "Agent Message Board — Start Failed",
        f"Running at {detail}" if ok else detail,
    )

    msg = wintypes.MSG()
    try:
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    finally:
        controller.stop()
        single.release()
        for hicon in icons.values():
            user32.DestroyIcon(hicon)
