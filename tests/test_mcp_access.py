import stat
from contextlib import asynccontextmanager

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from app.config import Settings
from app.main import create_app
from app.mcp_access import issue

LEGACY_KEY = "fixture-rest-api-key-" * 3
MESSAGE = {
    "from": "noreply@example.com",
    "to": ["recipient@example.net"],
    "subject": "Fixture",
    "text": "Fixture",
}


class FixtureStore:
    def __init__(self, settings):
        self.events = []

    def enqueue(self, message, idempotency_key):
        self.events.append("enqueue")
        return {"id": "fixture-id", "status": "queued"}

    def cancel(self, identifier):
        self.events.append("cancel")
        return {"id": identifier, "status": "cancelled"}

    def domains(self):
        return [{"domain": "example.com"}]


@asynccontextmanager
async def session(transport, bearer):
    async with httpx.AsyncClient(
        transport=transport, headers={"Authorization": f"Bearer {bearer}"}
    ) as http:
        async with streamable_http_client("http://testserver/mcp/", http_client=http) as streams:
            async with ClientSession(streams[0], streams[1]) as client:
                await client.initialize()
                yield client


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    monkeypatch.setattr("app.main.Store", FixtureStore)
    directory = tmp_path / "credentials"
    directory.mkdir()
    tokens = {}
    for scope in ("read", "delivery"):
        output = tmp_path / scope
        identifier = issue(directory, output, scope, [scope])
        assert stat.S_IMODE(output.stat().st_mode) == 0o600
        assert stat.S_IMODE((directory / identifier).stat().st_mode) == 0o640
        bearer = output.read_text().strip()
        assert bearer not in (directory / identifier).read_text()
        tokens[scope] = (identifier, bearer)
    settings = Settings(
        api_key=LEGACY_KEY, state_directory=tmp_path, mariadb_database="fixture",
        mariadb_user="fixture", mariadb_password_file=tmp_path / "unused-password",
        mcp_credentials_directory=directory, worker_enabled=False, _env_file=None,
    )
    return create_app(settings), directory, tokens


@pytest.mark.asyncio
async def test_mail_mcp_credentials_have_independent_scopes_and_revocation(fixture):
    app, directory, tokens = fixture
    read_id, reader = tokens["read"]
    _, sender = tokens["delivery"]
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with session(transport, reader) as client:
            assert {t.name for t in (await client.list_tools()).tools} == {
                "get_email_status", "list_emails", "page_emails", "list_domains",
            }
            assert not (await client.call_tool("list_domains", {})).isError
            assert (await client.call_tool("send_email", {"message": MESSAGE})).isError
            assert (await client.call_tool("cancel_email", {"id": "fixture-id"})).isError
            assert app.state.store.events == []
        async with session(transport, sender) as client:
            assert {t.name for t in (await client.list_tools()).tools} == {
                "send_email", "cancel_email",
            }
            assert (await client.call_tool("list_domains", {})).isError
            assert not (await client.call_tool("send_email", {"message": MESSAGE})).isError
            assert not (await client.call_tool("cancel_email", {"id": "fixture-id"})).isError
            assert app.state.store.events == ["enqueue", "cancel"]
        (directory / read_id).unlink()
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            for bearer in (reader, LEGACY_KEY, "invalid", ""):
                response = await http.post(
                    "/mcp/", json=body, headers={"Authorization": f"Bearer {bearer}"}
                )
                assert response.status_code == 401
            assert (await http.get("/v1/domains", headers={"Authorization": f"Bearer {sender}"})).status_code == 401
            assert (await http.get("/v1/domains", headers={"Authorization": f"Bearer {LEGACY_KEY}"})).status_code == 200
        async with session(transport, sender) as client:
            assert len((await client.list_tools()).tools) == 2
