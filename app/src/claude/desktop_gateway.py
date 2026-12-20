"""Follow the Claude desktop app's inference-gateway credentials (Windows).

The desktop app ("Claude-3p") keeps its gateway key sealed inside
``<Claude-3p>/configLibrary/*.json`` and injects the live
``ANTHROPIC_API_KEY`` / ``ANTHROPIC_BASE_URL`` into the CLI child process it
spawns for every session.  The bot runs as the same Windows user, so it can
read those variables straight from a live desktop CLI process and follow
whatever gateway the desktop app is configured with — no ``.env`` edit needed.
When no desktop CLI process with gateway credentials is alive, nothing is
overridden and the values from ``.env`` stay in effect.

Also hosts the tiny ``/v1/models`` client used by the bot's ``/model`` picker.
"""

from __future__ import annotations

import os
import sys
import time
from typing import Dict, Iterable, List, Optional

import structlog

logger = structlog.get_logger()

# Variables copied from the desktop CLI child into the bot's environment.
_CREDENTIAL_ENV_KEYS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
)

# Reuse a process scan for this many seconds so per-turn checks stay cheap.
_SCAN_TTL_SECONDS = 5.0
_scan_cache: Dict[str, object] = {"stamp": 0.0, "result": None}


def mask_key(key: str) -> str:
    """Return a log-safe fingerprint of an API key (never the whole key)."""
    if not key:
        return "<empty>"
    return f"{key[:6]}…({len(key)})"


if sys.platform == "win32":  # pragma: no cover - Windows-only code paths
    import ctypes
    import ctypes.wintypes as wt

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")

    _PROCESS_QUERY_INFORMATION = 0x0400
    _PROCESS_VM_READ = 0x0010
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _TH32CS_SNAPPROCESS = 0x00000002
    _MAX_PATH = 260

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wt.DWORD),
            ("cntUsage", wt.DWORD),
            ("th32ProcessID", wt.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wt.DWORD),
            ("cntThreads", wt.DWORD),
            ("th32ParentProcessID", wt.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wt.DWORD),
            ("szExeFile", wt.WCHAR * _MAX_PATH),
        ]

    class _PROCESS_BASIC_INFORMATION(ctypes.Structure):
        # Must have all six fields, otherwise NtQueryInformationProcess fails
        # with STATUS_INFO_LENGTH_MISMATCH (0xC0000004).
        _fields_ = [
            ("ExitStatus", ctypes.c_void_p),
            ("PebBaseAddress", ctypes.c_void_p),
            ("AffinityMask", ctypes.c_void_p),
            ("BasePriority", ctypes.c_void_p),
            ("UniqueProcessId", ctypes.c_void_p),
            ("InheritedFromUniqueProcessId", ctypes.c_void_p),
        ]

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wt.DWORD), ("dwHighDateTime", wt.DWORD)]

    _k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    _k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    _k32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _k32.Process32FirstW.restype = wt.BOOL
    _k32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _k32.Process32NextW.restype = wt.BOOL
    _k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _k32.OpenProcess.restype = wt.HANDLE
    _k32.CloseHandle.argtypes = [wt.HANDLE]
    _k32.CloseHandle.restype = wt.BOOL
    _k32.ReadProcessMemory.argtypes = [
        wt.HANDLE,
        wt.LPCVOID,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    _k32.ReadProcessMemory.restype = wt.BOOL
    _k32.QueryFullProcessImageNameW.argtypes = [
        wt.HANDLE,
        wt.DWORD,
        wt.LPWSTR,
        ctypes.POINTER(wt.DWORD),
    ]
    _k32.QueryFullProcessImageNameW.restype = wt.BOOL
    _k32.GetProcessTimes.argtypes = [
        wt.HANDLE,
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
    ]
    _k32.GetProcessTimes.restype = wt.BOOL
    _ntdll.NtQueryInformationProcess.argtypes = [
        wt.HANDLE,
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    _ntdll.NtQueryInformationProcess.restype = ctypes.c_long

    def _iter_pids() -> List[int]:
        snap = _k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if not snap or snap == wt.HANDLE(-1).value:
            return []
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            pids: List[int] = []
            ok = _k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                pids.append(int(entry.th32ProcessID))
                ok = _k32.Process32NextW(snap, ctypes.byref(entry))
            return pids
        finally:
            _k32.CloseHandle(snap)

    def _image_path(pid: int) -> Optional[str]:
        handle = _k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            buf = ctypes.create_unicode_buffer(32768)
            size = wt.DWORD(len(buf))
            if _k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return buf.value
            return None
        finally:
            _k32.CloseHandle(handle)

    def _read_remote(handle: int, address: int, size: int) -> Optional[bytes]:
        if not address or size <= 0:
            return None
        buf = ctypes.create_string_buffer(size)
        got = ctypes.c_size_t(0)
        ok = _k32.ReadProcessMemory(
            handle, ctypes.c_void_p(address), buf, size, ctypes.byref(got)
        )
        if not ok or got.value != size:
            return None
        return buf.raw

    def _read_u64(handle: int, address: int) -> Optional[int]:
        raw = _read_remote(handle, address, 8)
        if raw is None:
            return None
        return int.from_bytes(raw, "little")

    def _read_env_block(pid: int) -> Optional[Dict[str, str]]:
        """Read a 64-bit process's environment block via its PEB."""
        handle = _k32.OpenProcess(
            _PROCESS_QUERY_INFORMATION | _PROCESS_VM_READ, False, pid
        )
        if not handle:
            return None
        try:
            pbi = _PROCESS_BASIC_INFORMATION()
            status = _ntdll.NtQueryInformationProcess(
                handle, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), None
            )
            if status != 0 or not pbi.PebBaseAddress:
                return None
            peb = int(pbi.PebBaseAddress)
            # 64-bit PEB: ProcessParameters pointer at +0x20.
            params = _read_u64(handle, peb + 0x20)
            if not params:
                return None
            # RTL_USER_PROCESS_PARAMETERS: Environment at +0x80,
            # EnvironmentSize at +0x3F0.
            env_ptr = _read_u64(handle, params + 0x80)
            env_size = _read_u64(handle, params + 0x3F0)
            if not env_ptr or not env_size or env_size > 4_000_000:
                return None
            raw = _read_remote(handle, env_ptr, int(env_size))
            if raw is None:
                return None
            text = raw.decode("utf-16-le", errors="ignore")
            env: Dict[str, str] = {}
            for item in text.split("\0"):
                key, sep, value = item.partition("=")
                if sep and key:
                    env[key] = value
            return env
        except Exception:  # pragma: no cover - defensive against odd processes
            return None
        finally:
            _k32.CloseHandle(handle)

    def _creation_time(pid: int) -> int:
        handle = _k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return 0
        try:
            created, exited, kernel, user = (
                _FILETIME(),
                _FILETIME(),
                _FILETIME(),
                _FILETIME(),
            )
            if not _k32.GetProcessTimes(
                handle,
                ctypes.byref(created),
                ctypes.byref(exited),
                ctypes.byref(kernel),
                ctypes.byref(user),
            ):
                return 0
            return (created.dwHighDateTime << 32) | created.dwLowDateTime
        finally:
            _k32.CloseHandle(handle)

    def _scan_desktop_gateway_env() -> Optional[Dict[str, str]]:
        candidates: List[tuple] = []
        own_pid = os.getpid()
        for pid in _iter_pids():
            if pid == own_pid:
                continue
            path = _image_path(pid)
            if not path or not _is_desktop_cli_path(path):
                continue
            env = _read_env_block(pid)
            if not env or not env.get("ANTHROPIC_API_KEY"):
                continue
            candidates.append((_creation_time(pid), pid, env))
        if not candidates:
            return None
        # Newest desktop CLI child carries the most recent gateway settings.
        candidates.sort(key=lambda item: (item[0], item[1]))
        newest = candidates[-1][2]
        return {k: newest[k] for k in _CREDENTIAL_ENV_KEYS if newest.get(k)}

else:  # pragma: no cover - non-Windows platforms have no PEB to read

    def _scan_desktop_gateway_env() -> Optional[Dict[str, str]]:
        return None


def _is_desktop_cli_path(path: str) -> bool:
    """True for the CLI binary bundled inside the Claude desktop app."""
    lowered = path.replace("/", "\\").lower()
    return (
        lowered.endswith("\\claude.exe")
        and "claude-3p" in lowered
        and "claude-code" in lowered
    )


def find_desktop_gateway_env(force: bool = False) -> Optional[Dict[str, str]]:
    """Return gateway credentials from a live desktop CLI child, if any."""
    now = time.time()
    if (
        not force
        and now - float(_scan_cache["stamp"]) < _SCAN_TTL_SECONDS
    ):
        cached = _scan_cache["result"]
        return dict(cached) if cached else None  # type: ignore[arg-type]
    result: Optional[Dict[str, str]] = None
    try:
        result = _scan_desktop_gateway_env()
    except Exception as exc:  # never let a probe break a turn
        logger.debug("Desktop gateway probe failed", error=str(exc))
    _scan_cache["stamp"] = now
    _scan_cache["result"] = result
    return dict(result) if result else None


def refresh_from_desktop(base: Dict[str, Optional[str]]) -> Dict[str, str]:
    """Point the SDK env at the desktop app's gateway when one is running.

    ``base`` holds the values from ``.env``.  When no desktop CLI process with
    gateway credentials is alive the environment is restored to ``base``.
    Returns a log-safe summary (never the raw key).
    """
    found = find_desktop_gateway_env()
    if found and found.get("ANTHROPIC_API_KEY"):
        source = "desktop"
        values: Dict[str, Optional[str]] = dict(found)
    else:
        source = "env"
        values = dict(base)
    for key in _CREDENTIAL_ENV_KEYS:
        value = values.get(key)
        if value:
            os.environ[key] = value
        elif key in base:
            os.environ.pop(key, None)
    return {
        "source": source,
        "base_url": os.environ.get("ANTHROPIC_BASE_URL", ""),
        "key": mask_key(os.environ.get("ANTHROPIC_API_KEY", "")),
    }


# --- Gateway model catalogue (/v1/models) -----------------------------------

_MODEL_CACHE: Dict[str, object] = {"stamp": 0.0, "cache_key": "", "models": []}
_MODEL_CACHE_TTL_SECONDS = 300.0


def list_gateway_models(
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
    *,
    timeout: float = 15.0,
    force: bool = False,
) -> List[Dict[str, str]]:
    """Return the models the active gateway offers (cached for a few minutes)."""
    import httpx

    base = (base_url or os.environ.get("ANTHROPIC_BASE_URL") or "").rstrip("/")
    key = api_key or os.environ.get("ANTHROPIC_API_KEY") or ""
    if not base:
        raise RuntimeError("No gateway base URL configured (ANTHROPIC_BASE_URL)")
    cache_key = f"{base}|{len(key)}|{key[-6:]}"
    now = time.time()
    if (
        not force
        and _MODEL_CACHE["cache_key"] == cache_key
        and now - float(_MODEL_CACHE["stamp"]) < _MODEL_CACHE_TTL_SECONDS
    ):
        return list(_MODEL_CACHE["models"])  # type: ignore[arg-type]

    headers = {"anthropic-version": "2023-06-01"}
    if key:
        headers["x-api-key"] = key
    response = httpx.get(f"{base}/v1/models", headers=headers, timeout=timeout)
    response.raise_for_status()
    payload = response.json()
    items = payload.get("data", payload) if isinstance(payload, dict) else payload
    models: List[Dict[str, str]] = []
    for item in items or []:
        if isinstance(item, dict) and item.get("id"):
            models.append(
                {
                    "id": str(item["id"]),
                    "owned_by": str(item.get("owned_by") or ""),
                    "billing": str(item.get("billing") or ""),
                }
            )
    _MODEL_CACHE.update(cache_key=cache_key, stamp=now, models=models)
    return list(models)


def claude_models(models: Iterable[Dict[str, str]]) -> List[Dict[str, str]]:
    """Only Claude models — the ones a Claude Code CLI can drive."""
    return [
        m
        for m in models
        if m.get("owned_by", "").lower() == "anthropic"
        or m.get("id", "").lower().startswith("claude")
    ]
