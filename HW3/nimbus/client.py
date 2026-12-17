"""Консольный клиент пользовательского API NimbusDesk."""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from uuid import UUID, uuid4

BASE = os.getenv("AGENT_API_BASE", "http://127.0.0.1:8000")


USERS = ("alice", "anton", "olga", "boris")


def request(method: str, path: str, user: str, body: dict | None = None, *, key: str | None = None):
    token = os.environ[f"TOKEN_{user.upper()}"]
    headers = {"Authorization": f"Bearer {token}"}
    if key is not None:
        headers["Idempotency-Key"] = key
    if body is not None:
        headers["Content-Type"] = "application/json"
    return urllib.request.urlopen(
        urllib.request.Request(BASE + path, data=json.dumps(body, ensure_ascii=False).encode() if body is not None else None,
                               headers=headers, method=method), timeout=90,
    )


def resolve_dialog(value: str, user: str) -> str:
    try:
        return str(UUID(value))
    except ValueError:
        with request("POST", "/dialogs", user, {"name": value}) as response:
            return json.load(response)["dialog_id"]


def main():
    parser = argparse.ArgumentParser(description="NimbusDesk client")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("dialog", "chat", "confirm", "remember", "forget"):
        command = sub.add_parser(name)
        command.add_argument("values", nargs="*")
        command.add_argument("--user", choices=USERS, default=os.getenv("NIMBUS_USER", "alice"))
        if name in {"chat", "confirm"}:
            command.add_argument("--key", help="Stable key for retrying the same operation")
        if name == "dialog":
            command.add_argument("--name", help="Get or create an owner-scoped named dialog")
    args = parser.parse_args()
    values = args.values
    user = args.user

    def arguments(count):
        nonlocal user
        if len(values) == count + 1 and values[0] in USERS:
            user = values.pop(0)
        if len(values) != count:
            parser.error(f"{args.command}: expected {count} arguments, optionally preceded by a user")
        return values

    try:
        if args.command == "dialog":
            arguments(0)
            with request("POST", "/dialogs", user, {"name": args.name} if args.name else None) as response:
                print(json.load(response)["dialog_id"])
        elif args.command == "chat":
            label, question = arguments(2)
            dialog_id = resolve_dialog(label, user)
            key = args.key or str(uuid4())
            print(f"key: {key}", flush=True)
            with request("POST", f"/dialogs/{dialog_id}/stream", user, {"text": question}, key=key) as response:
                kind = None
                for raw in response:
                    line = raw.decode().strip()
                    if line.startswith("event: "):
                        kind = line[7:]
                    elif line.startswith("data: "):
                        data = json.loads(line[6:])
                        if kind == "text":
                            print(data["delta"], end="", flush=True)
                        elif kind == "proposal":
                            ticket = data["ticket"]
                            print(f"\n{ticket['subject']}\n{ticket['description']}")
                            print(f"service: {ticket['service_id']}, priority: {ticket['priority']}")
                            print(f"proposal_id: {data['proposal_id']}")
                        elif kind == "finish":
                            print(f"\nstate: {data['state']}")
                            print(f"request_id: {data['request_id']}")
                            if data.get("reason"):
                                print(data["reason"])
        elif args.command == "confirm":
            if len(values) != 2:
                parser.error("confirm: expected USER_OR_DIALOG PROPOSAL_ID")
            target, proposal_id = values
            if target in USERS:
                user = target
            else:
                dialog_id = resolve_dialog(target, user)
                with request("GET", f"/proposals/{proposal_id}", user) as response:
                    proposal = json.load(response)
                if proposal["dialog_id"] != dialog_id:
                    raise ValueError("Proposal belongs to a different dialog")
            with request("POST", f"/proposals/{proposal_id}/confirm", user, {"confirm": True}, key=args.key) as response:
                print(json.load(response)["ticket_id"])
        elif args.command == "remember":
            fact_key, content = arguments(2)
            with request("PUT", f"/memory/{fact_key}", user, {"content": content}) as response:
                print(json.load(response)["fact_key"])
        elif args.command == "forget":
            fact_key, = arguments(1)
            with request("DELETE", f"/memory/{fact_key}", user):
                print("deleted")
    except urllib.error.HTTPError as error:
        print(f"HTTP {error.code}: {error.read().decode()}", file=sys.stderr)
        raise SystemExit(1) from error
    except (ValueError, KeyError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
