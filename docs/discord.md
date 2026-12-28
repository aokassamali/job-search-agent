# Set up Discord delivery

## Create and install the bot

1. Create a private Discord server for the agent and add a regular text channel named `#daily`. The daily notice contains counts and a local link. Job descriptions, contact details and access keys stay out of it.
2. Open the [Discord Developer Portal](https://discord.com/developers/applications), choose **New Application**, and name it **Job Search Agent**. On **General Information**, leave **Interactions Endpoint URL** blank. The bot receives button clicks through the Discord Gateway.
3. On **Bot**, use **Reset Token** to generate and copy the bot token. Keep the token in your local `.env`. Use the default disabled settings for privileged intents.
4. On **Installation**, enable **Guild Install** and choose **Discord Provided Link**. Under **Default Install Settings → Guild Install**, add the `bot` scope. Grant **View Channel**, **Send Messages**, **Embed Links**, and **Read Message History**. Save the settings, open the install link, and choose **Add to Server** for the server you created. The daily channel needs View Channel, Send Messages and Read Message History. Health and practice also need Embed Links.
5. In the Discord desktop app, open **User Settings → Advanced → Developer Mode**. Right-click your own profile in the server member list and choose **Copy User ID**. Right-click `#daily` and choose **Copy Channel ID**.

[Discord bot setup](https://docs.discord.com/developers/quick-start/getting-started) · [Copying Discord IDs](https://support.discord.com/hc/en-us/articles/206346498-Where-can-I-find-my-User-Server-Message-ID)

## Configure the WSL clone

From the repository root in WSL, pull the code and open `.env`.

```sh
git pull --ff-only
uv sync --locked
test -f .env || (umask 077 && cp .env.example .env)
nano .env
```

Fill in these three values with the token and the two numeric IDs you copied. Save with Ctrl+O, Enter, then Ctrl+X in Nano.

```dotenv
DISCORD_BOT_TOKEN=your_bot_token
DISCORD_OWNER_ID=your_numeric_user_id
DISCORD_DAILY_CHANNEL_ID=your_numeric_daily_channel_id
```

## Morning delivery

At 07:00 Pacific the scheduler rechecks the shortlist and saves delivery in SQLite. Today can show the jobs immediately. Contact preparation gets up to 60 seconds before the bot sends one plain message to `#daily`. For example, with three jobs and two follow-ups due, the notice looks like this.

```text
<@101> 3 jobs and 1 stretch are ready. 2 follow-ups due.
http://127.0.0.1:8791/
```

The mention is limited to the configured owner. A zero count is omitted. One optional stretch is counted separately. A [released Qwen job](setup.md#release-undecided-qwen-picks) leaves the count until it is picked again. A Second look counts as one regular job. Existing Discord cards still accept decisions. Follow-ups alone also trigger a mention. When scoring fails, the notice still reports follow-ups or explains the outage. On a completed night with nothing to report the bot sends **No matches today.** without a mention, followed by any shortfall or deferred scoring explanation.

The plain link uses the saved site port, or 8791 by default. A test message in the daily channel on 2026-12-22 confirmed that the link opens from Discord on the owner's PC. It contains no access key. After deployment, open the private link from `uv run --offline --no-sync jobagent site --link` in the same browser once. The morning link then opens [Today](outreach.md#daily-use) at `/`. Applied, People, Archive, Outcomes and Practice share the sign-in. Today and earlier Discord cards use the same saved decisions.

`jobagent status` shows the separate `post`, `contacts` and `notify` steps for a scheduled run. If Discord is offline, the jobs remain delivered. The scheduler retries the notice after 15 minutes during the same local day. It uses the saved message ID, a stable nonce and recent bot messages to avoid duplicates. It can recover earlier picks without sending a backlog of daily notices.

### Manual delivery

After fetching and scoring jobs, run these commands in WSL.

```sh
uv run --locked jobagent select
uv run --locked --env-file .env jobagent post
```

`post` publishes today's picks, sends the notice if needed and listens for existing buttons until you press Ctrl+C. If the service is already running, use `uv run --offline --no-sync --env-file .env jobagent post --once` to refresh local picks and exit. Neither command creates or edits job cards. A repeat run leaves a successful notice alone. Without the service, run `uv run --offline --no-sync jobagent site` separately to host the pages.

Run health counts **Confirmed**, **Not listed** and **Can't tell**. On Today, **Apply** opens the confirmed company posting. If the company listing is uncertain, read the single warning under **Check first** and open the original posting. A recruiter job keeps its recruiter reminder.

For health reports, create a second private text channel such as `#board`, grant the four permissions above and put its numeric ID in `DISCORD_BOARD_CHANNEL_ID` in `.env`. Leaving the value blank keeps health reports local. See the [WSL scheduling guide](scheduling.md).

## Application history and ratings

Buttons on earlier cards still work while the service or manual listener is running. Only the owner can use them in the daily channel. The bot uses the original message ID to find the job. Older deliveries retain the original local date. New ones record the UTC delivery time.

- **Skip** opens a reason picker. Choose **Other** to add a note. **Later** keeps the decision open.
- **Applied** logs the job on the card after you submit it. You can follow a **Later** click with **Applied**.
- **Log links** opens a private form. Paste public job pages, one per line, up to 4,000 characters in total. Submit only jobs you applied to. The confirmation counts new and repeated links. If one line is invalid, correct that line and submit the whole batch again.
- **History** shows five per page, newest first, including previous Applied clicks. Dates use your computer's local time when logged. Until a source matches an external link, history shows its site and link. The CLI export includes long URLs that do not fit in the Discord preview.
- **Rate** on a pick or stretch records two whole numbers from 1 to 10. Score interest in the work and documented résumé fit separately. Rating again updates your scores. The agent stores the available model scores separately. Applications and skip reasons never change ratings.

Forms and private replies pass through Discord. Paste only public posting links. Keep confirmation pages, private application portals, account links and credentials out of the form. Use the WSL commands below to bypass Discord. Logging never opens the links, contacts an employer or starts the model. SQLite stores history and ratings in your ignored `data/agent.db`.

The tracker recognizes common tracking parameters, some job-board URL variants and previously verified destinations. A later exact match during discovery or link verification marks the opening applied and keeps it out of the unshown shortlist. Different sites' URLs can remain separate until the agent can match them. For best results, use the employer's public posting URL.

### WSL alternative

Run `uv run --offline --no-sync jobagent applied`, paste one public job URL per line, then press Enter on a blank line. Or pass one or more quoted URLs as arguments. These commands list history and optionally export it into the local data directory.

```sh
uv run --offline --no-sync jobagent applications
uv run --offline --no-sync jobagent applications --csv > data/applications.csv
uv run --offline --no-sync jobagent ratings > data/ratings.jsonl
```

The ratings export excludes the posting body unless you add `--with-posting`. It omits résumé text, traces, application history and skip notes. Card ratings carry `independent=false` because the model's scores were visible before rating. Keep them separate from blind evaluation cases. No training runs automatically.

## Blind review setup

For one posting at a time, use [Practice](reviews.md#local-review-desk). Web mode keeps the daily Discord channel active and disables separate practice messages. The setup below enables practice in Discord. If you previously selected web practice, run `uv run --offline --no-sync jobagent reviews --interface discord` and restart the service. This preserves the site, private key and port.

1. In your private Discord server create a regular text channel such as `#job-reviews`. Use a separate channel from daily recommendations and run health. Give the same bot View Channel, Read Message History, Send Messages and Embed Links. Enable Developer Mode in Discord settings if needed, then right-click the channel and copy its ID.
2. In the WSL clone run `nano .env` and add `DISCORD_REVIEW_CHANNEL_ID=123456789012345678` using the actual channel ID. Save with Ctrl+O, Enter, Ctrl+X. Keep the existing owner ID, token and other settings.
3. Restart the updated service with `systemctl --user restart jobagent.service`. After today's local delivery succeeds, the service can send today's reviews on its next check. No extra bot, subscription or model server is required.

Only the owner can use these controls in the configured review channel. The company, role, location, source credit and excerpts are visible to everyone permitted to read that channel. The full text, checked link and modal responses appear privately and pass through Discord. Use the terminal if you prefer to keep reviews entirely in WSL.

- **Resume** on any practice card gives you a private link to the oldest unrated card and the number left. It works across days and skips cards you finished out of order.
- **Full posting** opens the original saved description with headings, bullets and paragraph breaks. **Work**, **Qualifications** and **Preferred** show just the relevant sections when recognized. **All** restores the complete posting in its original order. Use **Previous** and **Next** within a view. **Find** searches all sections and highlights the first match, even on a posting without headings. You can rate from any page.
- **Check live link** looks for a matching job on an employer or hiring platform page. When the check succeeds, **Open employer posting** appears in the private reader. Otherwise the reader still opens with the saved text. A site may have closed the job, blocked the check, returned a homepage or required JavaScript. Rate the saved copy when it has enough information. Reopen the card if the private reader times out.
- **Rate** saves work alignment and documented résumé fit separately. You can add a short reason. The card shrinks and turns green with a **Rated** label. Only the status appears on the card. Scores and notes stay private.
- **Can't judge** turns the card gray and marks it **Passed**. It stays out of training and has no effect on the application queue.
- **Full posting → Edit rating** lets you correct a saved rating before the role becomes a recommendation. Reopen the posting to get this option. Ordinary repeat clicks and outdated forms cannot overwrite your answers.
- **Requirements** opens or resumes the private follow-up on a rated card. **Pending checks** finds unfinished questions across days, including after a restart. These optional checks are separate from **Resume**.

After a restart the bot uses your local review history to update previously posted cards in place. During the first update the labels may appear gradually. The service also picks up ratings saved from the terminal and retries failed card edits. You can keep rating while it catches up.

Complete or pass every card in the current set to receive up to five more. You can pause by leaving any card unanswered. The bot stops refilling at 60 independent ratings for the local day, at 400 total, or when it runs out of eligible jobs. Passes and ratings exposed to model scores do not count toward either target. After 60, choose **Keep going** on a new card to let Discord continue in sets of five up to the remaining total for this session's local day. At 400 it reverts to a single set on following days. The terminal can also go beyond 60.

### Requirement checks

After about three in ten independent ratings, the private confirmation shows two or three lines taken directly from recognized qualification sections in the frozen posting. Each line is marked **Required** or **Preferred**. A missing preferred skill can be marked Missing without making it mandatory. Responsibilities belong in your assessment of the work. When fewer than two clear qualifications are available, the bot skips the automatic follow-up. **Requirements** can still open a single clear line manually. Your scores have already saved. The next set of cards can arrive while you finish these. No extra model calls are needed.

If a button times out, leave the old panel and choose **Pending checks** on any practice card. It opens the oldest unanswered check. A click may have saved before Discord displayed the next question. Use **Requirements** on the original card to check that job specifically. You can keep rating other jobs and come back to checks later. Reserve **Skip** for genuine uncertainty. You do not need to rate the job again.

Private panels expire after 15 minutes of inactivity or a service restart. The bot acknowledges a live click immediately and then updates the same private message when the database is ready. A click on an expired panel gives recovery instructions without applying an answer.

- **Supported** means the résumé demonstrates the entire requirement, including any stated scope.
- **Partial** means there is relevant experience but something important is missing. One optimization project only partially supports a requirement for three years of optimization work.
- **Missing** means there is no documented evidence. It says nothing about what you could learn.
- **Skip** leaves out a real requirement you cannot assess. It is never counted as missing.
- **Bad line** sets aside titles, compensation notices, benefits or other irrelevant prompts. It looks for another unused line in the saved posting. No replacement inherits your old answer. Your work and fit scores stay the same.

On the first restart with schema 24, the bot keeps job ratings, valid qualification judgments and evidence links. It archives duties and other lines outside recognized qualifications, including their answers. This can reduce the count of active checks. It replaces unanswered prompts on still-blind reviews when suitable quotes exist. Open a fresh **Pending checks** panel after restarting. The inventory command reports how many lines were set aside. Future training exports exclude the archive. Previously frozen experiments stay unchanged.

For particularly revealing examples, tap **Show résumé excerpts** before answering. This sends short excerpts from your local profile to Discord in an owner-only reply. Choose one bullet from the menu, then press Supported or Partial. The bot suggests the closest text matches first. It only saves your explicit choice. You can label support without sending any résumé text to Discord. Back or Requirements lets you revise an answer. Relink a bullet when revising a supported or partial answer. Missing and Skip clear any link.

Aim for at least two judgments on 120 jobs. An all-skipped set leaves room for a new one. Short or unclear postings may have too little usable text. Requirements also lets you add checks to an independently rated job that did not receive an automatic invitation. The queue never blocks on optional checks. If a job has since been delivered as a recommendation, earlier blind judgments are preserved but further checks are disabled.

You can still review an earlier card after the next day starts. It counts for the day it was drawn. A practice rating or pass stays separate from an application. Log actual applications on **Applied** or with `uv run --offline --no-sync jobagent applied`. The [evaluation guide](reviews.md) explains how to check progress and export labels.

## Private contact research

A public LinkedIn job poster can appear without a key. For provider lookups, add either or both keys to the existing private WSL environment file. Keep them out of source control, Discord and shared logs.

~~~dotenv
MONID_API_KEY=
EXA_API_KEY=
~~~

Follow the [backup and deployment guide](outreach.md#deployment-and-recovery) before the first restart. After deployment, check local settings.

~~~sh
uv run --offline --no-sync --env-file .env jobagent contacts
uv run --offline --no-sync --env-file .env jobagent contacts --contracts
~~~

The first command shows configured providers, UTC counts and up to three recent outcomes without provider calls or personal details. The optional second command spends only capped Monid discovery and inspection requests. It validates the current free price and input shape without running a search, looking up a person or calling Exa. The service uses the same environment file. To refresh today's eligible picks, use the one-time post command. It can also deliver picks that became available later.

- The agent saves the local picks first and then looks for a primary contact and, when justified, one alternative with a different reason. It checks every delivered main pick with a confirmed open link, even when the posting is old or undated. It skips stretches. A failed lookup leaves the job in place.
- The job poster comes first. The agent skips both people searches and can check one email. For recruiter jobs without a poster, it looks only for a recruiter or recruitment consultant at the agency who covers the role. Ask who the employer is and what they need first.
- People abroad are usually left out. Posters and named hiring managers stay with a warning. Conflicting US and foreign locations also get that warning.
- Use **Find a contact** on the job’s contact card. Pasted applications need a posting date within seven days. On an existing Discord card, **Contact** opens a private reply. Verify the current employer and function on the linked profile. The card flags senior leaders, unconfirmed teams and differences in state for office jobs. Only a name in the posting confirms a hiring manager. The suggested question draws on posting topics. Send your own outreach separately.
- Use **Alternative** to see another saved suggestion. The correction menu records person, department, employer and alumni feedback separately. Message drafts have been retired. Write and send your message yourself. Reopen **Contact** after a correction or private-panel expiry.
- After reaching out, click **Mark contacted** in the private reply or use **I reached out** on Today to record LinkedIn, Email or X. This hides the profile across jobs unless the person posted another opening. That card warns you about prior contact. A dismissal still applies to that job. This records a receipt locally and does not mark an application, score the job or send a message.
- **History** shows the same reminders as **Needs you** on [Applied](outreach.md#daily-use). The 07:00 notice counts reach-outs and person follow-ups for the entire local day, including items stored for 09:00. Use Applied for reach-outs. You can also snooze, dismiss, close or record a reply or a manual follow-up on a person reminder in History. The service checks for automatic rejections before counting. It sends no extra alerts or messages to contacts.
- Contact eligibility is checked again on click. Closed, unverified and skipped jobs are ineligible. An expired availability check triggers a fresh link check. A lookup can return no supported match.

Search requests contain a public employer name and locally selected role topics. For office jobs Exa can also receive the public job city and state. Profile and email checks can send a public profile URL to Monid. The résumé, application history, job description and credentials for other services stay out of these requests. The owner can review profiles on a job’s contact card or privately through existing Discord controls. SQLite caches suggestions for 24 hours, a miss for six hours and a provider failure for one hour. Untouched suggestions expire after seven days. Applying, contacting someone or adding or editing details keeps the card until 90 days after the final application outcome. Reopening or recording a late reply stops the countdown. [Shared contacts and retention](outreach.md#interpretation-and-retention) follow the same rules on both interfaces.

The agent reserves calls in SQLite before each request, including failed requests. Limits per UTC day in one database are three [Exa Lite people searches](https://exa.ai/docs/pricing), three Monid searches, six profile reads and three optional email checks. Metadata requests and asynchronous status checks have separate caps. Exa usage draws on the account's credits. Use a free Starter account if you want to avoid paid credit usage. The agent cannot see usage by your other applications.

[Monid](https://monid.ai/lp/free-people-api) must list an allowed free endpoint and confirm a zero USD price on inspection. The bot skips unsupported tools and never switches to a paid Monid endpoint. Email runs and their status checks get 60 seconds each. A lookup can save after the morning notice. Email availability varies by catalog. Only a provider-verified address matching the employer domain can be shown. No address is guessed.
