"""Host-observed identity of a daemon listening on a local inference port."""

import hashlib
import subprocess

from cartremedy.ollama import Ollama, ProviderError


def _libproc_fingerprint(pid: int) -> str | None:
    """macOS kernel process start time via libproc (no subprocess/ps permission needed)."""
    try:
        import ctypes

        lib = ctypes.CDLL("/usr/lib/libproc.dylib")

        class ProcBSDInfo(ctypes.Structure):
            _fields_ = [
                ("pbi_flags", ctypes.c_uint32), ("pbi_status", ctypes.c_uint32),
                ("pbi_xstatus", ctypes.c_uint32), ("pbi_pid", ctypes.c_uint32),
                ("pbi_ppid", ctypes.c_uint32), ("pbi_uid", ctypes.c_uint32),
                ("pbi_gid", ctypes.c_uint32), ("pbi_ruid", ctypes.c_uint32),
                ("pbi_rgid", ctypes.c_uint32), ("pbi_svuid", ctypes.c_uint32),
                ("pbi_svgid", ctypes.c_uint32), ("rfu_1", ctypes.c_uint32),
                ("pbi_comm", ctypes.c_char * 16), ("pbi_name", ctypes.c_char * 32),
                ("pbi_nfiles", ctypes.c_uint32), ("pbi_pgid", ctypes.c_uint32),
                ("pbi_pjobc", ctypes.c_uint32), ("e_tdev", ctypes.c_uint32),
                ("e_tpgid", ctypes.c_uint32), ("pbi_nice", ctypes.c_int32),
                ("pbi_start_tvsec", ctypes.c_uint64), ("pbi_start_tvusec", ctypes.c_uint64),
            ]

        buf = ProcBSDInfo()
        lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        lib.proc_pidinfo.restype = ctypes.c_int
        size = lib.proc_pidinfo(pid, 3, 0, ctypes.byref(buf), ctypes.sizeof(buf))  # PROC_PIDTBSDINFO
        if size != ctypes.sizeof(buf) or buf.pbi_pid != pid:
            return None
        stamp = f"{buf.pbi_start_tvsec}:{buf.pbi_start_tvusec}".encode()
        return hashlib.sha256(stamp).hexdigest()[:32]
    except (OSError, AttributeError, ValueError):
        return None


def _process_fingerprint(pid: int) -> str | None:
    try:
        result = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True, text=True, timeout=3, check=False,
        )
        started = result.stdout.strip()
        if result.returncode == 1 and not started:
            return None
        if result.returncode or not started:
            started = None
    except (OSError, subprocess.SubprocessError):
        started = None
    if started is None:
        return _libproc_fingerprint(pid)
    return hashlib.sha256(started.encode()).hexdigest()[:32]


def daemon_boot_id(url: str) -> str:
    endpoint = Ollama(url)
    try:
        result = subprocess.run(
            ["lsof", "-nP", "-a", f"-iTCP:{endpoint.port}", "-sTCP:LISTEN", "-Fpn"],
            capture_output=True, text=True, timeout=3, check=True,
        )
        matches = []
        for field in result.stdout.splitlines():
            if field.startswith("p"):
                pid = int(field[1:])
            elif field in {f"n{endpoint.host}:{endpoint.port}", f"n[{endpoint.host}]:{endpoint.port}"}:
                matches.append(pid)
        if len(set(matches)) == 1:
            pid = matches[0]
            started = _process_fingerprint(pid)
            if started:
                return f"local:{endpoint.port}:{pid}:{started}"
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ProviderError("daemon_identity_unavailable") from exc
    raise ProviderError("daemon_identity_unavailable")


def verified_replacement(url: str, previous: str) -> str:
    try:
        kind, port, pid, fingerprint = previous.split(":")
        current = daemon_boot_id(url)
        if (
            kind == "local" and current.startswith(f"local:{port}:") and current != previous
            and _process_fingerprint(int(pid)) != fingerprint
        ):
            return current
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ProviderError("daemon_restart_unverified") from exc
    raise ProviderError("daemon_restart_unverified")
