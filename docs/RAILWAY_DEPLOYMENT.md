# Railway Deployment Guide

LaunchPad is deployed on Railway with PostgreSQL.

## Live Deployment

- **URL**: https://YOUR_APP.up.railway.app
- **Project**: `rail-linkedin-project`
- **Service**: `launchpad`
- **Database**: Railway PostgreSQL (referenced via `DATABASE_URL`)

## Architecture

The Dockerfile uses a 3-stage build:

1. **Frontend** (Node 20): `npm ci` + `npm run build` produces `frontend/dist/`
2. **Python deps** (Python 3.10): `requirements.txt` (Gemini-only matching — no PyTorch/ML deps)
3. **Production** (Python 3.10 slim): Copies built frontend + Python packages, runs Gunicorn

Key settings:
- Single Gunicorn worker (memory-constrained)
- `PRODUCTION=true` serves React build at `/`
- `${PORT:-8000}` for Railway's dynamic port assignment
- Healthcheck at `/api/health` with 120s timeout

## Environment Variables

All secrets are configured as Railway env vars. The app's `src/config.py` checks env vars first (via `ENV_OVERRIDES` mapping), then falls back to `config.yaml`, then defaults.

### Currently Set

| Variable | Description |
|----------|-------------|
| `DATABASE_URL` | PostgreSQL connection (auto-referenced from Postgres service) |
| `BRIGHTDATA_API_KEY` | Bright Data LinkedIn Jobs API key |
| `GEMINI_API_KEY` | Google Gemini AI API key |
| `GEMINI_ENABLED` | `true` |
| `MATCHING_ENGINE` | `gemini` (matching is Gemini-only; this var is no longer required) |
| `TELEGRAM_BOT_TOKEN` | Telegram bot token |
| `TELEGRAM_ALLOWED_USER_ID` | Authorized Telegram user ID |
| `TELEGRAM_CHAT_ID` | Chat that receives notifications (your user ID for a private chat) |
| `TELEGRAM_ENABLED` | `true` |
| `SHEETS_ENABLED` | `false` (OAuth tokens not available on Railway) |
| `JOB_PROVIDER` | `auto` |
| `SCHEDULING_ENABLED` | `false` — legacy Telegram-JobQueue scheduler only. The web-app scheduler (scheduled searches, score canary, weekly digest) ignores it and is controlled per schedule by `ScheduledSearch.enabled` |
| `ADMIN_TOKEN` | Bearer token for `/api/admin/*`; also accepted on every other API route, for scripts |
| `APP_PASSWORD` | Web app login password. Required in production: without it (and `SESSION_SECRET`) the API returns 503 |
| `SESSION_SECRET` | Signs session cookies (`openssl rand -hex 32`). Changing it logs every session out |
| `PRODUCTION` | `true` |

### Adding New Variables

```bash
railway variable set KEY=value --service launchpad
```

For secrets, pipe the value in with `--stdin` so it never lands in shell history or a
command line. In the dashboard, edit the existing variable's row rather than pasting into
the "New Variable" field, which turns a pasted value into the variable's *name*:

```bash
pbpaste | tr -d '\n' | railway variable set GEMINI_API_KEY --stdin --service launchpad
```

To add a new env var override, also add it to `ENV_OVERRIDES` in `src/config.py`.

## Common Operations

### Deploy

```bash
# From project root (linked to Railway)
railway up --service launchpad

# Or push to main — Railway auto-deploys if GitHub integration is connected
```

### View Logs

```bash
railway logs --service launchpad
```

### Check Status

```bash
railway service status --service launchpad
```

### Set Variables

```bash
railway variable set KEY=value --service launchpad
railway variable list --kv --service launchpad
```

## Troubleshooting

| Issue | Solution |
|-------|----------|
| Healthcheck fails | Check runtime logs — likely a missing module or OOM. Increase `healthcheckTimeout` in `railway.json` |
| `ModuleNotFoundError` | Add missing package to `requirements.txt` and redeploy |
| OOM / container killed | Reduce workers (currently 1); matching is Gemini-only so no large ML model is loaded |
| Frontend not served | Ensure `PRODUCTION=true` is set and `frontend/dist/` exists in image |
| Google Sheets fails | OAuth tokens require local browser flow; disable with `SHEETS_ENABLED=false` |
| Build fails at frontend | Ensure `frontend/package-lock.json` is committed and not in `.dockerignore` |

## Data Migration (SQLite to PostgreSQL)

### Fresh start
Tables are created automatically on first startup via SQLAlchemy `create_all()`.

### Migrate existing data
```bash
export POSTGRES_URL="postgresql://..."  # From Railway Variables
python -m src.database.migrations.migrate_to_postgres
```

## Cost Estimate

| Component | Estimated Cost |
|-----------|----------------|
| Web Service | ~$5-7/month |
| PostgreSQL | ~$5/month |
| **Total** | **~$10-12/month** |

Railway provides $5 free monthly credit for hobby tier.
