---
name: health-check
description: Check the health and status of the LaunchPad Railway deployment. Hits all key API endpoints (authenticated), verifies the auth gate, and scans logs for errors.
---
Check the health and status of the LaunchPad Railway deployment by running
curl requests against the following endpoints and reporting results in a
clear summary table.

The API requires authentication (see `backend/auth.py`). Authenticate with the
admin token as a bearer header, reading it from Railway inside the same command
so the value is never printed, echoed or written to a file:

  B=https://launchpad-production-1ce9.up.railway.app
  T="$(railway variable list --kv --service launchpad | grep "^ADMIN_TOKEN=" | cut -d= -f2-)"
  curl -s -o /dev/null -w "%{http_code} %{time_total}s\n" -H "Authorization: Bearer $T" "$B/api/jobs?limit=1"

Open endpoints (no header):
- $B/api/health
- $B/ (frontend)

Authenticated endpoints (bearer header):
- $B/api/jobs?limit=1
- $B/api/resumes
- $B/api/analytics/market
- $B/api/scheduler/schedules
- $B/api/search/health/gemini   (makes a real Gemini call; `available` must be true)

Auth gate check (no header): `$B/api/resumes` and `$B/openapi.json` must return
401. A 200 here means the API is publicly readable again; flag it as CRITICAL.
A 503 means APP_PASSWORD or SESSION_SECRET is missing on Railway.

For each endpoint report the HTTP status code and response time. Report only
status codes and summary fields, never response bodies from authenticated
endpoints (they contain resume text and match data).
Parse and pretty-print the /api/health JSON so the database and gemini
status are clearly visible.
Then check Railway logs for any recent ERROR or WARNING entries:
  railway logs --service launchpad 2>&1 | grep -E "(ERROR|WARNING|exception)" | tail -10
Flag any non-200 responses (other than the expected 401s) or log errors prominently.
