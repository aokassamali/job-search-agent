# Design

The project's long-term outcome is interview loops started per month. Its first useful release is a scheduled shortlist with one slot each for data analyst, data scientist, and ML engineer. A slot stays empty when no role reaches the score threshold.

## Runtime

The target is a personal WSL2 Ubuntu installation on a GPU-equipped Windows PC. One Python process schedules a nightly fetch and triage at 02:00 Pacific and a Discord delivery at 07:00 Pacific. SQLite stores postings and run state. Private files hold the owner's profile and rubrics. The local model runs behind an OpenAI-compatible server.

Company career boards are the first sources. Fetch adapters use the public Greenhouse, Lever, and Ashby APIs and normalize postings into a shared record. The hiring.cafe connector is a later v0 source. Each adapter can fail independently. Missing posted dates are allowed in storage because a feed may supply only an update time or no date.

The code filters clear misses and records ATS effort. When a title misses the configured searches, duties with concrete track signals can qualify the posting for review. A local model scores the duties against resume facts, goals, and the track rubric. It returns the track, work mode, fit, and supporting evidence. The pipeline validates role quotes and resume IDs and caps scores for transferable experience or clear qualification gaps.

The daily shortlist saves at most one role per track at fit 4 or higher and breaks ties by application effort, freshness, and target-company status. Unshown scores stay eligible for 14 days. Saved picks survive a restart and hold their slot for the configured local day.

The location screen uses straight-line distance from the Census ZIP Code Tabulation Area 94539 reference point. California place coordinates come from the 2025 Gazetteer Files. San Francisco uses City Hall as a mainland reference point. [Census Gazetteer Files](https://www.census.gov/geographies/reference-files/time-series/geo/gazetteer-files.2025.html) · [San Francisco City Hall coordinates](https://en.wikipedia.org/wiki/San_Francisco_City_Hall)

Discord delivers the picks and accepts Applied, Skip, or Later from the owner. A separate status channel reports source and triage health. Applications, free-text application answers, and outbound recruiter communication remain manual.

The bot keeps a Gateway connection open for button interactions. It stores the Discord message ID on each pick and checks recent bot-authored messages when recovering an interrupted delivery. Feedback requires the configured owner and channel and is recorded against the saved message ID.

## Milestones

| Milestone | Scope | Checkpoint |
| --- | --- | --- |
| 0 | Package, config, SQLite, synthetic data, tests | `pytest` passes and `jobagent --help` lists commands |
| 1 | Greenhouse, Lever, and Ashby fetchers, normalization, deduplication | Five sample boards populate `jobs` and a repeat fetch adds zero rows |
| 2 | Fast-path filters and ATS effort | Fixtures cover each drop rule |
| 3 | Local-model triage, structured output, evidence checks | Twenty fixtures produce valid output and a fabricated quote is rejected |
| 4 | Daily selection | One pick per track, no repeats, and empty slots below the threshold |
| 5 | Discord delivery and feedback | Skip with a reason persists one feedback event |
| 6 | Scheduler, catch-up, health, and service setup | A missed run executes and an interrupted run resumes without duplicate picks |
| 7 | hiring.cafe MCP source | Track searches store the same normalized records as career boards |
| 8 | Strong-model providers and shortlist ranking | Ranked output and a tested fallback on provider failure |
| 9 | Persistent queue, Router, and Mission | An owner message creates a task and receives a response |
| 10 | Graded memory and weekly consolidation | Repeated feedback yields a proposed rule requiring confirmation |
| 11 | Evaluation | A shared report compares keyword, local, and strong-model ranking |

After v0 is deployed, collect a week of owner feedback before adding conversational control or learning. Later versions add read-only outcome tracking, fact-grounded resume preparation, owner-reviewed form filling, and separate outreach and contract-work missions.
