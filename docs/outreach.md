# Outreach engineering log and operator guide

## 10A · Contract review, 22 December 2026

Reviewed the receipt, age and availability gates, cache, calls, SQLite reservations and Discord delivery at `39735c2`. No production lookup, opt-in, private record or account balance was used. The existing [9A log](progress.md) records one earlier catalog observation for search and profile. It does not establish present access or a free email endpoint. Automatic review blocked even the operational status read because it would load private settings and open the owner database. No live yield, account credit or data quality estimates are available.

- [Monid API](https://docs.monid.ai/api/overview.html) uses bearer authentication. Discover and [inspect](https://docs.monid.ai/api/inspect.html) precede each kind of execution in a batch. The documented [pricing](https://docs.monid.ai/guide/pricing.html) uses numeric USD amounts and optional base fees. Earlier fixtures used nested money objects and sectioned schemas. Support both and flat JSON Schema. Require unambiguous zero charges at both stages, reject unknown price fields, notes, required inputs, conflicting entries and endpoints outside the allowlist. Only SFT search, LinkedIn enrichment and professional email enrichment on the existing free paths qualify. No paid fallback. [Run](https://docs.monid.ai/api/run.html) completion can contain a provider error. Check HTTP status inside the envelope and poll bounded run IDs at most twice. A changed tariff between inspection and execution cannot be predicted.
- [Exa Lite](https://exa.ai/docs/changelog) supports people search. [Published pricing](https://exa.ai/pricing/) lists $4 per thousand Lite calls up to ten results. Eight results, one search per eligible recommended lookup, no extra enrichment products or article searches. Three calls per UTC day implies at most $0.012/day at that list price, **not a balance check**. The account may be shared. No expansion to manual jobs. Set `JOBAGENT_CONTACT_EXA=0` for hard disable. Optionally set `JOBAGENT_EXA_MONTHLY_SEARCHES` to a smaller independently verified allowance. Do not enable billing to use this feature.
- SQLite reserves before network access, including failure and polling. UTC daily maxima for EXA, CATALOG, INSPECT, SEARCH, PROFILE, EMAIL and POLL are 3, 5, 12, 3, 6, 3 and 12. Lower any with `JOBAGENT_CONTACT_<OPERATION>`. Three picks can exhaust both search allowances. Six profile checks allow two per pick. Manual checks compete for the same Monid quota. Batch reuse can save calls. Run `uv run --offline --no-sync --env-file .env jobagent contacts` privately for limits and fixed diagnostics. No returned provider text should be logged.
- The old LinkedIn-only filter discarded professional sites, admitted a start date as current, stopped at the first position, overwrote duplicate identities, required a leadership or recruiter title and used broad title topics. The old email check accepted a generic verification flag without considering contrary work evidence. Caching was by job only. The private button deferred correctly, with a single receipt and no correction path. Keep delivery, skip, expiration and availability checks. Only pasted applications still need a recent publication date.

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

A **job poster** comes first. The link check reads one name, LinkedIn profile and optional title from the recruiter section of an open LinkedIn job. It makes no extra page request. An ambiguous section gives no poster. A new poster replaces an untouched suggestion, even during the cache period. The agent skips both people searches. It can check one work email within the existing limit. A missing key, failed lookup or exhausted budget still leaves the poster visible.

The same poster can appear on several jobs. The card warns if you contacted that person about another job. Dismissing them on one job keeps them off that job.

A recruiter notice also changes the contact search. Without a poster, only a recruiter or recruitment consultant at the agency who covers the job’s function qualifies. The agency’s managers and colleagues stay out. The question is **Ask who the employer is and what they need first.**

For other searches a named hiring manager comes first. Other contacts rank by the number of warnings about seniority and location. General recruiters come last. The contact score breaks ties.

The card flags senior leaders, including directors for junior and analyst openings. For office jobs it flags different known states, even within a shared metro. Remote jobs ignore state differences. An unknown location carries no penalty.

The agent skips people based abroad, even for remote jobs. Conflicting US and foreign reports count as a weaker match. A named hiring manager or job poster stays eligible. In each of these exceptions the card says **May be based outside the US.** A state can disambiguate a city such as Paris, Texas. These rules only affect contacts.

A senior, lead, staff or principal colleague in the same function can appear when the posting names no team or product. The card says the team is unconfirmed. A different named team still rules the person out.

Corporate development and M&A share a search function. Data science and analytics take priority when the title also names those functions.

The contact score is an ordering heuristic. Team, function, hiring involvement, documented overlap, evidence strength and a specific question receive maximum weights 30, 20, 15, 15, 10 and 10. Optional integer overrides `JOBAGENT_RANK_TEAM`, `_FUNCTION`, `_HIRING`, `_SHARED`, `_EVIDENCE`, `_QUESTION` use the same prefix. Identity and current employer, role, size and team checks are independent gates. One fallback recruiter can be shown. The second slot requires another reason. No score is a probability. Only an explicit matching hiring-manager line can support that label. Treat posting claims as assertions requiring owner review.

Monid receives a broad function filter. Exa receives a bounded vocabulary of posting topics. It can also receive the public city and state for an office job. Only supported person entities and structured public profiles count. An attached publication or post requires an exact named byline. There is no second paid web search, speculative article attribution or automatic browsing of profile links. Current evidence comes from explicit open dates, current flags or current profile fields, subject to conflicts. Retrieval time is known, profile modification time often is not. Parent company, reporting line, market, responsibilities, technologies and requisition provide context when explicit. A parent is never automatically an employer match. Profile snapshots and business addresses are provider assertions. The usual work email check compares the domain label with the company name. Monid can also supply an `email` with an explicit verification flag, a matching `employer.name` and an `employer.domain` that matches the full address domain exactly, ignoring case. This allows shorter company domains and endings such as `.co.uk`. A subdomain cannot stand in for its parent. Personal mail services, conflicting evidence and multiple matching records are refused. Neither check proves domain ownership. Confirm independently before using an address.

Matching reads only structured evidence in the local approved JSON-format `master_resume.yaml` next to the database. Entries in `education` use `school` and `degree`. A campus job, extension course or unfinished degree cannot establish a Berkeley degree. Employment bullets need `organization`, `role` and explicit employment provenance (or kind/section).

You can also list past employers under a top-level `employment` field alongside `education`. Each entry needs an `organization` and a `role`. Add an optional list of `aliases` for other names the employer uses. For example, add this field inside the profile object.

```json
"employment": [{"organization": "Lantern Maps", "role": "Analyst", "aliases": ["Lantern Maps Group"]}]
```

Only contact matching reads this field. It stays local and has no effect on scoring or **Check first** notes. The matcher skips malformed entries, projects and advisory work. Names must match exactly after ignoring case, punctuation and a legal suffix. Lantern Maps Capital remains distinct from Lantern Maps, as does Bain Capital from Bain & Company. An organization name takes priority over an alias. An alias shared by two employers cannot establish a match on its own. The card shows the organization name and quotes the person's work history.

For work and education, an end date after the lookup day does not count as completion. A year or month counts once it begins. A start with an explicit null end indicates a current job or an unfinished degree. A start alone cannot establish current employment.

Monid gets 60 seconds for an email run and each status check. Other runs and their status checks get 20 seconds. Catalog, inspection and Exa calls get six seconds. The morning notice waits at most 60 seconds. The lookup can still finish and save afterward.

## 10C · Private contact review

On existing Discord cards, the owner-only **Contact** action reloads evidence. The ten-minute private panel shows the person, the evidence, any saved alternative, **Mark contacted** and a correction menu. Reopen the card if the panel expires. Discord receives these private replies. Site 3 removed message composition and the draft feedback choices. Earlier feedback remains in the history.

## 10D · Applications, follow-ups and outcomes

The original 10D release used schema 26. The second additive upgrade retains the first suggestion timestamp per job so coverage survives evidence expiry. It also accepts an intermediate schema 25 database. It does not move a single work rating, qualification label or blind example. The production scoring revision and selection rules are unchanged. Screening, interviewing, an offer and acceptance are explicit outcomes. Neither an application nor rejection supplies a new job rating. Contact corrections and outreach events have their own tables. No outcome is fed into a model.

### Daily use

1. After deployment, the daily notice opens **Today** at `http://127.0.0.1:8791/` by default. Print your private link with `uv run --offline --no-sync jobagent site --link`. Open it once in the browser that handles Discord links. The browser removes the key from the address bar and remembers it for every page. Keep that private link out of messages and screenshots.
2. To host the site yourself with provider settings, run `uv run --offline --no-sync --env-file .env jobagent site`. The `outreach` command is an alias. A running site prints its link. A different program on the port produces an error. Ctrl+C stops a terminal session. For an offline walkthrough, use `uv run --offline --no-sync jobagent site --demo` on port 8793. LinkedIn, X and Apollo controls show a notice. The fictional database disappears on exit.
3. Choose a job on Today. The full description loads when you open it. Check the reasons and gaps against the posting. **Apply on company site** uses a saved verified employer destination. **Open posting** uses the original link. Complete any application yourself, then choose **I applied**. **Later** leaves the job available. **Skip** asks for a reason. Earlier open picks and close matches stay on Today for 14 days unless applied to or skipped. **Undo** reverses the latest site decision if no later status, outreach or other decision prevents it. Retrying the original action after undo leaves it undone.
4. Review the contact card. **Someone else** shows the next saved option without spending a request. **Copy** puts just the email address on the clipboard. If copying is blocked, press Ctrl+C on the selected address. **Find on Apollo** copies the name and company and opens Apollo. **Find** beside X opens a people search. If there is no confirmed contact, **Search LinkedIn** searches for the company and team. **Add someone** needs a name. Role, LinkedIn profile URL, email and X are optional. Only your browser opens these destinations on a click.
5. A provider email must pass the work address checks. X requires the same LinkedIn identity on a response already received. There is no extra lookup. You can enter an email or an X handle, including an x.com or twitter.com profile link. The site saves the handle and marks your edits **Added by you**. Clear the field and save to remove it. Later lookups respect edits and clears. The agent excludes phone numbers from contact records. Write and send messages yourself. **I reached out** records LinkedIn, Email or X. Discord's **Mark contacted** records an unspecified channel.
6. Use **Find a contact** on any confirmed open main pick. The agent also checks these picks automatically, including old and undated postings. It skips stretches. A pasted application needs a confirmed open posting no more than seven days old. The seven-day statistic still measures age at application. Verify the employer, role, team and dates in the saved evidence. The feedback menu records corrections. Dismissing a lead can promote a saved alternative. A correction cannot consume another Exa search. A manually linked application shares the Monid caps and skips Exa. Changed openings require fresh evidence before reusing an untouched suggestion.
7. **Applied** lists open applications. Use **Log an application** for public posting links or **Applied** on an existing Discord card. The same URL matching checks stored public links, aliases and verified destinations. The agent never fetches a pasted page. A link can have a history and reminders before discovery matches it to an opening. A match keeps the original dates, outcomes and snoozes.
8. **Needs you** shows at most one reminder per job. After five weekdays without a message, reach out to the suggested person or open the posting. Messaging someone replaces that reminder with a follow-up five weekdays after contact. One person gets one follow-up across jobs. **Snooze** moves the reminder two weekdays. Use **People** to record a reply, referral, decline, closure or manual follow-up, or dismiss a reminder. **History** in Discord shares the same queue. The morning count includes the entire local day. There are no extra alerts or automatic messages.
9. Use **Update status** for a new application stage. You can record another recruiter screen or interview on a later day. **Got a reply** records news while keeping the current screen, interview or offer, even if the job went quiet. A reply, screen, interview or offer moves the job to **In conversation** and stops reminders. A declined or closed contact does not start a conversation. **Undo** restores your previous status and reminders while no later change depends on the update. A stale page refreshes when an update conflicts.
10. In **Archive**, **Got a reply** starts a new conversation after rejection or withdrawal. **Reopen** starts a fresh period while preserving the original application date. Use it to reverse an automatic rejection or bring back an accepted application. Reopening a skip returns an open posting to Today even beyond 14 days.

### Timing

By default a fresh application or an ongoing conversation moves to **The void** after 14 calendar days without news. The clock starts at application, reopening or the latest company news, whichever came last. Offers stay open. Your own messages do not restart the clock. Reach-out reminders end in the void. Person follow-ups can still come due there. Posting closure stops reminders only before application. Applications that predate schema 29 keep existing person reminders and never get reach-out reminders.

The service checks for 90 days in the void on startup and before the daily notice. It records a separate automatic rejection in history. Opening a page never triggers it. In `config.yaml`, set `followups.void_after_days` to 7–90 and `followups.reject_after_days` to 30–365 or 0 to keep jobs in the void indefinitely. The defaults are 14 and 90. Set `JOBAGENT_FOLLOWUP_DAYS` to 1–60 for the two reminders or 0 to turn both off. Weekdays include holidays.

### Fictional Discord interaction

On an existing job card, the private Contact reply might read as follows.

> **Primary · Emery Example**<br>
> Data Scientist, Experimentation · Ribbon Works<br>
> Relevant team member · Profile overlaps experimentation · hiring responsibility unconfirmed<br>
> Profile (Monid) · https://people.example.org/team/fixture-1<br>
> No saved email.<br>
> Shared background · UC Berkeley<br>
> Ask which experimentation problem the new hire would tackle first.<br>
> Awaiting outreach · check the profile and send any message yourself.

The owner separately records contact after sending. The private confirmation reads “Contact recorded. No message was sent.” The button never sends outreach.

### Interpretation and retention

- **Outcomes** counts each application once for each stage it reached, including recruiter screens, interviews and offers. Multiple rounds still count as one interview. Rejections, withdrawals and acceptances count only while they are the current result. **No reply for 3 months** stays separate from **Rejected**. Counts deduplicate people by professional profile and applications by job or unmatched canonical link.
- **Applications by week** includes weeks with zero applications. It shows up to 12 weeks through the current week and gives a separate count for earlier applications. **Applied today** and **Applied this week** use the configured local time zone.
- Outcomes uses unique recorded picks and close matches for the recommendation denominator. Historical scores are the latest stored scores for the matching revision when available. An opening awaiting a Practice rating has its scores hidden in both the job details and the report until rated or passed. Posting age at delivery uses calendar-day bands. Application timing uses the recorded application time relative to original posting time. Unknown dates stay unknown. Weekly totals start on Monday.
- Coverage uses linked applications with a known eligible posting age at application and a suggestion recorded for that job. Historical availability at the instant of application cannot always be reconstructed. The follow-up completion comparison covers people with a sent or currently due follow-up. Explicitly dismissed and future reminders are excluded. A good suggestion or correct person counts as accepted. A scheduled conversation or referral also counts as a positive reply. Median response hours use the first recorded contact and first recorded response. Activity recorded late can distort elapsed times.
- A person can appear in multiple role, channel and affiliation segments. Do not add overlapping groups. Counts of unique people and jobs are separate. Fourteen days is a descriptive observation window, not a response deadline. An interview requires an interview event even if an offer is recorded. Application and outreach correlations can reflect selection and exposure time. They do not identify causal effects.
- Request caching lasts 24 hours for a match, six hours for a miss and one hour after failure. Schema 28 stores cards separately. Untouched or merely viewed suggestions expire after seven days. Applying, recording contact or adding or editing details retains the card until 90 days after rejection, withdrawal or acceptance. Reopening or recording a late reply stops that countdown. An offer keeps the application open. Shared identifiers stay while any linked job still qualifies.
- Schema 30 stores the poster with the exact job URL. A failed check of that URL keeps the evidence without restarting its seven days. A new URL drops it. Card history follows the rules above. For dismissals, a hash lets the agent recognize the same profile after cleanup without keeping its URL.
- The site hides expired cards immediately. Daily maintenance removes personal details and preserves outcome counts, timing, channel, category and broad affiliation buckets. Stopping the service defers physical cleanup. Local backups can contain private history. Protect them like the live database.

### Original outreach release verification

All 965 tests passed on a temporary Secure Cloud CPU worker using the tracked suite plus campaign tests, fictional data, mock providers, real loopback HTTP and isolated SQLite databases. The last run took 52.63 seconds. Pytest reported 3,433 warnings, including existing dependency and numbered SQLite parameter deprecations. No runtime or test dependency was added. The lockfile check and wheel build passed. Packaged Python, CSS, JavaScript and HTML matched the remote tested files. A temporary Chrome hand check authenticated against the fictional board at 390×844 and 1440×900. In a self-contained fictional preview, search, the review filter and the Outcomes panel worked.

- Additional checks covered a schema 24 rollback after simulated migration failure, concurrent reminders, owner-only Discord controls, changed postings, both providers unavailable, quota exhaustion, reference count preservation, late link resolution, correction without an extra lookup, overlapping affiliations, separate outcomes and multiple contacts.
- On the fixed scenarios, withholding Exa left 23 useful first choices and one incorrect one. Withholding Monid left two useful first choices and no incorrect one. Combined replay yielded 24 useful first choices and none incorrect. Monid was supplied much more fixture evidence. The isolated results illustrate a conflict and complementary discovery. They cannot compare real provider coverage. Replay operations per useful contact went from 6.24 to 4.64, while total operations increased from 106 to 116.
- A separate remote check composed three formats for all 25 returned contacts in both tracker states, with no optional résumé sentence. The 150 copies used the correct application wording. Connection lengths ranged from 93 to 147 characters. Direct messages ranged from 41 to 58 words and email bodies from 68 to 85. The shorter copies omit unsupported filler. Separate tests cover a relevant independent project, missing and conflicting evidence, unsafe instructions and changed employment. There was no model, live delivery, inbox access or measurement of outreach effectiveness.
- Unverified items are current account access, free credits, actual input and response compatibility, the installed owner's résumé schema, live Discord rendering and delivery on the desktop. The only browser runs used fictional fixtures. No credentials, owner database, résumé, private history, holdout or research artifacts were sent to the worker.

### Cost and release scope

One temporary Secure Cloud CPU worker, two vCPUs at $0.06/hour total, ran from 20:01:29 UTC until the stop acknowledgement at 20:31:58 on 22 December 2026. Provider stopAt was verified at creation for 00:01:22 UTC on 23 December. All 10 GB were temporary. [RunPod's per-second rates](https://docs.runpod.io/pods/pricing) and elapsed time imply roughly $0.031 including disk against a $1 limit. The first billing query after deletion had no itemized row. Do not interpret a missing row as a zero charge. The worker was stopped, deleted and confirmed absent. Pre-existing resources were untouched.

The suite used the clean tracked baseline plus the release edits. Unpublished research code, tests and experiment directories were excluded. No service restart, production migration, private profile inspection, model training, holdout access or customer-facing action took place.

## Deployment and recovery

For the current site release, use the [WSL upgrade](scheduling.md#upgrade-an-installed-service) and [manual recovery commands](scheduling.md#upgrade-recovery).

These deployment and rollback steps describe the schema 26 outreach release only. Use the [WSL upgrade](scheduling.md#upgrade-an-installed-service) for schema 30. Any normal database-opening command may migrate it. Plan a quiet interval outside the nightly search and morning delivery. Let any active run finish and close other clients. Check the service log privately before stopping it. On another installation, update its checkout only after saving unrelated edits and taking the database backup.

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

Expect schema 26. Verify the known application history privately in the dashboard. Check the provider account allowance independently and set `JOBAGENT_CONTACT_EXA=0` in the private environment file to disable Exa if needed. When satisfied, run `systemctl --user start jobagent.service` and `systemctl --user is-active jobagent.service`. Verify one ordinary delivery. Open Contact privately, compare a role and employer to public evidence, check that a shared background is backed by both records and confirm History works. Leave any uncertain outreach unsent.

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
