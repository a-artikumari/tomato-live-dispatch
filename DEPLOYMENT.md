# Deployment checklist

The API requires a continuously running Python process, a background thread and persistent disk. A request-only serverless service is not suitable. One Docker web service is sufficient; the bundled render.yaml is a deployment starting point. Its starter plan and disk may incur charges: the account owner must select and authorize the hosting plan. Do not assume a free plan stays awake or retains data until the contest deadline.

## Publish to GitHub

1. Create a new **public** repository after the brief unlock (21 December). Suggested name: tomato-live-dispatch.
2. In the extracted project directory, initialize Git and publish using your own GitHub account. If the remote is empty:

```bash
git init -b main
git add .
git status --short
git diff --cached --stat
git commit -m "Implement Tomato Live order dispatch backend"
git remote add origin https://github.com/YOUR_USERNAME/tomato-live-dispatch.git
git push -u origin main
```

Inspect git status before committing: .env, local DB files, venv and keys must not be staged. The example env intentionally leaves secret values blank. No repository or hosting account is created by these local instructions.

## Always-on container host

Connect the repo as a Docker web service (the included Dockerfile auto-reads PORT). Configure persistent disk mounted at /app/data and ensure the app user can write there. Set these environment variables in the host UI, never in Git:

| Key | Value |
|---|---|
| DATABASE_PATH | /app/data/tomato.db |
| JWT_SECRET | Strong random secret, keep stable across restarts |
| PAYMENT_WEBHOOK_SECRET | Exact evaluation secret from contest brief |
| ENABLE_EVAL_HOOKS | true |
| RATE_LIMIT | true |
| OPENAI_API_KEY | Optional actual LLM key (secret) |
| OPENAI_MODEL | Optional configured model |

Leave DEMO_PASSWORD unset in a public deployment. The evaluation actors hook provides customer, restaurant, and rider tokens on demand. Use HTTPS. Use one worker/replica for SQLite and a durable local volume. On Render, the supplied blueprint requests a paid always-on service and persistent disk; confirm current service terms and price with your provider before deploying. If selecting another provider, maintain the same runtime and volume constraints.

## Validate deployed URL

Open in an incognito browser: /health, /docs and root tracking console. Test the complete flow with the live URL using a fresh isolated test database and matching payment secret:
```bash
python simulate.py --url https://YOUR-HOST --orders 200 --riders 100
python check_stream.py --url https://YOUR-HOST
```
If testing public deployment, avoid concurrent unrelated actors. Keep it running until 31 January per the contest form. A local URL is not a submission URL.

## Suggested three-line description (under 600 characters)

Tomato Live is an API-first order dispatch and tracking backend with JWT roles, signed payment verification and live SSE ETA updates.
A durable queue, RTree geospatial lookup and atomic capacity reservations prevent duplicate assignment, including parallel accept requests.
Locally verified 300 orders/100 riders in 26.28s with zero observed conflicts; next: PostGIS/Redis, event replay and traffic-aware routing.

Update this copy with actual hosted results if measured. Do not claim a live deployment until verified.


## Optional PostgreSQL checkpoint store on ephemeral hosts
Use a fresh local DB path per boot. Set SUPABASE_BACKUP_DSN in server secrets to the TLS session pooler URI for a dedicated login. Set JWT_SECRET before the first run. Never rotate it without re-encrypting the checkpoint. The application refuses to overwrite existing local state or start with inaccessible configured storage. Keep this variable unset for local SQLite and automated tests.

Provision with a database administrator, setting the login password separately through a secure channel.
```sql
create schema dispatch_private;
create table dispatch_private.checkpoints(slot int primary key check(slot=1), revision bigint not null, payload bytea not null, saved_at timestamptz default now());
alter table dispatch_private.checkpoints enable row level security;
create role tomato_backup login connection limit 3;
grant usage on schema dispatch_private to tomato_backup;
grant select,insert,update on dispatch_private.checkpoints to tomato_backup;
create policy backup_only on dispatch_private.checkpoints for all to tomato_backup using(slot=1) with check(slot=1);
```
