"""Hash the local MLX model weights and the files that define its prompt protocol."""

import hashlib
import json
from pathlib import Path


def snapshot_files(path: Path) -> tuple[Path, ...]:
    files = tuple(sorted(
        file for file in path.iterdir()
        if file.is_file() and file.suffix in {".safetensors", ".json", ".jinja"}
    ))
    names = {file.name for file in files}
    required = {"config.json", "model.safetensors.index.json", "tokenizer.json", "tokenizer_config.json"}
    if not required <= names:
        raise ValueError("Incomplete MLX snapshot")
    index = json.loads((path / "model.safetensors.index.json").read_text())
    shards = set(index["weight_map"].values())
    if not shards or not shards <= names:
        raise ValueError("Incomplete MLX weight shards")
    return files


def snapshot_digest(files: tuple[Path, ...]) -> str:
    hashes = {}
    for path in files:
        with path.open("rb") as stream:
            hashes[path.name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()


def snapshot_signature(files: tuple[Path, ...]) -> tuple:
    return tuple((file.name, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
                 for file in files for stat in (file.stat(),))
