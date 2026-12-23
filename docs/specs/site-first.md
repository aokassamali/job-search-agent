# Site-first job agent

The owner approved this spec on 2026-12-22. Written 2026-12-22 against `4dd5861`.

## Goal

The local site becomes the one place to read picks, apply, contact people and track what happened. Discord sends one short message each morning saying the site is ready.

A normal morning:

1. At 07:00 Discord sends one message that mentions the owner: "3 jobs are ready. 2 follow-ups due." with a link.
2. The link opens the Today page on the owner's PC. Each job has its full description, an apply link and a contact card.
3. The owner applies, clicks **I applied**, and the job moves to Applied.
4. Five business days later the job comes back as a follow-up. If there is still no news after 14 days, the site asks how it ended.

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
| Apollo | No API. The owner has no work email, which Apollo's free API requires. |
| Email lookup | Optional Hunter button, only if Hunter accepts the owner's Gmail sign-up. |
| Scoring | Unchanged. Same model, cutoffs, sources and three-pick limit. |

## Out of scope

- Sending messages, submitting applications or replying to email
- Automating LinkedIn or Apollo in a browser
- Phone access, hosting or a public address
- Changing the scoring model or using application outcomes as training labels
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
| Today | Today's picks, then picks from the last 14 days that are still open and undecided. Near matches are labeled when no job qualified. |
| Applied | Open applications, with follow-ups due first. |
| People | Everyone contacted or who wrote first, with the next follow-up date. |
| Archive | Rejected, no response, withdrawn, accepted and skipped jobs. Any of them can be reopened. |
| Outcomes | The existing counts and rates, with no response as its own result. |
| Practice | The existing rating desk. |

The cards at the top of Today show company, title, location, pay, posting age and both scores. A job shows its title, company, location, pay, posting age, both scores, why it was picked, known gaps and the full saved description split into sections. The description loads when the job is opened. The apply link uses the verified employer page when there is one, otherwise the posting. Actions are **I applied**, **Later** and **Skip** with the existing reasons.

Posting text, names and email content are always inserted as plain text, never as HTML.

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

### Follow-ups and outcomes

| When | What the site asks |
| --- | --- |
| Five business days after messaging someone | Follow up with this person |
| Five business days after applying, if nobody was messaged | Reach out, with the suggested contact |
| 14 days after applying, with no news | How did it end? Got a reply, Rejected, No response, Ask me in a week |

- A job has at most one item due at a time. Messaging someone replaces the "reach out" reminder.
- A reply, interview, rejection or withdrawal stops both timers.
- **No response** is a new status. It moves the job to Archive and can be changed if they write back later.
- Reminders appear on the site and in the morning count. There are no extra reminder messages.
- `JOBAGENT_FOLLOWUP_DAYS` still controls the five days. The 14 days becomes a setting in `config.yaml`.

### Gmail

- The owner creates a Google Cloud project with the Personal user type and a desktop client. Google documents Personal apps as limited to the creator's account, with no verification and no seven-day sign-in expiry. Its pages do not say whether that covers restricted Gmail scopes. Test the sign-in before building anything on it.
- `jobagent gmail login` requests `gmail.readonly` only and rejects any broader grant. Tokens stay in a private local file next to the database. Follow the pattern in `sources/nextplay_auth.py`.
- Search only for mail that matches a tracked company, a known application system, a saved contact or a LinkedIn message notification. Never list the whole inbox. Cap messages per check.
- Check before the morning message, again at 17:00, when the owner clicks **Check now**, and when the owner opens the site if the last check was more than 15 minutes ago.
- The check on opening runs in the background. The page loads at once with saved results and updates when the check finishes. It never sends a Discord message. Several open tabs share one check, and a failed check also waits 15 minutes before the next automatic try.
- Clear cases use fixed rules. Unclear ones go to the local model, which has no tools and returns only a category and an exact quote. Email text never leaves the PC and is treated as untrusted.
- Save the Gmail message ID, date, matched job or person, category and the owner's answer. Do not save the subject, body or quote.
- Results are suggestions such as "Sage Ledger looks like a rejection". Nothing changes until the owner confirms. An unmatched recruiter becomes a suggested new person.
- The 17:00 check sends a Discord message only for a likely reply or interview that the owner has not already seen on the site.
- If Gmail access lapses, the site says so and everything else keeps working.

## Milestones

Work happens on a branch in a separate worktree, because the live service runs directly from the main checkout. The worktree has no `data/` or `.env`. Tests use temporary databases and fake Discord and Gmail servers. Each milestone also updates the affected guide and `docs/progress.md`. The first one adds these milestones to `DESIGN.md`.

| # | Milestone | Check |
| --- | --- | --- |
| 1 | Delivery without cards: schema 27, delivery time, one morning message | `pytest tests/test_delivery.py` covers one message and no cards, no repeats the next day, restart without a second message, Discord outage with jobs still on the site, an empty day, near matches, and a schema 24 and 26 upgrade that keeps history |
| 2 | One site: shared server, remembered sign-in, Practice page, demo mode | `pytest tests/test_site.py` covers access rules, both APIs, no scores in Practice and demo isolation. `uv run --offline --no-sync jobagent site --demo` opens in a browser |
| 3 | Today page and contact card | `pytest tests/test_site_today.py` covers description, pay, apply link, actions, undo, copied and pasted details, X links, retention, removed drafts and hostile posting text. Screenshots at desktop and laptop widths |
| 3b | Owner's theme: the six color sets, Alegreya, logo, lion artwork and color picker from their personal site | `pytest tests/test_site_theme.py` covers contrast, saved choices, local assets and missing artwork. Compare every page with the mock-up in a browser |
| 4 | Applied, People, Archive, Outcomes, follow-ups and no response | `pytest tests/test_followups.py` covers both timers, weekends, snooze, one item per job, reopening and counts. Click through the demo from pick to archive |
| | **Go live.** Back up the database, merge, restart, test the Discord link | One real morning with one message and working pages |
| 5 | Gmail sign-in and matching | The owner signs in once and the read-only grant is confirmed. `pytest tests/test_gmail.py` covers query limits, scope checks, matching, hostile email text and what is stored |
| 6 | Gmail suggestions on the site, the check on opening and the 17:00 check | `pytest tests/test_gmail_suggestions.py` covers confirm, dismiss, no silent changes, lapsed access, message rules and the check on opening, including the 15-minute wait and several tabs |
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
