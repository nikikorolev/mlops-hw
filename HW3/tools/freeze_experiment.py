"""Freeze the hypothesis, configurations and source snapshot before final runs."""
import argparse
import hashlib
import json
import os
import subprocess
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from omegaconf import OmegaConf

from nimbus.config import get_config
from nimbus.version import fingerprint

ROOT = Path(__file__).resolve().parents[1]


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def differences(left, right, prefix=""):
    result = []
    for key in left.keys() | right.keys():
        path = f"{prefix}.{key}".lstrip(".")
        if isinstance(left.get(key), dict) and isinstance(right.get(key), dict):
            result.extend(differences(left[key], right[key], path))
        elif left.get(key) != right.get(key):
            result.append({"path": path, "baseline": left.get(key), "candidate": right.get(key)})
    return sorted(result, key=lambda row: row["path"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "reports/evidence")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    destination = args.output / "experiment.json"
    if destination.exists():
        raise SystemExit("Manifest already exists; choose a fresh --output directory for a new experiment")
    baseline, candidate = [OmegaConf.to_container(get_config(name), resolve=True) for name in ("baseline", "candidate")]
    diff = differences(baseline, candidate)
    assert diff == [{"path": "retrieval.lexical_weight", "baseline": 0.0, "candidate": 0.25}], diff
    fixture = [json.loads(line) for line in (ROOT / "data/cases_eval.jsonl").read_text().splitlines()]
    ids = baseline["evaluation"]["scenario_ids"]
    assert len(set(ids)) == len(ids) == 12 and set(ids) <= {case["case_id"] for case in fixture}
    files = [p for folder in ("nimbus", "conf", "prompts", "data", "tests", "tools")
             for p in (ROOT / folder).rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    files += [ROOT / name for name in ("ASSIGNMENT.md", "README.md", "pyproject.toml", "uv.lock", "Makefile",
                                      "Dockerfile", "compose.yaml", "compose.test.yaml", ".env.example", ".gitignore", ".dockerignore")]
    version = fingerprint()
    archive = args.output / f"source-{version}.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        for path in sorted(files):
            handle.add(path, arcname=str(path.relative_to(ROOT)))
    values = {}
    if (ROOT / ".env").exists():
        values = dict(line.split("=", 1) for line in (ROOT / ".env").read_text().splitlines()
                      if "=" in line and not line.startswith("#"))
    runtime = {}
    for key in ("LLM_MODE", "LLM_MODEL", "LLM_API_BASE", "EMBEDDING_MODE", "EMBEDDING_MODEL", "EMBEDDING_API_BASE",
                "LLM_INPUT_USD_PER_MILLION", "LLM_OUTPUT_USD_PER_MILLION", "EMBEDDING_USD_PER_MILLION"):
        value = os.getenv(key, values.get(key))
        if value and key.endswith("API_BASE"):
            url = urlsplit(value)
            value = urlunsplit((url.scheme, url.hostname + (f":{url.port}" if url.port else ""), url.path, "", ""))
        runtime[key] = value
    try:
        runner = subprocess.run(["llama-server", "--version"], capture_output=True, text=True, timeout=5)
        runner_version = (runner.stdout + runner.stderr).strip()
    except (OSError, subprocess.TimeoutExpired):
        runner_version = "external API"
    output = {
        "created_at": datetime.now(timezone.utc).isoformat(), "code_fingerprint": version,
        "scenario_ids": ids, "hypothesis": baseline["evaluation"]["hypothesis"],
        "acceptance": baseline["evaluation"]["acceptance"],
        "acceptance_rule": baseline["evaluation"]["acceptance_rule"],
        "configurations": {"baseline": baseline, "candidate": candidate}, "differences": diff,
        "runtime": runtime, "model_runner": runner_version,
        "model_files": {str(p.relative_to(ROOT)): sha256(p) for p in (ROOT / ".models").glob("*.gguf")},
        "archive": archive.name, "archive_sha256": sha256(archive),
        "file_sha256": {str(p.relative_to(ROOT)): sha256(p) for p in sorted(files)},
    }
    destination.write_text(json.dumps(output, ensure_ascii=False, indent=2))
    print(destination)
    print(version, diff)


if __name__ == "__main__":
    main()
