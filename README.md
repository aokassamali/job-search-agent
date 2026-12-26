# Job Search Agent

A job search assistant that runs on one PC. Overnight it searches job boards, scores new postings against a résumé with a local language model and picks up to three. In the morning it sends one Discord message with a link to a private site for reading the picks, finding a contact and tracking each application to an outcome.

It never applies to a job or messages anyone. The owner does both.

![The Today page with three fictional picks, the main requirements of the first one and a contact card](docs/images/today.png)

*All companies and people in the screenshots are fictional.*

## How it works

```mermaid
flowchart LR
    A[Job boards and<br>search feeds] --> B[Clean up and<br>remove duplicates]
    B --> C[Rules: title, place,<br>pay, experience, age]
    C --> D[Nemotron scores<br>work and résumé fit]
    D --> E[Check that the<br>posting is still open]
    E --> F[Up to three picks]
    F --> G[Private site with<br>posting requirements]
    F --> H[One Discord message]
    G --> I[Applications, contacts<br>and outcomes]
```

1. **Search.** Pulls from Greenhouse, Lever and Ashby boards, HiringCafe, Himalayas and optional feeds within daily request limits. One failing source doesn't stop the others.
2. **Screen.** Plain rules drop postings with the wrong title, pay, experience or age before any model runs. The search covers on-site and hybrid jobs anywhere in the United States, plus remote jobs that don't restrict where you live. A private list can exclude employers and whole industries.
3. **Score.** Nemotron 3.5 Decision 8B uses a private scoring layer and private rating scales. Work and résumé fit must both reach 7/10 across the US. Fresher groups come first, then the highest odds of meeting both thresholds. Degree differences appear under **Check first**. A clearance required up front, a missing license or an exact graduation-date mismatch can block selection.
4. **Deliver.** Keep up to three distinct picks and one optional **Stretch** with work at least 8, fit 6 and a 30% or higher chance of fit reaching 7. Today quotes the main requirements and flags specific issues to check. Model notes are off by default because some résumé citations were unrelated. Jobs stay available locally if Discord is down.
5. **Track.** The site reminds the owner to follow up after five business days, moves quiet applications to **The void** after two weeks and counts them as rejected after three more months. A late reply brings one back in a click.

The default search excludes freelance AI training and output review gigs. See [selection settings](docs/setup.md#requirements-and-freelance-work) to include them or enable optional model notes.

After switching scorers, you can [release undecided Qwen picks](docs/setup.md#release-undecided-qwen-picks) once. Up to one qualifying job a day can return as a **Second look** in one of the three seats.

![The Applied page, grouped into applications that need attention, active conversations and fresh applications](docs/images/applied.png)

## Engineering notes

- **Survives interruptions.** Every overnight step saves its progress in SQLite. After a restart it continues where it stopped, without sending a pick or message twice.
- **Treats postings as untrusted.** Job text only reaches models that have no tools and must return structured data. The site inserts it as plain text under a strict content security policy.
- **Private by default.** The site listens only on the local machine and needs a key. Résumé, history and credentials stay out of the repository.
- **Safe to change your mind.** Status changes are stored as history. Undo, two open tabs and repeated requests can't overwrite newer data.
- **Few dependencies.** The site is plain HTML, CSS and JavaScript on Python's standard HTTP server, with no build step.
- **Tested.** 2,400 automated tests cover the pipeline, database upgrades, reminders across weekends and time changes, and the site.

## How the scorer learns from ratings

The project also tests whether personal ratings can improve the scorer. The owner rates postings without seeing the model's scores, and whole employers are held out so a model can't benefit from recognizing a company.

The first Qwen experiments reduced scoring errors but missed good jobs in the daily top three. The owner later approved Nemotron with a private rank-eight layer. In one final check on 88 jobs from employers it had never seen, 15 of the 24 jobs it approved were good by the owner's own ratings (62.5%, against 35% of all 88). It also missed 16 of the 31 good jobs. [Install and check the scorer](docs/setup.md#install-the-nemotron-scorer) before running live triage. Keep the layer, personal ratings and model files outside version control.

Read the [full results and limits](docs/scoring-research.md), the [fine-tuning setup](docs/qlora.md) and [how ratings are collected](docs/reviews.md).

## Try the demo

You need Python 3.12 and [uv](https://docs.astral.sh/uv/). The demo uses fictional jobs in a temporary database and needs no model, keys or accounts.

```sh
git clone https://github.com/aokassamali/job-search-agent.git
cd job-search-agent
uv sync --locked
uv run --offline --no-sync jobagent site --demo
```

Open the link it prints. Press Ctrl+C to stop and delete the demo data.

Run the tests with `uv run --offline --no-sync pytest -q`.

## Documentation

| Topic | Where |
| --- | --- |
| Install, configure and run it | [Setup guide](docs/setup.md) |
| Architecture and milestones | [Design](DESIGN.md) |
| The site's plan and rules | [Site spec](docs/specs/site-first.md) |
| Schedule, recovery and service | [Scheduling](docs/scheduling.md) and [nightly backups](docs/scheduling.md#nightly-backups) |
| Contacts, follow-ups and outcomes | [Outreach](docs/outreach.md) |
| What was built and checked, step by step | [Progress log](docs/progress.md) |

**Next:** read-only Gmail checks that spot replies and rejections.

The site uses [Alegreya](src/jobagent/site/fonts/OFL.txt) under the SIL Open Font License 1.1.
