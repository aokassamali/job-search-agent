# Outreach engineering log and operator guide

## 10A · Contract review, 22 December 2026

Reviewed the receipt, age and availability gates, cache, calls, SQLite reservations and Discord delivery at `39735c2`. No production lookup, opt-in, private record or account balance was used. The existing [9A log](progress.md) records one earlier catalog observation for search and profile. It does not establish present access or a free email endpoint. Automatic review blocked even the operational status read because it would load private settings and open the owner database. No live yield, account credit or data quality estimates are available.

- [Monid API](https://docs.monid.ai/api/overview.html) uses bearer authentication. Discover and [inspect](https://docs.monid.ai/api/inspect.html) precede each kind of execution in a batch. The documented [pricing](https://docs.monid.ai/guide/pricing.html) uses numeric USD amounts and optional base fees. Earlier fixtures used nested money objects and sectioned schemas. Support both and flat JSON Schema. Require unambiguous zero charges at both stages, reject unknown price fields, notes, required inputs, conflicting entries and endpoints outside the allowlist. Only SFT search, LinkedIn enrichment and professional email enrichment on the existing free paths qualify. No paid fallback. [Run](https://docs.monid.ai/api/run.html) completion can contain a provider error. Check HTTP status inside the envelope and poll bounded run IDs at most twice. A changed tariff between inspection and execution cannot be predicted.
- [Exa Lite](https://exa.ai/docs/changelog) supports people search. [Published pricing](https://exa.ai/pricing/) lists $4 per thousand Lite calls up to ten results. Eight results, one search per eligible recommended lookup, no extra enrichment products or article searches. Three calls per UTC day implies at most $0.012/day at that list price, **not a balance check**. The account may be shared. No expansion to manual jobs. Set `JOBAGENT_CONTACT_EXA=0` for hard disable. Optionally set `JOBAGENT_EXA_MONTHLY_SEARCHES` to a smaller independently verified allowance. Do not enable billing to use this feature.
- SQLite reserves before network access, including failure and polling. UTC daily maxima for EXA, CATALOG, INSPECT, SEARCH, PROFILE, EMAIL and POLL are 3, 5, 12, 3, 6, 3 and 12. Lower any with `JOBAGENT_CONTACT_<OPERATION>`. Three picks can exhaust both search allowances. Six profile checks allow two per pick. Manual checks compete for the same Monid quota. Batch reuse can save calls. Run `uv run --offline --no-sync --env-file .env jobagent contacts` privately for limits and fixed diagnostics. No returned provider text should be logged.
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

## 10C · Private review and drafts

The persistent owner-and-channel-checked Contact entry point reloads current evidence after a restart. A ten-minute ephemeral panel defers network work, shows one person and supports an alternative, three draft formats, a local receipt and a private correction menu. Reopen from the daily card if the private panel expires. Nothing is sent to a third party by these actions. Discord itself receives private replies. Keep them private.

A deterministic composer was chosen for auditability and availability during local model outages. It limits connection requests to 190 characters as a design target. Check the platform's current composer limit before sending. The direct message and email distinguish manager, peer and recruiter, with a separate subject, one optional supported résumé sentence and a low-friction question. Applied wording requires the existing tracker. Drafts recheck job, profile and posting evidence against current stored data. Shared claims require the owner's approved structured evidence again. No generative continuation or learned convention is applied. Edit before sending and sign email personally. Unavailable or uncertain facts are omitted. No automated message channel is present.

Schema 25 adds job/person relationships, versioned receipts, action history and separate contact corrections under the existing transaction. Existing contacted profiles are imported without creating overdue reminders. The tracker keeps the URL as a deduplication key. The seven-day cleanup removes expired evidence and unused suggestions. Explicit receipts retain minimal identifiers, category and affiliation buckets. Private flows, alternatives, history and handoff to application tracking passed 86 targeted tests. A separate storage and review subset passed 104 tests. These sets overlap. No live Discord messages were sent.

## 10D · Applications, follow-ups and outcomes

Version 0.0.44 finishes at schema 26. The second additive upgrade retains the first suggestion timestamp per job so coverage survives evidence expiry. It also accepts an intermediate schema 25 database. It does not move a single work rating, qualification label or blind example. The production scoring revision and selection rules are unchanged. Screening, interviewing, an offer and acceptance are explicit outcomes. Neither an application nor rejection supplies a new job rating. Contact corrections and outreach events have their own tables. No outcome is fed into a model.

### Daily use

1. Once the shared site is deployed, the WSL service hosts **Board** at `http://127.0.0.1:8791/` by default. Print your private link with `uv run --offline --no-sync jobagent site --link`. Open it once in the browser that handles Discord links. The browser removes the key from the address bar and remembers it for the board and Practice. Keep the private link out of messages and screenshots. The daily notice opens the board without including the key. Older Discord cards still open **Contact** privately.
2. To host the site yourself with provider settings, run `uv run --offline --no-sync --env-file .env jobagent site`. The `outreach` subcommand is an alias. If the site is already running, the command prints its link and exits. If another program holds the port, it reports the conflict. Ctrl+C stops a terminal session. For an offline walkthrough, use `uv run --offline --no-sync jobagent site --demo` on port 8793. Demo lookups and drafts are fictional, and the temporary database disappears on exit.
3. Choose a role and use **Check contacts**. Check the named employer, role, team and dates under **Evidence & history**. A score orders leads, it cannot verify a relationship. An incorrect suggestion can be dismissed, corrected or replaced. Removing a lead promotes a cached alternative when possible. A new correction lookup cannot consume another Exa search. Changing the employer, title, URL, description or publication date invalidates previous evidence.
4. **Draft** offers a connection note, direct message or email. Edit the text in the dialog, copy, add your signature and send it personally. Close the dialog to discard edits. **Mark contacted via…** records a channel. Discord's one-click receipt uses the unspecified channel. **Give feedback** records relevance, wrong person, department, seniority, employer, alumni or profile corrections and draft quality. This feedback cannot change work or fit ratings.
5. Select an application status on the board, paste completed applications with **Log application** or use **Applied** on an existing Discord card. The same URL deduplication, application links, original timestamps and Applied feedback power all three views. Matching uses stored public links, board aliases and verified destinations. Posting text, title and employer come from saved inventory. A link outside that inventory remains trackable by URL and can acquire outcomes before a later feed links it. No arbitrary pasted page is fetched. Once linked, use **Check & research** on an eligible external application. It shares the original Monid caps and skips Exa. A recommended job keeps its normal checks.
6. **Follow-ups due** prioritizes pending conversations. A private History reply in Discord can also show the oldest reminder. The morning notice includes the number due at send time. The same item stays in the inbox until acted on. No automatic direct message, repeated alert or employer communication is scheduled. The default due time is 09:00 on the fifth weekday after contact, in the configured Pacific zone. Holidays are not excluded. Set `JOBAGENT_FOLLOWUP_DAYS` to 0 to disable new reminders or an integer from 1 to 60. Snooze moves the same item two business days. Follow-up sent, reply, decline, referral, closure, rejection, withdrawal, acceptance and dismissal suppress further reminders. A closed posting suppresses a new reminder without erasing a conversation. An unrecorded real-world closure or reply is unknown to the agent.
7. Use **Update conversation** and **Application status** independently. Use **Outcomes** to review conversion, cohorts and sample sizes. A person can be linked to multiple jobs. An opening can have multiple people. Counts deduplicate people by canonical professional profile and applications by saved job or still-unmatched canonical link. No fuzzy merging of identities. A different profile site can still represent the same person. Mark corrections when needed.

![Fictional application and outreach dashboard before the shared navigation was added](outreach-preview.png)

### Fictional Discord interaction

On an existing job card, the private Contact reply might read as follows.

> **Primary · Emery Example**<br>
> Data Scientist, Experimentation · Ribbon Works<br>
> Relevant team member · Profile overlaps experimentation · hiring responsibility unconfirmed<br>
> Profile (Monid) · https://people.example.org/team/fixture-1<br>
> No verified work email.<br>
> Shared background · UC Berkeley<br>
> Ask which experimentation problem the new hire would tackle first.<br>
> Awaiting outreach · check the profile and send any message yourself.

The owner selects Connection, LinkedIn DM or Email draft. A possible pre-application connection note follows.

> Hi Emery, I noticed we both studied at UC Berkeley. I'm considering the Product Data Scientist role at Ribbon Works. Would you be open to connecting?

The owner separately records contact after sending. The private confirmation reads “Contact recorded. No message was sent.” The button never sends outreach.

### Interpretation and retention

- The dashboard uses unique recorded main and stretch deliveries for the recommendation denominator. Historical scores are the latest stored scores for the matching revision when available. An opening awaiting a Practice rating has its scores hidden in both the job details and the report until rated or passed. Posting age at delivery uses calendar-day bands. Application timing uses the recorded application time relative to original posting time. Unknown dates stay unknown. Weekly totals start on Monday.
- Coverage uses linked applications with a known eligible posting age at application and a suggestion recorded for that job. Historical availability at the instant of application cannot always be reconstructed. The follow-up completion comparison covers people with a sent or currently due follow-up. Explicitly dismissed and future reminders are excluded. A good suggestion or correct person counts as accepted. A scheduled conversation or referral also counts as a positive reply. Median response hours use the first recorded contact and first recorded response. Activity recorded late can distort elapsed times.
- A person can appear in multiple role, channel and affiliation segments. Do not add overlapping groups. Counts of unique people and jobs are separate. Fourteen days is a descriptive observation window, not a response deadline. An interview requires an interview event even if an offer is recorded. Application and outreach correlations can reflect selection and exposure time. They do not identify causal effects.
- A positive lookup lives for 24 hours, a miss for six, and a failed lookup for one. Daily maintenance clears cached personal evidence after seven days and prunes untouched or merely viewed expired proposals. Stopping the service defers physical cleanup. Durable receipts include the canonical profile, timing, channel, category and broad affiliation buckets. Raw provider payloads and edited drafts are not retained. Removed suggestions with explicit feedback retain the minimal link for suppression. Local backups can contain private history. Protect them like the live database.

### Verification record

All 965 tests passed on a temporary Secure Cloud CPU worker using the tracked suite plus campaign tests, fictional data, mock providers, real loopback HTTP and isolated SQLite databases. The last run took 52.63 seconds. Pytest reported 3,433 warnings, including existing dependency and numbered SQLite parameter deprecations. No runtime or test dependency was added. The lockfile check and wheel build passed. Packaged Python, CSS, JavaScript and HTML matched the remote tested files. A temporary Chrome hand check authenticated against the fictional board at 390×844 and 1440×900. In a self-contained fictional preview, search, the review filter and the Outcomes panel worked.

- Additional checks covered a schema 24 rollback after simulated migration failure, concurrent reminders, owner-only Discord controls, changed postings, both providers unavailable, quota exhaustion, reference count preservation, late link resolution, correction without an extra lookup, overlapping affiliations, separate outcomes and multiple contacts.
- On the fixed scenarios, withholding Exa left 23 useful first choices and one incorrect one. Withholding Monid left two useful first choices and no incorrect one. Combined replay yielded 24 useful first choices and none incorrect. Monid was supplied much more fixture evidence. The isolated results illustrate a conflict and complementary discovery. They cannot compare real provider coverage. Replay operations per useful contact went from 6.24 to 4.64, while total operations increased from 106 to 116.
- A separate remote check composed three formats for all 25 returned contacts in both tracker states, with no optional résumé sentence. The 150 copies used the correct application wording. Connection lengths ranged from 93 to 147 characters. Direct messages ranged from 41 to 58 words and email bodies from 68 to 85. The shorter copies omit unsupported filler. Separate tests cover a relevant independent project, missing and conflicting evidence, unsafe instructions and changed employment. There was no model, live delivery, inbox access or measurement of outreach effectiveness.
- Unverified items are current account access, free credits, actual input and response compatibility, the installed owner's résumé schema, live Discord rendering and delivery on the desktop. The only browser runs used fictional fixtures. No credentials, owner database, résumé, private history, holdout or research artifacts were sent to the worker.

### Cost and release scope

One temporary Secure Cloud CPU worker, two vCPUs at $0.06/hour total, ran from 20:01:29 UTC until the stop acknowledgement at 20:31:58 on 22 December 2026. Provider stopAt was verified at creation for 00:01:22 UTC on 23 December. All 10 GB were temporary. [RunPod's per-second rates](https://docs.runpod.io/pods/pricing) and elapsed time imply roughly $0.031 including disk against a $1 limit. The first billing query after deletion had no itemized row. Do not interpret a missing row as a zero charge. The worker was stopped, deleted and confirmed absent. Pre-existing resources were untouched.

The suite used the clean tracked baseline plus the release edits. Unpublished research code, tests and experiment directories were excluded. No service restart, production migration, private profile inspection, model training, holdout access or customer-facing action took place.

## Deployment and recovery

These deployment and rollback steps describe the schema 26 outreach release only. The [site-first plan](specs/site-first.md#milestones) defers rollout of schema 27 until after the fourth milestone. This checkout already has the release changes. Any normal database-opening command may migrate it. Plan a quiet interval outside the nightly search and morning delivery. Let any active run finish and close other clients. Check the service log privately before stopping it. On another installation, update its checkout only after saving unrelated edits and taking the database backup.

Run in the repository root. Keep the backup path and release commit. The backup uses SQLite's online backup API and refuses to replace an existing file. The read-only source must already exist.

```sh
systemctl --user stop jobagent.service
umask 077
backup_dir="$(mktemp -d "$HOME/jobagent-backup.XXXXXXXX")"
export backup_dir
git rev-parse HEAD > "$backup_dir/release"
python3 - <<'PY'
import os, pathlib, sqlite3
root = pathlib.Path(os.environ["backup_dir"])
backup = root / "previous.db"
backup.touch(exist_ok=False, mode=0o600)
src = sqlite3.connect("file:data/agent.db?mode=ro", uri=True)
dest = sqlite3.connect(backup)
src.backup(dest)
assert dest.execute("PRAGMA integrity_check").fetchone() == ("ok",)
dest.close()
src.close()
print(root)
PY
```

Stop on any failed step. With a verified backup and updated checkout, run the following. The optional last metadata command reserves discovery and inspection calls within the existing daily caps. Skip it if the allowance is needed for the next delivery.

```sh
uv sync --locked
uv run --offline --no-sync jobagent init
uv run --offline --no-sync --env-file .env jobagent contacts
uv run --offline --no-sync --env-file .env jobagent contacts --contracts
```

Expect schema 26. Verify the known application history privately in the dashboard. Check the provider account allowance independently and set `JOBAGENT_CONTACT_EXA=0` in the private environment file to disable Exa if needed. When satisfied, run `systemctl --user start jobagent.service` and `systemctl --user is-active jobagent.service`. Verify one ordinary delivery. Open Contact privately, compare a role and employer to public evidence, check that a displayed introduction is backed by both records and confirm History works. Leave any uncertain outreach unsent.

For rollback, stop the service and all other database users. Preserve the upgraded database and sidecars separately. The old version will not read schema 26. Restoring the previous snapshot excludes actions made after that backup. If new events matter, retain both copies and reconcile before returning to the old service. For this checkout, use the exact release commit saved at deployment. The following reverses only the release runtime files, keeping unrelated history in Git. If the check fails, stop and resolve the overlapping local changes first.

```sh
release="$(cat "$backup_dir/release")"
git diff --binary 39735c2 "$release" -- src/jobagent pyproject.toml uv.lock > "$backup_dir/runtime.patch"
git apply --reverse --check "$backup_dir/runtime.patch"
git apply --reverse "$backup_dir/runtime.patch"
uv sync --locked
mkdir "$backup_dir/upgraded"
for name in agent.db agent.db-wal agent.db-shm agent.db-journal
do
    if test -f "data/$name"
    then
        mv "data/$name" "$backup_dir/upgraded/"
    fi
done
install -m 600 "$backup_dir/previous.db" data/agent.db
systemctl --user start jobagent.service
systemctl --user is-active jobagent.service
```

Do not edit the SQLite version number or reset unrelated changes. Keep the backup directory private. A previous schema and code restore should be a deliberate operator decision.
