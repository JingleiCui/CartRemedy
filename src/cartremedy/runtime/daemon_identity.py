"""Host-observed identity of a daemon listening on a local inference port."""

import hashlib
import subprocess

from cartremedy.ollama import Ollama, ProviderError


def _process_fingerprint(pid: int) -> str | None:
    result = subprocess.run(
        ["/bin/ps", "-p", str(pid), "-o", "lstart="],
        capture_output=True, text=True, timeout=3, check=False,
    )
    started = result.stdout.strip()
    if result.returncode == 1 and not started:
        return None
    if result.returncode or not started:
        raise ProviderError("daemon_identity_unavailable")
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
