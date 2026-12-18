# Railway deployment

Prepared on 18 December 2026. The service has not deployed yet: its source still
needs to be uploaded or connected from GitHub.

## Existing Railway resources

- Project: https://railway.com/project/d4a8658a-e8fb-4e01-9a02-a4288ee2863c
- Environment: production (`7bc49a52-0305-4370-8a70-6f87a31ea184`)
- Service: ad-intelligence (`8c7d024f-bc05-44fa-87b2-bce26e5985a0`)
- Persistent volume: ad-intelligence-data, mounted at `/app/data`
- Reserved URL: https://ad-intelligence-production-df10891f.up.railway.app

The URL will serve the dashboard after a successful deployment. Railway variables
already configure port 3000, public binding, persistent data, password access,
automatic verification and daily local database backup rotation.

The generated login is saved locally in `.cache/railway-access.txt`. Keep it
private. It is excluded from Git, Docker, Railway uploads and the source ZIP.
Use username `admin` in the browser password prompt.

## Finish from GitHub

1. Create an empty **private** GitHub repository named `ad-intelligence`.
2. Connect GitHub in ChatGPT and share the repository as `owner/ad-intelligence`.
   The assistant can then upload the prepared source and connect the existing
   Railway service. Alternatively, extract `railway-source.zip` from this
   workspace's `deployment` directory, upload its contents at the repository
   root, commit them, then select that repository as the source of the existing
   Railway service. Keep the Dockerfile at the repository root.
3. Wait for Railway to build the Dockerfile and pass `/health`. Do not add a
   custom start command: the image runs `bash start.sh`, then Waitress.
4. Open the reserved URL, sign in and verify research and report pages.

## Finish from a computer with Railway CLI access

From the source directory, after installing and signing into the official CLI:

```powershell
railway link --project d4a8658a-e8fb-4e01-9a02-a4288ee2863c --environment production --service ad-intelligence
railway up --detach
```

The current workspace blocks outbound shell networking, and browser automation
is unavailable. Its Railway connector can configure resources but cannot upload
local source, which is why source transfer remains pending.

## Validation and scope

Run `python scripts/railway_smoke.py` after installing `requirements.txt`.
Local checks passed for 16 pages, API responses and assets, unauthenticated
health checks, password protection, HTTPS cookies, and CSRF rejection/acceptance.

This is the standalone dashboard edition approved by the user. The handover
omitted `platform_core`; references to its older accounts, workspaces, billing,
and API-key system have been removed from startup. Ad Intelligence routes remain.
The research form now sends the CSRF token required by the server.

No existing data directory or proxy credentials were supplied. The service will
initialize a new database. Meta collection from Railway, the remote Docker build,
and browser automation still need live verification after upload. Configure any
required proxy credentials privately in Railway variables. Optional AI and
LangGraph integrations retain their existing fallback behavior.

SQLite and browser workers should run in a single service replica. Backups made
by `start.sh` share the data volume; independent offsite backups are a separate
operational task.
