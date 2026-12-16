"""Small CLI for the user-facing NimbusDesk API."""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.getenv("AGENT_API_BASE", "http://127.0.0.1:8000")


def request(method: str, path: str, user: str, body: dict | None = None):
    token = os.environ[f"TOKEN_{user.upper()}"]
    headers = {"Authorization": f"Bearer {token}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    return urllib.request.urlopen(
        urllib.request.Request(BASE + path, data=json.dumps(body, ensure_ascii=False).encode() if body is not None else None,
                               headers=headers, method=method), timeout=90,
    )


def main():
    parser = argparse.ArgumentParser(description="NimbusDesk client")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("dialog", "chat", "confirm", "remember", "forget"):
        command = sub.add_parser(name)
        command.add_argument("user", choices=("alice", "anton", "olga", "boris"))
        if name == "chat":
            command.add_argument("dialog_id")
            command.add_argument("text")
        elif name == "confirm":
            command.add_argument("proposal_id")
        elif name == "remember":
            command.add_argument("key")
            command.add_argument("content")
        elif name == "forget":
            command.add_argument("key")
    args = parser.parse_args()
    try:
        if args.command == "dialog":
            with request("POST", "/dialogs", args.user) as response:
                print(json.load(response)["dialog_id"])
        elif args.command == "chat":
            with request("POST", f"/dialogs/{args.dialog_id}/stream", args.user, {"text": args.text}) as response:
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
            with request("POST", f"/proposals/{args.proposal_id}/confirm", args.user, {"confirm": True}) as response:
                print(json.load(response)["ticket_id"])
        elif args.command == "remember":
            with request("PUT", f"/memory/{args.key}", args.user, {"content": args.content}) as response:
                print(json.load(response)["fact_key"])
        elif args.command == "forget":
            with request("DELETE", f"/memory/{args.key}", args.user):
                print("deleted")
    except urllib.error.HTTPError as error:
        print(f"HTTP {error.code}: {error.read().decode()}", file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
