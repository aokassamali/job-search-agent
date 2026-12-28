# Site-first job agent

The owner approved this spec on 2026-12-22. Written 2026-12-22 against `4dd5861`.

## Goal

The local site becomes the one place to read picks, apply, contact people and track what happened. Discord sends one short message each morning saying the site is ready.

A normal morning:

1. At 07:00 Discord sends one message that mentions the owner: "3 jobs are ready. 2 follow-ups due." with a link.
2. The link opens the Today page on the owner's PC. Each job has its full description, an apply link and a contact card.
3. The owner applies, clicks **I applied**, and the job moves to Applied.
4. Five business days later the job comes back as a follow-up. After 14 days with no news it moves to the void, and after three months there it counts as rejected.

## Decisions

| Topic | Decision |
| --- | --- |
| Where the site opens | The owner's PC only. It stays on `127.0.0.1`. |
| Discord | One message per day, mentioning only the owner. No job cards. |
| Follow-ups | Five business days, 09:00 Pacific. |
| Gmail | Read-only, one consumer Gmail account. |
| Outreach writing | The owner writes messages in their own Claude or ChatGPT chats. The agent does not draft them. |
| Contact channels | LinkedIn and work email first, X as an extra. No phone numbers. |
| LinkedIn inbox | Never opened by the agent. LinkedIn notification emails are read through Gmail. |
| Apollo | No API. Its free tier requires a work email. |
| Email lookup | Optional Hunter button, only if Hunter accepts the owner's Gmail sign-up. |
| Scoring | Milestone 4d. Nemotron, trained on the owner's ratings, scores work and fit. Work and fit must both reach 7. Today quotes the posting and shows rule checks by default. Qwen notes are optional. Sources and the three-pick limit stay the same. |
| Location | On 2026-12-22 the owner chose all US offices, including on-site work. The owner will skip cities they would avoid. Exclude remote work when a residence rule requires relocation. Flag ambiguous remote city labels for review. |

## Out of scope

- Sending messages, submitting applications or replying to email
- Automating LinkedIn or Apollo in a browser
- Phone access, hosting or a public address
- Training a new scoring model or using application outcomes as training labels
- New Python dependencies or a JavaScript build step

## How it works

### Delivery

The delivery time on the pick determines when a job counts as shown. Older Discord message IDs still identify cards for button actions.

- Schema 27 adds `delivered_at` to `picks` and `stretch_picks`. Rows with a message ID are migrated as already delivered. `stretch_picks` must accept rows with no message ID.
- Every "was this shown?" check uses `delivered_at`. Contact research and drafts are keyed by job, not by Discord message.
- Blind ratings exclude any reserved or delivered pick, including close matches. The exposure check in `pipeline/reviews.py` starts as soon as the pick is reserved, even before delivery.
- Order at 07:00: save the delivery, prepare contacts, then send the message. A slow or failed contact lookup cannot hold up the message. A Discord outage cannot hide jobs from the site.
- The message has its own stored receipt and its own retry. A restart never sends it twice.
- No picks but follow-ups due: send the message with the mention. Nothing at all: send "No matches today" without a mention, so silence always means something broke.
- The message contains counts and a link. No company, title, contact or access key.
- Buttons on old Discord cards keep working. The health channel is unchanged.

### One site

- `jobagent.service` hosts one site on the saved port (default 8791) with the existing access key. The application board at `/` stays in place until Today is built. Practice at `/practice` never returns model scores, sampling groups or splits. The board hides a drawn job's scores until it is rated or passed.
- The owner opens the private link once. The browser remembers the key for that address, as the rating desk already does, so the Discord link needs no key.
- If the browser has no valid key, the page says to run `uv run --offline --no-sync jobagent site --link` in WSL from the `job-search-agent` folder. Selecting Discord practice keeps the site and its key.
- Keep the current protections: loopback only, exact Host and Origin checks, bearer key, strict content policy, no job content in logs.
- The service retries a busy port every minute in the background. Search, delivery and Discord continue independently.
- `uv run --offline --no-sync jobagent site --demo` runs on port 8793 by default with a fresh key and a temporary database of fictional jobs. It never opens `data/` or `.env`. Use it for screenshots and hand checks.

### Pages

| Page | What it shows |
| --- | --- |
| Today | Today's picks, then picks from the last 14 days that are still open and undecided. A Stretch can accompany the picks. A Second look shows the original date. |
| Applied | Open applications, with follow-ups due first, then conversations, fresh applications and the void. |
| People | Everyone contacted or who wrote first, with the next follow-up date. |
| Archive | Rejected, withdrawn, accepted and skipped jobs. Any of them can be reopened. |
| Outcomes | The existing counts and rates, with "No reply for 3 months" separate from a rejection the company sent. |
| Practice | The existing rating desk. |

The cards at the top of Today show company, title, location, pay, posting age and both scores. A job shows its title, company, location, pay, posting age, both scores, why it was picked, known gaps and the full saved description split into sections. The description loads when the job is opened. The apply link uses the verified employer page when there is one, otherwise the posting. Actions are **I applied**, **Later** and **Skip** with the existing reasons.

Posting text, names and email content are always inserted as plain text, never as HTML.

### Wide windows

The first release was checked at 1440 and 1100 pixels. In a window 2560 pixels wide it used less than half the width, and a long posting took about 6,000 pixels of scrolling.

From about 1700 pixels, Today, Applied and Archive use three panes across the full width:

- **List on the left.** Today's jobs, then earlier undecided ones. On Applied, the existing groups with their buttons. It stays in view and scrolls on its own. The selected job is marked, and the first one opens by itself.
- **Job in the middle.** Matches and warnings side by side, then the description in two columns.
- **Actions on the right.** Apply, status and the contact card stay in view.

People and Outcomes also use the full width. Smaller windows keep the current layout. The color picker never covers a button at any size. Leftover label and value lines at the end of a posting are joined or dropped.

### Fair warnings

A warning means the scorer checked a requirement and found a gap. It never means the check didn't happen.

- **What matches** pairs a requirement with the resume line that supports it.
- **Worth checking** lists at most three real gaps, required ones first, with the closest resume line when there is one. Keep each one short.
- Requirements the scorer never finished go in one closed line, "5 requirements weren't fully checked", which opens to show each with its closest resume line.
- Everyday tools such as Git, code review participation, Office and Jira are never warnings.
- The list shows only "Close match", without a gap sentence.

Three scoring rules change with this milestone.

- Code reviews require prior leadership only when the role guides others, conducts reviews for a team or sets its standards. Conducting design and code reviews and helping engineers make architecture decisions counts. Participation and Git proficiency alone carry no ownership limit.
- Pipeline ownership requires a build or operating duty for the person in the role. Look for pipelines anywhere in the verb's list of objects in the same clause. The type can be clear from what they do, such as processing images or automating model training. Commercial pipelines, pipeline reporting, reviews and forecasts, knowing best practices, another person's work and supervised assistance don't count.
- A heading on its own line can mark required qualifications. Recognize **Required**, **Required Skills**, **Required Skills & Qualifications**, **Required Qualifications, Capabilities and Skills**, **Required Background / Skills**, **Must Have Skills**, **Must-haves**, **Basic Qualifications** and **Minimum Requirements for the Role**, with or without bold marks or a colon. A sentence starting with “Required” stays a sentence.

The two ownership errors could cap fit at 7 and stop the remaining checks. The heading error could make a must-have look like a duty. Recheck only affected scores when an old ownership limit falls away or a newly recognized heading changes a requirement. Unshown jobs still follow the usual freshness, eligibility and selection rules.

Nightly triage and the manual recheck start with up to ten affected, delivered close matches still visible on Today, including the previous 14 local days. Posting age alone does not disqualify them. Later is allowed. Exclude normal picks, closed or expired jobs and any application, skip or tracking history. Recheck eligibility when saving so a decision made during scoring wins. A failed check leaves the old score in place and the rest of the run continues.

Save the previous scores and show the latest assessment on the original card. Drop “Close match” only when both the fit and local work cutoffs are met. Keep the delivery date and position. This separate pass never takes a seat, creates a pick or sends a notice.

### Nemotron chooses the jobs

The owner approved this switch on 2026-12-22. Until now the live agent scored every job with an untrained Qwen 3.5 4B and hand-written limits. On 39 jobs the owner had rated, which neither scorer was trained on, that combination approved none of the 13 good ones. Nemotron 3.5 Decision 8B with the small layer trained on the owner's ratings picked eight, and all eight were good. Eight was the most any scorer could get with three picks a day, and those 39 jobs had been used to compare many versions. A [later check on 88 unseen jobs](../scoring-research.md#final-check-on-held-out-employers) gives the fairer figure, 15 good jobs in 24 approvals.

**Scoring**

- Nemotron reads the title, posting, goals and resume facts exactly as it did in training and returns odds for each score from 1 to 10 for work and for fit. The trained layer adjusts those odds. The score is the most likely value.
- A job qualifies when work and fit are both at least 7 in every accepted location. Match odds are P(work ≥ 7) × P(fit ≥ 7). Other installations can opt into a higher secondary work floor.
- Three regular seats are available. A separate **Stretch** can appear even with all three seats filled. It needs work ≥ 8, fit exactly 6, at least a 30% chance of fit ≥ 7 and no credential block. Apply the same freshness and odds order. Store at most one a day in `stretch_picks` and count it separately in the morning notice.
- Compare normalized titles and similar descriptions across employers and boards. Keep different duties and locations separate. Prefer the direct employer listing and then the earlier posting. Exclude copies of anything shown, applied to or skipped.
- Fresher groups still come first (24 hours, 3 days, 7 days, older). Inside a group, the best match odds win instead of the newest posting.
- Every eligible job in a freshness group is scored before that group fills a seat. Older groups are scored only while seats are open. One night scores at most 400 jobs.
- Decision on 2026-12-22. Degrees never block selection. Nemotron judges fit. Retain license and exact graduation-date checks. Recompute clearance eligibility from the current posting for regular, stretch and pending picks, including stored revision 6 scores. Preserve scores and delivered picks.
- Read each government security clearance label with its value, including in flattened text. Ignore Markdown and separators when interpreting the field. A clearance label ends a preferred section. Keep the original posting for evidence. Ignore absent requirements, preferences, Public Trust, retail and customs uses, and application instructions.
- A named clearance level or a requirement to hold an active or current clearance blocks selection. An explicit option to obtain it, eligibility or sponsorship gets a reminder. A named type with no clearance required to start gets the same reminder. A separate requirement for an existing level takes precedence over permission to obtain a higher one. Ask for clarification only when the clearance itself is conditional. Keep a spaced level such as T S/SCI together and treat a following commute condition separately.
- Decode HTML references in company names and titles at intake and for saved displays. Preserve the original identity keys. Default `selection.include_freelance_gigs` to false. Exclude and count `freelance_gig` only for explicit freelance or independent contractor arrangements paired with AI model training or output evaluation.
- Prefer a location field for hybrid, remote and on-site labels. Only use description wording about the role’s working arrangement.
- A posting too long for the model is set aside and counted. It is never cut short.

**Notes**

- Default to `selection.notes = "rules"`. Review found that model notes still paired requirements with unrelated résumé evidence. Skip Qwen entirely in the nightly run. There is no pending notes count, missing-notes notice or unfinished disclosure in this mode.
- **Main requirements** quotes up to six required lines directly from the posting. If none are available, quote duties. **Check first** shows at most three warnings about a credential or clearance, documented years, an absent named tool or ownership. Put a higher degree first. Use “Asks for” or “Prefers” with the documented level, or ask whether the degree is required. For an obtainable clearance, show “Needs a security clearance you'd have to obtain.” For conditional requirements, show “Check whether a clearance is required.” An MSc abbreviation needs degree context so mail stops do not trigger education notes. Leave out résumé excerpts and inferred matches.
- In both modes strip list numbers and omit questions, recruiter and agency terms, legal and accessibility boilerplate, URLs, language boilerplate, culture blurbs and role introductions. Use individual duty and qualification sentences in postings without headings.
- In `"model"` mode Qwen runs after Nemotron exits, only for jobs about to be shown and undecided jobs still on Today without current notes. Allow 20 jobs before 06:45. Select at most ten real requirements and duties per job, required first, then specific duties. Omit everyday tools, general traits, pay, benefits, locations, application instructions, legal text and company descriptions. Send up to six at a time with the most relevant résumé facts first.
- In model mode **What matches** pairs at most five specific all or most verdicts with matching résumé passages. Validate citations by skill family or distinctive shared terms, falling back to retrieved evidence. Names, titles, dates and generic terms do not count. Use a fact at most twice. Put unsupported claims and failed checks in the closed disclosure.
- In model mode **Worth checking** gives up to three notes in order of missing credentials, documented years, absent required tools, ownership duties, then required lines rated some or none. Use missing-part wording only when grounded in the requirement. Notes never affect scoring, order or delivery. Report pending counts and causes in health.

**Running it**

- After Nemotron exits, wait up to 30 seconds for memory to recover and log the outcome. Check available graphics memory before starting Qwen.
- Nemotron uses the settings already checked on the owner's PC: 10 layers on the graphics card, the rest on the processor at low priority with four threads.
- The private manifest checks the model, executable, trained layer and both ten-point scales. Require heads, rank and snapshot, validate both matrices for each task and ignore extra export metadata. Require `scorer install --labels PATH`. A private `scorer check --reference PATH` reports counts and maximum distribution differences only and requires at least 95% mode agreement on each task. Keep private files and wording out of the repository and logs.
- A Nemotron startup failure still allows the scheduled board fetch. Retry scoring until 06:30, then report once in health and on Today. Qwen never substitutes as scorer.
- The site names the model behind each score.
- Old Qwen scores stay in the database but no longer choose jobs. There is no schema change, so returning to the earlier version needs only the earlier code.

#### Release undecided Qwen deliveries once

- `jobagent site release-undecided` previews how many deliveries would return to the pool. Require `--yes` to move them. Include every delivered regular or stretch pick originally scored below revision 6, even outside the 14-day view. Keep Nemotron deliveries in place. Exclude any job ever applied to, skipped or tracked as an application. Later and contact activity alone leave it eligible.
- Preserve the exact receipts together in one private `runs` record. Repeat safely. `--undo` previews restoration and `--undo --yes` restores jobs without a subsequent pick, decision or application tracking. Do not change the schema, feedback, ratings, contacts or reminders. Continue resolving old Discord buttons. Keep these jobs out of blind Practice.
- Remove released jobs from Today and the morning count. With nothing left to decide, Today says “New jobs arrive at 7:00 AM.” Preserve any scoring failure explanation.
- Check released candidates first on the next run within the existing budget. Require both scores to reach 7, the same credential and eligibility checks, a current posting and a verified link. Take at most one of the three seats per day for the highest match odds among qualifying released jobs, before freshness ordering. Exclude duplicate copies. Fill all remaining seats normally. A released job cannot use the separate stretch slot.
- On re-selection show “Second look” and the original date on Today. The new delivery follows the normal decision flow. Test release, safe undo, contact and Practice isolation, Discord actions, scoring priority, duplicate handling and the daily limit.

### Anywhere in the US

- Set `location.scope` to `"us"`. A single US office qualifies, even alongside foreign offices or a restricted remote option. Treat a plain city as an office. Only an explicit residence limit on a fully remote role can override that inference. Ignore conditional language when identifying work mode.
- Honor explicit residence limits, including distance requirements and complete lists of approved states. A remote state label limits residence unless the posting opens the job more widely. Keep a remote city label and show “Remote · Atlanta, GA” with “Listed as remote in Atlanta. Check whether you can live elsewhere.” under **Check first** when residence is unclear.
- Read a city followed by its state or district as a city even when the names coincide. A general residence list takes precedence over a narrower list for hourly roles. Keep a US option alongside a foreign country and accept nationwide labels with US work authorization.
- Recognize state codes before cities, city and county pairs, known cities in building labels and US country labels. Read foreign place names as a whole. For a missing or generic label, require a US workplace, US work authorization or US pay with a US employment statement. For nationwide and multiple-state remote labels, explicit US pay also suffices. Leave uncertain jobs unscored.
- Apply the same rule to new and cached jobs, reports, selection and the $80,000 base-pay floor by worksite. Today lists US options first with city, state and known work arrangement. Preserve existing scores. Distance to an office carries no warning or score adjustment.
- Use United States for each HiringCafe physical search. Keep the existing remote queries, request and page budgets, freshness order, 400-job scoring limit, three seats and separate stretch. Preserve custom metro configurations.

### Excluded employers

**Goal** (Site 4f, approved 2026-12-22). The user can privately exclude employers and industries before scoring and again before selection. No score overrides an exclusion. Skip excluded boards and contact lookups. Keep prior deliveries and application history.

Read `excluded_employers.json` beside the database. A missing file disables exclusions. A malformed file stops the run. Match normalized names and whole words, with explicit exceptions taking precedence across groups. For posting text, ignore boilerplate and require a decisive phrase, two distinct phrases in one group, or three mentions of one phrase. A weaker match adds one **Check first** reminder quoting the posting. Keep the list private and report only the count.

**Out of scope** includes a settings page, automatic learning from skips, score changes and rewriting saved history.

**Files** include `pipeline/exclusions.py`, its callers in discovery, filters, scoring, selection, Practice, board and contact requests, Today, scheduling and coverage, plus [setup](../setup.md#exclude-employers-and-industries).

**Check** with `tests/test_exclusions.py` using fictional names and postings. Verify thresholds, exceptions, skipped text, private reminders, invalid files, saved scores, application history, request limits and counts. Time 5,000 fictional postings locally.

### Contact card

The card shows name, role, company, why this person, any shared background, LinkedIn link, email and X profile. Actions are **I reached out** and **Someone else**.

- Email appears when an existing provider returns a verified work address. **Copy** puts the bare address on the clipboard so it can be pasted into Gmail.
- X appears only when a provider ties it to the same LinkedIn profile, or the owner adds it. **Find** opens an X search in a new tab. The agent never guesses which account belongs to someone.
- With no confirmed person, **Search LinkedIn** opens a people search for the team and **Add someone** saves the person the owner found.
- **Find on Apollo** copies the name and company and opens Apollo in a new tab.
- The owner can add or edit an email or X profile. Those values are labeled as added by the owner.
- The agent never looks up, stores or shows phone numbers.
- The old template drafts are removed from the site and from Discord.
- With a Hunter key, **Find email** looks up one work address on request. Hunter's free plan lists API access and 50 credits a month, one per email found. Cap it locally at 50 a month. The request holds only the contact's name and employer.

**Retention change.** Contact names are now hidden after a day and deleted after seven, so a five-day follow-up would show "Saved contact #3". Keep the card details once the owner applies to the job, contacts the person or edits the card. Delete them 90 days after the application is archived. Untouched suggestions still expire after seven days.

### Contacts that show up

From 2026-12-23 to 2026-12-26, one of the 12 delivered picks had a suggested person. A live check on 2026-12-26 found four faults behind the empty cards and missing emails.

- **The wait was too short.** Monid runs took 5.4 and 6.4 seconds against a six-second limit. Allow 20 seconds for a Monid run and its status checks. Keep six seconds for the catalog, inspection and Exa requests. Request caps, free-price checks and the 60-second wait before the morning notice stay as they are. A lookup still running after that wait continues and saves its result.
- **Exa's dates were not read.** Exa returns work and school entries with `dates: {"from": "2021-09-01", "to": null}`. The reader only knew `start` and `end`, so it found no current job and dropped every person. Read both spellings. A start with an explicit null end is current. A start alone is still not evidence of a current job.
- **Monid splits some headlines in the wrong place.** For “Manager - Risk Analytics — Example”, it returns the title “Manager” and the company “Risk Analytics — Example”. When the company contains a spaced em dash, the part after the last one is the employer and the rest belongs to the title. Both the row and any matching Exa record then agree on the employer. Leave every other row unchanged.
- **Verified work emails were not recognized.** Monid returns `{"email": …, "verified": true, "employer": {"name": …, "domain": …}}`. The reader wanted a `workEmail` field and a domain that spells out the whole company name. Also accept an `email` marked verified when the provider's employer name matches the company on the job and its employer domain equals the address's domain. A subdomain does not count as equal. Personal mail services, conflicting flags, another person's profile and several matching records are still refused.
- An end date after the day of the lookup is not a finished job or a finished degree. A dated school entry with a null end is not a finished degree. Undated school entries keep the current rules.

**Past employers.** The private profile can list them at the top level, next to `education`:

```json
"employment": [{"organization": "Lantern Maps", "role": "Analyst", "aliases": ["Lantern Maps Group"]}]
```

- Only contact matching reads `employment`. The scorer, its prompts and the **Check first** notes give identical results with or without it.
- `role` is required and follows the existing rule that projects and advisory work do not count. `aliases` is optional.
- Compare names without case, punctuation or a legal suffix, on the person's side and the profile's side. The card shows the `organization` name. Matching stays exact otherwise. “Lantern Maps Capital” does not match “Lantern Maps”.
- Keep the Bain, Berkeley and existing bullet rules. A campus job is still not a degree.
- A malformed entry is ignored and the other entries still count.
- Nothing about the owner's background is sent to a provider.

### Contacts at the right level and deal-focused jobs

Site 4m, approved 2026-12-26. Three changes, with no change to the scorer, its prompts or saved scores.

**1. Contacts closer to the opening.**

- A title such as General Manager, VP, SVP, Head of, Managing Director or Chief is a **senior leader**, never a "likely direct manager". A Director is also a senior leader when the opening is junior or an associate, analyst or similar role without a senior or manager title. Someone the posting names as the hiring manager keeps that category and stays first at any level.
- A senior, lead, staff or principal colleague in the same function can be suggested when the opening names no team or product to check against. The card says the team is unconfirmed. Every existing refusal still applies, including a different team, a different function and conflicting records.
- Read the person's `location` from the provider row. When the job is not remote and both states are known and different, the person is a weaker match. An unknown location on either side is not a weakness. Resolve places with the existing US location code. Show only resolved state names, never raw provider text.
- Order: the named hiring manager, people with no weakness, people with one weakness, people with two, general recruiters. The existing score breaks ties inside each group. A weak match can still be suggested when nobody better is found, and the card names each weakness in plain words, for example "May be too senior for this role" and "Based in Minnesota. The job is in Georgia."
- For a job that is not remote, the Exa query may add the job's public city and state. Send nothing else new.

**2. Corporate development searches and older picks.**

- Corporate development and M&A are their own function for contact searches. "Associate, Corporate Development and Strategy" searches for corporate development people, not strategy people. Data science and analytics titles keep their own function when both appear.
- Look people up for every delivered main pick with a confirmed open link, whatever its posting date. Stretches still get no automatic lookup. An application added from a pasted link keeps the seven-day limit. The **Find a contact** button follows the same rule. Request caps are unchanged.
- The freshness order and the outreach statistics do not change.

**3. Deal-focused jobs.** The owner wants these only when the work is analytical.

- `selection.title_exclusions` in `config.yaml` holds `terms` and `unless`, both lists of whole-word phrases. A title that contains a term and no `unless` phrase is out before scoring and again at selection. Coverage counts it as `excluded_title`. A missing setting excludes nothing. An invalid one stops the run with a plain message.
- Ship with the terms corporate development, corp dev, M&A, mergers and acquisitions, and investor relations. The exceptions are analytics, data, data science, data scientist, machine learning, quantitative, pricing and forecasting. "Analyst" alone is not an exception.
- Delivered picks, applications, their history and pasted applications stay as they are.
- Remove the "corporate development" discovery phrase, since those results would now be discarded.
- For jobs that remain, add one **Check first** notice when a large part of the work is investor relations or M&A: "A large part of this job is investor relations." or the same with "mergers and acquisitions", with a quote from the posting. A large part means a duties heading that names it with a share of at least 25%, a duties heading that names it followed by at least two duties, or at least three separate duties that name it. Ignore the company description, benefits and preferred qualifications. The notice leaves room for all three requirement checks and does not change scores or order.

### Job posters, recruiter jobs and people abroad

Site 4n, approved 2026-12-27. The scorer, saved scores, pick order and request caps do not change.

**1. The person who posted the job.**

- The link check already opens public LinkedIn job pages. When that page has a "message the recruiter" section with one person, read the name, the `/in/` profile link and, when shown, the title. Make no extra request. A blocked, failed or changed page gives no poster and does not affect the link status.
- Treat the page as untrusted. Accept the poster only from an active result on `www.linkedin.com/jobs/view/`, from that section alone, through the existing name and profile checks. Several different people in the section means no poster. Names with accents are valid and their percent-encoded profile links must work.
- Save the poster with the link check for the exact job URL. A later check of the same URL that cannot read the page keeps it. A changed URL drops it. Delete posters on the schedule for untouched suggestions.
- The poster is the first contact, in the category "job poster", with the note "Posted this job on LinkedIn." Skip the people searches. Still make the one email lookup within its cap. A poster found after a contact was already saved replaces an untouched suggestion.
- One person can be the poster of several jobs. The rule that hides people already suggested for another job does not apply to posters. If the owner already contacted them about another job, show them with "You already contacted this person about another job." A person the owner dismissed for this job stays dismissed.

**2. Jobs posted by a recruiter.**

- Detect these with the same rule as the recruiter notice. Extend that rule to an agency "partnering with", "partnered with" or "working with" a described business "to hire" a role, in third person as well as first person. Ordinary partnerships that hire nobody stay out.
- Without a poster, suggest only a recruiter or recruitment consultant at the agency who covers the job's function. Never call an agency employee a likely direct manager or team member. With no such person, suggest nobody.
- For every recruiter job, the opening question is "Ask who the employer is and what they need first."

**3. People outside the US.**

- Classify a provider location as US, abroad or unknown. Recognize countries generally, and large cities that profiles list without a country. Keep this list for contacts only, so job filters do not change.
- Leave out a person who is abroad. When provider rows disagree, keep them as a weaker match with the note "May be based outside the US." A job poster or a named hiring manager stays, with the same note. An unknown location is still not a weakness.

**4. Slow email lookups.** The provider can take more than 20 seconds the first time it looks a person up. Allow 60 seconds for the email run and its status checks. Other waits stay as they are. The morning notice still goes out after at most 60 seconds, and a lookup in progress still finishes and saves.

### Openings checked on the company's own site

Site 4o, approved 2026-12-28. The scorer, its prompts, saved scores and the contact request caps do not change.

A job board can list a role after the company has closed it. Before a job takes a seat, look for it on the company's own hiring site.

**1. Three results.** Each finalist whose link check passed gets one of these:

- **Confirmed.** The role is open on the company's site. This includes a link check that already ended there. An active job page on www.usajobs.gov confirms a federal job.
- **Not listed.** The company's complete list was read and the role is not on it. The job cannot take a seat, and the next best job is checked.
- **Can't tell.** Everything else: no site found, a blocked, slow, changed or oversized response, a partial list, an unclear title or location, or a cap reached.

An open result on a job board alone is never Confirmed. Decide from known hiring systems and the employer's identity, not from a list of boards, because new boards appear.

**2. Finding the site.** Use these in order:

1. Links and native IDs already saved for the same employer. Ignore legal suffixes.
2. The employer's careers page on a domain guessed from its name. Allow redirects across .com, .org and .io for that same name. Drop tracking parameters. Require an exact employer phrase in a title or heading segment and a link to a supported hiring system.
3. A hiring-system address guessed from the name. This can confirm a role, never reject one, because another company can own that address.

Remember a found site or a definite search miss for seven days. Retry an interrupted search after 30 minutes. Other inconclusive searches last one day. Support Workday, Greenhouse, Lever, Ashby, Paylocity and Oracle lists. Avature and other employer pages are confirmed only by the existing link check.

**3. Matching the role.**

- Match the normalized title and a compatible location. When the board names only the US, accept any US location for that exact title. This includes remote US listings. Keep the usual location check for a city or state. When a description is available, it must not describe a clearly different job.
- Reject only when every known site of that employer was identified with certainty and read completely, and no title is the same or close. A close title or a different location is Can't tell. A missing location matters only for the same or a close title. An identified Workday site may use a different legal employer name.
- Read one page at a time. Stop at the first confirmed job. Skip malformed rows. Keep valid rows if a later page fails. Either problem makes the list incomplete.
- When a list is too long to read, search it by title. A search can confirm a role, never reject one.
- When the company's list has the role, a stale or blocked board link does not matter. The job is Confirmed.

**4. Order.** (Replaced by 4p.) Confirmed jobs come first, across all ages. Can't tell jobs only fill seats that are still empty. The existing order applies inside each group. The same rule applies to a second look and to the daily stretch. Keep checking down the list until the seats have confirmed jobs, the candidates end or the cap is reached. Existing age and match limits for blocked links still apply.

**5. Recruiter jobs.** The employer is not named, so there is no site to check. They keep the recruiter note and their current place in the order, beside Confirmed jobs. Never look for the role on the agency's own site to reject it.

**6. On the card.**

- **Apply** opens the company's posting for a Confirmed job.
- A Can't tell job shows "Couldn't confirm this on the company's site." as a Check first note. It replaces the existing unconfirmed-link note, so there is one note, not two.
- Delivered jobs keep their place and are not rechecked for removal.

**7. Limits.** At most 40 employers and 300 requests a day, reserved before each request, and 20 seconds per job. Protect the last 60 requests and six employers for saved, undelivered picks. At the cap, fill remaining seats under the existing link rules. Give the whole verification pass five minutes. After that use only current evidence. Keep the existing spacing per host, public-address check and User-Agent. Send only the public title or company name. Retry a transport error, timeout or HTTP 5xx once within the same budget. Count the retry. Skip retries for HTTP 403 and 429. A result normally lasts four hours, including a cap. If network trouble or server errors prevent a decision, check again after 30 minutes. Recheck expired picks from 02:00 before the 07:00 message. Not listed lasts seven days, but a new posting link is checked fresh. A failure here never stops the other jobs, the search or the message.

Health shows the counts of confirmed, not listed and can't tell. `jobagent misses` gives the reason for a job that was not listed.

### Match first, then place and age

Site 4p, approved 2026-12-28. This order replaces every earlier rule about pick order, including "confirmed jobs come first" in 4o. The scorer code, its prompts, the trained head, the 7 and 7 cutoffs and the contact request caps do not change.

**1. Words.**

- **Good:** a match probability of at least 80%. **Decent:** any other job that passes the cutoffs.
- **This week:** posted at most 7 days ago. **Older:** more than 7 days, or no reliable date.
- **Preferred place:** a job in one of the configured metro areas, or a job that is remote across the US. For a job with several locations, one preferred location is enough. A bare state or "United States" without remote is not a preferred place.

**2. Levels.** Match matters most. Place is a preference. Age raises the chance of a reply. A lower level always goes first.

| Level | Match | Place | Age |
| --- | --- | --- | --- |
| 1 | Good | Preferred | This week |
| 2 | Good | Other | This week |
| 3 | Good | Preferred | Older |
| 4 | Good | Other | Older |
| 5 | Decent | Preferred | This week |
| 6 | Decent | Other | This week |
| 7 | Decent | Preferred | Older |
| 8 | Decent | Other | Older |
| 9 | Below 50% | Any | Any |

The 50% minimum is a config value. Level 9 jobs still pass the cutoffs, so they can fill a seat that would otherwise be empty.

**3. Inside a level.** Sort by match plus a small age bonus: 5 points up to 24 hours, 3 points up to 3 days, otherwise 0. The bonus never changes Good to Decent or the reverse. Round the total to a whole percent. For equal totals, put jobs confirmed on the company's site, and recruiter jobs, before Can't tell jobs. Then use the newer posting and the existing tie-breaks.

**4. Everything uses this order.** Main picks, second looks, the daily stretch, previews, the replacement of a closed job and `jobagent misses` share one ranking function. A second look has no head start. The limits of one second look and one stretch a day remain. An undelivered reservation has no head start either: a better job found later in the night replaces it. Delivered picks never change. Not listed and closed jobs still cannot take a seat, and the current limits for unconfirmed links stay.

**5. One job per company per day.** Main picks and the stretch together contain at most one job per employer. Keep the best one. The others stay eligible for later days. Ignore legal suffixes and capital letters, and treat two names as one employer when they share an identified company hiring site or employer domain. Never treat a shared job board or hiring system as an employer.

**6. Bulk imports.** When one source gives five or more jobs from one employer publication times within two minutes of each other, that time shows an import, not a posting. Treat the date as unknown everywhere the age is used, including the card. A plain date without a time, or exactly midnight, is not evidence of an import. A date from the company's own page still counts.

**7. Nightly work.** A good match can be several days old, so a full set of jobs from the last 24 hours no longer ends the night. Run the scheduled search every night. Score waiting jobs in this order: second looks, preferred places from this week, other places from this week, then older jobs. Newest go first in each group. Stop only when no waiting job could outrank the current picks, even with a perfect match. Keep the 400-score cap, the 06:30 limit, retries, partial-group protection and the GPU rules.

**8. Search words.** Remove pricing titles and pricing phrases from the searches, the priority titles and the title-exclusion exceptions. Remove pricing from the business scoring guide in `sample_data/rubrics/biz.md`. Do not add a pricing exclusion: a data science job that includes pricing work still counts.

**9. On the site.** Show jobs in the saved order. No new badge or label is needed.

### Follow-ups and outcomes

An application is in one of three stages. The site works out the first two from dates, so the owner never has to answer "How did it end?".

| Stage | When | Where |
| --- | --- | --- |
| Fresh | The first 14 days after applying | Applied |
| The void | 14 days without hearing from the company | Applied, in its own group |
| Rejected | The owner marks it, or it spends 90 days in the void | Archive |

A reply, screen, interview or offer moves the job to **In conversation**.

| When | What the site asks |
| --- | --- |
| Five business days after messaging someone | Follow up with this person |
| Five business days after applying, if nobody was messaged | Reach out, with the suggested contact |

- The 14 days count from the day the owner applied or reopened the application, or from the last news from the company, whichever is latest. A conversation that goes quiet for 14 days also enters the void. An offer never does.
- The owner's own messages and follow-ups do not move a job out of the void or restart its 90 days. Only news from the company does.
- Moving to Rejected after 90 days is automatic. Archive and Outcomes show it as "No reply for 3 months", separate from a rejection the company sent. It runs once a day before the morning message and catches up after downtime.
- Late replies are normal. **Got a reply** is one click on every job in the void and in Archive, and moves the job back to In conversation. On a job already in conversation it records new news and restarts the 14 days. It never lowers a recruiter screen, interview or offer to a plain reply.
- A job has at most one reminder due at a time. Messaging someone replaces the "Reach out" reminder. "Reach out" ends when the job enters the void. A person follow-up still comes due there.
- A reply, interview, rejection or withdrawal stops the reminders.
- A reminder is due for the whole day in the owner's time zone, so the 07:00 message counts what is due that day. The site and the message use the same count.
- A posting that closes after the owner applied does not stop its reminders.
- Applications from before this update get no "Reach out" reminders. Otherwise they follow the same stages from their original dates.
- Reopening an application makes it fresh again from that day. Reopening a skipped job returns it to Today as undecided.
- Reminders appear on the site and in the morning count. There are no extra reminder messages.
- `JOBAGENT_FOLLOWUP_DAYS` still controls the five days. The 14 and 90 days are settings in `config.yaml`.

### Gmail

- The owner creates a Google Cloud project with the Personal user type and a desktop client. Google documents Personal apps as limited to the creator's account, with no verification and no seven-day sign-in expiry. Its pages do not say whether that covers restricted Gmail scopes. Test the sign-in before building anything on it.
- `jobagent gmail login` requests `gmail.readonly` only and rejects any broader grant. Tokens stay in a private local file next to the database. Follow the pattern in `sources/nextplay_auth.py`.
- Search only for mail that matches a tracked company, a known application system, a saved contact or a LinkedIn message notification. Never list the whole inbox. Cap messages per check.
- Check before the morning message, again at 17:00, when the owner clicks **Check now**, and when the owner opens the site if the last check was more than 15 minutes ago.
- The check on opening runs in the background. The page loads at once with saved results and updates when the check finishes. It never sends a Discord message. Several open tabs share one check, and a failed check also waits 15 minutes before the next automatic try.
- Clear cases use fixed rules. Unclear ones go to the local model, which has no tools and returns only a category and an exact quote. Email text never leaves the PC and is treated as untrusted.
- Save the Gmail message ID, date, matched job or person, category and the owner's answer. Do not save the subject, body or quote.
- A clear rejection moves the job to Rejected directly, whether it is an automated message or a person's reply to the owner's email. It must match exactly one application. Archive then says "Rejected by email, December 21" with **Open email** and **Not a rejection**, which puts the job back where it was.
- If the email could belong to several applications, or it is unclear whether it is a rejection, the site asks instead. A person who says they can't help or aren't the right contact is not a rejection. That closes the conversation with them, and the application stays open.
- Everything else is a suggestion, such as "Sage Ledger may want an interview". Nothing changes until the owner confirms. An unmatched recruiter becomes a suggested new person.
- Email is checked before the daily automatic rejection, so a late reply is seen first.
- If a rejection email arrives for a job already archived as "No reply for 3 months", the result changes to the rejection.
- Matching includes jobs in the void and in Archive, because replies can come months later. A likely late reply suggests moving the job back to In conversation.
- The 17:00 check sends a Discord message only for a likely reply or interview that the owner has not already seen on the site.
- If Gmail access lapses, the site says so and everything else keeps working.

### When scoring can't start

**Goal** (Site 4g, approved 2026-12-23). On the first night after the switch, the background service could not find `nvidia-smi`, because its search path leaves out the folder where WSL installs it. No jobs were scored. The checks before the switch ran from a terminal, where the tool is found.

- Look for `nvidia-smi` on the search path, then at `/usr/lib/wsl/lib/nvidia-smi`. Give a missing tool and a failed reading different messages.
- `jobagent scorer check --quick` validates the installed files and reads free graphics memory without loading the model. `ops/upgrade-wsl.py` runs it in the environment systemd gives the service, after the service is up. A failure prints a clear warning and leaves the new release running.
- When a night's scoring fails, the morning Discord message mentions the owner, gives the reason and links to the site, along with any jobs or follow-ups.
- A complete manual `jobagent triage` later the same day clears the failure from Today and keeps the original reason in the run record. A `--limit` run or another failure leaves it in place.
- Today and the tracker read `master_resume.yaml` beside `agent.db`, even when `config.yaml` is in another folder. If the profile is missing or unreadable, keep clearance reminders and show “Your resume file couldn't be read, so years, tools and degrees weren't compared.” This line counts toward the three **Check first** notes. Skip all comparisons that need the profile.
- A degree offered in place of experience gets no degree warning. Keep the warning for a higher degree the posting asks for. These display rules leave scores, selection and eligibility unchanged.

**Out of scope** includes automatic daytime scoring, a second Discord message after a manual catch-up, schema changes and any change to scores or selection.

**Files** include `providers/nemotron.py`, `scheduler.py`, `discord_bot.py`, `cli.py`, `ops/upgrade-wsl.py`, `review_web.py`, `today.py`, `pipeline/notes.py`, `pipeline/qualifications.py`, [setup](../setup.md) and [scheduling](../scheduling.md).

**Check** with `tests/test_nemotron.py`, the delivery tests and the upgrade tests. Exercise both detail pages through `SiteServer` in `tests/test_site_today.py` with separate config and database folders. Then run the quick check through systemd on the owner's PC and confirm it fails on the previous release and passes on this one.

### Pay ranges in words and quiet tool notes

**Goal** (Site 4h, approved 2026-12-24). Read "between $80,000 and $120,000" as one range. The reader took the first amount alone, so a posting could show the wrong pay or fall under the pay floor by mistake. The owner also asked for no notes about Excel or Tableau.

- Read "between X and Y", "X and up to Y", "X up to Y" and "from X up to Y" as one range when both ends are US dollar amounts and the second is higher. Keep separate amounts separate, such as base pay followed by a bonus, commission or equity.
- Saved jobs can hold the first amount, or both ends as two separate amounts. When the posting text now gives a range with those ends, use the range for the pay label and the floor. Apply this on reading. Leave saved rows alone.
- `selection.quiet_tools` lists tools that never get an "isn't on your resume" note. The owner's list is Excel, spreadsheets and Tableau. A choice such as "Tableau or Power BI" is quiet too. A separate Power BI requirement still gets its note. The setting never says that the resume shows a tool, and it leaves scores and selection alone.
- The five-year limit stays. A posting that asks for 5+ years can fill a normal seat or the stretch and keeps its years note. A posting that firmly asks for six or more is left out.

**Out of scope** includes rewriting saved pay, changing the pay floor, schema changes, prompts and scores.

**Files** include `pipeline/pay.py`, `pipeline/notes.py`, `today.py`, `config.yaml` and [setup](../setup.md).

**Check** with `tests/test_market_pay.py` for the wordings, saved rows and the floor, and `tests/test_site_today.py` for the pay label and notes on both detail pages. Then compare the pay label and the floor result for every saved posting on the owner's PC before and after the change.

### Openings we can't confirm and recruiter posts

**Goal** (Site 4i, approved 2026-12-25). On two nights the scorer approved 21 jobs, and 12 of them lost their seat because the link check was blocked. Most of those links end at a board that refuses automated requests. A fresh strong match should still get a seat, with a plain note. Recruiter posts that hide the employer also get a note, because the employer rules can't be checked.

**Openings we can't confirm**

- A regular pick may use an unverified link when all of these hold. The posting time is known and no more than 72 hours old. Match odds are at least 75%. The last check was blocked or gave no clear answer.
- Blocked or unclear means HTTP 401, 403, 429, 999 or 5xx, an access challenge, a timeout, or a page with no job-specific signal. A closed posting, a passed deadline, a 404 or 410, a redirect to a general careers page, several postings on one page and a changed listing still lose the seat.
- Keep the existing order. Freshness comes first and then match odds, and a confirmed copy of the same role still wins over an unconfirmed one. An allowed unconfirmed opening fills a seat, so the nightly search can stop.
- Check the link again before delivery under the existing rate limits and waits. Never retry sooner, change the User-Agent, or try to get past a block. If the new check shows the job is closed, release the seat.
- Stretches and second looks still need a confirmed link.
- Show **We couldn't confirm this is still open** first under Check first, in both notes modes. The job stays in To decide on later days until the owner decides or a check finds it closed. Remove the note once a check confirms the opening.
- Settings are `selection.unconfirmed.max_age_hours` (72) and `selection.unconfirmed.minimum_match` (0.75). Leaving `unconfirmed` out keeps today's behavior.

**Recruiter posts**

- Show **Posted by a recruiter. Ask who the employer is before you apply.** when the posting clearly says so, for example "our client is", "on behalf of our client" or "we're partnering with a software company". Quote that sentence. A company name such as "Example Staffing" or "Example Recruitment" also counts, without a quote.
- Ordinary mentions of "our clients", an in-house talent team and warnings about agencies do not count.
- The note never changes scores, seats or order.

Both notes appear before the requirement notes and don't use up their three places.

**Out of scope** includes finding the employer's own copy of a posting, new sources, schema changes, scores and prompts.

**Files** include `pipeline/availability.py`, `pipeline/selection.py`, `pipeline/notes.py`, `today.py`, `db.py`, `site/today.js`, `config.yaml` and [setup](../setup.md).

**Check** with `tests/test_selection.py`, `tests/test_site_today.py` and the existing link check tests. Then compare the seats each recent night would have had, and read every recruiter note, on a private copy of the owner's data.

### Nights that go wrong

A full read of the code on 2026-12-25 found failures that could cost a morning. Each one below was reproduced before being listed. Results on a normal night must stay identical.

**A scorer that stops answering.**

- A rating request waits at most 60 seconds, down from 300. A normal one takes about a second and a half.
- After one timeout the run moves on to the next job. A second timeout in the same run counts as an outage. The run stops, the server exits, and the usual retries start a fresh one until 06:30.
- A job that times out twice in one night waits for the next night, so one bad posting cannot hold up the rest.
- The existing outage message appears if nothing recovers by 06:30. The day never says "No matches today" because of timeouts. Timeouts are counted as timeouts, not as bad replies.

**A failed source on a day without regular picks.**

- From 07:00, a confirmed stretch or a follow-up that is due goes out even if a source failed. The usual single notice is sent and the health line still names the failed source.
- A day with nothing at all to show keeps waiting for the failed source, as today.

**A source that changes its format.**

- One bad row is skipped and counted. A bad optional pay field drops the pay, not the job.
- One bad board is reported as failed and the next source still runs.
- A database error during the search counts as a failed search, shows in the health line and retries. It must not be hidden as a source problem. At 07:00 whatever is ready still goes out.
- A board that returns rows but no usable ones is reported as a problem. Rows already saved count as usable.

**Screening that blocks the site.**

- The screen reads its rows, closes the read, then does the slow checks. Saving on the site during a screen must work.
- The screen should be faster, with identical decisions and reasons for every posting. The aim was half the time. The result was about a third less (11.5 to 7.5 seconds on the live inventory), accepted because saves no longer wait for it. On the live inventory the largest costs are the exclusion check (about 30%), the experience parser (25%) and location matching (15%).
- Checks on unchanged postings are reused through a whole run, including the minute checks on a day without picks. Decisions, expiry, applications and exclusion list changes are always read again.

**Warnings that go missing.**

- A manual scoring run clears the outage warning only if none of its jobs failed.
- When scoring and the notice both fail, the health line says both.
- A missing or unreadable profile is handled like an outage, with a fixed message that never includes a path or file contents. Sources are still searched and Today shows the warning.

**An edited posting.** When a waiting job's title or text changes, its saved link check is dropped along with its score.

**Two display bugs.** On an earlier job, the location and "Second look" run together. Give the label its own line. Bold markers left over from a posting (`**` around or after a label) should not show in the description.

**Tests.** The Himalayas test that sleeps for a real second uses a fake clock. The notes test that passes on empty lists must require a line. Remove `has_hiringcafe_job` and `search_ids`, which nothing uses, and keep their malformed input cases by testing the parser directly.

Not in this milestone, with the reason:

| Finding | Why it waits |
|---|---|
| Two jobs that differ only after `#/` in the link | None of the 5,983 saved links has this shape |
| Himalayas edits that hold back a job | No saved job is held back by one |
| A tier left unfinished at the 400-job cap | Normal nights score 19 to 93 jobs |
| A pick that closes during the few seconds of the stretch check at 07:00 | Rare, and Today already marks it closed |
| Practice reviews hiding a score | No unfinished review covers a shown job |
| A manual `select` followed by a day offline | The nightly service never does this |
| New text on a card already shown beside its old score | Needs a saved copy of the posting, a separate change |

## Nightly backups

Approved by the owner on 2026-12-25. Until now the database was copied only during an upgrade. This adds one private copy each night on the same PC and keeps the last seven.

**When.** At the first check of each scheduled day, after `nightly_at` and before the search starts. The copy then holds everything the owner did the day before, and a bad night cannot reach it. A PC that was off at 02:00 makes the copy when the service next starts. One copy per scheduled day.

**What.**

- `agent.db`, taken with SQLite's online backup API and never by copying the file.
- The private files that nobody can download again, when they exist: the resume profile, the private employer list, the owner's company board file, the local artwork folder and the files in `data/models/nemotron`.
- Not saved: `.env`, the site access key, the Next Play sign-in, logs, traces, lock files, experiments and the source pilot. The guide says how to recreate the first three.

**Where.** `config.yaml` gets `"backups": {"folder": "~/jobagent-backups", "keep": 7}`. The folder is outside the checkout, so cleaning or deleting the checkout leaves it alone. Folders are mode 700 and files 600. A config without the section makes no backups. Bad values are reported at startup like other settings.

**Safe by construction.**

- Each copy is built in a temporary folder inside the backup folder. It is renamed to its date (`2026-12-26`) only after `integrity_check` passes and the schema version matches the live database. Data reaches the disk before the rename. A failed or interrupted attempt leaves no dated folder, and the next attempt removes its leftovers.
- A dated folder is never overwritten. If the date already exists, that day counts as done.
- Old copies are removed only after a new one is in place. Only dated folders count toward the seven. Anything else in the folder is left alone. A week of failures removes nothing.
- The backup folder records which database it belongs to. A different database, such as a test or a second checkout, is refused before anything is written or removed.
- Links are not followed, for the private files or for the backup folders to remove.
- `Pipeline` makes no backups unless `run` or `serve` turns them on. No test may write outside its temporary folder.

**A failed backup never stops the search or the morning message.** It is retried every 15 minutes and the health line says so with a fixed message that has no path. A copy never contains a half-finished backup record. When the newest good copy is more than two days old and the latest attempt failed, Today shows one quiet line, for example "Your job data hasn't been backed up since Dec 23." If no copy has ever worked and the first failure is more than two days old, it says "Your job data hasn't been backed up yet." The line goes away after the next good copy.

**Restoring.**

- `jobagent backups` lists the copies with local time, size and number of applications. It writes nothing.
- `jobagent backups restore 2026-12-26` checks the copy again, refuses while the service holds its lock, refuses a copy from newer code, and shows what it will do. It changes nothing without `--yes`.
- With `--yes` it first moves the current database and its sidecar files to `before-restore-<time>` in the backup folder, then puts the copy in place through a temporary file and a rename. If anything fails, the current database goes back. Private files are put back only where they are missing and never replace an existing file.
- It works when `data/agent.db` or the whole `data/` folder is gone.
- The guide says that a restore loses anything done after that copy, and that restoring the same day may search again and send that day's notice again.

Not covered: a failed drive or a lost WSL installation, because the copies are on the same disk. A copy elsewhere would be a separate decision.

## Milestones

Work happens on a branch in a separate worktree, because the live service runs directly from the main checkout. The worktree has no `data/` or `.env`. Tests use temporary databases and fake Discord and Gmail servers. Each milestone also updates the affected guide and `docs/progress.md`. The first one adds these milestones to `DESIGN.md`.

| # | Milestone | Check |
| --- | --- | --- |
| 1 | Delivery without cards: schema 27, delivery time, one morning message | `pytest tests/test_delivery.py` covers one message and no cards, no repeats the next day, restart without a second message, Discord outage with jobs still on the site, an empty day, near matches, and a schema 24 and 26 upgrade that keeps history |
| 2 | One site: shared server, remembered sign-in, Practice page, demo mode | `pytest tests/test_site.py` covers access rules, both APIs, no scores in Practice and demo isolation. `uv run --offline --no-sync jobagent site --demo` opens in a browser |
| 3 | Today page and contact card | `pytest tests/test_site_today.py` covers description, pay, apply link, actions, undo, copied and pasted details, X links, retention, removed drafts and hostile posting text. Screenshots at desktop and laptop widths |
| 3b | Owner's theme: the six color sets, Alegreya, logo, optional local artwork and color picker | `pytest tests/test_site_theme.py` covers contrast, saved choices, local assets and missing artwork. Compare every page with the mock-up in a browser |
| 4 | Applied, People, Archive, Outcomes, follow-ups and the void | `pytest tests/test_followups.py` covers both reminders, weekends, the 07:00 count, snooze, one item per job, the void, automatic rejection, late replies, older applications, undo, reopening and counts. Click through the demo from pick to archive |
| | **Go live.** Back up the database, merge, restart, test the Discord link | One real morning with one message and working pages |
| 4b | Layout for wide windows | Browser checks at 2560, 1920, 1440 and 1100 pixels on every page: no empty half, no sideways scroll, nothing covered by the color picker, keyboard order and focus kept. The owner checks it on their monitor |
| 4c | Fair warnings and three scoring corrections | `pytest tests/test_site_today.py tests/test_triage.py tests/test_assessment.py` covers unfinished checks, the three-warning limit, everyday tools, review leadership, technical and commercial pipelines, required headings and targeted rechecks. Check score changes, concurrent decisions, seats and delivery history |
| 4d | Nemotron chooses the jobs | Compare requests and arithmetic with fictional labels. Verify private reference counts, tier completion, restart limits, distinct openings, a separate stretch, credential routes, both notes modes, encoded names, freelance filtering and board fetch during an outage. |
| 4e | Anywhere in the US | `tests/test_us_locations.py` checks US and foreign options, remote restrictions, uncertain evidence, cached imports, site pay, Today and unchanged search counts. Check legacy metro rotation too. |
| 4f | Excluded employers | `tests/test_exclusions.py` checks the private file, text and employer rules, saved candidates, preserved history, skipped requests and aggregate counts. |
| 4g | When scoring can't start | `tests/test_nemotron.py` finds the GPU tool outside the search path. Delivery tests cover the mention, reason and link. A manual catch-up clears the failure. The quick check runs through systemd on the owner's PC. |
| 4h | Pay ranges in words and quiet tool notes | `tests/test_market_pay.py` covers the range wordings, separate bonuses, saved single amounts and the floor. `tests/test_site_today.py` covers the pay label and quiet tools. Compare every saved posting before and after on the owner's PC. |
| 4i | Openings we can't confirm and recruiter posts | Selection tests cover each blocked and closed outcome, age, odds, confirmed copies, the recheck before delivery and later days. Site tests cover both notes in both modes. Replay recent nights on a private copy. |
| 4j | Nights that go wrong | Tests reproduce each failure first: a stalled scorer, a slow single job, a failed source with only a stretch or a follow-up, changed board formats, a save during a screen, hidden warnings and an edited posting. On a private copy, every saved posting gets the same decision and reason as before, in less time |
| 4k | Nightly backups | `pytest tests/test_backups.py` covers one copy per day, catching up, interrupted and failed copies, keeping seven, another database, links, a save during a copy, the Today line and a full restore including a missing data folder. On the owner's PC, restore the first real copy to a private folder and compare every table |
| 4l | Contacts that show up | `pytest tests/test_contacts.py tests/test_contact_contracts.py tests/test_contact_ranking.py` covers a slow run, the unchanged short waits and caps, both date spellings, unfinished jobs and degrees, past employers with aliases, near-miss names, malformed entries and an unchanged scorer input. `tests/contact_scenarios.py` keeps its totals. On the owner's PC, replay one saved search and confirm a suggested person |
| 4m | Contacts at the right level and deal-focused jobs | `pytest tests/test_contacts.py tests/test_contact_ranking.py tests/test_filters.py tests/test_notes.py` or the matching files cover levels, places, weak matches, older picks, the title rule and its exceptions, unchanged delivered jobs and the notice. `tests/contact_scenarios.py` keeps zero false suggestions. Replay the title rule on the owner's PC |
| 4n | Job posters, recruiter jobs and people abroad | `pytest tests/test_contacts.py tests/test_contact_ranking.py tests/test_notes.py` and the availability tests cover the poster section, hostile and changed pages, one poster on several jobs, recruiter jobs with and without a poster, places abroad and a slow email run. `tests/contact_scenarios.py` keeps zero false suggestions. Read one real posting on the owner's PC |
| 4o | Openings checked on the company's own site | `pytest tests/test_company_sites.py` covers each hiring system, the three results, identity, partial lists, close titles, order, recruiter jobs, caps, the 07:00 recheck, one note and the upgrade. On the owner's PC, replay recent picks against the live sites |
| 4p | Match first, then place and age | `pytest tests/test_pick_order.py` covers all nine levels, the 50%, 80% and 7-day edges, the bonus, ties, places, one job per company, replaced reservations, bulk import dates and the nightly stop rule. On the owner's PC: a practice selection on a private copy puts strong metro and remote matches first |
| 5 | Gmail sign-in and matching | The owner signs in once and the read-only grant is confirmed. `pytest tests/test_gmail.py` covers query limits, scope checks, matching, hostile email text and what is stored |
| 6 | Gmail results on the site, automatic rejections, the check on opening and the 17:00 check | `pytest tests/test_gmail_suggestions.py` covers clear rejections moving directly and being put back, unclear or multiple matches asking first, a person who can't help, confirm and dismiss for everything else, lapsed access, message rules and the check on opening, including the 15-minute wait and several tabs |
| 7 | Optional: Hunter **Find email** button | `pytest tests/test_hunter.py` covers the monthly cap, no lookup without a click, a missing key and no result |

The full test suite must pass at every milestone.

## Files

- Delivery: `db.py`, `discord_bot.py`, `scheduler.py`, `service.py`, `pipeline/selection.py`, `pipeline/reviews.py`, `pipeline/coverage.py`, `pipeline/misses.py`
- Tracking and contacts: `applications.py`, `outreach.py`, `outreach_board.py`, `outreach_metrics.py`, `pipeline/contacts.py`, `pipeline/drafts.py`
- The site uses `review_web.py`, `cli.py`, `demo.py` and the pages in `site/`.
- Gmail: new `gmail.py` and `gmail_auth.py`
- Hunter: `providers/contacts.py`
- Docs: `DESIGN.md`, `README.md`, `docs/discord.md`, `docs/outreach.md`, `docs/reviews.md`, `docs/scheduling.md`, `docs/progress.md`

## Risks to settle early

1. **Discord link confirmed on 2026-12-22.** A test message went to the daily channel. The plain `127.0.0.1` link opened from Discord on the owner's PC.
2. **The upgrade cannot be undone in place.** Back up the database before going live. Older code cannot read schema 27.
3. **The main checkout is live.** A PC restart loads whatever code is in that folder and upgrades the database. Do not merge until go-live.
