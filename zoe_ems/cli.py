"""Operator CLI over the local Unix socket."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import sys
from pathlib import Path

import yaml

from zoe_ems.ipc import receive, send


async def request(path: Path, message: dict) -> dict:
    reader, writer = await asyncio.open_unix_connection(path, limit=4096)
    try:
        await send(writer, message, 1)
        return await receive(reader, 4)
    finally:
        writer.close()
        await writer.wait_closed()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", type=Path, default=Path("/run/zoe-ems/core.sock"))
    commands = parser.add_subparsers(dest="action", required=True)
    for command in ("status", "stop", "revoke", "reset", "enable"):
        commands.add_parser(command)
    commands.add_parser("mode").add_argument("mode", choices=("AUTO", "LOCAL", "REMOTE", "MAINTENANCE"))
    grant = commands.add_parser("grant")
    grant.add_argument("source", choices=("LOCAL", "REMOTE"))
    grant.add_argument("seconds", type=float)
    grant.add_argument("--renew", dest="lease", metavar="TOKEN", help="extend the lease you hold without stopping")
    setting = commands.add_parser("set")
    setting.add_argument("source", choices=("LOCAL", "REMOTE"))
    setting.add_argument("lease")
    setting.add_argument("power_w", type=int)
    setting.add_argument("--ttl", type=float, default=5)
    # configapi (M1). Token from `login`: pass --token or export ZOE_TOKEN.
    token_parent = argparse.ArgumentParser(add_help=False)
    # sudo drops the environment: use --token, or `sudo --preserve-env=ZOE_TOKEN`.
    token_parent.add_argument("--token", default=os.environ.get("ZOE_TOKEN"))
    login = commands.add_parser("login")
    login.add_argument("user")
    for command in ("logout", "whoami", "users", "config-list"):
        commands.add_parser(command, parents=[token_parent])
    user_add = commands.add_parser("user-add", parents=[token_parent], help="root without --token: bootstrap")
    user_add.add_argument("user")
    user_add.add_argument("role", choices=("viewer", "operator", "engineer", "admin"))
    commands.add_parser("user-disable", parents=[token_parent]).add_argument("user")
    commands.add_parser("user-password", parents=[token_parent]).add_argument("user")
    for command in ("config-show", "config-approve", "config-apply"):
        commands.add_parser(command, parents=[token_parent]).add_argument("version", type=int)
    reject = commands.add_parser("config-reject", parents=[token_parent])
    reject.add_argument("version", type=int)
    reject.add_argument("--reason", default="")
    draft = commands.add_parser("config-draft", parents=[token_parent],
                                help="e.g. --set site:strategy.peak_target_w=50000 --note 'lower peak'")
    draft.add_argument("--set", dest="changes", action="append", required=True, metavar="FILE:KEY=VALUE")
    draft.add_argument("--note", required=True)
    rollback = commands.add_parser("config-rollback", parents=[token_parent])
    rollback.add_argument("version", type=int)
    rollback.add_argument("--note", default="")
    commands.add_parser("config-adopt", help="root: running /etc files become a new applied version"
                        ).add_argument("--note", required=True)
    args = vars(parser.parse_args())
    args["action"] = args["action"].replace("-", "_")
    if args["action"] in ("login", "user_add", "user_password"):
        # Interactive: hidden prompt. Piped (scripts): one line from stdin.
        args["password"] = getpass.getpass("password: ") if sys.stdin.isatty() else sys.stdin.readline().rstrip("\r\n")
    if args["action"] == "config_draft":
        changes = []
        for item in args["changes"]:
            target, _, value = item.partition("=")
            name, _, key = target.partition(":")
            if not value or not key:
                parser.error(f"--set {item}: use site:key.path=value or safety:key=value")
            changes.append([name, key, yaml.safe_load(value)])
        args["changes"] = changes
    path = args.pop("socket")
    try:
        response = asyncio.run(request(path, args))
    except (OSError, EOFError, ValueError) as exc:
        parser.exit(1, f"CLI: {exc}\n")
    print(json.dumps(response, indent=2, ensure_ascii=False))
    raise SystemExit(0 if response["ok"] else 1)


if __name__ == "__main__":
    main()
