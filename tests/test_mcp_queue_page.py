import sqlite3
from contextlib import contextmanager
from uuid import UUID

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from app.config import Settings
from app.main import create_app
from app.mcp_access import issue
from app.store import Store


@pytest.mark.asyncio
async def test_page_emails_uses_the_returned_cursor_and_preserves_the_recent_list(monkeypatch, tmp_path):
    database = sqlite3.connect(":memory:", check_same_thread=False)
    database.row_factory = sqlite3.Row
    database.executescript(
        """
        CREATE TABLE queue_lock(id INTEGER PRIMARY KEY);
        INSERT INTO queue_lock VALUES (1);
        CREATE TABLE messages(
            id TEXT PRIMARY KEY, message_id TEXT, domain TEXT, status TEXT, attempts INTEGER,
            created_at REAL, updated_at REAL, next_attempt REAL, error TEXT, accepted TEXT
        );
        """
    )
    ids = [str(UUID(int=number)) for number in range(1, 5)]
    for queue_id, created_at in zip(ids, (1.0, 3.0, 3.0, 4.0), strict=True):
        database.execute(
            "INSERT INTO messages VALUES (?, ?, 'example.invalid', 'queued', 0, ?, ?, ?, NULL, '[]')",
            (queue_id, f"<{queue_id}@example.invalid>", created_at, created_at, created_at),
        )
    database.commit()
    database.execute("PRAGMA query_only = ON")

    class FixtureCursor:
        def execute(self, query, parameters=()):
            self.result = database.execute(query.replace("%s", "?"), parameters)

        def fetchone(self):
            return self.result.fetchone()

        def fetchall(self):
            return self.result.fetchall()

    @contextmanager
    def fixture_db(self, *, write=False):
        assert not write
        yield FixtureCursor()

    monkeypatch.setattr(Store, "db", fixture_db)
    directory = tmp_path / "mcp-credentials"
    directory.mkdir()
    read_file = tmp_path / "read.token"
    delivery_file = tmp_path / "delivery.token"
    issue(directory, read_file, "Read fixture", ["read"])
    issue(directory, delivery_file, "Delivery fixture", ["delivery"])
    settings = Settings(
        api_key="synthetic-rest-fixture-" * 2,
        mcp_credentials_directory=directory,
        state_directory=tmp_path,
        mariadb_database="unused",
        mariadb_user="unused",
        mariadb_password_file=tmp_path / "unused",
        worker_enabled=False,
        _env_file=None,
    )
    app = create_app(settings)
    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                headers={"Authorization": f"Bearer {read_file.read_text().strip()}"},
            ) as http:
                async with streamable_http_client("http://testserver/mcp/", http_client=http) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                        assert set(tools) == {"get_email_status", "list_emails", "page_emails", "list_domains"}
                        assert tools["page_emails"].annotations.readOnlyHint is True
                        limit_schema = tools["page_emails"].inputSchema["properties"]["limit"]
                        assert (limit_schema["minimum"], limit_schema["maximum"]) == (1, 100)

                        first = await session.call_tool("page_emails", {"limit": 2})
                        assert not first.isError, first.content
                        page = first.structuredContent
                        assert [item["id"] for item in page["items"]] == ids[3:1:-1]
                        assert page["has_more"] is True
                        assert page["next_cursor"] == {"created_at": 3.0, "id": ids[2]}

                        last = await session.call_tool("page_emails", {"limit": 2, "cursor": page["next_cursor"]})
                        assert not last.isError, last.content
                        assert [item["id"] for item in last.structuredContent["items"]] == ids[1::-1]
                        assert last.structuredContent["has_more"] is False
                        assert last.structuredContent["next_cursor"] is None

                        recent = await session.call_tool("list_emails", {"limit": 2})
                        assert not recent.isError, recent.content
                        assert recent.structuredContent == {"result": page["items"]}
                        assert "payload" not in page["items"][0]

                        missing = await session.call_tool("get_email_status", {"id": str(UUID(int=99))})
                        assert missing.isError
                        assert "MESSAGE_NOT_FOUND" in missing.content[0].text

                http.headers["Authorization"] = f"Bearer {delivery_file.read_text().strip()}"
                async with streamable_http_client("http://testserver/mcp/", http_client=http) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        tools = {tool.name for tool in (await session.list_tools()).tools}
                        assert tools == {"send_email", "cancel_email"}
                        denied = await session.call_tool("page_emails", {"limit": 2})
                        assert denied.isError
                        assert "does not authorize" in denied.content[0].text
    finally:
        database.close()
