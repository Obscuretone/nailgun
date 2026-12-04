# Nailgun

Nailgun is a self-hosted outbound mail gateway. It accepts authenticated REST, Mailgun-compatible form submissions and MCP requests, and keeps a durable MariaDB queue for delivery through a TLS SMTP relay.

![Nailgun API reference showing the structured and raw mail endpoints](docs/images/api-reference.png)

The screenshot shows the gateway’s generated API reference at `/mail/docs` in a local demo. See how Nailgun fits into the [self-hosted stack](https://obscuretone.com/posts/en/self_hosted_tools).

An accepted request returns HTTP 202 and a queue ID. Reuse an idempotency key to retry the same logical submission. Reusing the key with a different payload returns HTTP 409. The authenticated status API returns metadata and omits message bodies. Use the raw MIME endpoint for attachments. A complete MIME message can be up to 5 MiB before base64 encoding.

## Run the gateway

1. Install Python 3.12 or later and MariaDB. Use a local Unix socket and a dedicated database account.
2. Run `uv sync --locked`. Provision the schema and its queue lock with `python deploy/migrate.py provision nailgun deploy/schema.sql /etc/vps-mail/mariadb.password` as a MariaDB administrator authenticated over the default Unix socket. Make the credential readable only by the service account.
3. Copy `.env.example` to a private configuration file. Set a randomly generated API key, the public hostname and your SMTP relay settings. The API key permits sending, viewing and canceling messages, and configuring sender domains.
4. Run `uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8893` behind a TLS proxy. Example systemd units and an Nginx location snippet are in `deploy/`. Adjust paths and identities to your installation. Enable only verified sender domains.

Use `POST /v1/messages` for structured mail and `POST /v1/messages/raw` for MIME. Authenticate with `Authorization: Bearer <key>`. For Mailgun clients, use the Nailgun origin with `POST /v3/<domain>/messages`
or `POST /v3/<domain>/messages.mime`. Use HTTP Basic authentication with
username `api` and the gateway key as password. Successful submissions return HTTP
200 with the Mailgun `id` and `message` fields. For a send-only client, set
`MAILGUN_SEND_KEYS_FILE` to a private JSON file mapping each domain to a
list of independent random keys. Those keys are scoped to the two POST
submission routes on their configured domain.

Structured sending supports text, HTML, repeated recipients, reply-to,
attachments and inline attachments. MIME sending accepts a multipart
`message` file and repeated `to` elements. Use a configured sender domain.
Options outside this outbound subset are rejected explicitly. Use the native
`/v1` API to retrieve queue status by queue ID.

### MCP access

The `/mcp/` endpoint uses separate bearer credentials. The `read` scope can inspect delivery status, recent delivery metadata, and allowed domains. The `delivery` scope can queue and cancel mail. Issue one credential per client with only the scopes it needs.

Set `MCP_CREDENTIALS_DIRECTORY` to an operator-owned, setgid directory (mode 2750) whose group is the HTTP service group. The service needs read access to the credential records. With no credential directory configured, MCP denies access. From the application environment, an authorized operator can issue a credential:

```sh
python -m app.mcp_access --directory /etc/vps-mail/mcp-credentials \
  issue --label dashboard --scope read --secret-file /private/path/dashboard.token
```

The command writes the bearer to a new mode-0600 file and prints its credential ID. Keep the token in the client's secret store. The server stores only the digest-derived ID and metadata. To revoke that credential for subsequent requests, run `python -m app.mcp_access --directory /etc/vps-mail/mcp-credentials revoke <credential-id>`. Revocation takes effect without restarting the service.

For MCP queue checks, pass the queue UUID to `get_email_status`. A `sent` result means the SMTP relay accepted the message. `list_emails` returns the newest 1–100 entries. For additional pages, use `page_emails` and pass its `next_cursor` back as `cursor` while `has_more` is true.

## Local submissions and WordPress

On Linux, the local broker uses Unix socket peer credentials to verify the operating-system account. Configure the allowed users and sender domains in the broker configuration. Install `integrations/sendmail.py` as `/usr/local/sbin/vps-sendmail` and grant submission socket access only to authorized accounts. Set `NAILGUN_SENDMAIL_SOCKET` if the broker listens at a custom path. The `--check` option validates a submission without queuing it.

The [VPS Mail Gateway plugin](wordpress/vps-mail-gateway) supports WordPress 6.8 or newer. Local mode uses the submission handler. API mode sends to the configured HTTPS endpoint and binds the API key to that endpoint. WordPress receives success once the queue accepts the message. SMTP delivery happens asynchronously.

## Upgrade or restore

Stop API, local submissions, and the delivery worker before importing a SQLite queue. Back up the stopped queue, provision an empty database, and run `python deploy/migrate.py import nailgun /absolute/path/to/queue.sqlite3`. The importer reconciles each copied row. Keep the original snapshot until both services and their message counts are verified. Back up the MariaDB schema and configuration separately, with access limited to the operator.

## Development

Set `NAILGUN_TEST_SOCKET` to an isolated development MariaDB server, then run `uv run --locked pytest -q`. The tests create and remove their own disposable databases and mock SMTP. Run `uv run --locked ruff check app tests` for static checks.
