# Outreach engineering log and operator guide

## 10A · Contract review, 22 December 2026

Reviewed the receipt, age and availability gates, cache, calls, SQLite reservations and Discord delivery at `39735c2`. No production lookup, opt-in, private record or account balance was used. The existing [9A log](progress.md) records one earlier catalog observation for search and profile. It does not establish present access or a free email endpoint. Automatic review blocked even the operational status read because it would load private settings and open the owner database. No live yield, account credit or data quality estimates are available.

- [Monid API](https://docs.monid.ai/api/overview.html) uses bearer authentication. Discover and [inspect](https://docs.monid.ai/api/inspect.html) precede each kind of execution in a batch. The documented [pricing](https://docs.monid.ai/guide/pricing.html) uses numeric USD amounts and optional base fees. Earlier fixtures used nested money objects and sectioned schemas. Support both and flat JSON Schema. Require unambiguous zero charges at both stages, reject unknown price fields, notes, required inputs, conflicting entries and endpoints outside the allowlist. Only SFT search, LinkedIn enrichment and professional email enrichment on the existing free paths qualify. No paid fallback. [Run](https://docs.monid.ai/api/run.html) completion can contain a provider error. Check HTTP status inside the envelope and poll bounded run IDs at most twice. A changed tariff between inspection and execution cannot be predicted.
- [Exa Lite](https://exa.ai/docs/changelog) supports people search. [Published pricing](https://exa.ai/pricing/) lists $4 per thousand Lite calls up to ten results. Eight results, one search per eligible recommended lookup, no extra enrichment products or article searches. Three calls per UTC day implies at most $0.012/day at that list price, **not a balance check**. The account may be shared. No expansion to manual jobs. Set `JOBAGENT_CONTACT_EXA=0` for hard disable. Optionally set `JOBAGENT_EXA_MONTHLY_SEARCHES` to a smaller independently verified allowance. Do not enable billing to use this feature.
- SQLite reserves before network access, including failure and polling. UTC daily maxima for EXA, CATALOG, INSPECT, SEARCH, PROFILE, EMAIL and POLL are 3, 5, 12, 3, 6, 3 and 12. Lower any with `JOBAGENT_CONTACT_<OPERATION>`. Three picks can exhaust both search allowances. Six profile checks allow two per pick. Manual checks compete for the same Monid quota. Batch reuse can save calls. Inspect `jobagent contacts` privately for limits and fixed diagnostics. No returned provider text should be logged.
- The old LinkedIn-only filter discarded professional sites, admitted a start date as current, stopped at the first position, overwrote duplicate identities, required a leadership or recruiter title and used broad title topics. The old email check accepted a generic verification flag without considering contrary work evidence. Caching was by job only. The private button deferred correctly, with a single receipt and no correction path. Active main receipt, skip, expiration, availability and original publication gates were already useful. Preserve them.

### Baseline

Run `PYTHONPATH=src python tests/contact_scenarios.py` on an isolated test worker. For the original algorithm use this same file with the source from `39735c2`. Fixed file SHA-256 `46794616d36f6bfc3f417182bb9a849a3da8a33f51684573f574b6110ada4880`. Forty scripted cases, 24 answerable, 25 useful identities, six documented shared affiliations. Judgments precede ranking changes. The remote original returned 25 suggestions, 17 useful, 16 preferred first, 10/16 correct abstentions. Wrong marketing team, generic VP, concurrent employers, unsupported dates, founder, conflicting names and hostile titles motivated independent gates. Baseline contact tests 32 passed. With new contract checks 43 passed. Counts below use replay operations, excluding real discovery, inspection, caching across jobs and transport retries. No conclusions about real-world response rates.

## 10B · Contact gates and ordering

| Frozen replay measure | Original | Updated |
|---|---:|---:|
| Useful in first slot / answerable | 17/24 | 24/24 |
| Preferred identity first | 16/24 | 24/24 |
| At least one useful in first two | 17/24 | 24/24 |
| Useful identities recovered | 17/25 | 25/25 |
| Correct employer among annotated returns | 17/19 | 25/25 |
| Correct function among annotated returns | 17/17 | 25/25 |
| Team-case relevance among annotated returns | 2/6 | 9/9 |
| Correct category / returned | 16/25 | 25/25 |
| Shared affiliations, correct / asserted | 0/0 | 6/6 |
| Incorrect affiliation, unsupported confirmed manager, duplicate or blocked returns | 0 each | 0 each |
| Correct abstention | 10/16 | 16/16 |
| Suggestions per eligible case | 25/40 | 25/40 |
| Replay calls per useful return | 106/17 | 116/25 |

The employer, function and team denominators count useful returns plus errors explicitly tagged for that dimension. Team cases include an acceptable specialist recruiter without a team assertion. Other errors, such as the unsafe title, count against overall usefulness. The fixed set is small, hand authored, visible during development and concentrated on known failure modes. The two providers receive unequal scripted fixtures. This is a regression check, not an estimate of production precision or relative provider yield. The additional profile reads represent targeted attempts to corroborate employment and history. The matching and contract suites passed 51 tests on the CPU worker.

The contact score is an ordering heuristic. Team, function, hiring involvement, documented overlap, evidence strength and a specific question receive maximum weights 30, 20, 15, 15, 10 and 10. Optional integer overrides `JOBAGENT_RANK_TEAM`, `_FUNCTION`, `_HIRING`, `_SHARED`, `_EVIDENCE`, `_QUESTION` use the same prefix. Identity and current employer, role, size and team checks are independent gates. One fallback recruiter can be shown. The second slot requires another reason. No score is a probability. Only an explicit matching hiring-manager line can support that label. Treat posting claims as assertions requiring owner review.

Monid receives a broad function filter. Exa receives a bounded vocabulary of posting topics. Only supported person entities and structured public profiles count. An attached publication or post requires an exact named byline. There is no second paid web search, speculative article attribution or automatic browsing of profile links. Current evidence comes from explicit open dates, current flags or current profile fields, subject to conflicts. Retrieval time is known, profile modification time often is not. Parent company, reporting line, market, responsibilities, technologies and requisition provide context when explicit. A parent is never automatically an employer match. Profile snapshots and business addresses are provider assertions. The domain check is conservative lexical matching and cannot prove domain ownership. Confirm independently before using an address.

Matching reads only structured evidence in the local approved JSON-format `master_resume.yaml` next to the database. Supported education entries use `school` and `degree`. Employment bullets need `organization`, `role` and explicit employment provenance (or kind/section). Missing evidence disables that introduction. Berkeley degree aliases exclude extension and other institutions. Bain & Company aliases exclude Bain Capital. Exact other shared employers, FalconX and Key.ai qualify with past work evidence. Matching does not imply attendance dates, mutual familiarity or collaboration.
