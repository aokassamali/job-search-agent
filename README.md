# Job Search Agent

This job search agent runs on one PC. Each night, it searches job boards for new postings. A language model on the PC compares the postings with a résumé and gives them scores. The agent then selects a maximum of three jobs.

In the morning, the agent sends one Discord message with a link to a private site. On the site, the owner can read about the jobs, find a contact and record the result of each application.

The agent does not apply for jobs. It does not send messages to other people. The owner does these tasks.

![The Today page with three fictional picks, the main requirements of the first one and a contact card](docs/images/today.png)

*All companies and people in the screenshots are fictional.*

## How it works

This document uses these terms:

- A **posting** is the text of a job on a job board.
- A **pick** is a job that the agent selects.
- The **owner** is the person who uses the agent.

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

1. **Search.** The agent gets postings from Greenhouse, Lever and Ashby boards, from HiringCafe and from Himalayas. It can also use optional feeds. It obeys daily request limits. If one source fails, the agent continues with the other sources.
2. **Filter.** Simple rules remove postings that have the wrong title, pay or experience level. The rules also remove old postings. This step occurs before a model reads the text. The search includes on-site and hybrid jobs in all parts of the United States. It also includes remote jobs that do not limit where you live. A private list can exclude employers and full industries.
3. **Score.** Nemotron 3.5 Decision 8B gives each posting a score for the work and a score for résumé fit. It uses a private scoring layer and private rating scales. To become a pick, a job must have 7/10 or more for each score. The agent puts the newest group of postings first. In each group, it starts with the job that has the best chance to meet the two limits.
4. **Deliver.** The agent keeps a maximum of three different picks. It can also add one **Stretch** job. The Today page shows the main requirements of each job and the items that you must check. If Discord is not available, you can see the jobs on the site.
5. **Track.** After five business days, the site reminds the owner to follow up. After two weeks without a reply, it moves the application to **The void**. After three more months, it counts the application as rejected. If a reply comes late, the owner can move the application back with one click.

A Stretch job has a work score of 8 or more and a fit score of 6. It must also have a 30% or higher chance that the fit score is 7 or more.

These conditions can prevent the selection of a job:

- The posting asks for a security clearance that you must already have.
- The posting asks for a license that is not in the résumé.
- The posting asks for an exact graduation date, and the date in the résumé is different.

A difference in degree does not prevent selection. The site shows it below **Check first**.

By default, the search does not include freelance jobs to train AI or to review its output. Notes from the model are also off, because some of them referred to unrelated parts of the résumé. To change these options, see the [selection settings](docs/setup.md#requirements-and-freelance-work).

After you change the scorer from Qwen to Nemotron, you can [release the undecided Qwen picks](docs/setup.md#release-undecided-qwen-picks) one time. The agent can then show one of these jobs each day as a **Second look**. The job must meet the current limits. It uses one of the three positions.

![The Applied page, grouped into applications that need attention, active conversations and fresh applications](docs/images/applied.png)

## Engineering notes

- **It continues after an interruption.** The agent saves the result of each night step in SQLite. After a restart, it continues from the last saved step. It does not send a pick or a message two times.
- **It does not trust postings.** Only models that have no tools can read the text of a posting. These models must return structured data. The site shows the text as plain text and uses a strict content security policy.
- **It is private by default.** The site is available only on the local machine. You must have a key to open it. The résumé, the history and the credentials are not in the repository.
- **You can change a decision.** The site keeps a history of each status change. An undo, a second open tab or a repeated request cannot replace newer data.
- **It has few dependencies.** The site uses HTML, CSS, JavaScript and the standard Python HTTP server. It has no build step.
- **It has tests.** The project has 2,400 automated tests. They cover the pipeline, the database upgrades, the reminders and the site. The reminder tests include weekends and time changes.

## How the scorer learns from ratings

The project also examines if personal ratings can make the scorer better. The owner rates postings but does not see the scores from the model. The tests keep all the postings from some employers separate. Thus, a model cannot get a better result because it knows a company.

The first experiments with Qwen decreased the scoring errors. But the model missed good jobs in the daily top three. Later, the owner approved Nemotron with a private rank-eight layer.

The final test used 88 jobs from employers that the model did not know. A job is good if the owner gave it 7 or more for work and for fit.

| Result of the final test | Jobs |
| --- | --- |
| Good jobs in the full set | 31 of 88 (35%) |
| Good jobs in the set that the model approved | 15 of 24 (62.5%) |
| Good jobs that the model missed | 16 of 31 |

Before you score live postings, [install and check the scorer](docs/setup.md#install-the-nemotron-scorer). Do not put the layer, the personal ratings or the model files in version control.

For more data, read these documents:

- [The full results and limits](docs/scoring-research.md)
- [The fine-tuning setup](docs/qlora.md)
- [How the owner gives ratings](docs/reviews.md)

## Try the demo

You must have Python 3.12 and [uv](https://docs.astral.sh/uv/). The demo uses fictional jobs in a temporary database. It does not use a model, keys or accounts.

1. Run these commands:

   ```sh
   git clone https://github.com/aokassamali/job-search-agent.git
   cd job-search-agent
   uv sync --locked
   uv run --offline --no-sync jobagent site --demo
   ```

2. Open the link that the last command shows.
3. To stop the demo and delete its data, press Ctrl+C.

To run the tests, use this command:

```sh
uv run --offline --no-sync pytest -q
```

## Documentation

| Topic | Document |
| --- | --- |
| Installation, configuration and operation | [Setup guide](docs/setup.md) |
| Architecture and milestones | [Design](DESIGN.md) |
| The plan and the rules for the site | [Site spec](docs/specs/site-first.md) |
| Schedule, recovery and service | [Scheduling](docs/scheduling.md) and [nightly backups](docs/scheduling.md#nightly-backups) |
| Contacts, follow-ups and outcomes | [Outreach](docs/outreach.md) |
| The record of each step and its checks | [Progress log](docs/progress.md) |

**Next feature:** The agent will read Gmail to find replies and rejections. It will have read-only access.

The site uses the [Alegreya](src/jobagent/site/fonts/OFL.txt) font under the SIL Open Font License 1.1.
