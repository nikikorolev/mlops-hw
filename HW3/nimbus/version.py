"""Контрольные отпечатки кода и файлов, использованных для получения результата."""
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def fingerprint() -> str:
    paths = [p for folder in ("nimbus", "conf", "prompts", "data")
             for p in (ROOT / folder).rglob("*")
             if p.is_file() and "__pycache__" not in p.parts]
    paths += [ROOT / name for name in ("pyproject.toml", "uv.lock", "Dockerfile", "compose.yaml")]
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(str(path.relative_to(ROOT)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]
