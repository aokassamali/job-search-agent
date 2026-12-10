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

- Set the default age window to 21 days. Eligibility now requires US remote or a listed place within 50 straight-line miles of the Fremont 94539 reference point.
- Added local structured triage using up to ten resume facts and the matching track rubrics. Stored scores carry literal posting evidence. The model is constrained to supplied quotes and resume IDs, and an invalid response is retried once.
- The test suite passed all 97 cases, including 20 fixture responses and a fabricated quote that was rejected before saving a score.
- The five live feeds returned 883 unique listings. Five reached triage and all five produced valid scores on the first attempt using a local Qwen2.5 3B model and the private resume profile. Two MLE listings scored 4. The other three were classified outside the allowed track.
- The same server produced 20 valid scores from 20 fictional postings on the first attempt. The live batch took 103 seconds and the fictional batch took 88 seconds with two CPU slots. A second triage run on either database queued zero jobs.
- The next checkpoint turns scored candidates into daily picks. The owner's WSL installation needs a running local model server and a private profile in `data/master_resume.yaml`.
