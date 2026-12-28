# Progress

## Milestone 0

- Created the Python package, command-line entry point, configuration, and synthetic sample profile.
- Added versioned SQLite initialization and read-only row counts. Database constraints protect job identity, daily pick slots, and feedback interaction IDs.
- Added fixture tests for initialization, CLI behavior, and data integrity.
- Verified on Python 3.12 with locked dependencies. All 16 tests passed and the installed `jobagent --help` listed the planned commands.
- The next checkpoint is career-board ingestion. It will verify that five sample boards populate the database and that a repeat fetch adds zero rows.

## Milestone 1

- Added the Greenhouse, Lever, and Ashby adapters, a shared posting format, and a `fetch` command. The adapters use public JSON endpoints and space requests to the same host.
- Reused the SQLite identity constraints to skip matching URLs or normalized company, title, and locations. Each board commits independently.
- Verified with 22 passing tests. Fixture coverage includes all three adapters, a repeated five-board fetch, malformed feeds, multiple locations, and Lever pagination.
- On December 9, 2026, the starter boards returned 889 listings and yielded 886 unique rows. A second live fetch added zero rows. All five boards succeeded and every stored row had a description.
- The next checkpoint adds fast-path eligibility filters and ATS effort labels.

## Milestone 2

- Added a read-only `jobagent filter` command. It checks triage history, posting age, configured title queries and deny lists, and location. It labels application effort from the URL and uses the source ATS when an employer uses a custom link.
- Verified with 80 passing tests. Fixtures exercise the rejection rules, overlapping tracks, ambiguous locations, and high effort on Workday.
- The final live run screened 883 unique postings from the five starter boards. Two Anthropic listings and one Wealthfront listing passed, all in MLE. The age cutoff rejected 765 and the title queries rejected 115.
- A repeat fetch into a milestone 1 database filled 755 missing publication dates and added zero rows. Job IDs and discovery times were preserved. All 882 listings shared by the two databases received the same eligibility decisions, and repeated filter runs left both databases unchanged.
- The next checkpoint is local-model triage. Run `jobagent filter --json` to review location assumptions or inspect why a posting was excluded.

## Milestone 3

- Set the default age window to 21 days. Eligibility now requires US remote or a listed place within 50 straight-line miles of the search center.
- Added local structured triage using up to ten resume facts and the matching track rubrics. Stored scores carry literal posting evidence. The model is constrained to supplied quotes and resume IDs, and an invalid response is retried once.
- The test suite passed all 97 cases, including 20 fixture responses and a fabricated quote that was rejected before saving a score.
- The five live feeds returned 883 unique listings. Five reached triage and all five produced valid scores on the first attempt using a local Qwen2.5 3B model and the private resume profile. Two MLE listings scored 4. The other three were classified outside the allowed track.
- The same server produced 20 valid scores from 20 fictional postings on the first attempt. The live batch took 103 seconds and the fictional batch took 88 seconds with two CPU slots. A second triage run on either database queued zero jobs.
- The next checkpoint turns scored candidates into daily picks. The owner's WSL installation needs a running local model server and a private profile in `data/master_resume.yaml`.

## Milestone 4

- Added `jobagent select` to save at most one pick per track each Pacific day at fit 4 or higher. Equal scores favor lower application effort, fresher postings, and target companies. Unshown scores are eligible for 14 days after scoring.
- Added a description fallback to track eligibility. Triage scores the job's duties against resume facts, career goals, and the track rubric. It checks quotes against the role excerpt and cites known resume facts. A clear experience minimum above the profile's documented experience caps the fit at 3.
- Verified with 116 passing tests. Fixtures cover empty tracks, score retention, ordering, repeated and concurrent selection, false quotes, and a stated experience minimum.
- Replayed the December 9 snapshot of 883 unique postings across the five starter boards. Five title matches and one description match reached triage. The local Qwen2.5 3B model saved all six scores in 92 seconds with two CPU slots. Three MLE listings scored 4, two MLE listings scored 3, and one listing scored 2 in `other`.
- The replay saved one MLE pick and left the DA and DS slots empty. A second run returned the same picks. A next-day run excluded the prior pick.
- The next checkpoint is Discord delivery and feedback. A local installation can check slot output with `jobagent select --json` after triage.

## Milestone 5

- Added `jobagent post`. It sends saved picks and an empty-slot notice to the configured Discord channel and listens for Applied, Skip, and Later. Skip collects a reason and prompts for a note when Other is selected.
- Added owner and channel checks, message ID recovery for interrupted sends, and transactional feedback writes. A retried click leaves one row. Later can be followed by a final Applied or Skip action.
- Verified with 127 passing tests and the wheel build. Tests simulate Discord login and API responses, exercise the installed client's serialization, and check the button flows and repeat delivery. Live setup can be checked with the owner's server using the [setup guide](discord.md).
- Reproduced the local model connection error with a disposable database, then started Qwen2.5 3B in llama.cpp and scored one fixture successfully. Selection ran after the server was stopped.
- The next checkpoint schedules delivery, adds startup catch-up and health reporting, and manages the local model around triage.

### Qwen3.5 compatibility fix

- Reproduced the empty response on Qwen3.5 4B Q6_K with llama.cpp build 13132. The previous request spent its 384-token budget on reasoning and returned an empty answer. Requesting reasoning effort `none` let the same posting produce a valid structured score.
- Added a diagnostic for a server that returns reasoning without an answer. All 128 tests passed, and the earlier Qwen2.5 3B setup still scored a fixture successfully.
- Replayed the six eligible postings from the five-board snapshot with Qwen3.5 4B. All six scores saved, and the highest score was 3/5, leaving all daily slots empty.

### Complete resume and posting evidence

- Triage sends every resume entry and the complete stored posting to the local scorer. Resume IDs and verified posting quotes ground the explanation.
- Added `triage --rescore` to refresh eligible, unshown scores. Valid responses update the score, and the save checks for picks or feedback before replacing it. The tests cover complete prompt inputs, a context limit error, and a pick saved during inference. All 132 tests passed.
- Replayed the six scores with Qwen3.5 4B, the full professional resume, and two 8,192-token slots. All six scores refreshed. The largest completed request used 3,964 tokens with zero context truncation. The model flagged a qualification gap for each of the six, leaving the daily slots empty at the 4/5 selection threshold.

### Ranked shortlist and broader discovery

- Added independent work alignment and resume fit scores. The daily shortlist saves up to three picks across all tracks with default floors of 3 and 4 respectively. The average orders the list and equal averages favor stronger resume fit.
- Schema 2 migrates old scores and dated picks and carries forward job IDs, Discord message IDs, and feedback. Eligible unshown jobs with a legacy score enter triage using the new rubric.
- Expanded discovery to finance, strategy, and business operations. The 30-day intake and the Chime, Affirm, and Faire feeds produced a live snapshot of 1,276 unique listings and 16 eligible candidates across five employers. Nine candidates matched business and finance discovery. A repeat fetch added one new listing and skipped all previously seen rows.
- The tests cover both score floors, several picks from one track, resuming Discord delivery, and migration of historical scores and feedback. All 141 tests passed. Qwen3.5 4B saved both scores on four live business and finance postings. Each scored below the resume fit floor. A fictional associate-level role matched to the profile scored 5/5 for work alignment and 4/5 for resume fit and reached the ranked shortlist.

### Qualification evidence and fit calibration

- Replayed the committed scorer on three public postings flagged during shortlist review. It reused unrelated resume facts and returned a strong fit score even while explicitly flagging an unmet degree requirement.
- Split work alignment from qualification assessment. Proposed strong fits now get separate evidence and scope checks against the exact resume entries. A required doctorate without a documented match caps fit at 2. Adjacent business work can clear the work alignment floor with a 3.
- Schema 3 keeps older scores as history and queues eligible, unshown roles for a fresh assessment before selection. Saved picks and feedback keep their links.
- The end-to-end replay with Qwen3.5 4B scored all five cases successfully. The three flagged postings fell below the resume fit floor. Two fictional controls with documented pricing and associate-level finance work both reached the shortlist.
- All 147 tests and the wheel build passed. The migration also passed on a copy of the baseline replay database. A larger review set should measure both inappropriate picks and credible matches that the scorer misses.

### Refresh saved picks after a scoring change

- Reproduced the stale shortlist with all three daily ranks occupied before upgrading. Under schema 3, triage queued zero jobs and selection returned the three legacy scores.
- Schema 4 records which scoring rules produced each pick. Normal triage reopens eligible picks from today that have no feedback. Selection can fill their ranks with qualifying jobs. Prior scores, past picks, Discord message IDs, and feedback carry through the upgrade.
- Replayed the three reported postings with Qwen3.5 4B Q6_K. All three received fresh scores, all fell below the resume fit floor, and a repeat triage queued zero. Two fictional controls, a pricing analyst and a strategic finance associate, then filled the first two ranks in the same database.
- All 151 tests and the wheel build passed. The tests cover upgrading with a full shortlist, retaining a qualifying job under a new track, and feedback arriving during scoring. Simulated Discord delivery updated retained cards, marked superseded cards, and kept their buttons linked to the original jobs.

### Ten-point scores and required experience

- Reproduced a senior operations recommendation using the previous scorer. It extracted the eight-year minimum and still returned fit 4/5 when the private profile omitted an experience bound.
- Work alignment now has ten duty-based anchors. Resume fit uses coverage of core qualifications and a comparison of the demonstrated scope. The default floors are 6/10 for work and 8/10 for fit. A mandatory experience shortfall limits fit independently. Preferred experience can inform the model's scope assessment.
- Schema 5 preserves five-point history and delivery links and reopens eligible scores for a fresh review. An underfilled shortlist reports the number of other recent, in-scope roles below each cutoff and below both. Existing five-point config cutoffs carry forward.
- All 185 tests and the wheel build passed. The tests exercise every fit grade, both score cutoffs, mandatory and preferred tenure, profiles without a years field, and a database with multiple scoring revisions at the same daily rank. Qwen3.5 4B Q6_K also selected both fictional controls, a pricing analyst and a strategic finance associate.
- In the eight-board snapshot, 16 of 1,276 postings passed intake. Twelve were from one employer. All 16 got fresh Qwen assessments. Fourteen cleared work alignment and missed resume fit, and two were outside the selected tracks. The shortlist was empty and repeat triage queued zero. A CPU timeout required retrying part of the run in single-slot batches. Replaying the recorded model responses against the final grading code verified the result for all 16 postings and both controls.

### Milestone 6 — Scheduled runs, recovery, and health

- Added the 02:00 and 07:00 Pacific schedule, a one-shot catch-up command, per-stage SQLite checkpoints, and an optional Discord health channel. The Gateway stays available for feedback during scoring. Managed inference starts on demand and releases the child process after the batch.
- Tested missed nights, a saved shortlist across a multi-day outage, both daylight-saving transitions, partial source and model failures, optional health delivery, and retry of an unavailable Discord channel. In a test database, two process-kill scenarios recovered two jobs, two scores, two picks, two Discord messages, and one recorded feedback event. The kills occurred immediately after the first score write and after Discord accepted the first card before its message ID was saved.
- All 203 tests and the wheel build passed. Two full one-shot CLI calls with simulated boards and Discord produced one empty-day message. A real local test server exercised child startup, reuse, and cleanup. The Windows task validated against Microsoft's published schema, and systemd verified the unit with its launcher in a temporary directory.
- The remaining desktop check is a Windows sign-in followed by an overnight run on the owner's WSL2 installation with all terminals closed. Compare the service status, Discord delivery and feedback, and GPU release there. The hiring.cafe MCP discovery source is milestone 7.

### WSL installer executable lookup

- Reproduced installation stopping when an unpacked llama.cpp release existed outside the shell PATH. Installation now records the absolute executable from an explicit option, the configured environment, PATH, the user's bin directories, or a single checkout build. Multiple distinct checkout builds are listed for an explicit choice.
- All 207 tests and the wheel build passed. An installation test used the reported `llama-b13132/llama-server` layout with a fixture executable, then ran the generated launcher with an empty search path. Local GPU inference and overnight delivery still require the owner's WSL service to be running.

## Milestone 7 — HiringCafe discovery

- The scheduled and manual fetch commands now search HiringCafe for analytics, data science, ML, and business/finance roles. Four daily searches alternate between US remote and the configured search radius. Defaults allow five results per search and 32 total HTTP requests per local search day. Only public search arguments and job IDs go upstream. Full descriptions are scored locally.
- On December 10, 2026, eight company boards supplied 1,276 unique openings. HiringCafe added 20 full descriptions from 20 additional employers in 26 HTTP requests. A same-day repeat of the four searches added zero jobs and used zero additional MCP requests. A second combined fetch on the replay database recognized all 1,302 source results and added zero rows.
- Two postings on day 30 initially fell outside the intake window because their date-only values had been interpreted as midnight UTC. With source date precision preserved, 19 of the 20 HiringCafe roles passed the local screen on the same snapshot, bringing the total from 16 to 35. Ten qualified by proximity and nine by US remote. One role missed the title and duties screen. These figures measure intake. The owner's resume and Discord were not used for the live check.
- All 227 tests and the wheel build passed. Coverage includes both source orders for overlapping jobs, five-to-six schema migration with scores and Discord history, capped concurrent requests, rate limits across restarts, a posting removed between search and detail retrieval, incomplete descriptions, and retry of an interrupted track without a false empty digest.
- On the owner's active WSL service, pull and restart to pick up the connector. The next scheduled run exercises private resume scoring and delivers the usual digest. Milestone 8 is a stronger-model ranking pass with fallback.

### Separate title searches and newest-first review

- Expanded the title rules for BI, business intelligence, and corporate development. All eight requested role families pass local title screening. Each title alternative runs separately in both geographies. Compound software engineering searches keep their ML qualifiers.
- The December 10 live sweep completed all 138 searches across 69 phrases. Its 2,855 returned results contained 2,132 distinct HiringCafe IDs. The agent checked 40 full descriptions, stored 39 new jobs and matched one existing job. Nineteen of the 39 passed local intake. A repeat added zero jobs and made zero additional MCP requests. The other 2,073 unread IDs remained in SQLite. For strategy and operations, the spelled-out phrase returned 25 results in each geography while the ampersand version returned zero.
- Triage now reviews in posting-date order and can use an unshown qualifying score without calling the model again. It stops when all three slots have a qualifying match. A two-day fixture exercised a missing posting date, separate failures on each score floor, carryover, and zero repeated inference. In a replay of the live snapshot with deterministic model responses, five of 52 eligible jobs needed review to fill three slots. Two scheduler ticks produced one simulated delivery. The owner's resume and Discord channel were outside the test.
- All 243 tests passed. Coverage includes recovery of unread IDs from schema 6, same-day request budgets across restarts, cooldowns, concurrent review, and a partially filled day. Version 0.0.9 includes the expanded discovery queue and daily review rule.

### Five-year experience limit

- Version 0.0.10 checks the employer's mandatory minimum before local scoring and when selecting cached scores or delivering a pending pick. Five-year minimums pass. Preferred experience, unstated minimums and lower-experience alternatives remain eligible. The default schedule requests 138 searches with the five-year filter and rotates 46 broader searches each night. All scopes receive a broader query over three consecutive search days.
- A December 10 live check of US-remote Business Analyst jobs returned 25 of 1,196 matches on the broad query and 25 of 1,050 on the filtered query. Twenty-one IDs appeared in both. Together they exposed 29 distinct jobs. The public connector has no next-page parameter.
- Replaying local intake on the public December 10 snapshot removed 11 of the previous 52 eligible jobs before scoring, including the Faire Fulfillment Senior Lead requiring eight years. The remaining 41 included the Mayo Clinic Business Analyst and Snowflake Internal Audit Data Analyst. These counts describe the public snapshot.
- All 264 tests passed and the wheel built. Tests cover rotating query coverage and request budgets, duplicate IDs across filtered and broad queries, reuse of earlier cached searches, required versus preferred tenure, missing minima, degree-dependent alternatives, and replacement of undelivered picks while keeping existing Discord receipts.

### Pageable discovery and review progress

- Version 0.0.11 adds a US-remote Himalayas source. The default checks Data Analyst and one rotating phrase with four total HTTP requests per local day. The agent refreshes the first page and saves where it stopped reading older pages. Within each search, a returned empty page ends a pass. Durable ID and score records survive page shifts, retries and restarts.
- Three public Data Analyst pages captured on December 10 returned 60 distinct listings against an estimated 2,609 keyword matches. Replaying the first two pages inserted 40 postings. Repeating the same logical day downloaded zero pages and inserted zero jobs. In a simulated next night, the same head page produced 20 repeats and page three produced 20 new IDs. Seven of the 60 passed the local prefilter. This check used public descriptions and no private resume or Discord connection.
- A separate fixed 1,000-listing fixture reached all 1,000 IDs and the terminal empty page over 50 simulated nights while making two requests per night. Live search pages and result totals change over time. An empty page records the end encountered on that pass.
- HiringCafe now rotates at most eight queries per night and admits up to ten full descriptions within a 20-request daily HTTP limit including setup and retries. The upgrade recovers first-seen IDs from existing SQLite search history. `jobagent coverage` distinguishes newly discovered IDs, overlapping hits, pending descriptions, eligible unscored jobs, current scores and Discord deliveries.
- All 274 tests passed and the wheel built. On a copy of the prior public test database, the schema upgrade preserved all 1,335 full postings and all 2,073 queued IDs. It recovered 2,133 distinct HiringCafe IDs from search and job history.

### Shared metro and base-pay filters

- Version 0.0.12 applies the same title or duties, 30-day recency, metro or US-remote location, required experience and $80,000 annual base-pay policy to newly downloaded jobs, cached candidates and pending picks. A crossing salary range and an undisclosed salary each get a distinct label in the CLI and Discord. Existing job IDs, scores and posted message receipts survive the schema update.
- The metro lookup includes suburbs, the NYC and central NJ corridors, the NJ side of Philadelphia, and Denver, Boulder, Colorado Springs and Fort Collins. HiringCafe rotates US-remote, nationwide office and metro-centered queries within the existing daily budget. `jobagent sources` prints the active board list and aggregators from the local configuration.
- On December 10 the eight default career boards returned 1,279 listings and 1,273 distinct jobs. Twelve passed the combined intake filters, including ten at Anthropic, one at Affirm and one at Wealthfront. Eleven had disclosed base pay and one had undisclosed pay. Replaying 60 public Himalayas descriptions kept five of seven otherwise eligible jobs and excluded two for pay below the floor. These checks used a temporary public database. The owner's WSL service handles personal scoring and delivery.
- All 353 tests passed and the wheel built with the reproducible metro lookup. Tests cover metro suburbs and out-of-area names, required experience, location-specific pay bands in multi-office jobs, annualized hourly pay, undisclosed pay, schema migration, cached scores and pending Discord picks.

### Direct employer coverage audit

- The original December 10 sample contained 1,273 distinct jobs from eight employers. The first rule to exclude each opening accounted for 863 over 30 days old, 387 without a matching title or duties, three denied titles, three locations and five required-experience minima. Twelve reached résumé review. No salary exclusion occurred at this stage.
- Version 0.0.13 recognizes additional analytics and applied ML titles and quantitative duties. Ashby’s structured office addresses now disambiguate labels such as New York. A Greenhouse national base-pay range that mentions individual states applies nationally, and time-off terms for hourly employees no longer determine the period for an annual salary band.
- Replaying the original jobs with the corrected screen passed 16. The four recovered openings were at Chime, Faire, Modal and Affirm. The eight additional employers were Airbnb, Coinbase, DoorDash, Mercury, Oscar Health, Plaid, Ramp and Snowflake. All eight responded on their verified boards. Their 1,778 distinct listings contributed another 16 eligible openings. Across both samples, 32 jobs at 11 employers passed intake. These counts precede personal scoring.
- The default schedules eight of the 16 employers per night. Schema 10 recovers company board history from earlier scheduler runs. Replaying the public snapshots on two simulated run dates four days apart covered all 16 employers and 3,051 jobs. Replaying each group on the same date added zero duplicates.
- All 365 tests passed, including concurrent selection, recovery of the previous board list, omitted nights, manual and scheduled fetches and read-only source reporting. The wheel built. The public verification did not use the owner's résumé, WSL service or Discord.

### FreeHire and Headcount Labs source pilot

Version 0.0.14 adds an opt-in `jobagent source-pilot` command. On December 10, 2026 (Pacific), the live pilot submitted the same 17 batches of title alternatives across all four tracks. It requested one page per batch from each source after counting. FreeHire used its public agent search, newest first by first-recorded time. Headcount used its keyless public MCP, ordered by update time with full descriptions and posting fields. Its response-size limit fit one to four jobs per page. The public comparison consumed zero records from the owner's Headcount account.

The baseline contained 3,170 previously fetched public records from the 16 direct boards (3,051), Himalayas (60) and HiringCafe (59). Each candidate passed through the configured 30-day, metro or US-remote, pay, title or duties, and experience checks. This stage measures the supply of candidates for résumé scoring.

| Live sample | FreeHire | Headcount public MCP |
| --- | ---: | ---: |
| Rows returned across the batches | 170 | 43 |
| Distinct provider IDs | 146 | 42 |
| Eligible openings after exact ID/link deduplication | 39 | 24 |
| Exact eligible matches to baseline | 0 | 0 |
| Additional possible matches by employer and title | 2 | 0 |
| Eligible with no baseline match by either check | 37 | 24 |
| Descriptions present / at least 500 characters | 146 / 144 | 42 / 42 |
| Published in last 7 days / publication date available | 136 / 146 | 11 / 34 |
| Median age where publication date was available | 0.8 days | 10.3 days |
| Known application-link types | 146 FreeHire redirects | 23 recognized ATS, 19 other external links |

Across both samples there were 63 eligible openings by exact identity, zero cross-source exact matches and no further cross-source employer/title matches. Sixty-one had no identified counterpart in the baseline. One FreeHire candidate carried an explicit integration-sandbox employer name. Three Headcount employer/title combinations each had multiple eligible requisitions. Different employer names and reposts can conceal additional duplicates. The pages represent different sort orders and sizes. These figures describe that sample and do not estimate catalog sizes, employer verification rates or interview fit.

FreeHire's live search returned 2,421 US results for each of `title:"data analyst"` and `title:"analyst data"` with a 30-day publication filter. `title:"product analyst"` returned 459 and the title-scoped union returned 2,837. A made-up control term returned zero. A follow-up FreeHire pilot run with a ten-record budget resumed the saved offset and added ten previously unseen provider IDs in two requests. Employer career pages corroborated the sampled Leprino Foods Data Scientist I and Mount Sinai Data Analyst II postings. Link-type measurements come from the returned URLs.

Automated tests cover both provider contracts, two search languages, independent source failures, quota uncertainty, concurrent processes, monthly rollover, timestamp windows, stale cursor recovery, overlapping pages, FreeHire's offset ceiling, sparse fields, eligibility, link identity, and read-only baseline comparison. The full suite passed (386 tests) and the wheel built. The owner's authenticated REST run and the incremental yield on subsequent days remain to be measured before deciding whether to enable either source nightly.

[FreeHire API](https://freehire.me/docs/api) · [Headcount query language](https://headcountlabs.com/docs/query-language/) · [Headcount count endpoint](https://headcountlabs.com/docs/job-counts/) · [Headcount quotas](https://headcountlabs.com/docs/rate-limits/) · [Headcount public MCP](https://headcountlabs.com/docs/mcp-tools/)

### Local-first nightly discovery

Version 0.0.15 connects FreeHire and Headcount Labs to the nightly shortlist. The scheduler imports eligible saved source records, reuses current scores and reviews the remaining local queue newest first. Three qualified jobs end discovery for the night. With vacancies it alternates FreeHire and Headcount, starting with FreeHire. It applies the same local eligibility policy to each page and checks résumé fit before requesting another page. If slots still remain, the service uses its existing employer boards, HiringCafe and Himalayas. A scoring outage pauses discovery while it can still deliver a fully qualified cached shortlist.

The two supplemental sources each get up to eight HTTP requests per night by default, including counts, and reuse the existing source cache, page positions and provider cooldowns. The scheduler records each request before sending it. A restart preserves spent requests and recovers saved pages before spending more. The Headcount account-usage check, uncertain-read reservations and 90,000-record monthly ceiling apply to nightly and manual runs together. The free public FreeHire API needs no key. Headcount reads `HEADCOUNT_LABS_API_KEY` from the service's local environment.

Schema 11 adds stable provider IDs, URLs and ATS identifiers to the main inventory's duplicate checks. It indexes existing jobs during upgrade so previously scored or shown roles keep their IDs. Jobs with unusable identity, link, description or explicit test-posting markers stay in the source cache. Confirmed picks, scores, feedback and Discord delivery still use the main inventory.

- Replaying the public source cache against a copy of the earlier 3,051-job direct-board inventory added 61 postings on the first pass (38 FreeHire, 23 Headcount) and zero on the second.
- A live public FreeHire nightly page used two HTTP requests and returned ten rows. Six passed local eligibility, and a repeat import added zero.
- All 399 tests passed and the wheel built. End-to-end fixtures covered zero discovery calls with three local matches, stopping after a third match from either API, weak fits, rejected locations, expiry and test listings, credential isolation, fallback to the regular sources, monthly and nightly budgets, service restarts and recovery between download and import. Authenticated Headcount and local-model responses used fixtures. The owner's WSL deployment and first nightly digest still require the local service update.
- The next design milestone is 8, strong-model providers and shortlist ranking with a tested local fallback.

## Milestone 8 — Subscription shortlist ranking

Version 0.0.16 uses Codex first when two or three qualified jobs need new ranks. Qwen still scores full postings against the full local résumé. The existing newest-first search, fit and alignment thresholds, and retention of unshown jobs determine which candidates reach review. The reviewer may return only a permutation of those IDs. A rerun reuses saved ranks and Discord receipts.

Claude Code is an optional second provider. Timeouts, rate limits, missing CLIs, incompatible sign-ins and invalid orders fall back automatically. Codex sees scores, controlled duty and qualification terms, and other typed signals. Claude can also read the public job text with tools disabled. Neither adapter takes an API key. The shared default budget is two attempts per local calendar day with a hard configurable maximum of 40. Schema 12 records each reservation before dispatch and retains interrupted attempts. Feedback or changing eligibility during inference causes a fresh local selection. The nightly health report and manual selection identify the reviewer or the reason for fallback.

- All 433 tests passed, and the 0.0.16 wheel built. Synthetic scheduling tests delivered the reordered IDs and, after a simulated HTTP 429, the same eligible jobs in local order. They verified the health message and a repeat run with one total CLI attempt. Other fixtures covered secondary-provider success and failure, exhausted budgets, missing credentials, invalid or duplicate IDs, concurrent selection, feedback during a call, interrupted reviews, and the schema 11 upgrade.
- The Codex flags were checked against the installed CLI. Both authenticated response formats were exercised with test executables. The owner's WSL sign-in, live model judgment and first real Discord delivery are hand checks. Run `uv run --locked --env-file .env jobagent ranker-status` after updating, then check the health report after a night with at least two new finalists.
- Milestone 9 adds the persistent task queue, Router and Mission. Comparative ranking-quality evaluation remains scheduled for Milestone 11.


## First live digest review, December 11, 2026

Version 0.0.17 adds market-specific work thresholds and finalist availability checks. Richardson is in the configured Dallas–Fort Worth metro. It remains eligible at work ≥8 and fit ≥8. The dated posting window, salary policy, experience ceiling, three daily slots and provider allowances use the same configuration as 0.0.16. The age window in the shipped configuration is 30 days.

The three original public destinations were checked with the production verifier. FreeHire listed no closure date for KONNECTINGTREE and its link redirected to a Dice job returning HTTP 410. Oracle published requisition 352387 through its recruiting endpoint. Berry Appleman & Leiden's UKG record identified its specific application, published status and open flag. Its qualifications include three to seven years of related experience, forecasting models, SQL and Python, enterprise reporting and leadership of analytical initiatives.

The earlier extraction offered Oracle's section headings as qualifications. The previous scorer could also award 8 from three selected requirements. Scoring revision 3 strips labels, ranks substantive criteria across competencies, includes duties alongside formal qualifications and checks for omitted material work. Explicit technical scope and provenance inform the score. The detailed local audit includes each numbered criterion and cited IDs when new traces are available.

| Public description | Prior work / fit | Revised work / fit | Prior / revised model calls |
| --- | --- | --- | --- |
| Oracle senior MLE | 9 / 8 | 6 / 5 | 4 / 2 |
| KONNECTINGTREE applied AI | 9 / 8 | 9 / 6 | 4 / 2 |
| Berry Appleman & Leiden forecasting | 9 / 8 | 9 / 6 | 4 / 4 |

These are controlled scorer replays of the full public descriptions. The test double credited every selected criterion using one synthetic, topically related accomplishment per case. On Oracle the previous extractor selected three headings, and the revised extractor selected six substantive criteria. The original Discord cards independently reported 9/8, 9/8 and 8/8 respectively. The private full-résumé scores and Qwen wall time require the WSL replay. The local model still has at most four scoring stages before retries. Jobs with more requirements can use longer individual responses.

All 493 tests passed and the 0.0.17 source distribution and wheel built. The suite covers closed, deferred and active application links, morning replacement, current eligibility on cached jobs, persistent feedback and receipts, grouped source locations, earlier people-research/finetuning/finance false positives, positive forecasting matches and scope-limited projects. Verification used public read-only requests and synthetic databases. The optional replay command is in the README.

## WSL digest replay, December 11, 2026

Reproduced the reported connection failure with a fresh shell and a WSL service launcher containing both model paths. Version 0.0.18 reads the installer's paths for manual replay, honors overrides for either path, and shares the nightly triage lock while using the model. A saved digest can be inspected with the model offline.

All 498 tests passed and the source distribution and wheel built. An end-to-end CLI test used a temporary SQLite digest and a loopback server subprocess to verify startup, a scoring request, valid JSON output, process cleanup and lock release. The remaining on-device check is replaying the December 11 digest with the owner's Qwen GGUF in WSL.

## Nightly scoring recovery, December 13, 2026

Reproduced a local stage stuck on two qualification timeouts and an assessment that omitted both résumé evidence and a gap. The repeated partial stage blocked every later source. Version 0.0.19 gives local completions a 300-second read timeout, explains validation errors on one correction attempt, and defers individual timeouts, context overflows and exhausted validation attempts until the next scheduled night. SQLite checkpoints keep those jobs out of later pages and retries for that night. Server connection failures keep the existing retry interval.

All 503 tests passed. The wheel and source distribution built. A simulated morning update resumed partial checkpoints, reached both fallback sources, selected three other verified candidates and delivered once across a restart. Tests also covered retrying a deferred posting the following night, preserving model call counts after a process kill and disclosing incomplete scoring in empty digests. Real inference latency and Discord delivery require the updated WSL service.

## Second live review, December 13, 2026

Version 0.0.20 uses scoring revision 4. Informal qualification headings had left the mandatory sections empty on three public listings. The model then approved a partial list of duties. An absent profile tenure value also inherited the search ceiling. The new review checks common credentials and specialist durations across the full requirements before relying on the six model checks. It keeps degree paths separate, distinguishes operating responsibility from tool use, and ranks cited evidence by the method and task. Titles in operations research can route to DS even when the generic research scientist phrase matches MLE.

A controlled comparison used three full public descriptions, synthetic facts and an optimistic model double that accepted all citations. Work alignment was fixed. The comparison isolates changes to fit and extraction. It does not estimate local model accuracy.

| Description | Previous fit | Revised fit | Previous / revised calls |
| --- | --- | --- | --- |
| Platform data science with degree-dependent tenure | 8 | 6 | 4 / 2 |
| Customer operations strategy with transferable experience | 8 | 8 | 4 / 4 |
| Operations research with a graduate credential and specialist minimum | 8 | 3 | 4 / 1 |

The platform listing had an annual USD band in Greenhouse metadata and on adjacent lines of the description. Both parsers mistook explicit exclusions of variable pay for mixed compensation. Both paths now recover the same base range. Eligibility also retries annual text from cached empty bands while preserving hourly schedule uncertainty. Existing source budgets, schedule, market thresholds, and delivery remain in place.

All 542 tests passed. Regression coverage includes qualified controls, alternative degrees, preferred and equivalent credentials, overlapping roles, independent work, specialist tenure, stronger supporting evidence, and salary recovery. Keep reviewed examples private. Record work and fit separately from the application decision, rejection reason, system errors and preferences. An unattractive offer can still be a strong qualification match. Use the local read-only digest replay for an actual model comparison.

## Separate work and fit checks, December 13, 2026

Version 0.0.21 advances SQLite to schema 14 and scoring revision 5. The previous scorer already used separate prompts. It lost both results when either assessment failed, and it allowed a free-form scope explanation to add a claim to the displayed résumé passage.

Work and fit now have independent inputs and SQLite checkpoints. The work evaluator quotes a duty. The fit evaluator sees a fixed set of posting criteria, per-criterion BM25 suggestions and the full résumé. Retrieval changes presentation order only. The local scorer retains citations, scope verdicts and structured gaps. Finalists still need complete reviews and the existing eligibility and availability checks. The subscription reviewer can flag concentrated evidence from aggregate counts within its existing ranking call. The flag is advisory.

A read-only comparison runs the same local model with reasoning off and on in succession. It records latency, completion status and token counts where available. The summary omits candidate facts and job text. The detailed audit retains local assessment outputs and excludes hidden reasoning. An interrupted comparison keeps a completed baseline if the second server cannot start.

In a first trial with a synthetic profile, reasoning on put a positive confirmation about the required tools into the material-gap field. The old parser treated any text there as a shortfall. The revised schema accepts a limited set of categories or null. The regression test sends a positive sentence in that field and confirms that validation requests a correction before awarding fit.

### Local replay checks

Compared version 0.0.20 with the new scorer using three public postings and a nine-fact synthetic résumé. The same Qwen3.5 4B Q6_K ran on CPU through llama.cpp build 13132, with one 8,192-token slot. The synthetic profile had a quantitative bachelor's degree and four years of general professional experience. The table reports work alignment and résumé fit on ten-point scales. These examples test behavior and provide no estimate of overall accuracy.

| Posting type | Previous work / fit | Revised work / fit with reasoning off |
| --- | --- | --- |
| Platform data science | 8 / 6 | 8 / 6 |
| Customer experience operations | 6 / 6 | 6 / 6 |
| Operations research | 9 / 3 | 8 / 3 |

The operations profile documented relevant work without a duration in that discipline. Its score reflects that synthetic input. The research role still had a missing graduate degree and specialist tenure. These checks did not change which jobs qualified.

In the platform replay, reasoning initially changed fit from 6 to 4. After restricting the gap field, both modes returned 8 for work and 6 for fit, identified the tenure gap and surfaced the pricing experiment. Both completed normally. The direct run generated 279 tokens over two calls in 133 seconds. With reasoning, the model generated 850 tokens over two calls in 266 seconds. These are CPU inference times on the test machine. The scheduled default remains reasoning off. There is no evidence from this small check that a larger model is needed.

The new tests cover checkpoint reuse and invalidation, independent prompts, exact source text for citations, partial replay, recovery from output limits, advisory flags and migration from schema 13. All 568 tests passed in the development checkout and a clean export with locked dependencies. Package builds and Ruff's F checks passed. The synthetic database hash matched before and after replay.

The next check is a read-only replay against the owner's private profile in WSL. The earlier personal replay failed without a visible error in the filtered output. Its cause is unresolved. Hold off on learning a ranking function until there are independently labeled examples of both good and poor matches. Preserve pay and personal preference feedback separately from qualification labels.

## Offline review of near misses

Added `audit-misses` to sample work-aligned jobs one and two points below the fit cutoff, including nights without a shortlist. Review links and criteria locally with scores hidden, then inspect the same jobs with saved gap types, verification status and a separate count of résumé term matches. The comparison excludes private explanations and résumé quotes. It uses the current profile and cannot reconstruct overwritten scores.

All 573 tests passed with locked dependencies. The source distribution and wheel built successfully. Synthetic tests cover the two market thresholds, UTC date boundaries, later scores, blind sampling, omitted private fields, term boundaries and unchanged database bytes. The scoring revision, daily thresholds, source budgets and delivery are unchanged.

Next, compare independent qualification judgments with the saved checks, including single partial duties and multiple mandatory gaps. Validate any weighting on separate labeled examples before changing selection.

## Qualification extraction after the first near-miss review

Version 0.0.23 separates source credits, interview steps and employer screening from skills. It recognizes minimum and preferred headings in parentheses, distinguishes a doctoral or all-but-dissertation requirement from a generic graduate degree, and keeps equivalent experience and platform options in the evidence review. Defining a metric goes through evidence review without assuming system ownership. Explicit accountability still matters.

The command `show-job` reads complete stored descriptions by ID without calling any service. A criteria version on new assessments allows selective retries of affected legacy gaps. Shown, skipped and applied jobs remain protected. There is no database migration, global score reset, new model or change to the selection thresholds.

Controlled comparisons used synthetic postings and résumé facts. The test reviewer marked process and source text as gaps and accepted the substantive evidence. Work stayed at 8 in each case.

| Test case | Previous fit | Updated fit |
| --- | --- | --- |
| Source attribution, employer screening or interview as the only gap | 6 | 8 |
| Metric definition with applicable evidence | 7 | 8 |
| Explicit metrics ownership without evidence | 7 | 7 |
| Doctoral requirement under a parenthesized minimum heading, bachelor's profile | 6 | 3 |

All 589 tests passed with locked dependencies. The comparison checks the decision rules only. It cannot predict the private model's new scores. Check the next eligible replays in WSL and obtain independent fit labels before changing the scoring formula.

## Diagnosing empty daily shortlists

Version 0.0.24 adds source activity and scoring outcomes to empty daily Discord notices. Scheduled saves now count rechecks even when they replace an existing score. The counters and the score commit together. The delivery notice separately describes recent unshown jobs, including fit misses one point below the cutoff and jobs that passed both cutoffs but failed availability checks.

The read-only `audit-misses --date YYYY-MM-DD --summary` command reports the criteria versions still present for the scoring window, scores that cleared the market-specific work floor, the fit distribution, gap counts by job, source activity and deferrals. Later score replacements can change historical totals. The report uses current thresholds. It requires no private profile or external requests.

All 593 tests passed with locked dependencies. Tests cover process termination and recovery, replacement scores, retries across multiple discovery pages, secondary markets, distinct gap counts, restricted and closed links, and idempotent Discord delivery. The checks used temporary data and simulated providers. No scoring, budget, eligibility or scheduling policy changed. The December 15 diagnosis still requires the local WSL records.

## Hybrid résumé fit and targeted second reviews

Version 0.0.25 uses criteria version 3. Work alignment remains separate. The local model verifies evidence and scope, and a deterministic skill and experience score contributes up to 30% of fit. These are starting weights. The scorer has no trained coefficients or new dependencies. One ordinary duty can remain open when other verified work is strong. The reason and quoted duty identify the gap. Missing mandatory qualifications and explicit experience limits still apply.

A targeted recheck revisits eligible, unshown earlier near misses in posting order, with applied, skipped and already selected roles excluded. The next scheduled run handles this automatically. The optional command `triage --recheck-misses` uses the installed model, prints score changes, and previews verified openings locally without reserving ranks. Existing search budgets, scheduling and Discord delivery rules stay in force. Run a historical `audit-misses --summary` before rechecks to inspect the previous scoring window and available evidence for any job that passed both thresholds. The latest cached link status can change over time.

### Controlled comparison

The same synthetic postings, profiles and scripted model responses ran against the 0.0.24 tree and the new code. Work scores stayed constant. All figures below are résumé fit out of ten.

| Scenario | Previous | Hybrid |
| --- | --- | --- |
| One partial reporting duty, three verified quantitative duties | 6 | 8 |
| One unsupported reporting duty, three verified quantitative duties | 6 | 8 |
| Omitted SQL evidence accepted on both checks | 6 | 8 |
| Omitted SQL evidence rejected | 6 | 6 |
| Missing production infrastructure experience | 6 | 6 |
| Optimistic verdict with no matching listed skills | 8 | 6 |
| Strong direct evidence | 8 | 8 |
| Senior platform role with tenure and ownership gaps | 6 | 6 |
| Operations research role with mandatory graduate degree | 3 | 3 |
| Strategy and operations match | 8 | 8 |

The three improved examples used four calls instead of two. A failed evidence check stopped after three. The remaining six cases used the same number of calls as before. No private profile, live WSL inference, external search or Discord post was used. The results check the scoring rules. Actual changes in shortlist quality need local reviews and later interview outcomes.

All 615 offline tests passed with locked dependencies. The suite covers independent work scoring, alternative evidence acceptance and rejection, incomplete reviews, selective retries, saved feedback, availability diagnostics and the WSL preview.

## Verify Himalayas finalists and explain saved rechecks

Version 0.0.26 uses the [Himalayas single-job lookup](https://himalayas.app/docs/remote-jobs-api) for a qualifying finalist instead of probing the protected HTML page. The agent validates the returned listing identity, title, application link and dates. It withholds a recommendation if the description, location or stated compensation conflicts with the stored job. A 410 or expired deadline closes the listing. A 404, blocked response or rate limit leaves it unverified. Only a cached 403 at the original Himalayas listing URL is superseded by the move to the API. Successful checks last up to 15 minutes. The four daily search requests, other source budgets, scoring and selection thresholds are unchanged.

The agent retains source attribution and keeps the stable ID as the deduplication key. The feed only reports the last update, so the original opening date remains unknown to the agent. The preview and Discord card label this limitation. A later update by itself never resets the saved age.

`verify-matches` reuses existing scores to preview verified openings without reserving slots or sending messages. It also summarizes saved hybrid rechecks, including those performed after a scheduled run. The same data appears separately in the offline summary for the requested local date.

All 635 offline tests passed. A live public lookup returned an open listing and an attributed application URL. Replaying that response against a temporary inventory with a prior 403 and a fixture score produced one verified preview. A repeat used the cache. Neither preview changed scores or booked a rank. The private WSL inventory, actual local score changes and employer submission form were not checked.

## Review complementary evidence before limiting fit

Version 0.0.27 uses criteria version 4. A live summary showed 18 rechecks, one second review and zero weighted decisions. Earlier code could stop the review when a disputed requirement needed more than one résumé fact or the strongest evidence was already cited. The aggregate counts alone could not identify which individual decisions were correct.

The new review can use up to three complementary facts. It can also propose a fact for an unrecognized skill when at least two substantive search terms match. A single disputed criterion scoring below 6 at first pass needs at least two matching skill groups to qualify for review. Both the evidence and scope verdicts must confirm the proposed facts to clear the gap. Production use and operational work must be documented together. The skill weights, minimum scores, discovery budgets and daily slot rules remain unchanged.

Earlier unshown version 3 near misses receive a local evidence check first. Jobs with no viable evidence stay out of the model queue. A saved version 4 score ends automatic reconsideration for that job. The offline report distinguishes earlier flags from recorded version 4 limits.

### Controlled comparisons

The same synthetic postings, résumé facts and scripted verdicts ran against the 0.0.26 and 0.0.27 source trees. These figures show fit out of ten. Work alignment stayed unchanged.

| Scenario | Previous | New |
| --- | --- | --- |
| SQL and Python in separate accomplishments, both reviews accept | 6 | 8 |
| Pricing experiments and SQL analysis in separate accomplishments, both accept | 4 | 8 |
| Forecasting in Python using an already cited fact, both accept | 4 | 8 |
| Same forecasting case, evidence rejected | 4 | 2 |
| Same forecasting case, scope partial | 4 | 4 |
| Customer interviews with matching work, both accept | 6 | 8 |
| Missing Kubernetes experience | 6 | 6 |
| Missing required license | 3 | 3 |
| Missing metrics ownership | 6 | 6 |
| One ordinary partial duty | 8 | 8 |
| Five years required with four documented | 6 | 6 |
| Keyword present only in a skills list | 6 | 6 |
| Senior platform role with tenure and operating gaps | 6 | 6 |
| Operations research role with a missing graduate degree | 3 | 3 |

All 651 offline tests passed. A temporary inventory exercised the selective upgrade, unchanged prior scores, preserved feedback and zero repeated model calls after completion. These tests check scoring behavior under known verdicts. The private WSL postings, actual Qwen verdicts and interview outcomes remain unmeasured.

## Review strong skill matches that stop before weighting

Version 0.0.28 uses criteria version 5. A mixed report combined 16 older reviews with two new ones. Both new jobs had strong measured coverage and no weighted evidence score. The reports did not identify the exact requirements or whether either applicant match was genuine.

The local screen and the model now share the rules for disputed checks. A preliminary 5 with two disputes in three checks can reach verification. An ordinary duty may remain open subject to the same corroboration rule as a fresh score. A disagreement on method, scope or another task can trigger a focused Qwen search for résumé facts at 7.5/10 classical coverage with two or more matched groups. The cutoff for this additional search is a heuristic. Identifiers are validated locally. Only evidence and scope approval can close a dispute. A search that finds no proof leaves the gap intact. The fit formula, score floors, source budgets and scheduling are unchanged.

A manual recheck reports the current command separately from older scores still available for a slot. The calendar report separates different criteria versions. A new offline correction can record an earlier opening date from the exact Himalayas listing URL. The public API supplies an update time and the website can show an earlier opening day. The command applies the verified day to the existing recency checks and leaves the link status alone. Other rows with unknown opening dates still rely on feed updates.

### Controlled comparison

The same synthetic roles, facts and scripted responses ran against versions 0.0.27 and 0.0.28. Work alignment was unchanged. The first two rows assume the additional reviews established the actual qualification.

| Skill coverage | Result of looking for equivalent work | Previous fit | New fit | New local calls |
| --- | --- | --- | --- | --- |
| 10 | Both checks accept | 6 | 8 | 5 |
| 7.5 | Both checks accept | 5 | 8 | 5 |
| 7.5 | Scope missing | 5 | 6 | 5 |
| 10 | Scope partial | 6 | 6 | 5 |
| 10 | Evidence rejected | 6 | 6 | 4 |
| 10 | No relevant fact | 6 | 6 | 3 |

All 667 offline tests passed. A temporary inventory showed that repeating a completed review made no new model calls. A cached active listing older than the age cutoff was excluded after the date correction, including after a feed refresh. Mixed reports and a recheck spanning midnight counted the intended jobs. Live Qwen judgments and the private inventory remain untested. No external job searches or Discord deliveries ran in these tests.

## Empty-day delivery and ownership checks

Version 0.0.29 keeps the main thresholds and newest-first search unchanged. When no main picks qualify, Discord can show a separate list of up to three verified 7/10 stretches. Each card names a gap drawn from the stored assessment. Unknown gaps and stale ownership findings are skipped. The same eligibility checks and cached availability verifier apply. Schema 15 stores stretch receipts separately from picks and feedback. A delivered stretch is seen on subsequent days.

Criteria version 6 separates coaching and explicitly divided team responsibilities from prior ownership. Only affected earlier ownership checks bypass the old local screening step. New reviews still check exact graduation cohorts and explicit experience shipping and operating production models. No employer or job IDs participate in the scoring rules.

The same synthetic profile and scripted model responses ran on both revisions. Work alignment stayed at 8. The comparison measures rule behavior with fixed evidence. Actual recommendations still depend on local postings, evidence and model judgments.

| Additional posting text | Previous fit | New fit | Result |
| --- | --- | --- | --- |
| Learning through review | 7 | 8 | No prior review duty |
| Another group owns reporting | 7 | 8 | Candidate's modeling duty retained |
| Learning plus an undocumented graduation cohort | 7 | 3 | Required date missing |
| Another group owns reporting plus required production experience | 7 | 7 | Model operation after launch missing |
| Candidate owns metrics | 7 | 7 | Responsibility still missing |
| Lead reviews and maintain pipelines | 6 | 6 | Both gaps preserved |
| Five years required with four documented | 7 | 7 | Tenure gap preserved |
| Supported duties only | 8 | 8 | Unchanged |

All 683 offline tests passed. Coverage includes schema migration, work floors, pay, experience, recency, a link becoming ineligible during verification, skipping closed and unverifiable destinations, empty-day limits, interrupted delivery, subsequent days, owner feedback and one-time refresh of an existing digest. Tests used temporary databases, scripted model responses and simulated Discord and availability checks. The private WSL inventory, live model and Discord channel were not accessed.

For a local check, update and restart the service, run `jobagent triage --recheck-misses`, and review the preview. After a completed empty digest, `jobagent post --once` with the local environment loaded updates that day without opening a second bot listener. Later scheduled runs handle this automatically.

## Faster local inference and broader nightly retrieval

Version 0.0.30 adds a device check and discovers a matching Linux CUDA runtime bundle for the managed llama.cpp process. The model, context per worker, résumé checks and selection thresholds stay the same. The local inventory and subsequent fallback pages share one lazily started server. Idle workers refill while reserving room for newer outstanding jobs. A temporary content cache expires at the end of each preparation pass. Feedback, dates and closure checks remain live.

A reported WSL llama-bench comparison used the same Qwen 4B Q6_K weights, two repetitions, and 0 versus 99 GPU layers. The CUDA plugin initially could not locate three runtime libraries. Pointing the child process at the matching bundle exposed the device.

| Measurement | Before | After | Speedup |
| --- | ---: | ---: | ---: |
| Prompt processing, 512 tokens | 683.11 tokens/s | 2,769.29 tokens/s | 4.05× |
| Generation, 64 tokens | 5.76 tokens/s | 87.46 tokens/s | 15.18× |
| Ten local queue scans with no model work | 17.77 s | 3.26 s | 5.45× |

The queue benchmark used a temporary database of 3,500 synthetic jobs with 320 existing scores and no remaining eligible work. Both versions started cold. The new version scoped the ten calls to one filter session. These measurements cover different tasks. Overall nightly duration depends on volume, GPU offload under server load, source latency and link checks.

The two fallback providers now request up to 100 rows per nightly page, with a rotating first page for recent analyst and data science openings. Normal search positions remain independent. The first-page sample can be incomplete and can overlap regular searches. The status report attributes eligible imports to each sample. The request caps, Headcount reservation rules and 90,000-record monthly ceiling remain in force. HiringCafe uses title, location and experience hints to break date ties for its ten detail requests. A preview never qualifies or excludes a job on its own.

All 702 offline tests passed. A mock search with ten out-of-area jobs followed by three eligible jobs filled the shortlist with one count and one page. Additional tests covered server cleanup, worker scheduling, device discovery, policy changes, cursor continuity, repeat IDs and budget enforcement. Applying the upgrade twice to synthetic v15 databases preserved the saved score, queued ID and usage ledgers. No live source requests, paid usage or Discord deliveries were needed for these checks.

For the next live run, use the installed checkout's `jobagent model-status` before restarting the service. Check the journal for layer offload and `jobagent status` for scoring seconds, calls, rows and new eligible jobs. Review actual shortlist yield over comparable nights before changing search priorities again.

## Read-only Next Play discovery

Version 0.0.31 adds an optional search source after local inventory and the existing fallback. The only permitted MCP tools are job search and job details. Browser consent uses a temporary loopback address, OAuth with PKCE and read-only scope. Private tokens are stored outside Git. SQLite v17 adds daily usage, successful pages and pending IDs. The agent reserves a maximum of four searches, 12 detail calls and 24 total MCP requests per local calendar day across manual and nightly fetches. Authentication and public finalist checks are separate. Existing budgets, thresholds and scheduling times are unchanged.

All 733 offline tests passed, including the upgrade from v16, a local browser callback with mock OAuth endpoints, refresh, explicit access denials, concurrency, provider cooldown, cross-source deduplication and closed or incomplete jobs. With 40 distinct fixture IDs from four pages, 12 jobs were fetched and 28 remained queued. A same-day rerun fetched zero new descriptions. The first three searches continued to refresh first pages as the older offsets progressed from 20 to 40 over three days.

Public checks verified the OAuth metadata and the unauthenticated MCP challenge. A public Next Play listing redirected to an Ashby job that renders its application controls in JavaScript. The original HTML check returned unverified. The updated check followed the redirect and confirmed the exact published employer, title and posting ID from the destination. Test cases cover an expired deadline, a hidden posting and conflicting IDs.

Live authenticated search, response compatibility, and the number of new eligible roles still need a local employee grant. Follow [Connect Next Play](setup.md#connect-next-play), then check the first fetch and later coverage for repeat IDs, scored jobs and deliveries. The offline test did not use an account, send any résumé content or contact Discord.

## Resume Next Play details from saved searches

Version 0.0.32 handles the live detail tool's `ids` input. An array with an explicit maximum allows multiple jobs per request. Otherwise the agent sends one ID at a time. It reserves one detail per requested ID, including failures, and keeps the 12-detail and 24-request daily limits. Replies are matched by job ID across reordered results. Missing and duplicate entries stay unverified. The manual report separates daily totals from the pages added by this fetch.

The previous build reproduced the reported failure on a synthetic SQLite inventory with four completed pages, 80 distinct IDs, 75 waiting, seven requests and zero detail calls. On the same database, the fix imported 12 fixture descriptions with zero new searches. A simulated five-ID maximum produced batches of five, five and two. The next rerun used no requests. All 741 offline tests passed, including missing IDs, timeouts, per-ID accounting and alternate response formats.

The actual detail response and eligible count still need an authenticated fetch from the installed WSL clone. Reuse the saved grant and database. No account, real postings, inference or Discord messages were needed to replay this failure.

## Application links, owner ratings and posting checks

Version 0.0.33 upgrades the private database to schema 18. The Discord owner can record completed applications on picks or paste public URLs into a modal, including on empty days. History combines prior Applied clicks and pasted links. Logging is offline. Duplicate pastes preserve the original date. A later inventory or verified destination match associates the link with the opening and removes it from future consideration. Selection continues to the next candidate if this happens during link verification. WSL also supports `applied`, `applications` and CSV output.

Optional Rate inputs keep work alignment and documented résumé fit separate from application actions. A local JSONL export pairs these judgments with available model scores. Ratings made after seeing a card are identified as assisted. No fine-tuning, automatic policy changes or inference from skipped jobs runs here.

A source can label five-digit annual amounts as hourly, inflating pay 2,080-fold. The pay screen now discards implausible hourly units on new and cached listings, rechecks posting text and reports unverified pay when it lacks reliable evidence. Display suppresses an inferred onsite suffix on a location that already mentions remote work. A single generic qualification pass gets an explicit coverage warning. The tenure screen distinguishes a stated no-degree substitute from a mandatory minimum. Thresholds, scheduled feeds and request budgets are unchanged.

All 766 offline tests passed. The tests cover owner and channel checks, persistent buttons, refresh and crash recovery, repeated and concurrent pastes, hidden input on validation failure, rating edits, link matching during selection and pay fallback. A separate synthetic schema 17 upgrade kept 5,000 jobs and all 200 existing applications. Pasting 300 employer links added 100 and recognized 200. Repeating the paste added zero. SQLite integrity and foreign key checks passed.

The installed WSL database, live Discord interactions and actual source pay metadata still need local verification. After the service update, use History to confirm prior Applied clicks. On a real application, log it once and check that a second paste counts as already recorded. No live messages, applications, credentials or private profiles were used in these tests.

## 9A · Posting age and private contact research

Version 0.0.34 upgrades SQLite to schema 19. First-day matches can stop the nightly searches. Otherwise the usual capped discovery pass runs before older matches fill openings. Selection and final review respect the 24-hour, 72-hour and seven-day windows. Older eligible jobs through day 30 and postings with unconfirmed dates are application-only fallbacks. Daily slots, fit and work thresholds, source request caps and delivery receipts are unchanged.

After a main card is delivered, optional contact research looks for a matching employer and function. The owner can review a profile privately and record contact separately from an application or a rating. Unsupported lookups, expired openings, conflicting evidence and provider failures do not create a new pick or trigger outreach. No messages are sent to employers.

All 802 offline tests passed with one Discord dependency deprecation warning. Fixtures cover exact time boundaries, missing dates, stale inventory, cross-window review, an expired link during contact review, the free search and profile input fields, conflicts, price checks, rate limits, caching, privacy, migration and duplicate suppression. A temporary CLI smoke test initialized schema 19 and showed zero lookup calls. The supplied catalog check confirmed free search and profile reads. It did not confirm email coverage.

The installed service still needs a live check. Use the contact status command and review the first eligible card privately. Confirm the current role, company and suggested question manually. No live people search, email lookup, Discord delivery or model training ran during development. Continue collecting separate work and fit labels. Hold out fresh, independently reviewed jobs, including missed roles, before testing a fine-tuned scorer.

## 9B · Independent examples for fine-tuning

Version 0.0.35 upgrades SQLite to schema 20. A separate, optional Discord channel and an offline terminal command share up to five blind reviews per local day. The draw uses existing inventory, including jobs the scorer missed or did not score. The owner assigns separate scores for interest and documented résumé fit. Passing a review has no effect on the application queue. The service reconciles review receipts after the scheduled digest and retries failed review deliveries separately.

The database preserves the posting and any existing model scores. The progress report compares available training examples with their original scores. Independent labels can be exported locally as separate training and held-out datasets. The split uses normalized employer names. Neither export contains saved model predictions. Ordinary card ratings and examples exposed before rating stay separate.

All 824 offline tests passed with one Discord dependency deprecation warning. Tests cover the schema 19 upgrade, repeat and concurrent draws, hidden scores, edits and exposure, delivery recovery, owner checks and isolation from the normal shortlist. A 30-day simulation with 4,000 synthetic postings yielded 150 distinct examples, 116 for training and 34 held out, with no employer overlap and zero pick or feedback writes. A wheel build included the review module. An empty temporary database passed the terminal practice and export checks.

For a live check follow the [Discord instructions](discord.md#blind-review-setup). Confirm that the same batch appears after a restart, that the full description opens privately and that a rating increments the count in `jobagent reviews`. No live Discord messages, private profiles or source calls were used in these tests. The nightly model is unchanged. The [first model experiment](reviews.md#first-model-experiment) will use independent ratings to evaluate a small adapter against both baselines before considering deployment.

## 9B update · Faster review collection

Version 0.0.36 upgrades SQLite to schema 21, retaining existing ratings, frozen descriptions and Discord receipts. The review channel now refills in sets of five after the owner answers the current set. It aims for 40 independent ratings per local day through the first 200, then returns to one set on each subsequent day. Terminal practice can continue beyond 40. The inventory command counts eligible unseen examples without requesting new jobs or reserving cards. Application selection, provider budgets and scoring are unchanged.

All 830 offline tests passed with one Discord dependency warning. Tests cover the upgrade from a populated schema 20, concurrent draws, pass and exposure replacements, recovering after a restart mid-set, retrying when inventory grows, terminal catch-up and the return to five per day. In a five-day simulation with 4,000 synthetic jobs, the inventory check found 267 distinct eligible examples. Ten passes and 200 independent ratings yielded 161 training examples and 39 held out, with no shared employers and no writes to picks or feedback. A second inventory with 85 distinct eligible examples stopped at 85.

On the WSL installation, check `jobagent reviews --inventory` and confirm that completing the last card releases another set in the configured review channel when there is capacity. No live Discord, production data or external sources were used in testing. The training pilot remains separate and depends on usable owner ratings.

## 9C · Offline Qwen scoring pilot

Version 0.0.37 adds private, named experiments. The trainer fits two separate rank-four updates to the ten score-token logits using the last hidden vectors from the installed Qwen GGUF. It keeps internal model layers frozen. It uses llama.cpp and the existing Python environment, with no extra dependencies, cloud training or changes to production scores. The pilot uses only independent owner labels. A deterministic subset of training employers is reserved for development. The existing employer holdout is evaluated only when explicitly requested.

The report compares untuned Qwen under the same score-token prompt, the learned corrections and a fresh hybrid replay. It includes paired work and fit errors, coverage, threshold misses, extra strong predictions, both-cutoff decisions and potential qualification conflicts. All weights and reports stay in the ignored data directory. The nightly process never applies the learned weights.

All 841 offline tests passed with one Discord dependency warning. A wheel build included all four new modules. Synthetic checks cover label isolation, partition leakage, input integrity, task separation, identical prompt token IDs, oversize inputs, training loss, invalid probabilities, missing scores, thresholds, final evaluation and unchanged production data.

A separate CPU run used llama.cpp b13132 and Qwen3.5-4B Q6_K with a sample profile, four fictional training jobs, one development job and one held-out job. Training and both three-way comparisons completed. The adapted fit score matched the development label but produced an extra strong fit on the held-out job. One case per split cannot establish a quality gain. The packaged smoke command also completed using the real model and disposable examples.

The remaining local check is to run the [pilot](experiments.md) in WSL with the installed GGUF, the owner's independently rated examples and longer full postings. GPU memory and personal accuracy remain unverified. Internal attention-layer tuning, automatic promotion and production integration are outside this pilot.

## 9D · Discord requirement checks and QLoRA

Version 0.0.38 advances SQLite to schema 22 and retains earlier blind ratings and delivery receipts. Discord offers up to 60 independent ratings per day in sets of five, with an owner-only extension up to 400. Roughly 120 reviews invite private requirement checks on exact posting excerpts. The owner can optionally associate a résumé bullet with Supported or Partial. Skips and unlinked evidence are never converted to negative labels. The nightly scorer, source budgets and three application slots are unchanged.

The separate [training environment and guide](qlora.md) use the approved PyTorch, Transformers, PEFT, Accelerate and bitsandbytes packages. A signed-in bot or local server is unnecessary for the QLoRA worker. The WSL commands create private prompts, grade development and held-out predictions locally and optionally join the three original pilot methods. A BM25 baseline, matched NF4 control, ratings-only and joint QLoRA variants share frozen employers. The final worker checks hashes and does inference only.

All 850 offline tests passed with one Discord dependency deprecation warning. The wheel built, its new modules were present and the main lockfile passed validation. Tests exercised SQLite migration, stale interactions, owner and channel checks, the evidence menu, score isolation, split integrity, exact-match metrics, ranking, held-out locks and the RunPod helper with stub SSH and SCP commands. A seven-day synthetic simulation of 400 ratings collected 360 checks across 120 jobs and 240 explicit fact links. Its 276 training, 43 development and 81 held-out employers had zero overlap. It wrote no production scores, picks or feedback.

The separate CPU smoke test used the real Qwen3.5 tokenizer and a tiny random two-layer Qwen3.5 fixture. Both variants trained 17,184 internal adapter parameters in 4-bit mode and reproduced predictions after reload. A second integration run carried nine fictional ratings and 27 requirement checks from temporary SQLite through actual NF4 training and development and held-out grading. These runs verify mechanics only.

Live checks still needed are a private owner click on the installed WSL service and a full 4B CUDA run on an authorized GPU when the owner has collected real labels. No live Discord messages, remote Pod operations, real applications, personal profile uploads or production model changes were made during verification. Check peak memory, time, evidence counts, threshold errors and the employer-level uncertainty interval before considering any deployment.

## 9D correction · Relevant Discord checks

Version 0.0.39 replaces the blind review picker's dependency on the general triage excerpt. A role title beginning with an action word could be treated as a duty. Pay or benefits could appear under an inherited qualifications heading, while a benefits section above the role could hide the later job text. The picker now scans the complete saved posting, requires a concrete qualification or action, rejects metadata and will leave checks unfilled. The owner can flag an irrelevant question via **Bad line** and see another unused prompt if available. The production scoring pipeline is unchanged.

SQLite schema 23 archives rejected prompts with their old answers and evidence links in the same transaction. It keeps job ratings and valid answers, offers fresh unanswered checks only on still-blind cards, and excludes archived entries from new experiments. Previously frozen experiments are unchanged.

All 856 offline tests passed with one Discord dependency warning. The wheel built and contains the new picker. Tests include compact and multiline compensation-first postings, a role analyzing compensation and benefits, no usable questions, migration with completed and pending checks, protected exposed cards, stale reactions, manual replacements, and exclusion from the training snapshot. Separate spot checks on two public job descriptions used both line-preserving and flattened text. The exact WSL posting and live Discord were not accessed. After upgrading, check the inventory report and open a new Pending checks panel to see any replacements.

## 9D · Resume Discord practice

Version 0.0.40 marks existing and new blind reviews as Unrated, Rated or Passed using the saved SQLite answers and Discord message IDs. Completed cards collapse in place and hide the ordinary rating and pass actions. Resume gives the owner a private link to the oldest unfinished card across days. Pending checks remains available separately. The service reconciles earlier messages on connection and catches terminal ratings and failed edits on scheduled checks. No schema migration or new job searches are needed.

The first submission wins in a transaction. An intentional correction through Full posting and Edit rating checks that the saved answer is still current and respects the existing protection for ratings later exposed to recommendations. Daily picks and stretch ratings are unchanged.

All 859 offline tests passed with one dependency deprecation warning. The lockfile check and wheel build passed. Tests cover an existing two-day queue, out-of-order answers, concurrent submissions, stale posting pages, corrections, terminal ratings, failed edits and retries, no duplicate posts after reconnect, and Discord message serialization with mocked HTTP. No live Discord messages or owner data were accessed. After updating WSL, check that an older rated card turns green, Resume links to the first unfinished card and optional checks still open privately.

## 9D · Discord requirement button timeouts

Version 0.0.41 acknowledges private requirement interactions before accessing SQLite or résumé files. After the work finishes, it updates the same private panel. Requirements and Pending checks acknowledge before looking up the original card. Old panels left open across a restart or beyond the view timeout now give the owner private recovery instructions. The recovery handler never records an answer. The existing requirement revision checks still reject stale submissions.

All 868 offline tests passed with one dependency deprecation warning. Lockfile validation and wheel packaging passed. A separate exercise used discord.py dispatch, mocked Discord HTTP and a temporary SQLite database. With the writer lock held for 3.25 seconds the button acknowledgement reached the mock in under a millisecond. The panel advanced after the lock cleared. Three answers each had one revision and the two job scores stayed intact. A new bot receiving a stale button returned the private recovery message and left the question open.

The live WSL cause is unconfirmed. After restarting the updated service, open Pending checks on a practice card. Verify that one answer advances to the next question or shows completion. No owner data, cloud training or live Discord messages were used during testing.

## 9D · Read and annotate practice jobs

Version 0.0.42 removes unchecked title links from Discord practice cards, including older linked cards. The private reader groups the saved posting into headings, bullet lists and paragraphs. It has section buttons, a full-text Find action and rating from every page. Check live link verifies a public employer detail page on demand and returns the same saved copy if a destination is stale, inaccessible or ambiguous. Himalayas-only records retain source credit and use the saved text. The new check does not write to the production availability cache or change discovery, scoring, application links or delivery decisions.

SQLite schema 24 keeps blind job ratings, Discord receipts, valid qualification answers and evidence links. Required and preferred questions use explicit sections in the saved text. The migration archives old duties and other unsuitable prompts with their answers and only offers replacements from the original job. Existing experiments stay frozen. In a separate upgrade rehearsal, the prior release created ten synthetic ratings. After two initializations all ten rows and receipts were intact. Six qualification judgments stayed active, one answered duty was archived and two unanswered duties were replaced with preferred questions.

All 905 offline tests passed with one Discord dependency deprecation warning. Lockfile validation and wheel packaging passed. The packaged reader, database and review pipeline modules matched the tested files. Coverage includes redirects through FreeHire and Dice, homepage and job mismatches, empty application forms, unverified and closed pages, owner access, old card recovery, section navigation, long text, search and training exclusions. No real owner data or live Discord calls were used. After the WSL restart, open Full posting on an existing card and try Qualifications or Find. Check live link on an employer-hosted role and open a fresh Pending checks panel. Some sites require a browser or sign-in and will still fall back to saved text.

## 9D · Local review desk

Version 0.0.43 adds a local, single-job reader and rating form. The WSL service hosts the reader on loopback when selected. Daily recommendations, contact tools and tracking stay in Discord. The browser resumes the oldest unfinished blind review across days, including previously delivered practice cards, and draws from the existing sampler up to 400 independent ratings. It can defer optional qualification checks until a separate session. The title opens the saved source, then the verified employer page if a requested check succeeds. Expired sources can still have useful saved descriptions.

The new interface shares schema 24, keeps prediction and split information out of the browser, reuses the first-write and edit checks, and loads résumé excerpts only on request. The web setting and private access key stay in a local owner-only file. The service suppresses practice delivery in web mode even when the port is busy. A bind failure leaves the scheduler running. No dependency, training, inference or source budget changes were needed.

All 913 offline tests passed with one dependency deprecation warning. Lockfile, JavaScript syntax and wheel checks passed. Tests used temporary SQLite databases and real loopback HTTP, including a restart after the first of three qualification answers, stale edits, exposure between reading and rating, access restrictions and a busy port. A separate run with 529 synthetic postings stopped at 400 distinct ratings, exported 400 rows across both partitions and allocated 360 optional questions to 120 jobs. Browser checks used simulated replies from synthetic examples at desktop, laptop and narrow widths. They covered section jumps, numeric shortcuts, saving, highlighted requirements, deferral, advancing and history.

No owner data, live Discord messages or cloud training were involved. On the owner's PC, enable web practice, restart the service and open the private address in Windows. Check the count against the local reviews command, refresh after a save and confirm the next ordinary Discord digest. A source may have captured only part of an employer posting. Pass if the saved text cannot support a rating.

## 10A–10D · Outreach and application management

Version 0.0.44 adds a [private application board and operator guide](outreach.md). The owner authorized the four milestones in one campaign. The existing job scorer, source limits, recommendation rules and model research remain separate.

- 10A froze 40 fictional cases against `39735c2`, audited Monid and Exa contracts and added bounded diagnostics. The existing contact tests passed 32/32. With the first contract checks 43 passed. No authenticated provider validation was available.
- 10B added posting-specific queries and current-role, identity and affiliation checks. Useful first suggestions improved from 17/24 to 24/24 on answerable fixtures. Correct abstentions improved from 10/16 to 16/16. The six shared affiliations were matched without false affiliations or unsupported confirmed managers. This set was used during implementation.
- 10C added alternative contacts, private drafts, receipts and independent corrections. Three formats for 25 fictional contacts in each application state passed status and length checks. An owner still reviews, edits and sends each message.
- 10D extended the existing application history through schema 26. Verified reversible migration failure, link resolution, unique outcome counts, durable reminders, concurrent actions and access controls. A private inbox replaces repeated notifications.

The final RunPod CPU run passed 965 offline tests, lockfile validation and a wheel-content comparison. Chrome loaded the fictional loopback board at 390×844 and 1440×900. The [preview](outreach-preview.png) uses fictional data. The temporary worker was terminated. Live service rollout, actual provider access, résumé structure and private Discord hand checks remain for deployment. Follow the [backup and rollback procedure](outreach.md#deployment-and-recovery). No private artifacts or live service changes were included.

## Research archive · Personalized scoring

The [development summary](scoring-research.md) records aggregate results for Qwen, the frozen-model comparison, synthetic compatibility checks, internal Nemotron LoRA and runtime replay. No fine-tuned family met the advancement criteria. The frozen Nemotron candidate still needs independent blinded evaluation. The final holdout remains sealed and live scoring is unchanged.

The [sanitized research harness](../training/sweep/README.md) uses an explicit experiment directory, a separately supplied manifest pin and a generic work rubric. The replay tools print only aggregate results. Full records, personalized settings, checkpoints and original source copies remain private. The worker change invalidates historical inference caches for this version.

Archive checks cover Git exclusions, the staged file list, whitespace and manual review for sensitive content. Added synthetic cases for snapshot checks, replay output and unlinked qualification judgments. The updated tests await an authorized remote run.

## Site 1 · Delivery without cards

- Schema 27 records local delivery on picks and close matches. Earlier Discord receipts retain their original pick date. New deliveries record the full UTC timestamp. The application board and repeat checks use delivery history. Blind review excludes picks and close matches as soon as they are reserved. Earlier Discord buttons resolve the saved job ID.
- The scheduler and manual `post` commands save delivery first. They wait up to 60 seconds for contact research and record one daily Discord notice separately. The health report shows a failed notice until a retry succeeds and omits contact lookup errors. A failed notice can retry the same day. Recovery publishes older saved picks without sending old notices.
- All 65 delivery, review, scheduler and database tests passed. Both schema 22 and 23 repairs also passed with the delivery columns absent. The full suite passed all 994 cases in four parallel groups with separate temporary directories and the pytest cache disabled. Tests used fictional jobs, temporary databases and fake Discord objects. The sandbox blocked sockets, so temporary pipes carried asyncio wakeups and local HTTP test traffic. No tests were skipped. A separate check exercised fresh initialization and simulated upgrade paths from versions 1 through 26.
- Site 1 used the existing review port in the notice. The shared server and Today page were deferred to Sites 2 and 3.
- On 2026-12-22 a test message went to the daily channel. The plain `127.0.0.1` link opened from Discord on the owner's PC. At the planned rollout after Site 4, back up the database before upgrading, open the morning link, check an earlier card's buttons, verify one notice after restart, and check health and practice delivery.

## Site 2 · One site

- One loopback server hosts the existing application board at `/` and the rating desk at `/practice`. Both pages use the shared navigation, light and dark themes and the existing `review-access` browser key. Each API accepts only its own actions. The tracker withholds job scores from details and aggregate rates between a practice draw and a rating or pass.
- The service keeps the site running with either practice setting. It upgrades the private settings file atomically with mode 0600, keeps the saved port and key and retries a busy port every minute in the background. New installations keep Discord practice. One-shot runs omit the listener. The terminal command checks an existing listener without sending it the bearer key.
- `uv run --offline --no-sync jobagent site --demo` uses a fresh key, temporary SQLite database, fictional résumé and example-domain links on port 8793 by default. The subprocess audit exercised research, drafts, employer checks and practice with fake provider keys. It found no private file access, outside connections or subprocess launches. The temporary database was removed on exit.
- All 22 cases in `tests/test_site.py` passed. The full suite passed all 1,012 cases in four parallel groups of 156, 245, 341 and 270 with separate temporary directories and no skips. The sandbox blocked sockets. Temporary pipes carried loopback HTTP and asyncio wakeups for these runs. The demo test uses normal termination because a background shell can pass an ignored Ctrl+C signal to its children. The existing Discord dependency emitted an `audioop` deprecation warning.
- All three scripts passed `node --check`. The offline wheel contained all nine site files, matching the source, and neither old desk folder. The unpacked wheel produced the demo board and practice queue. Node checks with simulated browser objects exercised both sign-in paths, rejected fragments, theme changes, filtering, keyboard ratings, employer checks, résumé evidence and history editing.

### Existing tests moved to `tests/test_site.py`

No tests were removed. The first three moved from `tests/test_review_web.py`, the last from `tests/test_outreach_board.py`.

| Test | Reason for the change |
| --- | --- |
| `test_loopback_permissions_and_packaged_assets` | Check both pages and the new asset list. The API access and invalid-body cases now run against both endpoints in `test_api_access_and_action_isolation`. |
| `test_restart_midway_through_a_review` | Resume the saved check through `/api/practice` across shared-server restarts. |
| `test_cli_service_switch_only_affects_practice` | Verify that switching to Discord keeps the site and key. Busy-port recovery and continued nightly work have their own test. |
| `test_authenticated_dashboard_and_cli` | Keep contact, draft and duplicate receipt checks on `/api/tracker` and verify that `outreach` uses the shared port. Common access checks now cover both pages and APIs. |

### Hand checks and deferred work

- The review reran the full suite with real sockets. All 1,012 tests passed.
- On 2026-12-22 the review drove the demo in headless Chromium. It covered private link sign-in, key removal from the address bar and reuse, navigation between Board and Practice, a keyboard rating, the theme carrying across pages, fallback to the saved key after a bad link, the locked page and demo cleanup on termination.
- That run found that a private link pasted into a locked tab did nothing. Both pages now reload when a non-empty fragment arrives. A second run confirmed the fix on both pages and covered the résumé picker, a saved check, editing a rating and the fictional contact draft.
- The owner has not tried the shared site yet.
- The board still includes its existing Outcomes tab. Today and the contact card are Site 3. Applied, People, Archive, the new Outcomes page and revised follow-ups are Site 4. The live installation, service, Discord and private data were untouched during Site 2. Rollout remains deferred until after Site 4.

## Site 3 · Today and contact card

The owner approved the design on 2026-12-22 with pay on the top cards, copyable email, optional X profiles, no phone numbers in contact records and no message drafts. The phone restriction leaves posting text and personal notes unchanged.

- Today opens at `/`. The existing Board moved to `/board` and Practice stays at `/practice`. All three use the same private access rules. The due count opens Board and disappears at zero. The locked page gives the command its own line.
- Today uses the original local pick date and the preceding 14 calendar days, including the fourteenth day. Earlier open jobs stay available after **Later**. The list shows pay from the existing salary check. Opening a job loads the saved description and evidence. Scores and explanations stay hidden while a Practice draw is blind.
- The site and earlier Discord buttons share one decision write path. A retry uses the original receipt even after undo. Undo checks for a later decision, application status, linked application or outreach before removing the one feedback row.
- Contact cards use existing provider responses and saved alternatives. A provider must return an X handle or profile on a record with the same LinkedIn identity. A manually entered email or X takes precedence across lookups. Clearing one keeps the field blank. **I reached out** records a channel and uses the existing five-business-day follow-up. The composer and draft buttons are gone. Old feedback remains readable.
- Schema 28 separates contact details from request caching. Untouched suggestions expire after seven days. Applying, contacting someone or adding or editing details keeps the card until 90 days after rejection, withdrawal or acceptance. Cleanup checks all linked jobs and preserves aggregate outcome history.

### Site 3 test changes

The shared `suggestions` fixture moved from `tests/test_outreach_drafts.py` to `tests/conftest.py` and uses the current local pick date so it also exercises Today. Two tests were removed and nine were changed or moved.

| Existing test | Change and reason |
| --- | --- |
| `test_fact_boundaries_application_and_copy_variants` | Removed with the draft composer. There are no message variants or application-specific templates to check. |
| `test_outage_and_hostile_material_never_quoted` | Removed with the composer and its failure handling. Today has separate hostile posting and name coverage. |
| `test_real_private_views_and_alternative_receipt` | Moved to `test_outreach_board.py`. Keeps owner access, alternative and receipt checks. Checks corrections, closed openings and the absence of draft buttons. |
| `test_correction_and_replacement_no_labels` | Moved to `test_outreach_board.py` and uses its time zone. Keeps correction, replacement and rating isolation coverage. |
| `test_changed_posting_invalidates_cache_without_extra_exa` | Checks Board availability after a posting changes. The former draft action no longer exists. |
| `test_reuse_alternative_and_keep_aggregate_after_expiry` | Expects the applied job to keep the promoted contact after the request cache expires. |
| `test_upgrade_keeps_delivery_and_owner_history` | Expects schema 28 after upgrading delivery history. |
| `test_loopback_permissions_and_packaged_assets` | Checks Today, the relocated Board, navigation, the locked command and the new assets. |
| `test_api_access_and_action_isolation` | Runs the access and malformed request checks on `/api/today` too and checks that actions cannot cross endpoints. |
| `test_authenticated_dashboard_and_cli` | Expects the retired draft request to fail while retaining the Board, receipt and CLI checks. |
| `test_demo_subprocess_isolation_and_fictional_actions` | Exercises Today, manual contact details, X, outreach, decisions and undo inside the demo audit. Checks fictional URLs and rejects the old draft action. |

### Site 3 verification and hand checks

- The review checked all four site scripts with `node --check` and ran the full offline suite in four parallel groups with separate temporary directories. All 1,083 tests passed with no skips. The groups passed 188, 230, 425 and 240 tests. The new `tests/test_site_today.py` accounts for 72 cases, including rollback and upgrade from schemas 24, 26 and 27. The existing Discord dependency emitted an `audioop` deprecation warning.
- The sandbox blocked sockets, so temporary pipes carried loopback HTTP and asyncio wakeups. An initial restart check found a stale pipe in the temporary transport. The review corrected that transport, reran the restart and busy-port checks, then reran all four groups. The temporary transport was removed after the run.
- The review exercised Today with simulated browser objects and the real handlers on a temporary demo database. The 25 requests covered loading and advancing, the earlier list, a lost response and retry, undo, the finished state, copy and blocked clipboard fallback, contact edits, alternatives, outreach and demo link isolation.
- Before round 1, the review reran the full suite with real sockets. All 1,083 tests passed. The review drove the demo in a browser at 1440 and 1100 pixels in both light and dark themes. The page matched the approved design well.
- Site 4 covers Applied, People, Archive, the new Outcomes page and the remaining follow-up rules. Gmail and any additional lookup provider remain later milestones. Rollout stays deferred until after Site 4. The live installation, service and private data were untouched.

### Site 3 · Round 1

1. The review fetched two previously scored postings with ten-digit requisition numbers. Phone filtering changed the text and both scores disappeared. A changed posting can also lose its pending pick. Restored the Site 2 handling of titles, companies, locations, descriptions, deduplication keys, Practice text and skip notes. Phone filtering is confined to contact records.
2. The review found that numeric LinkedIn slugs and evidence links could disappear during lookup or upgrade. Contact cleanup now drops phone fields, preserves HTTP and HTTPS links and removes numbers from free text while keeping the rest of each excerpt.
3. A closed posting blocked application logging and the contact card. Today now hides the apply link and keeps **I applied**, **Skip**, contact edits, adding someone and **I reached out** available. A final application outcome still stops outreach.
4. **Later** previously blocked applying for the rest of the day. It still counts as decided in the headline, and the job can be opened, applied to or skipped the same day.
5. Undo used to disappear with the six-second notice. The decision panel now offers **Undo** after reload while the original receipt is still valid. If the job has left the earlier list, **Last decision** reopens the panel. The skip notice no longer claims the choice is permanent.
6. **Someone else** used to stop at the last suggestion. It now opens **Add someone** after the saved alternatives. A new contact appears first. The form checks for duplicate profiles, email addresses and X handles, and for matching names when a profile is missing.
7. **Why it was picked** previously showed only posting lines. A supported check can now show a short excerpt from a cited fact in the résumé beside the site config. Missing files or facts leave the posting line alone. A blind Practice draw hides the whole explanation. The demo has matching citations.
8. Today now explains gaps in plain sentences, labels shared background with a colon and uses letters for initials. Discord and report wording are unchanged.

#### Round 1 test changes

`tests/test_site_today.py` adds 24 cases. No tests were removed. The following existing tests changed.

| Test | Reason |
| --- | --- |
| `test_numbers_removed_at_provider_and_posting_boundaries` | Renamed to `test_contact_numbers_removed_without_losing_urls_or_excerpts` for the corrected contact-only rule. Separate tests now verify unchanged postings, scores, pending picks, notes and Practice text. |
| `test_schema_28_preserves_history_and_rolls_back_all_changes` | Exercise numeric profile and evidence URLs and partial excerpt cleanup on upgrades from 24, 26 and 27. |
| `test_receipts_concurrent_retry_and_undo` | Check that a valid Undo receipt appears only in the matching detail and disappears after use. |
| `test_refuse_stale_undo` | Check that a later change also removes the stale receipt from the detail. |
| `test_saved_alternatives_only_and_contact_fields` | Check the transition to **Add someone**, the shared background label and letter-only initials. |
| `test_delivered_cards_lazy_description_pay_and_evidence` | Verify the demo's posting line and matching résumé excerpt without fact IDs. |
| `test_drawn_job_scores_and_reasons_blind_until_passed` | Verify that cited facts stay hidden during blind Practice and appear after a pass. |

**Round 1 passed review on 2026-12-22.** The review reran the full suite with real sockets and all 1,107 tests passed. It repeated the requisition number check: both saved postings kept their titles and scores after a second fetch. In a browser it checked applying after Later, Undo after a reload, adding someone from **Someone else**, resume excerpts, email copying, Board and Practice. There were no page errors.

## Site 3b · Shared theme

The owner approved the design. Today, Board, Practice and the locked page now share six color sets, the logo, Alegreya, square corners and ruled section headings. The picker remembers the choice across pages and open tabs. **Black Cloud, Red Fire** replaces old light and dark preferences. Keyboard focus stays visible and reduced motion turns off color transitions.

- The site serves its own fonts and supports optional local artwork. All site assets use fixed paths under the existing access rules. No data, schema or API changes were needed.
- Email addresses can break before the @ sign. Copy still puts the plain address on the clipboard.
- Today's count, badge and next job exclude closed picks. A closed card still opens for **I applied** or **Skip**. The reopening button now reads “Last decision: Applied, TITLE at COMPANY”.
- Practice keeps the existing rating controls, shortcuts and blind scoring rules. Descriptions use 18px text with 1.55 line spacing, dropping to 17px on narrow screens.

### Site 3b checks

- Added 25 tests in `tests/test_site_theme.py` for contrast, local assets, missing and invalid files, unlisted and traversing paths, font and reading styles, saved choices, cross-tab updates, focus, copying and the two Today changes. No existing tests changed or were removed.
- The lowest measured text contrast across the six palettes was 4.62 to 1. The offline wheel included all 16 site files byte for byte, including both font subsets and the license.
- All four scripts passed `node --check`. The full suite passed in four parallel groups with separate temporary directories (203, 182, 440 and 307 tests, 1,132 total). The sandbox blocked sockets, so the local run used temporary pipes. A Node check with a simulated browser also exercised Practice ratings by button and keyboard, including Enter to save and Escape to close the picker.
- **Passed review on 2026-12-22.** The review reran the full suite with real sockets and all 1,132 tests passed. In a browser it compared Today, Board, Practice and the locked page with the approved design, with and without local artwork. It checked the picker by mouse and keyboard, the saved choice across pages, an old saved theme, email wrapping, artwork paths and sideways scrolling at 1100 pixels. It also repeated the earlier Today checks. The picker was not checked in two open tabs in a browser; a test covers it. Rollout waits for Site 4.

## Site 4 — Applied, People, Archive and Outcomes

The owner chose a quiet period for applications that go unanswered. Fresh and The void are calculated from dates. The site never asks for a verdict on silence. The service records a separate automatic rejection after the configured time in the void. A late reply moves an archived application directly to In conversation.

- Added the four pages to the shared navigation. Old `/board` links redirect to `/applied` and keep the first-visit fragment. The pages reuse Today’s detail view, evidence, contact controls, description sections and clipboard fallback. A pasted link without a saved opening shows its link and history. Practice stays blind in details and aggregate rates.
- One calendar supplies Today, the Applied badge, Applied, People, the Discord morning count and the private History queue. It compares local dates so the 07:00 notice sees reminders stored for 09:00. It limits each job to one reminder and each person to one follow-up. A posting closing after application leaves reminders intact.
- Five weekdays after applying, reach out if nobody has been messaged. Messaging replaces this with a person follow-up. Snooze moves the reminder two weekdays. `JOBAGENT_FOLLOWUP_DAYS=0` disables both. Applications already present at upgrade keep existing person reminders and never acquire a reach-out reminder.
- News from the company stops reminders. After 14 days without news, even a conversation moves to The void. Offers stay open. The owner’s own messages leave that clock alone. Reach-out reminders end there and person follow-ups can still come due. After another 90 days, the service appends a rejection. Startup catches up, and the daily check rechecks history under the write lock before counting the morning notice. Failures log only the error type. The two periods are configurable and automatic rejection can be disabled.
- Schema 29 adds the upgrade time, pre-upgrade membership, receipts, reminder history and reversals in one transaction. A late match of a pasted link carries its history and snooze to the saved opening. Status updates check the version and append history. Undo restores the reminders they cleared and refuses dependent changes. Reopening stops the 90-day contact cleanup countdown, preserves the original application date and starts a fresh period. Reopened skips return to earlier picks even outside the 14-day window. Delivery history stays intact.
- Pages check for updates once a minute while idle. A conflicting edit shows the current entry. The demo keeps all three picks and includes both reminders, a conversation, a fresh application, the void and every Archive result. All demo links to external services stay closed.

### Where Board actions moved

| Previous action | Where to find it |
| --- | --- |
| Log application, search | Applied has **Log an application**. Applied and Archive search by company, title or person. |
| Check contacts, Check & research | **Find a contact** on an eligible job’s contact card. Existing posting checks, request budgets and the manual lookup restrictions still apply. |
| Review a suggestion, see alternatives, inspect evidence | Open the job. The shared card has **Reviewed**, **Someone else**, **Evidence** and contact history. The job shows application history. |
| Record contact, copy email, open a profile | The shared card has **I reached out** and the channel choices. Applied and People also have profile and email actions. |
| Application stages | Today records **I applied**. A tracked job before application has **Interested** and **I applied** in its detail. Applied has **Update status**. Archive has **Reopen** and **Got a reply**. |
| Update conversation, follow up, snooze, dismiss | **Needs you** on Applied has the immediate actions. **Update** on People has the conversation outcomes, follow-up sent, snooze and dismissal. |
| Correct contact details or suggestions | The card has the email and X editors. **Give feedback** on the card and on People keeps the original correction choices. |
| Counts, conversion rates and breakdowns | Outcomes leads with four totals and weekly bars, followed by all counts and the rates table with numerators and denominators. |

### Site 4 test changes

No existing test was removed. The shared outreach tests moved from `test_outreach_board.py` to `test_outreach.py` with their helper pointed at the replacement tracking handler. The old Board assets and handler were retired.

| Existing test | Reason for the change |
| --- | --- |
| `test_restart_retries_business_days_snooze_and_reply` | The negative check now falls on the previous local day because a reminder is due all day. |
| `test_closed_role_or_terminal_application_no_contact_or_new_labels` | A closed posting keeps an applied job’s reminder. Fixed dates separate that case from final outcomes. |
| `test_multiple_contacts_conversion_and_unique_counts`, `test_external_link_dedup_late_resolution_preserves_events` | Use the version supplied with the job. It now covers contact, decision and timer changes too. |
| `test_one_plain_owner_notice_site_visible_no_repeats`, `test_discord_outage_retries_only_notice` | Read the shared tracking snapshot to check local delivery. |
| `test_upgrade_keeps_delivery_and_owner_history`, `test_schema_28_preserves_history_and_rolls_back_all_changes` | Expect schema 29 while preserving the earlier migration and rollback assertions. |
| `test_loopback_permissions_and_packaged_assets` | Check the new routes and assets. The shared page list also extends `test_all_page_assets_are_served_locally`, `test_explicit_demo_folder` and `test_incomplete_or_invalid_art_is_entirely_absent` to the new pages. |
| `test_pending_practice_scores_also_hidden_from_board_rates` | Verify that opening a tracked job also withholds grades, reasons and gaps. |
| `test_demo_subprocess_isolation_and_fictional_actions` | Select the intended sample contact explicitly and exercise the new groups, badge, status, snooze, reopening and Undo in the isolated demo. |
| `test_delivered_cards_lazy_description_pay_and_evidence`, `test_close_matches_only_when_no_main_and_empty_discord_reason` | Account for the demo reach-out reminder as well as the existing person reminder, including the empty fixture. |
| `test_add_person_contact_and_business_day_reminder` | Check the shared snapshot and all reminders due on the local date. |
| `test_receipts_concurrent_retry_and_undo`, `test_edit_refresh_clear_and_no_provider_numbers`, `test_refetch_requisition_preserves_scored_pending_pick_and_original_text`, `test_separate_card_lifetime_and_event_counts`, `test_shared_person_keeps_details_until_both_jobs_expire` | Read the replacement snapshot for the same decision, privacy, posting and retention checks. |
| `test_no_draft_actions_or_controls_but_old_feedback_readable` | Check the current routes and scripts for retired actions. |

### Site 4 checks

- Added 48 cases in `tests/test_followups.py`. They include the 07:00 Discord send, weekdays and daylight saving, restarts, the two quiet months before an interview request, concurrent automatic checks, late replies, Undo, contact retention, unmatched links, and rollback from schemas 26, 27 and 28. The HTTP path runs from a Today pick through application, contact, follow-up, the void, automatic rejection, late reply, company rejection, reopening and Undo.
- Added six cases in `tests/test_site.py` for navigation, the redirect, shared details, conflicting tabs and rendering the four demo pages with an offline Node harness.
- All four scripts passed `node --check`. The full suite passed in four parallel groups with separate `--basetemp` folders (294, 200, 321 and 371 tests, 1,186 total). Each group reported the existing Discord dependency’s `audioop` deprecation warning. The sandbox blocked sockets. This run used temporary local pipes, removed along with the test folders after the run.
- A separate offline Node check opened the details for seven Applied entries, two People entries and five Archive entries, including a pasted link without a saved posting. Repeated rendering kept the Outcomes table in place.
- The review ran all 1,186 tests with real sockets and checked upgrades from schemas 26 and 28, the owner’s two-month example, the 07:00 count, stale tabs and all pages in a browser. Those checks passed. The review also found the issues below.

### Site 4 — Round 1

- **Got a reply** on In conversation rows and in the opened job records news without losing the current screen, interview or offer. The same rule applies to a reply from the void. A final result ends that stage, so a reply from Archive starts a new conversation. Another screen or interview can be logged on a later local day. Each round restarts the quiet period.
- Outcomes now counts rejections, automatic rejections, withdrawals and acceptances from current results in both totals and rates. Screens, interviews and offers still count once per job across all rounds.
- Removed automatic rejection Undo from Archive and the server. The old reversal left the deadline in the past. **Reopen** starts a fresh period that survives the next daily check. Accepted jobs offer only **Reopen**.
- Submitted jobs on Applied, People and Archive have a normal **Open posting** button. The primary application link remains available before submission. Applied places email and Copy under the reminder text, with the existing clipboard fallback.
- The weekly chart includes zero weeks, ending with the current local week. It shows up to 12 weeks and reports how many applications came earlier. The two short-term counts now read **Applied today** and **Applied this week**.
- Added 11 cases in `tests/test_followups.py` for multiple rounds, replies in and after conversations, current results, historical milestones and the weekly chart. Replaced `test_automatic_undo_restores_pending_person_reminder` with `test_automatic_rejection_requires_reopen_and_stays_fresh_next_run` because automatic rejections now require reopening or recording a reply. Extended `test_tracking_script_renders_demo_without_network` to check the revised buttons, email placement, stage choices, chart and labels.
- All four scripts passed `node --check`. The full suite passed in four parallel groups with separate `--basetemp` folders (294, 200, 321 and 382 tests, 1,197 total). The only warning was the existing Discord dependency’s `audioop` deprecation. The sandbox blocked sockets. A temporary pipe stand-in initially kept a test port reserved after a fixture exited. After correcting the stand-in, the full run passed. The temporary files were removed.
- An additional offline Node check exercised both reminder types. Copy put the bare address on the clipboard, and a blocked clipboard selected the address and showed the Ctrl+C prompt. The check also verified the submitted posting link and the reply button in an open interview.
- **Round 1 passed review on 2026-12-22.** The review reran the full suite with real sockets and all 1,197 tests passed. Its own script checked repeated interviews, replies from the void and Archive, current results in Outcomes, and a reopened application after the next daily run. In a browser it checked every page at 1440 and 1100 pixels, the new buttons, a stale tab and the color choice across two open tabs. Rollout waits for the owner's approval. Inbox work follows it.

## WSL upgrade to schema 29

- The upgrade handles the older unit’s SIGTERM exit, checks nine table counts and distinct applied jobs against the verified backup, and checks the scheduler and saved site port. [Manual recovery](scheduling.md#upgrade-recovery) preserves the upgraded files. The installer copies the updated unit unchanged.
- All 30 upgrade cases passed in two parallel groups. All 1,227 tests passed in four parallel groups (324, 200, 321 and 382) with separate `--basetemp` folders. The sandbox blocked TCP. The suite used temporary pipes after fixing a stale simulated port in the test setup. Warnings concerned `audioop` and fork in a multithreaded process.
- A temporary database created by the earlier schema 26 code with sample jobs upgraded to 29 with all counts intact and no foreign key errors. The site answered on the saved port. A separate rehearsal of the recovery commands refused a mismatched release and restored the matching snapshot while keeping the upgraded database and sidecars. Both used fake service controls.
- **Passed review on 2026-12-22.** The review ran all 1,227 tests with real sockets. It then rehearsed the upgrade on a separate install with sample history, a real systemd user service and its own port. The older unit stopped with exit 143, the backup verified, every count matched, schema 26 moved to 29 and the site answered. A second run changed nothing. A site that failed to answer left the service stopped and printed the recovery steps.

## Site rollout

The owner approved the rollout after Site 4. On 2026-12-22 the live installation moved from schema 26 to 29 in one run.

- The verified backup and the upgraded database had the same row count in all nine checked tables and the same number of applied jobs. There were no foreign key errors.
- The service held its scheduler lock and stayed up without a restart or a warning in its log. All six pages opened in a browser on the live site with no script errors. The old Board address redirects to Applied.
- That day's picks had already gone to Discord under the earlier release, so no second notice was sent. No application was old enough for an automatic rejection.
- The former README is now the [setup guide](setup.md). The new README introduces the project with screenshots of the fictional demo.

Still to check by hand: the first 07:00 notice and its link, the buttons on an earlier Discord card, the health message and practice delivery.

## Site 4b

**Passed review on 2026-12-22 after one round of fixes.** The review ran all 1,262 tests with real sockets and checked every page in a browser at 2560, 1920, 1440 and 1100 pixels. The fixes restored the idle refresh after a click, removed a posting footer with several locations and chose bullets from the text. The owner still needs to look at it on their monitor.

- At 1700px and wider, Today, Applied and Archive show a scrollable list, one selected job and its actions. Applied and Archive open the first visible job unless a selection or a link such as `/applied?job=7` identifies another visible job. A group change keeps the job open. Filtering it out selects the first result. Narrow windows keep inline tracking details.
- The posting uses two columns on wide screens. People pairs contact cards and Outcomes puts the weekly chart and counts beside the rates. The picker uses a small tile in the margin when full-width rows would pass under it. Practice keeps its own reading and rating layout.
- Cards show **Close match** without the gap sentence. Display cleanup joins split parenthesized place lists and drops recognized runs of trailing posting fields. It leaves saved text and evidence intact. The fictional Ribbon Works demo has a longer posting.
- Extended the offline Node harness and the site, Today and follow-up tests. All four scripts passed `node --check`. All 1,246 tests passed in four parallel groups (338, 200, 322 and 386) with separate `--basetemp` folders. The sandbox blocked TCP, so HTTP tests used temporary local pipes. The existing warnings concerned `audioop` and fork in a multithreaded process.
- Checked all six pages in headless Chromium with offline demo responses at 2560×1280, 1920×1080, 1700×900, 1699×900, 1440×900 and 1100×900, plus narrower and shorter windows. No horizontal page overflow or picker collisions appeared at the top or end. Checked column breaks, focus rings, independent pane scrolling, selection, search, a status change, Undo, and typed values through resizing. Synthetic masks verified artwork placement behind the panels.
- The owner reported that all 1,246 tests and browser checks at 2560, 1920, 1440 and 1100 passed. The initial focus check missed that leaving a job button focused prevented the minute refresh from running.

### Site 4b — Round 1

- The minute refresh now runs with a job, action, link or pane focused. It keeps the selected job and contact, restores the matching control without scrolling, and falls back to the list if the control disappears. Editing, open dialogs, the color menu and open disclosures still pause refresh.
- The posting renderer accepts multiple values under a recognized location label only when every value looks like a place or address. A test covers the five-location footer inside a long About section. Ambiguous tails stay visible.
- Sections with at least three lines use bullets when most items are short fragments or single sentences. Introductions ending in a colon, pay ranges, legal text, addresses and multi-sentence prose sections stay in paragraphs. These display changes leave saved text and evidence alone.
- All four scripts passed `node --check`. All 1,262 tests passed in four parallel groups (352, 200, 323 and 387) with separate `--basetemp` folders. The sandbox blocked TCP, so HTTP tests used temporary local pipes. The existing warnings concerned `audioop` and fork in a multithreaded process.
- In headless Chromium at 1699px and 1700px, a full minute elapsed after selecting a demo job. New picks appeared, the selected job moved into **Still to decide**, and its button kept focus. The page, rail and wide list kept their scroll positions. Further refreshes checked the second contact, focus on the rail and the fallback to the list when **Later** disappeared.
- Real TCP and native Tab and Page Down events remain unchecked here. Site 4c warning and scoring changes are deferred.

## Site 4c

**Reviewed on 2026-12-22. All 1,502 tests passed.**

- Criteria version 7 distinguishes review leadership from participation and checks who builds or operates a technical pipeline. Business pipelines, reporting, supervised help and another person's work no longer trigger that ownership limit. Metrics and production model ownership keep their existing rules.
- Scoring and site sections recognize standalone required headings, including bold and colon variants. Affected unshown jobs use the existing recheck queue. The comparison looks for a retired ownership finding or a newly mandatory criterion. A cached pass awaiting review cannot take a slot. The model, cutoffs, sources, freshness and availability checks, and daily limit are unchanged.
- **What matches** shows confirmed checks with cited résumé excerpts. **Worth checking** shows up to three finished gaps, required ones first. One closed disclosure contains unfinished checks. Routine tools alone appear in neither list. Discord and near-miss reports use confirmed gaps without private evidence. Old scores keep unrelated valid warnings when a retired limit is hidden.
- A fictional posting previously held at fit 7 by its Git line passed the normal cutoff with six completed checks under the fake model. Missing review leadership, technical pipeline operation, metrics ownership and production model ownership each still capped fit. The recheck tests cover previous scores, unchanged jobs, closed and stale jobs, low work scores, earlier picks, applications and skips.
- The fictional Oak and Anchor posting in the demo shows a match, a partial gap and four unfinished checks. Headless Chromium checked the disclosure, evidence labels, idle refresh guard and horizontal clearance at 2560, 1920, 1700, 1699, 1440, 1100 and 390 pixels with offline demo responses.
- All four scripts passed `node --check`. All 1,410 tests passed in four parallel groups (388, 200, 428 and 394) with separate `--basetemp` folders. The sandbox blocked TCP, so HTTP tests used temporary local pipes. The existing warnings concerned `audioop` and fork in a multithreaded process.
- Real sockets, live model results and the impact on the owner's saved jobs remain unchecked here. No live recheck or rollout ran.

### Site 4c review follow-up

- The owner confirmed the initial 1,410 tests with real sockets. Comparing saved jobs identified missed technical pipeline duties and delivered close matches that still showed their original scores.
- The pipeline check now follows a build or operating verb through its list of objects in the same clause. Fictional examples cover processing images, model training automation, coordinated duties, commercial pipelines, reporting, indirect assignments and supervised work. Conducting design and code reviews while helping teams make architecture decisions also counts as leadership.
- Nightly triage and `--recheck-misses` start with up to ten affected close matches still on Today. The nightly cap spans discovery pages and restarts. Later stays eligible. The writer repeats the eligibility check in its transaction. Tests cover the local date window, a posting beyond the freshness limit, normal picks, applications, skips, tracking, closed and expired jobs, and a decision during inference.
- A fictional 90-day-old posting delivered 14 days earlier rose from fit 7 to 8 and kept its date and Later choice. Today uses the latest scores and warnings and removes the label only when both cutoffs are met. Other tests cover lower and unchanged fit, the secondary market floor, a full shortlist, failed inference and a failed write. Three fresh jobs still filled the three available seats. Delivery receipts and notices stayed unchanged.
- All 1,502 tests passed in four parallel groups (397, 200, 484 and 421) with separate `--basetemp` folders. `git diff --check` passed. The sandbox blocked TCP, so HTTP fixtures used temporary local pipes. Real sockets, the installed model and private saved jobs remain unchecked for these fixes. No live recheck or rollout ran.

## Site 4d

**Reviewed on 2026-12-22.** The full suite passed again outside the sandbox with real sockets (1,734 tests). On the owner's PC the installed scorer matched the research distributions on 20 of 20 work and 20 of 20 fit examples (largest gap 0.026). It needs about 4.6 GB of graphics memory at ten layers.

**Known gaps.** The earlier degree and clearance rule misjudged some postings even after two corrections. On 1,129 open jobs it blocked 69 (143 with the previous rule). At least 9 of those were preferences or alternatives, and at least 7 postings with a real requirement got through. All 7 blocked jobs that Nemotron had rated received a fit of 1, so the rule rarely decides a pick. In a follow-up sample Nemotron gave a fit of 1 to 20 of 25 degree blocks, but it doesn't treat a missing clearance as disqualifying (fits of 6 and 7 among four missed postings). None of the seven missed postings reached 7/7. Some company boilerplate still appears under **Main requirements**.

**Decision on 2026-12-22.** Degrees belong in **Check first** and never block selection. The clearance rule blocks a pick only when the posting requires a clearance up front.

- Nemotron 3.5 Decision 8B scores complete postings with a private rank-eight layer. Revision 6 alone competes for seats. Earlier scores and delivery receipts stay in schema 29. Undecided jobs on Today upgrade first in place. The new path replaces the 4c criteria-change screen, its separate ten-job close-match recheck and Qwen scoring checkpoints. Historical Qwen scoring remains available for explicit research comparisons.
- Complete every freshness tier before picking from it, order by match odds, and reserve up to 400 attempts across stages and restarts. Defer overlong inputs until they change. The optional reviewer breaks ties only within the same tier and odds. Use four threads in place of the sweep’s six.
- The first build passed 1,528 tests. The owner’s review identified the need for the exact private rating scales, better credential and evidence checks, duplicate handling and a separate stretch.

### Site 4d review follow-up

- Installation now requires a private labels file. The installer saves it and the layer with mode 600 and verifies their fingerprints on every start. The reference check reports mode agreement and the largest probability difference separately for work and fit. Fictional tests compare the request bytes and arithmetic to the sweep, including the 95% agreement boundary.
- Use work 7 and fit 7 everywhere by default. Compare normalized titles, locations and similar posting text across company names and boards. Prefer direct employer pages and earlier postings. Separate different duties at import, and exclude copies of deliveries, applications and skips when filling seats.
- Deliver up to three picks and one verified **Stretch** with work ≥ 8, fit 6 and P(fit ≥ 7) ≥ 30%. The additional job has its own receipt, card label and count in the morning notice. The demo shows a fictional stretch.
- Preferred headings, including inline sections, degree alternatives and optional credentials stay out of blocking decisions. Require clear evidence that a clearance must already be held. Use location and explicit working arrangements for job mode. Fictional tests cover one-paragraph postings and a high score with a preferred graduate degree.
- Send Qwen up to ten substantive requirements and duties in batches of six. Order facts by relevance, check citations and retrieved alternatives for a shared skill or distinctive term, and show at most five specific matches with at most two uses of each fact. Prioritize factual warnings ahead of model concerns. Qwen has no effect on scores or delivery.
- Keep fetching boards during a scoring outage and retry Nemotron until 06:30 Pacific. Keep only the latest run’s sanitized server diagnostics. A 30-second GPU recovery timeout is informational. Qwen uses a separate free-memory check set to 5,000 MiB, matching Nemotron’s threshold. Record pending notes and their cause in health. Allow up to 20 jobs before 06:45.
- On 2026-12-22 all 1,639 tests passed with one pytest runner under `nice -n 19 ionice -c3`. The only warning was the existing Discord dependency’s `audioop` deprecation. `git diff --check` passed.
- This sandbox denied TCP sockets. HTTP fixtures used a temporary local pipe transport outside the repository. Live Discord, real sockets, CUDA memory behavior and the private reference set remain unchecked here. No installation, private scoring, or live service run took place.

### One-time release of undecided Qwen picks

**Reviewed on 2026-12-22.** Release and undo restored a copy of the inventory exactly.

- Added `jobagent site release-undecided` to preview the count. With `--yes`, the command moves pre-revision-6 deliveries into one private `runs` row. It preserves the original receipts for `--undo --yes`, old Discord buttons and Practice exclusions. Undo skips jobs picked again, decided or tracked since release. No schema, feedback or preference changes are needed.
- Stretch receipts lack a revision, so the command uses the score history at delivery. An earlier Later action or contact by itself leaves the job eligible. Applications, skips, tracking, People and follow-ups stay in place.
- Nemotron checks eligible returns first. The best qualifying match by odds can take one of three regular seats each day. Existing age, link, credential, duplicate and eligibility checks still apply. Today labels a return **Second look** with the original date and says “New jobs arrive at 7:00 AM.” when nothing remains to decide.
- Fictional tests cover the revision boundary, exact undo, repeated commands, old Discord decisions, a skip during inference, contact reminders, blind sampling, duplicate copies, failed links, daily seats, notice counts and the Today display.
- On 2026-12-22 all 1,655 tests passed with a single pytest runner under `nice -n 19 ionice -c3`. The only warning was Discord’s existing `audioop` deprecation. `git diff --check` passed.
- The sandbox blocked TCP, so HTTP fixtures used temporary local pipes. Real sockets, a live browser, Discord, the installed models and the private inventory remain unchecked. No live release or undo ran.

### Site 4d final review fixes

**Reviewed on 2026-12-22.** See the known gaps at the top of this section.

- The installer accepts extra training metadata alongside the required heads, rank and snapshot. Both tasks still pass the same shape, field and numeric checks.
- Model notes are off by default because they paired some job requirements with unrelated résumé lines. In `selection.notes = "rules"`, Today quotes up to six main requirements or duties and computes at most three checks when the job opens. It ignores stored model claims. The nightly run skips Qwen and pending-note notices. The opt-in `"model"` path keeps the limited batches, citation checks and health reporting.
- Both modes filter boilerplate and list numbers before choosing lines. Postings without headings use their own sentences. A shared table of fictional cases exercises preferences, equivalent experience, alternative degrees, ambiguous credentials and clearance requirements in separate clauses. Unclear requirements prompt a question and leave the score eligible.
- Decode company names and titles at intake and on saved displays. Preserve feed keys, prior aliases and scores. With `selection.include_freelance_gigs = false`, exclude explicit freelance AI training or output review and count `freelance_gig` in coverage.
- On 2026-12-22 all 1,734 tests passed with one pytest process under `nice -n 19 ionice -c3`. The only warning was the existing Discord dependency’s `audioop` deprecation. `git diff --check` passed.
- The sandbox denied TCP sockets. The HTTP fixtures used temporary local pipes outside the repository. Real sockets, a live browser, Discord, the private layer and postings, and GPU inference remain unchecked. No live installation or scoring ran.

## Site 4e

**Reviewed on 2026-12-22.** The owner chose nationwide office searches. On a private copy with saved and cached postings, 1,731 passed every filter compared with 1,173 before the change. The first version dropped 67 previously eligible jobs. After the fixes below only one is still out, and its label limits it to another state.

- The shipped location scope accepts on-site and hybrid jobs anywhere in the US. Remote eligibility depends on explicit residence restrictions and state-only labels. A remote city prompts a check when residence is unclear. An available US office still qualifies. Existing metro and radius configurations remain supported.
- Shared checks resolve US offices and state lists, foreign code collisions and missing location evidence. The $80,000 annual base-pay floor uses eligible sites. Today and the CLI show US locations first, including known work arrangements. Coverage counts outside and uncertain jobs separately.
- HiringCafe uses the United States for each hybrid/on-site search. Its remote searches and budgets are unchanged. FreeHire and Headcount already search nationally, Himalayas uses US remote and time-zone restrictions, Next Play searches by title and the direct boards have no metro filter.
- Fictional cache tests verify that earlier location exclusions can enter the next import without a request. The same posting in three US cities produces identical Nemotron inputs and match odds. Schema 29, score revision 6, freshness order, the 400-job cap, three seats, stretch and second looks are unchanged.
- On 2026-12-22 all 1,856 tests passed in one pytest process started with `nice -n 19 ionice -c3`. The only warning was the existing Discord dependency’s `audioop` deprecation. `git diff --check` passed.
- The sandbox denied TCP sockets, so fake HTTP servers used temporary local pipes outside the repository. Real sockets, live feeds, a browser, Discord, private inventory counts and GPU scoring remain unchecked. No live import or service restart ran.

### Degree and clearance decision

**Reviewed on 2026-12-22.** The degree reminders read correctly on a sample of private postings. The first clearance rule matched 43 of 67 hand-labeled postings, which led to the field fixes below.

- Removed the degree floor, cross-line education route checks and nearby wording lookup. Nemotron judges fit. A higher degree appears first under **Check first**, with distinct wording for requests, preferences and uncertain requirements. Keep the existing experience, licensing and exact graduation-date checks.
- Evaluate each clearance clause separately. An offer to sponsor or accept the ability to obtain a clearance gets a reminder. A separate requirement for a current clearance still blocks selection. Conditional wording prompts a question.
- Selection rechecks regular, stretch and reserved candidates against the posting. Tests cover stale blocks, newly required clearances, unchanged revision 6 scores and preserved receipts. No schema change or rescore is needed.
- The spec, setup instructions, public examples and 4e notes describe eligibility without attributing personal qualifications or residence to anyone.
- All 1,848 tests passed with one pytest process under `nice -n 19 ionice -c3`, including a 59-case wording table. The only warning was the Discord dependency’s `audioop` deprecation. `git diff --check` passed.
- TCP sockets were unavailable in the sandbox. Fake HTTP fixtures used temporary local pipes. Real sockets, live browser rendering, Discord, private postings and profiles, and live model scoring remain unchecked. No live rescore, database migration or service restart ran.

### Site 4e review fixes

**Reviewed on 2026-12-22.** All previously eligible offices and remote city jobs returned. New York City labels, US options alongside Canada and nationwide work authorization needed the follow-up below.

- A plain US city counts as an office even when the description mentions remote work. Only a fully remote role with a residence limit that rules out the supported region can override a plain city. Conditional statements do not set work mode.
- Remote city labels retain the city and state on Today. When residence is unclear, **Check first** asks whether the person can live elsewhere. State-only labels, explicit residence rules, distance limits and complete lists of approved states still guide selection.
- Accept city and county pairs, state codes before cities and known cities in building labels. Nationwide and multiple-state remote listings can use explicit US pay or US work authorization as evidence. Foreign island names no longer supply a false state or country match.
- Fictional regression tests cover office eligibility, mixed office and remote labels, and selection and display with unchanged saved scores.
- All 1,920 tests passed in one pytest process under `nice -n 19 ionice -c3`. The only warning was the existing Discord dependency’s `audioop` deprecation. `git diff --check` passed.
- TCP sockets were unavailable in the sandbox. Fake HTTP fixtures used temporary local pipes. Real sockets, live feeds, browser rendering, Discord delivery and the effect on private inventory counts remain unchecked. No live import, rescore or service restart ran.

### Clearance field review fixes

**Reviewed on 2026-12-22.** The rule matches 62 of the 67 hand-labeled postings. The five misses are mostly postings that name both a current clearance and permission to obtain one.

- Read a clearance label and its next value as one statement, including bullets and flattened fields. Keep the original wording for evidence. A new clearance field ends a preferred section.
- Distinguish an existing clearance from eligibility, sponsorship and permission to obtain one. An existing level still takes precedence over a later upgrade. A named type with no clearance required to start gets the obtain reminder. Ask only about conditional requirements.
- Ignore negative values, preferences, unrelated uses and application instructions. Require degree context for MSc so a mail stop cannot trigger a graduate degree note.
- The fictional wording table checks fresh scoring, selection with a stored assessment and the note shown under **Check first**.
- All 1,987 tests passed with one pytest process under `nice -n 19 ionice -c3`, including 126 credential cases. A separate check of the 106 clearance-related examples without an added requirements heading gave the same results. The only warning was the existing Discord dependency’s `audioop` deprecation. `git diff --check` passed.
- TCP sockets were unavailable in the sandbox, so fake HTTP fixtures used temporary local pipes. Private postings, real sockets, live scoring, browser rendering and Discord delivery remain unchecked. No live rescore or service restart ran.

### Site 4e and clearance review follow-up

- Remote city and state pairs for New York and Washington, DC keep the city reminder. A state-only remote label still follows the residence rule. Honor a general approved list before a narrower hourly list, US options alongside Canada and nationwide work authorization for any employer.
- Recognize a spaced T S/SCI level and separate a clearance requirement from the next commute clause in flattened postings. All 482 location and scorer tests passed before starting Site 4f.

## Site 4f

**Reviewed on 2026-12-22.** On private postings the matcher agreed with an independent reference except for one entry in the private file, which was corrected. All 2,060 tests passed again in two halves, and the demo pages passed the browser check.

- Added private employer and industry exclusions on 2026-12-22. See [setup](setup.md#exclude-employers-and-industries) for the file format. A missing file leaves all employers eligible for the normal checks. Invalid rules stop the run without printing the private entries.
- Check names and posting text before scoring, new Practice draws and selection, including previously scored candidates and stretch jobs. Preserve existing deliveries, saved scores and application history. Skip excluded employer boards and contact requests.
- Exceptions apply across groups. A weak mention quotes only the matched posting text under **Check first**. Nightly health and coverage give a single count including current cached records rejected before import.
- On 5,000 fictional postings of about 4,800 characters with one rule group and a weak mention in every fifth posting, the compiled matcher took 0.37 seconds. No real exclusions or inventory were used.
- All 2,060 tests passed in one pytest process under `nice -n 19 ionice -c3`. The only warning was the existing Discord dependency’s `audioop` deprecation. `git diff --check` passed. Schema 29 and score revision 6 are unchanged.
- The sandbox denied TCP sockets. Fake HTTP fixtures used temporary local pipes outside the repository. Real sockets, live feeds and contact providers, browser rendering, Discord delivery, GPU scoring and private inventory remain unchecked. No live import or service restart ran.

## Site 4g

**Reviewed on 2026-12-23.** Through systemd on the owner's PC, the previous release failed to read free graphics memory and this one succeeded. All 2,093 tests passed again in two halves with real sockets. After going live, a full rating of a fictional job through systemd loaded the model, returned both scores and released the graphics memory in 22 seconds.

**When scoring can't start, 2026-12-23.** The WSL user service can have a shorter `PATH` than the terminal. Nemotron now tries `nvidia-smi` on that path first, then the executable in `/usr/lib/wsl/lib`. A missing tool and a failed memory reading give different reasons.

- Added `jobagent scorer check --quick` to validate the installed files and read free GPU memory without loading the model. Low memory gives a note. After verifying the service, the [upgrade](scheduling.md#upgrade-an-installed-service) checks scoring through systemd. A failure or timeout warns and leaves the release running.
- A scoring failure now reaches the owner in the one daily notice with the site link and any picks, stretches or follow-ups. Restart tests cover both the new notice and the old plain failure message.
- A full manual `triage` for the same local date clears the recorded failure from Today and health, including at the 400-job cap. The run keeps `original_scoring_failure`. Nightly retries, limited runs, rechecks and another scorer outage leave the warning alone.
- All 636 affected tests passed, then all 2,081 tests passed in one full run under `nice -n 19 ionice -c3`. Four deprecation warnings covered Discord's `audioop` import and Python's `fork()` in three scheduler restart tests. `git diff --check` passed. Schema 29, scores, selection and prompts are unchanged.
- The sandbox blocked TCP. Temporary local pipes carried the fake HTTP traffic and event loop wakeups. The WSL comparison across releases, real GPU readings and live Discord delivery remain unchecked. No live upgrade, service restart or manual scoring ran.

### Site 4g display follow-up

**2026-12-23.** Today and the tracker now read `master_resume.yaml` beside `agent.db`. The old site looked beside `config.yaml`, which hid **Check first** notes when the two folders differed.

- If the profile is missing or unreadable, keep clearance reminders and explain which comparisons were skipped. The explanation uses one of the three available lines. A degree offered in place of experience gives no warning. A higher degree the posting asks for still does.
- Tested both detail pages through `SiteServer` with separate folders and a valid, missing or malformed fictional profile. Stored scores stayed unchanged. The display fixes leave selection and eligibility alone.
- All 817 affected tests passed, followed by all 2,093 tests in one full run under `nice -n 19 ionice -c3`. The same four deprecation warnings appeared. `git diff --check` passed.
- The sandbox blocked TCP, so the fake HTTP servers and event loop used temporary local pipes. The live site, private profile, browser rendering and real TCP connections remain unchecked. No deployment or live rescore ran.

## Site 4h

**Pay ranges in words and quiet tool notes, 2026-12-24.** A posting with base pay between $70,000 and $120,000 now clears the $80,000 floor and shows both amounts on Today and in the application.

- Read “between”, “up to” and “and up to” as ranges when the amounts and units agree with the rules below. Keep bonuses, commission and equity separate. On read, use the posting range for a matching saved lower amount and any matching upper amount in the same region. Leave stored rows and open-ended bands alone.
- Added [quiet tools](setup.md#requirements-and-freelance-work) for both notes modes. Excel, spreadsheets and Tableau give no missing-tool warning. Separate Power BI requirements, ownership and uncertain credentials still get checked. Changing the tool groups refreshes eligible model notes under the existing nightly limits.
- Before review, compared 240 fictional ranges with their dash equivalents, including units on both amounts, regional labels and foreign currencies. All agreed. Extended the existing experience tests to pin the five-year limit. Schema 29, scoring, prompts and selection order are unchanged.
- All 954 affected tests passed, followed by all 2,144 tests in one full run under `nice -n 19 ionice -c3`. Four existing deprecation warnings covered Discord's `audioop` import and three scheduler restart tests using `fork()`. `git diff --check` passed.
- The sandbox blocked TCP, so fake HTTP traffic and event loop wakeups used temporary local pipes. Private data, real TCP, live models and browser rendering were not checked. No deployment ran.

**Review round 1, 2026-12-24.** The owner's comparison found 42 changed pay labels and no changed floor decisions. Of 39 distinct joined sentences, 38 were correct.

- Keep the monthly education contribution separate from the lifetime cap. Bare “up to” needs “from” or pay wording in the same clause. Worded ranges require compatible periods and a higher second amount no more than five times the first. Dash and “to” ranges keep their existing rules.
- Strip the surrounding sentence from pay regions. Both worded and dashed Ohio ranges show $79,000 to $119,000 for Barberton, US. An Oregon job excludes the Ohio range. When a repair would hide previously listed pay, apply the regional checks to the original saved amounts instead.
- Compared 27 rejected joins with the pre-4h reader on fictional examples. All returned the same bands.
- All 513 affected tests passed, followed by all 2,156 tests in one full run under `nice -n 19 ionice -c3`. The same four deprecation warnings appeared. The sandbox still required temporary local pipes. `git diff --check` passed.

**Review round 2, 2026-12-24.** The owner confirmed both round 1 fixes and found 12 saved postings with incorrect or missing pay after the region cleanup.

- Clean sentence wording only for a single place. Keep the earlier wording for groups of places and use the earlier region reader when recovering missing labels beside those groups. State lists in regional pay are still not interpreted.
- Checked all 50 state names individually and all 2,450 ordered pairs of distinct states separated by a comma. Single states kept the cleanup. Every pair kept its pre-4h wording.
- Checked the three-line example against `6d32a0a`. The New York and US-remote jobs both kept $244,850 to $321,366. Short and full labels and floor decisions agreed in all 40 comparisons across four location spellings and five floors.
- All 523 affected tests passed, followed by all 2,166 tests in one full run under `nice -n 19 ionice -c3`. The same four deprecation warnings appeared. `git diff --check` passed. The sandbox used temporary local pipes for the HTTP fixtures and event loop. The 12 private postings remain unchecked after this fix.

**Pay region follow-up, 2026-12-24.** When a clause starts just after “and”, “plus” or “with”, use the earlier region reader so the last state in a list doesn't get the whole range. The previous line already reaches the reader intact. State lists are still not interpreted.

- In the “and Washington” example, New York and Miami both keep $85,000 to $110,000 and clear the $80,000 floor with or without saved bands. Across four conjunctions and three floors, all 192 comparisons of short and full labels and floor decisions for dashed and worded ranges matched the dashed form at `6d32a0a`.
- All 535 affected tests passed, followed by all 2,178 tests in one full run under `nice -n 19 ionice -c3`. The same four deprecation warnings appeared. `git diff --check` passed. The sandbox used temporary local pipes for HTTP fixtures and the event loop. Private postings and real TCP remain unchecked.

**Pay from posting text, 2026-12-24.** Use the cleaned pay label only when it resolves to a state. Keep the earlier wording for cities and longer phrases so “position based in Virginia” cannot become a fictitious town.

- With no saved bands, Richmond and Raleigh show $95,000 to $120,000 and clear the $80,000 floor. Both show $60,000 to $75,000 and fall below the floor for the lower range. South San Francisco shows $110,000 to $150,000. All five results matched `6d32a0a` for both short and full labels.
- Updated city and foreign label expectations. The tests still check that California, Toronto and Canada pay stays off an Ohio job. Saved bands still use the city and state checks to distinguish one place from a list.
- All 540 affected tests passed, followed by all 2,183 tests in one full run under `nice -n 19 ionice -c3`. The same four deprecation warnings appeared. `git diff --check` passed. The sandbox used temporary local pipes for HTTP fixtures and the event loop. The 14 private postings and real TCP remain unchecked here.

**Reviewed on 2026-12-24.** Compared the pay label and floor result for all 9,414 saved and cached postings with the previous release, once with saved pay and once from the posting text alone. With saved pay, 19 labels changed, no posting lost its pay and no floor decision changed. From text alone, no posting lost its pay and five floor decisions changed. Four postings that had been dropped by mistake now pass, and one now correctly falls below the floor. Excel, spreadsheet and Tableau notes are gone from the 112 scored postings, and no other note was lost. All 2,183 tests passed again in two halves with real sockets. After going live, every page opened in a browser without errors.

## Final scoring check

**One pass over the sealed jobs, 2026-12-25.** The live Nemotron scorer rated the 88 held-out jobs once, after a rehearsal on the 39 development jobs. The plan and scripts were fixed first. Of 24 approvals 15 were good, and it found 15 of 31 good jobs. See the [full table](scoring-research.md#final-check-on-held-out-employers). No scorer, setting or database changed. This check should have run before Nemotron went live on 2026-12-22. The 88 jobs can no longer serve as an unseen test.

## Site 4i

**Openings we can't confirm and recruiter posts, 2026-12-25.** The [link rules](setup.md#save-the-daily-shortlist) let a regular pick fill a seat after a blocked or unclear check. The supplied settings require a known posting date within 72 hours of reservation and at least 75% match odds. Omit `selection.unconfirmed` to require confirmation for every seat.

- Selection, preview, discovery and delivery use the same eligibility rule as earlier picks on Today and the notes queue. Store each reservation time in the existing nightly inference checkpoint. A second block at 07:00 keeps the seat. A closure or general careers redirect frees it for a replacement. Confirmed copies win, and stretches and second looks still need confirmation.
- Both notes modes show the unconfirmed opening first and the recruiter reminder next, with room for three requirement checks. Quote the posting sentence when available. A staffing or recruitment company name can trigger the reminder alone. The normal 14-day Today window, link check waits, scores, prompts, Discord notice and schema 29 are unchanged.
- Replayed two fictional nights in temporary databases. With the setting omitted each delivered one pick. With it enabled both reserved three and delivered three and two respectively after one morning closure. Checked all three recruiter reminders five days later. One quoted the client sentence and two came from the agency name alone. The ordinary mention of clients gave no warning.
- All 1,327 tests in 19 affected files passed, followed by all 2,267 tests in one full run under `nice -n 19 ionice -c3`. Four existing deprecation warnings covered Discord's `audioop` import and three scheduler restart tests using `fork()`. `git diff --check` passed.
- The sandbox blocked sockets, so fake HTTP traffic and event loop wakeups used temporary local pipes. Tests exercised the site renderer with a simulated DOM. Real TCP and browser rendering were left to review.

**Review round 1, 2026-12-25.** Review confirmed the link rules on a private replay of recent nights. The recruiter notes that appeared were correct, but some hiring language was missed. This round leaves the link rules unchanged.

- Recognize more client hiring, partnership and recruiting phrases. Prefer one sentence about the client or employer over the posting company's own agency description. A name ending in “Resourcing” also qualifies without a quote. Keep the note text, order and three requirement checks.
- Checked 11 fictional 20,000-character postings with repeated near matches. None triggered a note. Each averaged under 4 ms across ten runs here.
- All 348 tests in `tests/test_site_today.py` and `tests/test_live_feedback.py` passed under `nice -n 19 ionice -c3` with one existing Discord `audioop` warning. Local HTTP fixtures used temporary pipes. `git diff --check` passed.

**Reviewed, 2026-12-25.** All 2,302 tests passed with real local sockets. In a private replay of the last two nights, unconfirmed matches of 87% to 97% took two of the three seats each night. They replaced confirmed matches of 62% to 72% and one seat that would have been empty. The confirmed first pick stayed in place both nights. All 39 recruiter notes across the saved postings were read and correct. Both notes were checked on the real page in a browser.

**Live, 2026-12-25 15:25 PST.** Commit `5313ca8` runs in the service on schema 29 with every record count unchanged. Every live page opened without errors. No live pick has used the new rule yet. The 02:00 run on 2026-12-26 is the first that can.

## Site 4j

**Nights that go wrong, 2026-12-25.** Ratings time out after 60 seconds. Two stalls stop the run. Nightly counts survive restarts. Bad rows and failed boards stay isolated. Verified stretches and due follow-ups can still go out. Fixed missing warnings, stale link checks on waiting jobs and two Today display bugs.

- Site saves work during screening. Each tick reuses posting checks and reads decisions again. Review confirmed all 2,334 tests with real sockets and identical results on 5,983 private postings. One pass fell from 11.5 to 9.3 seconds. The first generated test used short postings and overstated the gain.

**Review round 1, 2026-12-25.** A storage error during search is recorded, reported and retried. The ready pick still goes out at 07:00. Next Play keeps its own failures isolated.

- Skip unrelated sentences when checking exclusions. Keep Unicode matches and the original reminder text. Skip unnecessary location, pay and duty checks.
- Generated 6,000 postings (1,994 current) with 5,224–7,499 characters and 76–102 sentences or bullets. The median posting used 9 of 12 exclusion keywords. Three-pass medians went from 10.326 seconds at `8b200c6` to 5.305 seconds. The 48.6% reduction falls just short of half.
- Decisions, reasons, mentions, locations, pay, experience, duties, sections and recruiter notes all matched. All 1,080 affected tests passed, then all 2,341 tests in two halves (1,392 and 949). This sandbox used temporary pipes for HTTP fixtures and event loop wakeups. Each half had one existing Discord warning.
- The [seven deferrals](specs/site-first.md#nights-that-go-wrong) stand.

**Reviewed, 2026-12-25.** All 2,341 tests passed with real local sockets. On a private copy of the 5,983 saved postings, every decision, location, pay label, experience value, section, duty and recruiter note matched the previous version. One pass took 7.5 seconds, down from 11.5. That is about a third less, short of the half this milestone aimed for. A save during a pass took 0.02 seconds. Before, it failed after 5.

Simulated three nights with 30 fictional jobs each. A scorer frozen all night was restarted 16 times until 06:16 and the notice named the timeout. The previous version said "No matches today". A scorer that recovered at 03:00 saved 26 scores, up from 18. One posting that always froze cost two minutes and the other 29 were scored.

**Live, 2026-12-25 16:20 PST.** Commit `271cb9e` runs in the service on schema 29 with every record count unchanged. Every live page opened without errors and both display fixes show. The first night on it is 2026-12-26.

## Site 4k

**Nightly backups, 2026-12-25.** The service saves a private copy before search and keeps seven dates. Failed copies retry after 15 minutes. Today reads the saved results. The CLI lists copies, previews a restore and restores with `--yes`.

- All 2,400 tests passed in review with local sockets, 59 of them for backups.
- Review added two fixes. Today now mentions backups that have failed since the first night. An interrupted first use no longer leaves the folder refused.
- Rehearsed on a private copy of the live data. A copy took 0.1 seconds. Eight copies made during constant saves all worked and no save waited. After the whole data folder was deleted, the restore brought back all 44 tables and every private file unchanged. Restoring over a working database kept the replaced one.

**Live, 2026-12-25 18:45 PST.** Commit `1710535` runs in the service on schema 29 with every record count unchanged. The service made its first copy within seconds of starting. Restored to a private folder, all 44 tables and 16 private files matched. A restore over the live database was refused while the service ran. Every live page opened without errors. The first copy made on schedule is due after 02:00 on 2026-12-26.

## Site 4l

**Contacts that show up, 2026-12-26.** Monid runs and polls wait up to 20 seconds. Contact matching reads both Exa date formats, excludes unfinished work and degrees from shared history, and uses private employer aliases. The scorer profile stays unchanged.

- Ran `pytest -q tests/test_contacts.py tests/test_contact_contracts.py tests/test_contact_ranking.py` offline. The new cases exposed 24 failures before the fix. All 95 tests passed afterward. `git diff --check` passed.
- `tests/contact_scenarios.py` produced identical output before and after across 40 jobs and 116 requests. Both runs returned 25 useful contacts, 24 preferred first choices, 16 abstentions and six shared affiliations.
- Corrected Monid search titles split before the last spaced em dash. All 102 contact tests passed and the 40 scenario totals stayed unchanged.
- Added support for Monid's verified email with a matching employer name and exact domain. All 119 contact tests passed offline and the 40 scenario totals stayed unchanged.

**Reviewed, 2026-12-26.** All 2,445 tests passed with real local sockets. One real search saved from the owner's PC was replayed through the new code. Exa returned eight people and four became usable. All eight had been rejected before. Two of the ten Monid people had a split headline and now show the right employer. With a past job renamed to one of the owner's employers, each of the four usable people reached the card with that employer listed. A company with a similar name did not match. The scorer reads the same profile with and without the new field.

**Live, 2026-12-26 09:46 PST.** Commit `d292b50` runs in the service on schema 29 with every record count unchanged. A saved real search went through the live code and filled in the contact for one of the day's picks, confirmed by Monid and Exa. Two email lookups followed. One ran past 20 seconds and one returned a verified address in 2.9. Every live page opened without errors. The first morning run with the longer wait is 2026-12-27.

**Email fix live, 2026-12-26.** The verified address from the go-live check had been refused, because Monid's reply no longer uses the field names the reader expected. After the fix all 2,462 tests passed. Commit `58b0b6b` runs in the service with every record count unchanged. The saved reply passed the new checks and the address shows on that pick's card.

## Site 4m

**Contacts at the right level and deal-focused jobs, 2026-12-26.** Named hiring managers come first. Saved cards explain seniority, state differences and unconfirmed teams. Confirmed main picks qualify at any posting age. Pasted jobs keep the seven-day limit. Freshness order, statistics and request caps stay the same.

The title screen runs before scoring and at selection. It covers pending picks and stretches. Past deliveries and applications keep their history. Discovery skips the corporate development phrase. Both notes modes can quote one notice about substantial deal work. Scores, prompts and the schema are unchanged.

**Fictional replay.** Compared all 40 jobs before and after. All 25 suggestions were useful. There were zero false suggestions. The same 24 jobs got their preferred first choice. There were 16 abstentions, six shared affiliations and 116 replay calls. Only the category count changed, from 25 to 23 matches against the frozen judgments. In `small founder`, Head of Analytics became a senior leader. In `engineering`, ML Lead became a colleague with an unconfirmed team. Neither person changed.

**Existing tests changed.** These are the original test names.

- `test_fixed_judgments` checks both new categories against the unchanged replay.
- `test_no_request_for_undated_older_skipped_unverified_or_missing_receipt` keeps the refusals that still apply. New tests cover undated and older picks.
- `test_existing_cache_cannot_extend_outreach_window` keeps an eligible cached pick past day seven.
- `test_warm_only_researches_delivered_fresh_receipts` includes older main picks.
- `test_contact_only_on_fresh_main_picks_and_both_interactions_are_private` allows the older pick and keeps the privacy checks.
- `test_review_cannot_promote_fallback_or_undated_above_fresh` checks the new labels and eligibility at the same ranks.
- `test_track_queries_and_deny_terms` excludes Corporate Development Associate.
- `test_acquisition_duties_can_qualify_for_corporate_development` checks the exclusion and the original match without the rule.
- `test_search_plan_covers_both_scopes_for_each_phrase_and_respects_policy` drops corporate development from both searches.
- `test_missing_experience_searches_rotate_without_displacing_targeted_queries_or_details` drops that phrase from the rotation.
- `test_all_title_branches_fit_both_languages` checks that neither fallback feed searches for it.

**Verification.** All 785 tests in the affected files passed. The full suite ran once. All 2,557 tests passed with five deprecation warnings. Tests ran one invocation at a time under `nice -n 19 ionice -c3`. The sandbox used temporary local pipes for event loop wakeups and HTTP fixtures. `git diff --check` passed.

**Deferred checks.** Real sockets and live providers were outside this offline run.

**Review.** A read-only replay on the owner's PC matched the intended titles and no others. The notice appeared only on postings with a large investor relations section. A replay with invented people put a local manager ahead of a distant or more senior person. All 2,557 tests passed again.

**Live.** Running on the owner's PC since 2026-12-26. Record counts stayed the same. Every page opened without errors. The first nightly run with these rules is 2026-12-27.

## Site 4n

**Job posters, recruiter jobs and people abroad, 2026-12-27.** Schema 30 adds a nullable poster to the link check. The existing LinkedIn response can supply one person. A failed check of the same URL keeps the original expiry. A new URL drops the poster. The upgrade from 29 kept every other row and value. Tests restored backups from both versions. The WSL upgrade also checks the counts for link checks and contact cards.

The poster takes priority over cached suggestions. Both people searches are skipped. One capped email lookup can still run. A poster can appear on several jobs. The site and Discord flag earlier contact elsewhere. A dismissal applies to that job. Cleanup removes the profile URL and keeps a hash for matching the dismissal.

The recruiter notice and the contact search use the same evidence. Without a poster, only an agency recruiter or recruitment consultant covering the function qualifies. The card asks who the employer is and what they need first. People abroad are left out. Conflicting US evidence, named managers and posters get a warning instead. Job location filters, scoring, pick order and caps are unchanged.

Monid email runs and status checks get 60 seconds each. Other waits are unchanged. A test held the email result until the morning notice went out. The worker then saved the address.

**Fictional replay.** All 25 suggestions were useful. There were zero false suggestions and zero duplicates. All 24 answerable jobs kept their preferred choice. The other 16 had no suggestion. The 40 cases used 116 simulated calls.

**Existing tests changed.** These names refer to the original tests.

| Test or fixture | Reason |
| --- | --- |
| `test_upgrade_preserves_old_applied_and_resolved_destination` | Give the old link check a null poster. |
| `test_score_pass_explains_cached_outcome_without_rechecking_or_leaking_text` | Give the cached checks null posters. |
| `test_recent_review_uses_current_shortfall_not_one_day_and_makes_no_calls` | Give the unverified check a null poster. |
| `test_legacy_403_recovers_in_preview_without_rescoring_or_consuming_a_pick` | Give the blocked check a null poster. |
| `test_known_older_opening_overrules_recent_update_and_active_cache` | Give the active checks null posters. |
| `test_no_returning_pass_leaves_three_fresh_seats` | Give the closed check a null poster. |
| `test_unshown_eligible_examples_only_no_repeat_or_extra_search` | Give the closed check a null poster. |
| `test_only_visible_undecided_jobs_can_upgrade` | Give the blocked checks null posters. |
| `test_decision_during_close_match_inference_wins` | Give the closed checks null posters. |
| `suggestions` and `delivered` fixtures | Keep the existing people searches by using null posters. |
| `test_upgrade_keeps_delivery_and_owner_history` | Expect schema 30 after the delivery upgrade. |
| `test_upgrade_keeps_old_applications_and_rolls_back` | Expect schema 30 after the application upgrade. |
| `test_schema_28_preserves_history_and_rolls_back_all_changes` | Expect schema 30 after the card upgrade. |
| `test_upgrade_from_26_to_29` | Renamed to `test_upgrade_from_26_to_30`. Verify the new version and both added table counts. |
| `test_other_supported_schemas_and_growth` and the `install` fixture | Exercise version 29 without the poster column. Keep the current version case. |
| `test_loss_or_changed_application_count_blocks_restart` | Confirm that a failed verification leaves schema 30 in place. |

**Hand checks deferred.** Read one real public LinkedIn posting on the owner’s PC. Check live provider timing and real sockets there. This session used only offline fixtures. No service or owner database was changed.

**Verification.** The affected run passed 979 tests. The final focused run passed 348. The full suite ran once. All 2,642 tests passed with five existing deprecation warnings for `audioop` and `fork()`. Each test command ran separately under `nice -n 19 ionice -c3`. Temporary pipes handled event loop wakeups and local HTTP fixtures. `git diff --check` passed.

**Review.** The new reader found the poster on two real LinkedIn postings on the owner's PC. A rehearsal upgrade on a database copy changed no existing value. Recruiter detection over 2,454 recent postings gained one correct match and lost none. All 2,642 tests passed again.

**Live.** Running on the owner's PC since 2026-12-27 with schema 30. Record counts stayed the same and every page opened without errors. The first nightly run with these rules is 2026-12-28.

## Site 4o

**Openings checked on the company's own site, 2026-12-28.** Schema 31 adds company checks, saved sites and daily request counts. The upgrade test from 30 compared every old row and value. The scorer, prompts, score revision and contact limits stayed the same.

Confirmed jobs and recruiter jobs come first. The agent keeps checking candidates across ages. It skips an opening only when every identified list is complete and no title is close, or when the existing eligibility rules exclude it. A company match can rescue a blocked or stale board link. Today opens the company posting. An uncertain listing gets one warning. The morning check leaves delivered jobs alone.

The six list readers use the existing public address check and host spacing. The agent reserves each request before sending it. Workday and Oracle switch to title search above 200 openings. Search results and guessed sites can confirm a job. They cannot rule one out. Run health shows all three counts. `jobagent misses` shows saved exclusions by job ID. Add `--date YYYY-MM-DD` to limit the report to one check date.

**Existing tests changed**

| Test or fixture | Reason |
| --- | --- |
| `offline_shortlist` | Block the new company transport in offline tests. |
| `test_restore_availability_before_and_after_poster_upgrade` | Restore schemas 29, 30 and 31. Check the new request counters. |
| `test_schema_29_gains_only_nullable_poster` | Expect schema 31 after the poster migration. |
| `test_upgrade_keeps_delivery_and_owner_history` | Expect schema 31 after the delivery upgrade. |
| `test_upgrade_keeps_old_applications_and_rolls_back` | Expect schema 31 after the application upgrade. |
| `test_schema_28_preserves_history_and_rolls_back_all_changes` | Expect schema 31 after the card upgrade. |
| WSL `install` fixture and `test_other_supported_schemas_and_growth` | Build a schema 30 database without the new tables. Include it in the supported versions. |
| `test_upgrade_from_26_to_30`, renamed `test_upgrade_from_26_to_31` | Verify the new target and success message. |
| `test_loss_or_changed_application_count_blocks_restart` | Verify a failed count check leaves schema 31 in place. |
| `test_stretches_separate_verified_limited_and_actionable` | Check all six candidates when none has company confirmation. Keep one stretch. |
| `test_weak_mention_and_later_exclusion_keep_applied_history` | Expect the company warning before the profile and industry reminders. |
| `test_clearance_and_unreadable_resume_fit_within_three_notes` | Check the company warning separately from all three requirement notes. |
| `test_degree_does_not_override_native_pass` | Check both degree messages after the company warning. Keep the score checks. |
| `test_older_inventory_does_not_cancel_fresh_search_and_fills_remaining_slots` | Keep the fresh search. Prefer the three older Greenhouse openings. |
| `test_legacy_403_recovers_in_preview_without_rescoring_or_consuming_a_pick` | A recovered Himalayas record still needs company confirmation. |
| `test_api_denial_is_cached_and_changed_conditions_cannot_take_a_rank` | Label the one unchanged Himalayas result as unconfirmed. |
| `test_known_older_opening_overrules_recent_update_and_active_cache` | Count board-only checks as uncertain before and after correcting the date. |
| `test_finalists_backfill_cache_and_recheck_at_delivery` | Check two more candidates beyond the three active board links. |
| `test_reviewing_near_misses_only_probes_work_passes_until_one_verified` | Make the third destination an employer page so verification stops there. |
| `test_preview_and_ranking_keep_odds_but_prefer_confirmed_copy` | Keep the recruiter copy ahead of both uncertain openings. |
| `test_unconfirmed_morning_recheck_and_refill` | Recheck all four board links. Preserve the order of remaining picks and show the warning on each. |

**Hand checks and deferred work.** The offline contact replay returned 25 useful suggestions for 40 fictional jobs. It made zero false suggestions and returned no duplicates. All 16 cases without a useful contact stayed empty. Live hiring sites, the private inventory, GPU scoring, browser rendering and Discord delivery remain unchecked. No deployment or service restart ran.

**Verification.** The full suite ran once. It passed 2,721 tests and found four old assertions about warning order. Only those tests changed after the run. All 388 tests in the two affected files then passed. The existing Discord `audioop` warning remains. Every test command ran separately under `nice -n 19 ionice -c3`. The sandbox blocked sockets. Temporary pipes carried event loop wakeups and local HTTP fixtures. `git diff --check` passed.

### Site 4o replay review

Careers redirects can cross .com, .org and .io for the same name. The agent drops tracking parameters. It checks exact phrases in title and heading segments. It ignores legal endings in saved employer names and native IDs. A Workday subsidiary name can differ. The role and location must still match. An active USAJobs posting confirms a federal opening.

All six readers normalize spaces in titles and locations. A missing location leaves only a matching or similar title uncertain. The agent retries a failed site search after one day. A definite miss lasts seven days.

The last 60 requests and six employers are for saved picks awaiting delivery. Other jobs can still fill seats under the link rules. The morning checks share five minutes. Once time runs out, only current evidence can qualify a job.

**Existing tests changed in review**

| Test or fixture | Reason |
| --- | --- |
| `add_score` in `test_selection.py` | Give the board and employer distinct names after stripping Company. |
| `test_reviewing_near_misses_only_probes_work_passes_until_one_verified` | Match the third redirect to the renamed employer. |
| `test_reserved_before_calls_and_restart` | Exercise the full 300 requests and 40 employers with the saved seat allowance. Separate tests cover the lower limits. |

**Review verification.** All 2,789 tests passed in one full run. The Discord `audioop` deprecation warning remains. The contact replay returned zero false suggestions. Test runs used one process at a time under `nice -n 19 ionice -c3`. Temporary pipes served local socket fixtures. The replay cases used fictional companies. The 18 live picks were not retried offline. No GPU or private inventory was used. `git diff --check` passed.

### Site 4o second replay review

A board location of US, USA or United States can match any US listing with the exact title. Remote US jobs qualify. The description check still applies. City and state rules stay the same.

All six readers skip malformed rows. A bad row or a failed later page makes the list incomplete. Valid listings can still confirm a job. Workday and Oracle stop at the first confirmation, including during a title search.

A transport error, timeout or HTTP 5xx gets one retry within the same 20 seconds. The retry uses another request. HTTP 403 and 429 get no immediate retry. An unresolved network failure leaves **Can't tell** for 30 minutes. A failed site search from the same outage expires then too. Caps and definite answers keep their usual times.

**Existing tests changed in the second review**

| Test | Reason |
| --- | --- |
| `test_only_related_missing_locations_matter` | A title with a control character now leaves an incomplete list. Expect **Can't tell**. |
| `test_search_cache_requires_definite_answers` | Allow a new search after 30 minutes for timeouts and server errors. Keep one day for blocks and seven days for definite misses. |

**Second review verification.** The full offline suite passed all 2,841 tests, including 52 new cases. The contact replay had zero false suggestions. The existing Discord `audioop` warning remains. Each test run used `nice -n 19 ionice -c3` and ran alone. Temporary pipes carried local socket fixtures. No private inventory, live sites or GPU were used. The live replay remains unchecked here. `git diff --check` passed.

### Site 4o final replay review

A Workday site counts once across saved links, native IDs and cached spellings. Compare site names without regard to case. Accept a fully lowercased saved job path only when it matches the returned path after lowercasing. The tenant, site and job must still agree. Apply uses Workday's validated external URL when available.

Greenhouse, Lever and Ashby also compare board names without regard to case. Lever and Ashby accept either case in UUIDs. Oracle and Paylocity return numeric job IDs. Their lists have no returned site key to compare. Their readers stayed unchanged.

**Existing tests changed in the final review**

The following tests now expect the validated Workday link, including its language prefix. They previously expected a link built from the list path.

- `test_list_results`
- `test_workday_paging`
- `test_company_rescues_stale_board_and_apply`
- `test_workday_subsidiary_on_identified_site`
- `test_morning_recheck_can_use_protected_requests_and_employers`
- `test_malformed_row_does_not_hide_good_rows_or_prove_absence`
- `test_first_compatible_page_stops_more_calls`
- `test_workday_search_skips_broken_fourth_page_row_and_bad_details`
- `test_retry_midway_uses_same_budget_and_result_ttl`
- `test_failed_workday_detail_does_not_hide_another_location`
- `test_incomplete_first_page_allows_only_confirmation_on_last_page`

**Final review verification.** All 2,856 tests passed in one offline suite run. The 15 new cases cover all six systems. The contact replay returned zero false suggestions. The existing Discord `audioop` warning remains. Each run used `nice -n 19 ionice -c3` and ran alone. Local fixtures used temporary pipes. The live employer was not queried. No GPU or private inventory was used. `git diff --check` passed.

**Review.** Live replays of 18 recent picks found problems the offline tests missed: careers pages that redirect to another domain, a listing without a location, a malformed search row, country-only locations and site names that differ only in capital letters. After three fix rounds, 12 picks were confirmed on the company's site. One closed job was caught, and three stayed unclear, two of them with closed links. Two recruiter jobs kept their note. A rehearsal upgrade on a database copy changed no existing value. A practice run of the next day's selection took 73 seconds and 85 requests. All 2,856 tests passed.

**Live.** Running on the owner's PC since 2026-12-28 with schema 31. Record counts stayed the same and every page opened without errors. The first nightly run with these rules is 2026-12-29.

## Site 4p

**Match first, then place and age, 2026-12-28.** The revised nine levels put all Good matches ahead of Decent matches. The 50% floor sends lower scores to the last level and keeps them available. Rounded totals include the 24-hour and 72-hour bonuses. Confirmation and recruiter evidence break ties before posting time. The reviewer can only reorder peers tied through posting time. US eligibility, the 7 and 7 cutoffs, scorer, prompts, request caps and schema 31 are unchanged. Pricing terms left discovery and the sample business guide.

Main picks, second looks, stretches, previews and misses share the order. The daily company limit uses normalized names, identified hiring tenants and employer domains. Only delivered ranks are fixed. Reservations compete again in a transaction and retained jobs keep their original reservation times. Today already reads saved ranks in order.

The nightly run always attempts scheduled discovery. Waiting jobs compete with a perfect possible score before each group is skipped. The checkpoint stores job IDs so a partial batch cannot hide completed scores in the same group. On upgrade, the first unfinished legacy bucket and the most recent scoring stage start identify the interrupted work. Import detection uses the full inventory, including ineligible jobs. Three bulk queries read jobs, saved sites and URL aliases. Native company-feed dates, date-only values and midnight timestamps are preserved. Other clustered dates are masked in memory for filtering, ranking, verification, cards, tracking and contact eligibility.

**Older tests and fixtures changed**

| File and test or fixture | Reason |
| --- | --- |
| `test_selection.py` · `add_score` | Give separate seats distinct fictional employers by default. Tests can still specify aliases. |
| `test_reviewer_only_reorders_first_three_and_does_not_repeat_calls` | Give the reviewer peers tied through posting time. |
| `test_scheduled_rank_reaches_delivery_and_health` | Stub and expect the scheduled search with a full shortlist. |
| `test_select_prioritizes_recency_then_breaks_ties_by_effort_and_target_without_track_quotas` | Use two target employers so the target tie-break still has an open seat. |
| `test_select_requires_both_score_floors_and_orders_by_average` | Use a data scientist title after removing pricing search terms. |
| `test_select_is_repeatable_and_remembers_prior_picks` | A stronger late job moves an undelivered reservation down. |
| `test_one_independent_stretch_with_probability_threshold` | The older higher total wins. Skip it and still check the exact probability boundary. |
| `test_preview_and_ranking_keep_odds_but_prefer_confirmed_copy` | Retain the verified copy and rank the three distinct jobs by total. |
| `test_unconfirmed_morning_recheck_and_refill` | Probe the fourth job only when a higher total fails verification. |
| `test_first_block_at_delivery_uses_each_reservation_time` | The late higher match leads before the age check at delivery. |
| `test_company_sites.py` · `test_unknown_only_fills_empty_seat_with_one_note` (now `test_stronger_unknown_leads_with_one_note`) | A stronger Can't tell pick leads and retains one warning. |
| `test_check_beyond_first_seat`, `test_timeout_and_other_failures_do_not_stop_next_job`, `test_five_minutes_shared_across_main_and_stretch_use_only_current_links` | Tie the totals so the next company check can change the result. Retain the original confirmation, timeout and deadline assertions. |
| `test_deadline_fills_regular_seats_only_from_eligible_link_evidence` | Separate the employers to retain three independent seats. |
| `test_discord_bot.py` · `add_pick`, `add_stretch` | Use independent employers for multiple cards and the separate stretch. |
| `test_stretches_separate_verified_limited_and_actionable` | Stop after the first eligible stretch when the remaining totals are lower. |
| `test_discovery_fallback.py` · `test_finish_entire_fresh_tier_even_with_three_passes`, `test_nightly_page_reaches_suitable_roles_after_first_ten_rows`, `test_fallback_stops_at_three_and_checks_both_cutoffs`, `test_optional_source_failure_does_not_block_other_provider_or_spend_more_after_full` | Expect one scheduled fetch after local or optional jobs fill all seats. |
| `test_three_local_including_pilot_cache_skip_all_discovery_and_post_once` (now `test_three_local_including_pilot_cache_skip_fallback_and_post_once`), `test_unconfirmed_seats_stop_discovery_and_respect_retry_after` (now `test_unconfirmed_seats_stop_fallback_and_respect_retry_after`) | Only optional paging stops. Check the scheduled stage and retain delivery and retry checks. |
| `test_committed_source_page_survives_interruption_before_inventory_import` | Scheduled discovery runs even when the optional page import fails. Recovery reuses both receipts. |
| `test_older_inventory_does_not_cancel_fresh_search_and_fills_remaining_slots` | Today's bonus beats older confirmed jobs with equal match probabilities. |
| `test_exclusions.py` · `test_nightly_and_coverage_count_local_and_cached_exclusions_once` | Expect the primary search as well as the three eligible scores. |
| `test_filters.py` · `test_deal_exceptions_and_unrelated_acquisitions` | Pricing no longer exempts a deal title. The new suite checks the exclusion and a data scientist title with pricing work. |
| `test_live_feedback.py` · `candidates`, `test_newest_first_scores_beyond_failed_verifications` | Assign distinct employers where several seats must fill. |
| `test_finalists_backfill_cache_and_recheck_at_delivery` | Recheck in current order without prioritizing the reservation. |
| `test_nemotron.py` · `live`, `test_finish_fresh_tier_rank_by_odds_then_age_and_leave_older_unscored` (now `test_finish_preferred_week_rank_by_odds_then_age`) | Use distinct employers and finish the preferred week, including the better 26-hour job. |
| `test_exact_end_of_allowance_prevents_another_provider_page` | Exercise the replacement pre-search stage at the same 400-score boundary. |
| `test_release.py` · `test_released_first_one_seat_by_odds_even_with_three_new_matches` (now `test_one_strong_second_look_competes_with_three_new_matches`) | Score newer second looks first and give the returning job enough merit to win the seat for the card and receipt checks. |
| `test_link_failure_backfills_second_look_before_fresh` (now `test_link_failure_backfills_second_look_after_stronger_new_pick`) | The stronger new job leads the replacement second look. |
| `test_contact_only_release_preserves_people_and_followups` | Inspect the returning queue without the removed freshness switch. |
| `test_scheduler.py` · `test_full_shortlist_is_reserved_after_partial_fetch_and_delivered_at_seven`, `test_triage.py` · `test_concurrent_runs_score_each_job_in_the_tier_once` | Use independent employers for a full shortlist. |
| `test_source_pilot.py` · `test_recent_groups_rotate_without_adding_unapproved_phrases` | Check the exact four remaining priority titles after removing pricing. Retain the size, rotation and validation checks. |
| `test_us_locations.py` · `test_scope_replaces_city_settings_and_detail_priority` | Match preference lists when comparing two otherwise equivalent US policies. |

**Hand checks and deferred verification.** A temporary inventory of 7,000 fictional jobs with 400 scored rows took about 0.07 seconds per warm selection-pool pass. This measures local ranking and filtering only. The owner-PC practice selection on a private copy remains deferred. No owner data, live sources, GPU, deployment or commits were used.

**Verification.** All 39 tests in `tests/test_pick_order.py` passed. A focused run passed 1,355 tests. The single full run passed 2,893 tests and failed one old priority-title count in `test_source_pilot.py`. Only that test and this record changed afterward. The source-pilot and pick-order files then passed all 68 tests together. The existing Discord `audioop` deprecation warning remains. Test commands ran one at a time under `nice -n 19 ionice -c3`. An initial focused run stalled on the sandbox's blocked socket wakeups. Subsequent runs used temporary local pipes for the event loop and fake HTTP fixtures. `git diff --check` passed.

**Shared hiring domains, 2026-12-28.** A fictional payroll vendor and five customers reproduced the loss of daily seats and the false bulk date flag on all six jobs. Inventory now resolves identified tenants first and checks names across subdomains before accepting a domain match. Known hiring vendors, portals, generic owner labels and unrelated customers cannot establish an alias through the domain. A single subsidiary can still match through a significant name word or a plain careers, jobs or www host. The three inventory queries are unchanged.

**Follow-up verification.** All 707 tests in `test_pick_order.py`, `test_db.py`, `test_selection.py`, `test_company_sites.py`, `test_audit_misses.py`, `test_contacts.py`, `test_site_today.py` and `test_release.py` passed, including 16 new cases. The existing Discord `audioop` warning remains. Runs used one process at a time under `nice -n 19 ionice -c3` with temporary offline pipes. The full suite and owner-data checks were outside this review.

**Review.** The full suite passed all 2,910 tests after the shared-domain fix. A practice selection on a private copy put three Good jobs in preferred places first, one per company, in 13 seconds. On real data, bulk detection masked 33 of 6,542 dates. The first build joined unrelated employers that share a hiring vendor's domain. One fix round corrected it.

**Live.** Running on the owner's PC since 2026-12-28 with schema 31. Record counts stayed the same and every page opened without errors. The 235 saved scores were refreshed. The first nightly run with this order is 2026-12-29.
