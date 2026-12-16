"""Create local development secrets without overwriting an existing .env."""
from pathlib import Path
from secrets import token_urlsafe

path = Path(__file__).resolve().parents[1] / ".env"
if path.exists():
    print(f"{path} already exists; unchanged")
else:
    values = {name: token_urlsafe(32) for name in (
        "POSTGRES_PASSWORD", "TOKEN_ALICE", "TOKEN_ANTON", "TOKEN_OLGA", "TOKEN_BORIS"
    )}
    with path.open("x", encoding="utf-8") as file:
        for key, value in values.items():
            file.write(f"{key}={value}\n")
    path.chmod(0o600)
    print(f"Created {path}")
