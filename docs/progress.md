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
