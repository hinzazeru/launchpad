# AI Assistant Context - LaunchPad 💸

This file provides context for AI assistants (Claude, GPT, Copilot, etc.) working on this codebase.

## Project Overview

LaunchPad 💸 is a Python application that automates job discovery by:
1. Fetching job postings from LinkedIn via the Bright Data API
2. **Gemini AI Matching**: Jobs matched against resume using Gemini AI (rich insights). No NLP fallback — if Gemini is unavailable, searches fail and retry later
3. **Advanced AI Features**: AI-powered match analysis with strengths/concerns/recommendations, resume bullet rewrites, and persistent AI suggestions
4. Sending scheduled-run alerts, a weekly digest and canary alerts via Telegram

## Key Design Decisions

1. **Scheduling lives in the web app**: `backend/services/webapp_scheduler.py` runs scheduled searches, the weekly digest and the canary on APScheduler inside the FastAPI process, and sends alerts through `src/notifications/telegram_sender.py`. There is no interactive Telegram bot: the old bot (`src/bot/`, `JobScheduler`), Google Sheets export, email notifications and the legacy Gemini reranker/score blending were deleted on 2026-12-17 (none ran in production). They're recoverable from git history (last present at `3f34051`).

2. **Single Keyword Profiles**: Each profile has one keyword to minimize API costs (1 call per search instead of N calls for N keywords).

3. **HTML Escaping**: Telegram alerts are sent with `parse_mode="HTML"`, so dynamic content (titles, companies, schedule names) goes through `html.escape()` (see `format_top_match()` in `webapp_scheduler.py`). An unescaped "S&P Global" makes Telegram reject the whole message.

4. **Gemini-Only Matching Engine**: All job matching uses Gemini AI. There is no NLP fallback. If Gemini is unavailable or a match fails, the engine raises `GeminiUnavailableError` (`src/matching/engine.py`) and the caller fails the search so it can be retried later — never persisting a degraded result. `JobMatcher` raises at construction if Gemini isn't configured.

5. **Retry-Later Semantics**: Web searches (`backend/routers/search.py`) mark the `SearchJob` as `failed` on a Gemini failure; scheduled runs (`backend/services/webapp_scheduler.py`) record the error and reschedule per the schedule's `max_retries`/`retry_delay_minutes`.

6. **AI Match Insights**: When using Gemini matcher, each match includes:
   - Component scores (skills, experience, seniority, domain)
   - Skill matches with confidence levels
   - Skill gaps with transferability analysis
   - Strengths, concerns, and application recommendations
   - With the matching rubric on (#19), component scores carry the nearest rubric category (requirements → skills, PM type → experience, level → seniority, domain → domain), and the full breakdown is in `match_rubric_scores`.

7. **Location-Aware Matching**: Regular searches filter jobs by configured location (e.g., Canada). Remote searches skip location filtering since remote jobs can be listed from anywhere.

8. **Job Freshness Filter**: Only matches jobs posted within `max_job_age_days` (default: 7 days) to focus on recent listings and avoid stale month-old postings.

9. **Persistent AI Suggestions**: AI-generated bullet point rewrites are saved to the database (`MatchResult.bullet_suggestions`) automatically. This prevents re-running expensive LLM calls when revisiting a job match.

10. **Role-Aligned Suggestions**: Saved AI suggestions are mapped to resume roles using a composite key (`Company_Title`), ensuring they attach to the correct experience even if resume order changes.

11. **Domain Keys vs Names**: Resume domains MUST use standardized keys from `data/domain_expertise.json` (e.g., `"financial_services"`, `"b2b_saas"`), NOT human-readable names (e.g., `"Financial Services"`). The matching engine compares domains by exact key match. Using names will cause skill gaps to be incorrectly reported in analytics.

12. **Global Search State (Zustand)**: The "Get Jobs" search state is managed via Zustand (`frontend/src/stores/searchStore.ts`) so searches persist across page navigation. A floating `SearchStatusIndicator` shows progress on all pages when a search is running.

13. **Performance Logging**: All critical operations (Search, AI Analysis) are wrapped with `PerformanceLogger` contexts. Metrics are persisted to the database for the `/analytics/performance` dashboard.

14. **Environment Variable Config Overrides**: `src/config.py` checks env vars before YAML values via the `ENV_OVERRIDES` mapping. This enables Railway/cloud deployments where secrets are injected as env vars. Config.yaml is optional — if missing, the app runs on env vars and defaults only. Boolean coercion handles `"true"/"false"` strings automatically.

15. **Parallel Gemini Enrichment**: During job import, Gemini extraction (domains, summaries, requirements) runs concurrently across jobs using `ThreadPoolExecutor(max_workers=5)` via `src/importers/enrichment.py`. The existing `GeminiRateLimiter` (thread-safe `threading.Lock`) throttles calls to stay within Gemini rate limits. The Bright Data provider uses this helper.
    - **3 separate calls per job (intentional)**: Domain extraction, summarization, and requirements extraction are kept as 3 individual Gemini calls rather than 1 combined call. Combining them into a single prompt was tested and significantly reduced extraction accuracy — focused single-task prompts produce better results. Do not attempt to merge these into one call to save API quota.

16. **Bright Data is the only job source**: a Greenhouse provider was built, measured and deleted (last present at `60cf891`), and a broader ATS comparison was still below the go threshold. Before adding or evaluating any job source, load the `job-sources` skill for the measurements and rules.

17. **Railway Deployment**: The app is deployed on Railway at `https://YOUR_APP.up.railway.app`. Uses a multi-stage Dockerfile (Node frontend build + Python deps; no ML/PyTorch). PostgreSQL replaces SQLite in production. Railway sets `PORT` dynamically; the Dockerfile CMD uses `${PORT:-8000}`.

18. **Web App Authentication (single user)**: Every `/api/*` route plus `/docs`, `/redoc` and `/openapi.json` sits behind one middleware in `backend/main.py` (`require_auth`), so new routes are protected without opting in. Credentials accepted: a session cookie from `POST /api/auth/login` (password = `APP_PASSWORD`, cookie HMAC-signed with `SESSION_SECRET`, 30 days, `HttpOnly` + `SameSite=Strict`), or `Authorization: Bearer <ADMIN_TOKEN>` for scripts. Open paths: `/api/health` (Railway healthcheck) and `/api/auth/*`. `/api/admin/*` additionally keeps its own bearer check.
    - **Fails closed**: in production, missing `APP_PASSWORD` or `SESSION_SECRET` → 503 on every gated path, never open. Locally, leaving both unset disables auth (tests and dev unchanged); setting only one is always an error.
    - **Read secrets via `backend/auth.py`, not `Config.get()`**: untyped `get()` coerces a numeric password to int and `"true"` to bool.
    - **Rotate**: change `APP_PASSWORD` to change the password; change `SESSION_SECRET` to log out every session (sessions are stateless, so logout only clears one browser's cookie).
    - Added 2026-12-16 after finding the API fully public: resumes, matches and paid search triggers were reachable by anyone with the URL.

19. **Matching Rubric (behind `matching.rubric.enabled`, env `MATCHING_RUBRIC_ENABLED`)**: The model picks one anchor label per category (domain, level, requirements, PM type, company stage, plus work arrangement and employment type) with a line of evidence; **code** turns labels into points, applies the gates and grades (`src/matching/rubric.py`, prompt in `src/matching/rubric_prompt.py`, preferences in `data/match_preferences.json`). Built and measured 2026-12-16 against 120 jobs the user rated (`tasks/tasks-matching-rubric.md`): pairwise accuracy 0.64 → 0.84, and alerting at 80, 24 of 30 alerts were worth applying to (20 of 40 for the free-form score at 85).
    - **Never let the model output a number.** Tune weights, gates and cut-offs in `rubric.py`, then re-check offline with `scripts/eval_rubric.py --no-score` (free: re-scores cached anchors). Any prompt change bumps `RUBRIC_PROMPT_VERSION` and gets re-measured before shipping.
    - **Gates:** US on-site/hybrid (US remote is fine), anywhere outside North America (even remote) and contract roles keep 20% of their score: never alerted, order kept. Locations come from `parse_location()`; LinkedIn metro names without a state or country ("Miami-Fort Lauderdale Area") need an entry in `_US_METROS`/`_CA_METROS`, or the job is ungated.
    - **Two scores:** `total` (alerts, sorting) and `role_score` (the role alone, location aside).
    - **The prompt version joins the engine version** (`1.0.0+rubric-2`): switching on or changing the prompt re-matches instead of reusing cached scores, the match cache only reuses same-version scores, and the canary starts a new baseline (`canary.scoring_epoch`).
    - **Different scale:** with it on, `matching.rubric.high_match_threshold` and `matching.rubric.digest_min_score` replace the usual bars (`src/matching/thresholds.py`); grade cut-offs follow the alert threshold (`grade_cutoffs`).
    - **Model (`matching.rubric.model`, env `MATCHING_RUBRIC_MODEL`):** production runs **gemini-3.1-flash-lite** with alert 0.75 and digest 60 (since 2026-12-17). On the 120 ratings it ranked as well as gemini-3-flash-preview (0.85 vs 0.84) at about a quarter of the cost (no thinking tokens), but its totals run lower, so its threshold is 75, not 80. **Thresholds belong to a model:** never change the model without re-running `scripts/eval_rubric.py --model X` and `--compare`. A rubric model other than the matching model adds a short hash to the engine version (`1.0.0+rubric-2.ab12`; the columns are VARCHAR(20)).
    - **Profile:** every caller builds the candidate with `rubric_profile(parsed)`, the same function the offline evaluation uses.

20. **Target Companies Watch (behind `target_companies.enabled`, env `TARGET_COMPANIES_ENABLED`)**: The user lists companies on the Targets page; `backend/services/target_watch.py` reads each one's own careers board (Greenhouse, Ashby, SmartRecruiters, Rippling via `src/targets/boards.py`) at `target_companies.check_times` (default 07:00, 11:00, 15:00, 19:00, 23:00 Toronto), or, for companies with no readable board (Revolut), a company-filtered Bright Data search at the first check of the day only. New Product roles (`src/targets/filters.py`: PM roles plus **senior** Product Operations; never Product Marketing/Design/Analyst) in Canada or remote in Canada/US are imported, matched with the rubric and alerted in a **separate** Telegram message at `alert_min_score` (50). Built 2026-12-18 (`tasks/tasks-target-companies.md`).
    - **First check of a company is silent**: what's already open is recorded as `baseline`, except postings the board dates on/after the later of `target_companies.start_date` (2026-12-18) and the day the company was added or resumed (`watch_from`). Adding or resuming a company never floods alerts.
    - **Tracked per board posting** (`TargetPosting`), not per `JobPosting`: `job_postings` is unique on title+company and one company can post the same title in two cities. Closing lives there too: new tables are free on Postgres, new columns are not.
    - **Closed** = missing from 2 successful reads in a row. A failed read, or an empty board after a non-empty one, closes nothing. Bright Data targets never close (a shorter search result isn't a closed role). Matches shows a "Closed" badge once every board posting for a job is closed.
    - **`posting_date` is when the board was first read**, not the board's own date (which can be months old after an edit), so the 7-day freshness filter doesn't drop new roles. Imports go through `src/importers/job_import.py` with `track_reposts=False` and the target's LinkedIn spelling of the company, so a role found by both sources is one row.
    - **Same title, two cities** (one `JobPosting`): one alert line listing both places; a later opening of the same title reuses the earlier score instead of re-matching. A role a LinkedIn search already matched is `known`, never re-alerted.
    - **Matching runs one posting at a time**; a posting that fails 6 checks in a row becomes `error` so it isn't re-billed forever. Gemini being down just leaves postings `new` for the next check.
    - **Check board names before adding**: the Greenhouse board `wise` and the Ashby board `relay` belong to other companies. The add flow previews the board's jobs for this reason.

## Common Tasks

### Modifying Match Algorithm

Matching is Gemini-only. With the rubric on (decision #19), edit `src/matching/rubric.py` (points, gates, grades) or `src/matching/rubric_prompt.py` (anchors; bump `RUBRIC_PROMPT_VERSION`), then measure with `scripts/eval_rubric.py` against the user's ratings before shipping. Otherwise:
- Matching prompts: `src/matching/gemini_matcher.py` → `AI_MATCH_PROMPT`
- Data structures: `src/matching/requirements.py` → `GeminiMatchResult`, `StructuredRequirements`
- Orchestration / failure handling: `src/matching/engine.py` → `match_job()`, `match_jobs()`, `GeminiUnavailableError`
- Requirements extraction: `src/integrations/gemini_client.py` → `GeminiRequirementsExtractor`
- Resume bullet scoring (for `/analysis`): `src/integrations/gemini_client.py` → `GeminiBulletRewriter.score_bullets()`, consumed by `src/targeting/role_analyzer.py`

### Skill Relationships

Related skills get 0.7× partial credit during matching; edit `data/skill_relationships.json`.

### Adding New Configuration Options

1. Add to `config.yaml.example` with comments
2. Access via `self.config.get("section.key", default_value)` using `src/config.py`
3. For cloud-deployable secrets, add an entry to `ENV_OVERRIDES` in `src/config.py`
4. Set the env var on Railway: `railway variable set KEY=value --service launchpad`

## Files to Update Together

When modifying features, these files often need synchronized updates:

| Change | Files to Update |
|--------|-----------------|
| Telegram alert format | `webapp_scheduler.py` (`format_top_match`), `weekly_digest.py`, `telegram_sender.py` |
| New config option | `config.yaml.example`, `config.py` (+ `ENV_OVERRIDES`), relevant docs |
| Deployment config | `Dockerfile`, `.railway/railway.ts`, `.dockerignore`, `docs/RAILWAY_DEPLOYMENT.md` |
| AI matching algorithm | `gemini_matcher.py`, `requirements.py`, `engine.py`, `ARCHITECTURE.md` |
| Matching rubric | `rubric.py`, `rubric_prompt.py` (+ `RUBRIC_PROMPT_VERSION`), `data/match_preferences.json`, `tests/test_rubric.py`, re-run `scripts/eval_rubric.py` |
| AI match insights UI | `api.ts` (types), `JobMatches.tsx`, `Dashboard.tsx` |
| Database schema | `models.py`, `crud.py`, may need migration |
| Job enrichment pipeline | `enrichment.py`, `brightdata_provider.py` |
| Target companies watch | `src/targets/` (boards, filters, detect), `backend/services/target_watch.py`, `backend/routers/targets.py`, `register_target_jobs` in `webapp_scheduler.py`, `frontend/src/pages/TargetCompanies.tsx`, `tasks/tasks-target-companies.md` |
| Web app auth | `backend/auth.py`, `backend/routers/auth.py`, `backend/main.py` (`require_auth`), `frontend/src/components/AuthGate.tsx`, `frontend/src/services/auth.ts`, `.claude/skills/health-check/SKILL.md` |

## Deployment

- **Local**: `uvicorn backend.main:app --reload` (SQLite, frontend via Vite dev server)
- **Railway** (production): `https://YOUR_APP.up.railway.app`
  - Project: `rail-linkedin-project`, Service: `launchpad`
  - Database: Railway PostgreSQL (auto-referenced via `DATABASE_URL`)
  - All secrets as env vars (see `ENV_OVERRIDES` in `src/config.py`)
  - Deploy: `railway up --service launchpad` or push to `main` branch
  - Logs: `railway logs --service launchpad`
  - Guides: `docs/RAILWAY_DEPLOYMENT.md`, `ideas/railway_deployment.md`

### Database Backups
- The Hobby plan has no Railway backups (schedules and manual backups are Pro only), so the backup is a local `pg_dump`: `scripts/backup_db.sh` (SSH tunnel, `postgresql@17` client, row counts checked) writes to `~/Backups/launchpad/`. Run it outside the weekday run times.
- **Monthly reminder:** at the start of a session, check the newest file in `~/Backups/launchpad/`. If it is older than 30 days (or missing), remind the user to run `scripts/backup_db.sh` before anything else. Also run it before risky production DB work (migrations, bulk rematches, deletes).

### Service Config (Infrastructure as Code)
- `.railway/railway.ts` declares the `launchpad` service (Dockerfile build, `/api/health` healthcheck, 120 s timeout). It replaced `railway.json` on 2026-12-25 (Config as Code stops being read on 2027-01-01). Postgres isn't in it.
- Changes don't apply on push: edit the file, then `railway config plan` and `railway config apply`. The SDK is the root `package.json` devDependency `railway` (`npm install` first).
- Variables are unmanaged (`variables: { managed: false }`): secrets stay on Railway, never in the file.
- IaC has no restart-policy field, so the service uses Railway's default (on failure, 10 retries; `railway.json` had 3).
- `.railway/.cac-migration.json` is the local undo snapshot for the cutover (`railway config migrate undo`), not committed.

### Dockerfile Notes
- Single Gunicorn worker to stay within Railway memory limits
- `PRODUCTION=true` env var enables serving React build from `/frontend/dist/`

## Known Limitations

1. Resume parsing only supports plain text (.txt) and markdown (.md)
2. Bright Data API has rate limits and costs per call
