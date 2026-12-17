"""Package local synthetic evidence for submission; no credentials or weights."""
import hashlib
import io
import json
import tarfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    output = ROOT / "reports/evidence/simplified-results.tar.gz"
    output.parent.mkdir(parents=True, exist_ok=True)
    files = [ROOT / "reports/REPORT.md"]
    files += [p for p in (ROOT / "reports/evidence").rglob("*") if p.is_file()
              and p != output and p.suffix in {".json", ".xml", ".txt", ".py", ".gz", ".csv"}]
    files += [p for p in (ROOT / "results").glob("*") if p.is_file() and p.suffix in {".json", ".xml", ".csv"}]
    files = sorted({p for p in files if p.exists()})
    index = {"created_at": datetime.now(timezone.utc).isoformat(),
             "note": "Results retain their own code fingerprints; historical runs are not scores of newer code.",
             "files": {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}}
    with tarfile.open(output, "w:gz") as archive:
        for path in files:
            archive.add(path, arcname=str(path.relative_to(ROOT)), recursive=False)
        data = json.dumps(index, ensure_ascii=False, indent=2).encode()
        header = tarfile.TarInfo("EVIDENCE_MANIFEST.json")
        header.size = len(data)
        archive.addfile(header, io.BytesIO(data))
    print(output.relative_to(ROOT), f"({len(files)} files)")


if __name__ == "__main__":
    main()
