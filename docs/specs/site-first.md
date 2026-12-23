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
| Scoring | Same model, cutoffs, sources and three-pick limit. Milestone 4c corrects two rules that wrongly held jobs at fit 7. |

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

Two scoring rules change with this:

- A mention of code review no longer counts as something the owner must have led.
- The pipeline rule covers data, ETL and model pipelines the person in the role runs. Sales, acquisition and corporate development pipelines, and work another team does, don't count.

Both rules capped fit at 7 and stopped the remaining checks. After the change, open jobs held back by them are checked again in full with the same model and cutoffs. A job becomes a pick only if it reaches the normal cutoff.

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
| 4c | Fair warnings and the two rule corrections | `pytest tests/test_site_today.py tests/test_triage.py` covers unfinished checks, the three-warning limit, everyday tools, code review, both kinds of pipeline, another team's work and real ownership gaps that must still count. Compare the affected jobs before and after |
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
