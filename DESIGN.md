# Design

The project's long-term outcome is interview loops started per month. Its first useful release is a scheduled, ranked shortlist of up to three credible openings across analytics, data science, ML, business operations, strategy, and finance.

## Runtime

The target is a personal WSL2 Ubuntu installation on a GPU-equipped Windows PC. One Python process schedules a nightly fetch and triage at 02:00 Pacific and a Discord delivery at 07:00 Pacific. SQLite stores postings and run state. Private files hold the owner's profile and rubrics. The local model runs behind an OpenAI-compatible server.

The nightly search takes complete snapshots of configured employer boards, reads numbered pages of US-remote jobs from Himalayas, and rotates title and location queries on HiringCafe. A Himalayas search refreshes its first page and resumes older pages from the last successful checkpoint. SQLite commits the full descriptions, stable IDs, per-query membership and page progress together. HiringCafe's public MCP returns a bounded list of IDs per query and provides full descriptions one at a time. Its queue prioritizes the newest hits. Each aggregator enforces its own daily HTTP budget across scheduler and manual runs. A missing posting date falls back to when the agent first saw the opening. [Himalayas public API](https://himalayas.app/api) · [HiringCafe connector documentation](https://hiringcafe.com/documentation/hiringcafe-claude-connector)

The code filters clear misses and records ATS effort. Titles and duties both guide discovery. A local model assesses work alignment from the job duties and goals. It compares core qualifications with specific resume facts and checks the proposed strongest matches against the exact evidence before deriving resume fit. Preferred qualifications inform the role's scope. Material gaps in core qualifications cap the resume fit score.

The daily shortlist takes up to three of the most recently posted eligible openings meeting work alignment 6/10 and resume fit 8/10. The agent checks cached passes in posting-date order alongside new jobs and stops local inference when all slots have qualifying matches. Equal dates among scored postings favor stronger combined score and resume evidence, lower application effort, and target companies. An explicit minimum above five years excludes the job before scoring and delivery. A preferred or unstated minimum keeps the job eligible for resume review. HiringCafe discovery combines experience-filtered queries with rotating broader queries for employers whose experience metadata is missing. Unshown scores can qualify for 14 days from scoring while the posting is fresh. Saved picks survive a restart and hold their rank for the configured local day and scoring revision. A new revision reopens eligible picks from today that have no feedback and preserves prior scores and Discord message links.

The location screen uses straight-line distance from the Census ZIP Code Tabulation Area 94539 reference point. California place coordinates come from the 2025 Gazetteer Files. San Francisco uses City Hall as a mainland reference point. [Census Gazetteer Files](https://www.census.gov/geographies/reference-files/time-series/geo/gazetteer-files.2025.html) · [San Francisco City Hall coordinates](https://en.wikipedia.org/wiki/San_Francisco_City_Hall)

Discord delivers the picks and accepts Applied, Skip, or Later from the owner. A separate status channel reports source and triage health. Applications, free-text application answers, and outbound recruiter communication remain manual.

The bot keeps a Gateway connection open for button interactions. It stores the Discord message ID on each pick and checks recent bot-authored messages when recovering an interrupted delivery. Feedback requires the configured owner and channel and is recorded against the saved message ID.

APScheduler checks the latest due local night once per minute and on startup. SQLite checkpoints fetch, triage, selection, delivery, and health. The process recovers saved, undelivered picks under their original dates. After multiple nights away it searches the latest due night once. A systemd user service and a Windows logon task keep the agent available while the owner is signed in. The [WSL scheduling guide](docs/scheduling.md) describes installation and recovery.

## Milestones

| Milestone | Scope | Checkpoint |
| --- | --- | --- |
| 0 | Package, config, SQLite, synthetic data, tests | `pytest` passes and `jobagent --help` lists commands |
| 1 | Greenhouse, Lever, and Ashby fetchers, normalization, deduplication | Five sample boards populate `jobs` and a repeat fetch adds zero rows |
| 2 | Fast-path filters and ATS effort | Fixtures cover each drop rule |
| 3 | Local-model triage, structured output, evidence checks | Twenty fixtures produce valid output and a fabricated quote is rejected |
| 4 | Daily selection | Up to three ranked picks, stable daily ranks, and no repeat postings |
| 5 | Discord delivery and feedback | Skip with a reason persists one feedback event |
| 6 | Scheduler, catch-up, health, and service setup | A missed run executes and an interrupted run resumes without duplicate picks |
| 7 | hiring.cafe MCP source | Track searches store the same normalized records as career boards |
| 8 | Strong-model providers and shortlist ranking | Ranked output and a tested fallback on provider failure |
| 9 | Persistent queue, Router, and Mission | An owner message creates a task and receives a response |
| 10 | Graded memory and weekly consolidation | Repeated feedback yields a proposed rule requiring confirmation |
| 11 | Evaluation | A shared report compares keyword, local, and strong-model ranking |

After v0 is deployed, collect a week of owner feedback before adding conversational control or learning. Later versions add read-only outcome tracking, fact-grounded resume preparation, owner-reviewed form filling, and separate outreach and contract-work missions.
