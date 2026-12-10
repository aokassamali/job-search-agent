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
