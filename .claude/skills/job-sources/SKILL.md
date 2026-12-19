---
name: job-sources
description: Measurements and rules for job sources. Use before adding, reviving or evaluating a job source (Greenhouse, Ashby, Lever, Workday, tolara-atlas, any ATS board reader) or re-running the net-new comparison against Bright Data.
---

# Job sources

Bright Data (LinkedIn) is the only source for scheduled searches. The target companies watch (CLAUDE.md #20, 2026-12-18) reads ATS boards too, but only for companies the user picked, so it isn't a general second source and the measurements below still apply to one. History, moved from CLAUDE.md decision #16:

**Greenhouse provider was removed**: A Greenhouse job-board provider was built and measured on 2026-09-19 (59% overlap with Bright Data, 2 net-new Canadian PM roles/week against a go threshold of 10), shelved, then deleted on 2026-12-16. Bright Data is the only job source. If a second source is ever needed, the provider, company-name canonicalizer and yield spike are recoverable from git history (last present at `60cf891`) — re-measure before reviving.
- **Re-measured 2026-12-16, broader than Greenhouse**: tolara-atlas (github.com/GabeTHEGeek/tolara-atlas, reads ~1,600 US-focused companies' Greenhouse/Ashby/Lever/Workday/etc. boards daily) was compared against the full production `job_postings` history over 28 days: **5.5 net-new senior+ Canadian PM roles/week** (9.8/week at all levels), still under the threshold of 10. 18 of the 22 senior+ misses were at companies Bright Data already covers, so the gap is mostly how many results each run fetches, not which companies are covered.
- **Compare against `job_postings`, never match results**: a first estimate against matches alone gave ~13.5/week, inflated because many fetched postings never reach matching.
- **Follow-up experiment**: every scheduled run was hitting its `max_results` cap (28–30 of 30), so SPM - Canada Only and PPM - Remote were raised 30 → 100 the same day. Re-run the comparison around 2026-12-30 (script and steps are local-only in `tasks/netnew/`); if the known-company misses don't shrink, LinkedIn doesn't list those roles and a job-board reader is the only way to get them.
- tolara-atlas has **no license**: borrow ideas and its public ATS endpoints, never its code.

