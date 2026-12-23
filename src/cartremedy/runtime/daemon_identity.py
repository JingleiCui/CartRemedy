"""Host-observed identity of a daemon listening on a local inference port."""

import hashlib
from pathlib import Path
import re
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


def parse_ollama_runtime_log(log_text: str) -> dict:
    """Parse server-config and llama-server engine KV-cache/Flash-Attention evidence from an Ollama log."""
    env_kv = re.search(
        r"(?:OLLAMA_KV_CACHE_TYPE|kv_cache_type|KvCacheType)[=:\s\"']+([a-z0-9_]+)",
        log_text,
        re.IGNORECASE,
    )
    env_fa = re.search(
        r"(?:OLLAMA_FLASH_ATTENTION|flash_attention|FlashAttention)[=:\s\"']+(true|false|1|0)",
        log_text,
        re.IGNORECASE,
    )
    # Engine-level evidence (llama-server CLI flags and llama_kv_cache / llama_context output)
    engine_kv_matches = re.findall(
        r"(?:--cache-type-k\s+([a-z0-9_]+)|K\s*\(([a-z0-9_]+)\))",
        log_text,
        re.IGNORECASE,
    )
    engine_kv = None
    if engine_kv_matches:
        last = engine_kv_matches[-1]
        engine_kv = (last[0] or last[1]).lower()

    engine_fa_matches = re.findall(
        r"(?:--flash-attn\s+(on|off|1|0|true|false)|flash_attn\s*=\s*(enabled|disabled|true|false|1|0))",
        log_text,
        re.IGNORECASE,
    )
    engine_fa = None
    if engine_fa_matches:
        raw = (engine_fa_matches[-1][0] or engine_fa_matches[-1][1]).lower()
        engine_fa = raw in {"on", "enabled", "true", "1"}

    fallback = re.search(
        r"(?:kv cache quantization.*disabled|falling back to f16|flash attention.*not supported|flash attention.*disabled)",
        log_text,
        re.IGNORECASE,
    )

    cfg_kv = env_kv.group(1).lower() if env_kv else None
    cfg_fa = None
    if env_fa:
        cfg_fa = env_fa.group(1).lower() in {"true", "1"}

    # Engine evidence takes precedence over server config if present.
    effective_kv = engine_kv if engine_kv is not None else cfg_kv
    effective_fa = engine_fa if engine_fa is not None else cfg_fa
    return {
        "observed_kv_cache_type": effective_kv,
        "observed_flash_attention": effective_fa,
        "config_kv_cache_type": cfg_kv,
        "config_flash_attention": cfg_fa,
        "engine_kv_cache_type": engine_kv,
        "engine_flash_attention": engine_fa,
        "engine_verified": engine_kv is not None and engine_fa is not None,
        "fallback_warning": fallback.group(0) if fallback else None,
    }


def _pid_open_log_paths(pid: int) -> list[str]:
    """Return regular file paths currently open on stdout/stderr (fd 1 or 2) by the exact live PID."""
    proc_fd = Path(f"/proc/{pid}/fd")
    if proc_fd.is_dir():
        paths = []
        for fd in ("1", "2"):
            try:
                target = str(Path(proc_fd / fd).resolve())
                if Path(target).is_file() and target not in paths:
                    paths.append(target)
            except OSError:
                continue
        return paths
    try:
        result = subprocess.run(
            ["lsof", "-nP", "-a", "-p", str(pid), "-d", "1,2", "-Fn"],
            capture_output=True, text=True, timeout=3, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    paths = []
    for line in result.stdout.splitlines():
        if line.startswith("n/"):
            candidate = line[1:]
            if candidate != "/dev/null" and Path(candidate).is_file() and candidate not in paths:
                paths.append(candidate)
    return paths


def verify_ollama_runtime_evidence(
    url: str,
    *,
    required_kv_cache_type: str | None = None,
    required_flash_attention: bool | None = None,
) -> dict:
    """Bind KV-cache and Flash-Attention verification to the exact live Ollama daemon PID/boot_id."""
    boot_id = daemon_boot_id(url)
    try:
        pid = int(boot_id.split(":")[2])
    except (IndexError, ValueError) as exc:
        raise ProviderError("daemon_identity_unavailable") from exc

    log_paths = _pid_open_log_paths(pid)
    if not log_paths:
        raise ProviderError("runtime_attestation_unavailable")

    combined = []
    for path_str in log_paths:
        try:
            combined.append(Path(path_str).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
    log_text = "\n".join(combined)
    if not log_text.strip():
        raise ProviderError("runtime_attestation_unavailable")

    parsed = parse_ollama_runtime_log(log_text)
    if parsed["fallback_warning"]:
        raise ProviderError("runtime_kv_cache_mismatch")
    if required_flash_attention is True and parsed["observed_flash_attention"] is not True:
        raise ProviderError("runtime_flash_attention_disabled")
    if required_flash_attention is False and parsed["observed_flash_attention"] is not False:
        raise ProviderError("runtime_flash_attention_mismatch")
    if required_kv_cache_type is not None:
        if parsed["observed_kv_cache_type"] is None:
            raise ProviderError("runtime_attestation_unavailable")
        if parsed["observed_kv_cache_type"] != required_kv_cache_type.lower():
            raise ProviderError("runtime_kv_cache_mismatch")

    return {
        "daemon_boot_id": boot_id,
        "pid": pid,
        **parsed,
    }
