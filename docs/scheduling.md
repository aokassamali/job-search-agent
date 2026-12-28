# Run the agent automatically in WSL2

At 02:00 Pacific the Ubuntu service screens the local inventory and previously fetched FreeHire and Headcount records. After an optional [Qwen release](setup.md#release-undecided-qwen-picks), Nemotron checks eligible released jobs first. At most one verified return counts toward the three seats, ranked by match odds across ages. Nemotron then upgrades the other undecided deliveries on Today. It scores every eligible unscored job in the freshest tier before selecting by match odds. Discovery stops when verified first-day matches cover the open seats. Older and undated matches wait until the scheduled searches have run. With vacancies, FreeHire goes first. The agent screens and scores each page before trying Headcount and alternating between the two. Each has up to eight HTTP requests per night by default, including counts. Requests, stable IDs and paging progress survive restarts. Headcount uses the local `HEADCOUNT_LABS_API_KEY` and shares the 90,000-record UTC monthly ceiling with manual runs. FreeHire uses its public API.

If seats remain open or scoring fails, the service checks its rotating eight employer boards, resumes Himalayas pages and runs HiringCafe searches. [Connecting Next Play](setup.md#connect-next-play) adds optional startup searches at this stage. The service reads the local grant at fetch time. A failed Next Play fetch still allows delivery from other sources. At 07:00 Pacific it delivers up to three picks with both scores at least 7/10 plus at most one separately counted stretch with work ≥ 8, fit 6 and at least a 30% chance of clearing fit 7. It saves delivery locally, waits up to 60 seconds for contact preparation and sends [one daily notice](discord.md#morning-delivery), even when a completed search finds nothing. Additional eligible jobs carry over for later nights within the age and score-retention windows.

Company checks use up to 40 employers and 300 requests per local day. The last 60 requests and six employers are for saved picks awaiting delivery. New candidates can use up to 240 requests and 34 employers. Each request is reserved in SQLite before it starts. The allowance survives restarts. Each job has 20 seconds for the company search. The agent sends only the public company name or job title as search terms.

A verification pass has five minutes for link and company checks together. Morning preparation, selection and the stretch share that deadline. If the company budget runs out, the agent still checks links to fill empty seats. After five minutes it uses only current evidence. The usual age and match rules still apply.

The agent retries a company request once after a connection failure, timeout or HTTP 5xx. The retry counts against the same daily budget and 20 seconds. HTTP 403 and 429 get no immediate retry. The agent stops reading pages as soon as it confirms the job.

Company results normally last four hours. This includes **Can't tell** at the cap. A link deadline can shorten that time. **Not listed** lasts seven days. A new posting URL gets a fresh check.

If network trouble or a server error leaves the result uncertain, the agent can check again after 30 minutes. This also applies when the failure interrupted site discovery. Other inconclusive site searches, including access blocks and rate limits, last one day. A found site or a definite search miss lasts seven days.

At 07:00 it checks expired evidence from 02:00 and replaces missing jobs before delivery. It leaves delivered jobs in place. Health reports counts for all three results.

The shipped configuration enables this behavior in `discovery_fallback`. Setting `enabled` to false restores the original scheduled sources and keeps the manual comparison available. `requests_per_source_per_night` accepts 2–60. The monthly Headcount ceiling is fixed. For an existing installation, follow [Upgrade an installed service](#upgrade-an-installed-service).

## Install once

The default shortlist reviewer uses your Codex sign-in in the same Ubuntu distribution. Run `codex login` once, then `uv run --locked --env-file .env jobagent ranker-status`. The nightly health line records the reviewer or the reason for local fallback when at least two finalists needed ordering. After changing a provider or executable in `.env`, restart `jobagent.service`. [Provider and fallback settings](setup.md#rank-the-finalists-with-a-subscription-cli)

[Install and check Nemotron](setup.md#install-the-nemotron-scorer) first. The default rules mode uses no Qwen server. Only add `--model PATH` to the installer for optional Qwen notes or research. Use the Ubuntu clone that already has your private profile, working llama.cpp executable, and Discord `.env`. Stop any manual `jobagent post` process with Ctrl+C. To have the service release the GPU after scoring, stop your manually started `llama-server` too.

```sh
cd ~/job-search-agent
git pull --ff-only
uv run --locked --env-file .env python ops/install-wsl.py
systemctl --user is-active jobagent.service
uv run --locked jobagent status
```

If you supply a Qwen model, the installer prints the `llama-server` executable it selected and saves its absolute path for the service. To switch builds, rerun the installer with `--llama-server /absolute/path/to/llama-server` or set `JOBAGENT_LLAMA_SERVER` in `.env` before running it. The command-line option takes priority.

With no override, the installer checks the exported Ubuntu PATH, `~/.local/bin`, `~/bin`, and source builds or unpacked releases under `~/llama.cpp`. This includes releases such as `~/llama.cpp/llama-b13132/llama-server`. If it finds multiple distinct builds, it lists their paths. Run the candidate's `--list-devices` command to identify your GPU build, then pass that executable to the installer. To locate executables elsewhere in Ubuntu, run this command.

```sh
find "$HOME" /opt /usr/local -name llama-server -xtype f -executable -print 2>/dev/null
```

The server at `providers.triage.base_url` is for optional Qwen notes and historical research. Leave it idle while scoring. Nemotron always starts its own authenticated loopback server on a free port.

### Check the model runtime

Use `jobagent scorer check` for Nemotron. For an optional Qwen installation, check the runtime before restarting the service.

```sh
uv run --offline --no-sync --env-file .env jobagent model-status
```

This runs `llama-server --list-devices` using the installed executable and the same library lookup as a managed launch. It exits with code 1 if no accelerator is visible. CPU-only installations can still run. For NVIDIA, look for `CUDA0`. A visible device confirms discovery. Check the service journal for actual layer offload on a scoring run.

When the Linux executable and CUDA plugin are in `llama-bNNN/`, the agent looks beside that folder for one complete `cudart-llama-bNNN-bin-ubuntu-cuda-X.Y-x64/` with matching build number and runtime, cuBLAS and cuBLASLt libraries. Only the child process gets the extra library path. If the layout differs or there are multiple bundles, set `JOBAGENT_CUDA_RUNTIME_DIR` to the absolute path of the trusted library directory in your local `.env`. Setting it to `off` disables automatic discovery. Restart the user service after updates. A server you started separately keeps its own environment until you stop it.

After a scheduled run, `jobagent status` shows elapsed seconds in completed scoring calls and model request counts per stage. Scoring time includes filtering, startup when needed and finalist checks inside triage. It excludes source fetches, the wait until delivery and Discord. Compare similar numbers of calls across nights.

The installer enables a systemd service for your Linux user and registers a Windows task named `Job Search Agent (<distribution>)` for your Windows sign-in. The task holds a foreground WSL client open after terminal windows close. The service checks for due work as soon as it starts. Sleep and power-off pause execution. On a reboot the Windows task runs at sign-in. The installation uses the existing user accounts. [Microsoft WSL systemd guide](https://learn.microsoft.com/en-us/windows/wsl/systemd) · [WSL instance lifetime](https://devblogs.microsoft.com/commandline/systemd-support-is-now-available-in-wsl/)

If the installer reports that the user service manager is unavailable, check `systemctl --user status` in Ubuntu. For a distribution with systemd disabled, add `systemd=true` under `[boot]` in `/etc/wsl.conf`. Save any work in other WSL sessions, run `wsl --shutdown` in Windows PowerShell, reopen Ubuntu, and rerun the installer. [Microsoft setup instructions](https://learn.microsoft.com/en-us/windows/wsl/systemd)

## Nightly backups

The first scheduled check after 02:00 Pacific saves the database before search. It also saves the résumé, employer exclusions, company boards, site art and installed Nemotron files. If the PC was off, the next check catches up. A failure retries every 15 minutes.

The default `backups` section in `config.yaml` keeps seven dates in `~/jobagent-backups`. Use a private folder outside the checkout on the same filesystem. It belongs to one database path. Removing the section disables backups. These copies cannot protect against a lost drive or WSL installation.

**Restoring loses all changes after the copy.** Restoring today’s copy can repeat today’s search and Discord notice. Close other clients. From the original checkout, list the dates and stop the service. Replace the example date in both commands. Check the preview before running the line with `--yes`.

```sh
uv run --offline --no-sync jobagent backups
systemctl --user stop jobagent.service
uv run --offline --no-sync jobagent backups restore 2026-12-26
uv run --offline --no-sync jobagent backups restore 2026-12-26 --yes
```

Check the result before restarting. The old database and sidecars stay in `before-restore-<time>`. Only missing private files are restored. If needed, [rebuild `.env` from the example](discord.md#configure-the-wsl-clone) and [reconnect Next Play](setup.md#connect-next-play). Run `systemctl --user start jobagent.service`. Startup upgrades older copies and creates a missing site key. Use `uv run --offline --no-sync jobagent site --link` to sign in again.

## Upgrade an installed service

Schedule a quiet interval outside search and delivery. Close other database clients and let any active stage finish. Before updating the installed checkout, run `git rev-parse --verify HEAD` there and save the full commit ID of the working release for rollback. If the checkout has already changed, use `git reflog` to identify that commit. Keep it separate from the upgrade commit.

Once the rollout is approved, update the checkout to the clean release. Before running any jobagent command or restarting, run this from its root.

```sh
python3 ops/upgrade-wsl.py
```

The script accepts schemas 24 through the checked-out version (currently 31). It stops the service and verifies a private SQLite backup. It checks for lost rows, including link checks, company checks, saved hiring sites, request counts and contact cards. The count of distinct applied jobs must stay the same. It starts the scheduler and checks for HTTP 200 on the saved loopback port without sending the access key. Keep the backup directory private. Its `release` file records the **upgrade commit**. New installations accept exit status 143 after SIGTERM. The upgrade also handles older units that report this exit as failed with no remaining main process.

Once the service is ready, the upgrade runs `jobagent scorer check --quick` in the systemd user environment. A failed check, a 30-second timeout or a missing `systemd-run` prints a warning. The new service stays up and the upgrade exits successfully. After [troubleshooting Nemotron](setup.md#install-the-nemotron-scorer), repeat the check from the checkout.

```sh
systemd-run --user --wait --pipe --collect --quiet --working-directory="$PWD" \
  "$(command -v uv)" run --offline --no-sync jobagent scorer check --quick
```

## Upgrade recovery

Keep the service stopped and close all other clients. If the script could not confirm a stop, check `systemctl --user status jobagent.service` first. If the backup was never verified, migration did not start. Resolve the stop or backup problem and rerun the upgrade. Never restore an incomplete backup.

If only the site check failed, resolve the port or startup problem and rerun the script. Keep the original backup even if the retry makes a new one. For a count mismatch, leave the service stopped and investigate before retrying. A retry compares against a new snapshot and cannot detect an earlier loss.

For a **manual rollback**, save these commands before switching commits. Restoring the snapshot excludes any later actions. The commands keep the upgraded database and SQLite sidecars in `upgraded/` for reconciliation. Run them from the installed checkout in Bash. Replace the two values with the printed path to the verified `previous.db` and the full commit ID of the working release saved **before** the update. Stop on any error.

```bash
(
    set -eu
    umask 077
    backup="$HOME/jobagent-backup.REPLACE_ME/previous.db"
    old_release=REPLACE_WITH_PRE_UPGRADE_COMMIT
    backup_dir="$(dirname "$backup")"
    release="$(cat "$backup_dir/release")"
    test "$(git rev-parse --verify HEAD)" = "$release"
    test "$(git rev-parse --verify "$old_release^{commit}")" = "$old_release"
    changes="$(git status --porcelain --untracked-files=all -- src/jobagent pyproject.toml uv.lock)"
    test -z "$changes"
    test -f "$backup"
    test -f data/agent.db
    systemctl --user stop jobagent.service || true
    if test "$(systemctl --user show jobagent.service --property=ActiveState --value)" = failed
    then
        test "$(systemctl --user show jobagent.service --property=MainPID --value)" = 0
        test "$(systemctl --user show jobagent.service --property=ExecMainStatus --value)" = 143
        systemctl --user reset-failed jobagent.service
    fi
    test "$(systemctl --user show jobagent.service --property=ActiveState --value)" = inactive
    python3 - "$backup" "$old_release" <<'PY'
from pathlib import Path
import re, sqlite3, subprocess, sys
source = subprocess.check_output(["git", "show", sys.argv[2] + ":src/jobagent/db.py"], text=True)
version = re.search(r"^SCHEMA_VERSION = ([0-9]+)$", source, re.MULTILINE)
db = sqlite3.connect(Path(sys.argv[1]).resolve().as_uri() + "?mode=ro", uri=True)
if not version or db.execute("PRAGMA user_version").fetchone() != (int(version[1]),):
    sys.exit("The earlier commit does not match the backup schema.")
if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
    sys.exit("Backup integrity check failed.")
db.close()
PY
    git switch --detach "$old_release"
    uv sync --locked
    mkdir -m 700 "$backup_dir/upgraded"
    for file in data/agent.db data/agent.db-wal data/agent.db-shm data/agent.db-journal
    do
        if test -f "$file"
        then
            mv "$file" "$backup_dir/upgraded/"
        fi
    done
    install -m 600 "$backup" data/agent.db
    systemctl --user start jobagent.service
    systemctl --user is-active jobagent.service
)
```

The checkout now runs the earlier commit in detached HEAD mode. Keep both database copies until you have verified the history privately. Returning to the newer code will migrate the database again at startup.

## Local site

After rollout, `jobagent.service` and `jobagent serve` host the private site on `127.0.0.1` at the saved port (default 8791). The one-shot commands `jobagent run` and `jobagent serve --once` check due work without starting the site. A busy port produces one warning. The listener retries every minute in the background while search, delivery and Discord continue.

At startup and once each day before counting the morning reminders, the service checks for applications that have spent 90 days in the void. It rechecks the dates under the write lock and records an automatic rejection once. An earlier reply takes precedence. A failure logs the error type without job names and leaves search and delivery running. Browsing the site never runs this check.

The site and Discord count reminders for the whole local day, including reminders stored for 09:00 when the notice goes out at 07:00. Both reach-out and person reminders default to five weekdays. Snoozing adds two weekdays. See [timing settings](outreach.md#timing) for the two calendar periods and the reminder switch.

Run `uv run --offline --no-sync jobagent site --link` and open the full private link once on this PC. The service keeps the key and port from an existing `data/agent.review-web.json`. An older file selects web practice. On first use without a file, the service creates an owner-only file and keeps Discord practice. To change the port, use `uv run --offline --no-sync jobagent reviews --interface discord --port 8794` or select `web` in the same command. Restart the service and sign in at the new address. Switching interfaces never removes the site.

To run just the site in the terminal, use `uv run --offline --no-sync jobagent site`. It prints the saved link and exits if the same site is already answering, and reports a conflict if another program owns the port. `uv run --offline --no-sync jobagent site --demo` runs separately on port 8793 with temporary fictional data.

## What happens after downtime

- The scheduler records each stage in SQLite. After a restart it reuses completed fetches, scores, ranks, local deliveries and notice receipts. A second service for the same database exits with a message.
- When several nights were missed, the scheduler fetches the latest due night once. It publishes older **already saved picks** locally under their original dates without sending old notices.
- Failed boards and unfinished aggregator requests within their daily allowances retry at 15-minute intervals until local delivery or a new nightly cycle is due. HiringCafe remembers completed searches, downloaded jobs, its request budget, and any provider cooldown. A board with rows fails if none are usable. Valid repeats count. From 07:00 a pick, a verified stretch or a due follow-up is enough for delivery. Health names the failed source. With nothing to show, the agent waits for the scheduled searches and scoring to finish within their budgets. If Discord is unavailable, the notice retries separately every 15 minutes for the rest of the local day.
- One night allows 400 Nemotron job attempts, including upgrades, retries and interrupted attempts. SQLite reserves each attempt before scoring. A partial tier cannot fill seats. Each rating request has a 60-second timeout. The first timeout moves the job to the end of its tier. Two timeouts for one job in a night set it aside until the next night, even across restarts. Invalid results are set aside. Overlong or truncated inputs are deferred until the text changes.
- Local inventory and provider pages share a Nemotron worker. It stops before the slower source fetch and restarts only if needed. A second timeout in one run stops the worker. After a stall, a startup failure or an unreadable profile, the scheduler still fetches the boards and retries scoring every 15 minutes until 06:30 Pacific. If scoring stays down, Today and health show the reason. Health also reports a failed notice. The morning notice mentions the owner and includes the failure, any jobs and follow-ups, and the site link.
- After fixing the problem, run `uv run --offline --no-sync jobagent triage` that day. A complete run with no failed jobs clears the warning from Today and health, even at the 400-job cap. The run history keeps the reason. Using `--limit` or `--recheck-misses` leaves the warning in place, as does another scorer outage. No second daily notice goes out.
- After the child exits, wait up to 30 seconds for GPU recovery. A memory change is logged in the private last-run file `data/logs/nemotron.log`. Saved scores stand.
- The default `selection.notes` value of `"rules"` skips Qwen and all pending-notes reporting. The site builds the checks when a job opens. Model notes sometimes cited unrelated résumé passages.
- Only with `selection.notes` set to `"model"` and at least 5,000 MiB free, Qwen can prepare notes for up to 20 jobs before 06:45. Health reports the count and reason for pending notes. Unfinished jobs can get notes the next night.

## Check health

```sh
uv run --locked jobagent status
journalctl --user -u jobagent.service -n 40 --no-pager
```

Status shows each stage for the latest scheduled night. The health line identifies a shortlist filled locally, FreeHire and Headcount requests and additions, new and repeat listings from Himalayas, first-seen and repeat HiringCafe IDs, pending descriptions, scores and picks. Run `uv run --locked jobagent coverage --phrase "data analyst"` to see saved page positions and review progress. Unreviewed IDs carry over when the daily description budget is used. It flags a late start of 15 minutes or more, three consecutive successful calendar-day fetches with zero results from a source, a JSON validation failure rate above 10% of recorded triage replies, and an empty shortlist. If the service is offline, it reports the missed start on recovery.

Health also goes to Discord when `DISCORD_BOARD_CHANNEL_ID` is set. The bot edits the same daily status message as a failure clears or the picks are delivered. The report shows a failed morning notice until a retry succeeds. Contact lookup problems stay in the local stage history. Your existing daily channel and owner ID are sufficient for delivery and feedback. [Discord setup](discord.md)

## Service controls

```sh
systemctl --user stop jobagent.service
systemctl --user start jobagent.service
```

To run in a terminal, stop the service and use `uv run --locked --env-file .env jobagent serve`. For a single check, use `uv run --locked --env-file .env jobagent run`. Both obey the scheduled times. For managed inference in either foreground command, set `JOBAGENT_MODEL_PATH` and optionally `JOBAGENT_LLAMA_SERVER` in the terminal or `.env`. Restart the service after editing its environment or pulling a code update. Run `uv sync --locked` first when dependencies change.

To remove automatic startup, end and delete the `Job Search Agent (<distribution>)` task in Windows Task Scheduler, then run `systemctl --user disable --now jobagent.service` in Ubuntu. Your SQLite history remains available.
