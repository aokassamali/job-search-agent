# Design

The project's long-term outcome is interview loops started per month. Its first useful release is a scheduled, ranked shortlist of up to three credible openings across analytics, data science, ML, business operations, strategy, and finance.

## Runtime

The target is a personal WSL2 Ubuntu installation on a GPU-equipped Windows PC. One Python process schedules a nightly fetch and triage at 02:00 Pacific and a Discord delivery at 07:00 Pacific. SQLite stores postings and run state. Private files hold the owner's profile and rubrics. The local model runs behind an OpenAI-compatible server.

The nightly search starts with the main inventory and locally cached FreeHire and Headcount descriptions. If fewer than three picks clear both cutoffs, it alternates bounded FreeHire and Headcount pages, screening and scoring each before the next request. Remaining vacancies trigger a rotating group of named employer boards, numbered pages of US-remote jobs from Himalayas, and title and location queries on HiringCafe. The public Greenhouse and Ashby endpoints each take a single employer’s board identifier. The agent selects up to eight employers for the night in one SQLite transaction, starting with the least recently scheduled. Retries reuse the saved selection. A Himalayas search refreshes its first page and resumes older pages from the last successful checkpoint. SQLite commits the full descriptions, stable IDs, per-query membership and page progress together. HiringCafe’s public MCP returns a bounded list of IDs per query and provides full descriptions one at a time. Its queue prioritizes the newest hits. HiringCafe and Himalayas share their daily HTTP budgets with manual fetches. FreeHire and Headcount each have a durable nightly request budget. Manual and scheduled Headcount reads share the same monthly record ledger. A missing posting date falls back to when the agent first saw the opening. [Greenhouse Job Board API](https://docs.greenhouse.io/job-board.html) · [Ashby Job Postings API](https://developers.ashbyhq.com/docs/public-job-posting-api) · [Himalayas public API](https://himalayas.app/api) · [HiringCafe connector documentation](https://hiringcafe.com/documentation/hiringcafe-claude-connector)

Every downloaded posting passes through one local screen combining title or duties, posting age, work location, explicit required experience and pay. Cached scores and pending selections face the same checks. HiringCafe rotates through US remote, a nationwide hybrid/onsite search and individual metro areas within its request budget. The agent records ATS effort separately. A local model assesses work alignment from the job duties and goals. It compares core qualifications with specific resume facts and checks the proposed strongest matches against the exact evidence before deriving resume fit. Preferred qualifications inform the role's scope. Material gaps in core qualifications cap the resume fit score.

The daily shortlist takes up to three of the most recently posted eligible openings meeting work alignment 6/10 and resume fit 8/10. The agent checks cached passes in posting-date order alongside new jobs and stops local inference when all slots have qualifying matches. Equal dates among scored postings favor stronger combined score and resume evidence, lower application effort, and target companies. An explicit minimum above five years excludes the job before scoring and delivery. A preferred or unstated minimum keeps the job eligible for resume review. HiringCafe discovery combines experience-filtered queries with rotating broader queries for employers whose experience metadata is missing. Unshown scores can qualify for 14 days from scoring while the posting is fresh. Saved picks survive a restart and hold their rank for the configured local day and scoring revision. A new revision reopens eligible picks from today that have no feedback and preserves prior scores and Discord message links.

The default location policy accepts US remote and the metros in `location.markets`. The offline lookup maps places, counties and townships to metro areas. It includes the nine Bay Area counties, New Jersey suburbs on the Philadelphia side, and the Raleigh–Durham region. An explicit office location in a description can resolve a state-only listing. The legacy ZIP 94539 radius applies to custom configurations without a market list. To regenerate the lookup, pass the following three downloads and an output path to `python ops/build-market-places.py`. [2023 metro delineations](https://www2.census.gov/programs-surveys/metro-micro/geographies/reference-files/2023/delineation-files/list1_2023.xlsx) · [2020 places by county](https://www2.census.gov/geo/docs/reference/codes2020/national_place_by_county2020.txt) · [2020 county subdivisions](https://www2.census.gov/geo/docs/reference/codes2020/national_cousub2020.txt)

The pay screen uses published USD base pay from the source or posting text. A maximum below the configured floor excludes the opening when it covers every eligible location. A range that reaches the floor qualifies. An undisclosed salary or an open-ended minimum below the floor stays eligible with an explicit label. Selection and Discord show the pay decision with each pick. The source queries omit a salary minimum to retain openings with missing pay metadata.

Discord delivers the picks and accepts Applied, Skip, or Later from the owner. A separate status channel reports source and triage health. Applications, free-text application answers, and outbound recruiter communication remain manual.

After local triage, two or three open finalists receive one comparative review through the signed-in Codex CLI. Claude Code can be configured as the primary or secondary reviewer. Codex uses a fixed vocabulary of locally matched duties and qualifications alongside the scores. Claude's restricted worker can also read the full public posting. The full résumé stays with local triage. An exact permutation of the finalists can change their new ranks. A provider failure uses the configured secondary reviewer or the local ordering. SQLite reserves the shared daily allowance before dispatch. Selection rechecks the current eligible pool after inference and records the outcome with the final ranks.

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
