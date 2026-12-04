import argparse
import hashlib
import json
import os
import re
import secrets
import tempfile
from contextvars import ContextVar
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

READ_TOOLS = frozenset({"get_email_status", "list_emails", "page_emails", "list_domains"})
DELIVERY_TOOLS = frozenset({"send_email", "cancel_email"})
SCOPES = frozenset({"read", "delivery"})
request_scopes: ContextVar[frozenset[str]] = ContextVar(
    "mail_mcp_request_scopes", default=frozenset()
)


def token_id(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def scopes_for(directory: Path | None, bearer: str) -> frozenset[str]:
    if directory is None or re.fullmatch(r"ngm_[A-Za-z0-9_-]{43}", bearer) is None:
        return frozenset()
    try:
        record = json.loads((directory / token_id(bearer)).read_text())
        scopes = record["scopes"]
        if not isinstance(scopes, list) or not all(isinstance(scope, str) for scope in scopes):
            return frozenset()
        result = frozenset(scopes)
        return result if result <= SCOPES else frozenset()
    except (OSError, ValueError, TypeError, KeyError):
        return frozenset()


def tool_allowed(name: str) -> bool:
    scopes = request_scopes.get()
    return ("read" in scopes and name in READ_TOOLS) or (
        "delivery" in scopes and name in DELIVERY_TOOLS
    )


class ScopedMailMCP(FastMCP):
    async def list_tools(self):
        return [tool for tool in await super().list_tools() if tool_allowed(tool.name)]

    async def call_tool(self, name, arguments):
        if not tool_allowed(name):
            raise ToolError("This credential does not authorize the requested mail tool.")
        return await super().call_tool(name, arguments)


def issue(directory: Path, secret_file: Path, label: str, scopes: list[str]) -> str:
    bearer = "ngm_" + secrets.token_urlsafe(32)
    identifier = token_id(bearer)
    fd = os.open(secret_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as secret:
            secret.write(bearer + "\n")
        with tempfile.NamedTemporaryFile(mode="w", dir=directory) as record:
            os.fchmod(record.fileno(), 0o640)
            json.dump({"label": label, "scopes": sorted(set(scopes))}, record)
            record.flush()
            os.link(record.name, directory / identifier)
    except BaseException:
        secret_file.unlink()
        raise
    return identifier


def main():
    parser = argparse.ArgumentParser(description="Manage Nailgun MCP credentials.")
    parser.add_argument("--directory", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("issue")
    create.add_argument("--label", required=True)
    create.add_argument("--scope", choices=sorted(SCOPES), action="append", required=True)
    create.add_argument("--secret-file", type=Path, required=True)
    revoke = commands.add_parser("revoke")
    revoke.add_argument("identifier")
    args = parser.parse_args()
    try:
        if args.command == "issue":
            print(issue(args.directory, args.secret_file, args.label, args.scope))
        else:
            if re.fullmatch(r"[a-f0-9]{64}", args.identifier) is None:
                parser.error("Supply the credential ID printed at issuance.")
            (args.directory / args.identifier).unlink()
    except OSError as error:
        parser.exit(1, f"Credential operation failed: {error.strerror}\n")


if __name__ == "__main__":
    main()
