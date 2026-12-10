# Set up Discord delivery

## Create and install the bot

1. Create a private Discord server for the agent and add a regular text channel named `#daily`. Picks include a brief fit explanation based on your scoring profile.
2. Open the [Discord Developer Portal](https://discord.com/developers/applications), choose **New Application**, and name it **Job Search Agent**. On **General Information**, leave **Interactions Endpoint URL** blank. The bot receives button clicks through the Discord Gateway.
3. On **Bot**, use **Reset Token** to generate and copy the bot token. Keep the token in your local `.env`. Use the default disabled settings for privileged intents.
4. On **Installation**, enable **Guild Install** and choose **Discord Provided Link**. Under **Default Install Settings → Guild Install**, add the `bot` scope. Grant **View Channel**, **Send Messages**, **Embed Links**, and **Read Message History**. Save the settings, open the install link, and choose **Add to Server** for the server you created. If you set channel-specific permissions, grant the bot the same four permissions in `#daily`.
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

## Post and check feedback

After fetching and scoring jobs, save your shortlist and start the bot.

```sh
uv run --locked jobagent select
uv run --locked --env-file .env jobagent post
```

Leave the bot command running while using the buttons. You can stop the model server after scoring finishes. `post` sends the saved picks for the configured local day to `#daily`. An empty shortlist produces a single summary. If you have yet to fetch, `uv run --locked jobagent init` creates a database for an empty-channel smoke test.

Each pick has **Applied**, **Skip**, and **Later** buttons. Choose a reason after clicking Skip. If you choose **Other**, enter a note. The confirmation is only visible to you. `uv run --locked jobagent status` shows the feedback row count. Only the configured owner can record feedback in the configured channel.

Stop the manual bot with Ctrl+C before installing the scheduled service. For a manual scoring update, rerun `triage` and `select`, then restart `post`. It updates existing cards for today's retained picks, marks superseded cards, and posts new picks. Feedback on an earlier card stays linked to its original job.

The scheduled service listens for button clicks around the clock while the PC is running. For health reports, create a second private text channel such as `#board`, give the bot the same four channel permissions, and put its numeric ID in `DISCORD_BOARD_CHANNEL_ID` in `.env`. Leaving the value blank keeps health reports local. See the [WSL scheduling guide](scheduling.md).
