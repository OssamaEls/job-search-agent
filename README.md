# Job search agent

[![tests](https://github.com/OssamaEls/job-search-agent/actions/workflows/tests.yml/badge.svg)](https://github.com/OssamaEls/job-search-agent/actions/workflows/tests.yml)

An AI agent that searches job sites every day, scores each new job against your CV, and emails you only the good matches.

Built by Ossama El Sanharawi.

## How it works

```mermaid
flowchart LR
    A[Daily schedule] --> B[Search job sites]
    B --> C[Remove repeats]
    C --> D[Drop clear mismatches with rules]
    D --> E[AI scores each job against the CVs]
    E --> F[Scores checked and saved]
    F --> G[Email the good matches]
    H[Daily health check] --> I[Email only if something broke]
```

Example email, with invented jobs:

```text
2 new matching job(s), 24.0h window

1. [91] Backend Engineer, Example Parcels
   Manchester · £60k–£70k/yr · perm
   Python and PostgreSQL delivery platform; hybrid Manchester.
   https://example.com/jobs/1
```

[See the full sample](examples/sample-email.txt)

## Design choices

| Problem | Solution |
|---|---|
| The PC was off | Each search starts from the last successful one, so missed days are covered (up to a limit you set). |
| The same job is on several sites | Jobs are matched by company and title, and by link. |
| More jobs than one run can score | The newest jobs go first, and the rest wait. |
| AI calls cost money | Simple rules remove clear mismatches first. If nothing needs a score, the AI is not called. |
| The AI may return bad scores | Scores are checked before saving. If one is invalid, none are saved. |
| The AI may skip a job | That job is sent again on a later run. |
| One job site breaks | The other sites still run. The health check tracks each site and reports repeated failures. |
| Are the matches any good? | `review.py` samples accepted and rejected jobs, and you can label them good or bad. |

[Hermes Agent](https://github.com/NousResearch/hermes-agent) handles scheduling, AI calls and email. [JobSpy](https://github.com/speedyapply/JobSpy) searches LinkedIn and Indeed. Reed and Adzuna are searched through their APIs.

## Setup

You need Python 3.11+, an OpenRouter key and an email account that allows SMTP and IMAP. Reed and Adzuna keys are free but optional.

```bash
git clone https://github.com/OssamaEls/job-search-agent.git
cd job-search-agent
python agent/setup.py --init    # creates ~/.job-agent with example settings
# edit the files in ~/.job-agent
python agent/setup.py           # installs everything and schedules the jobs
```

Use `python3` on Linux and Mac if `python` is not found. If Hermes is missing, setup asks before installing it. After setup, `python agent/setup.py --check` shows what would be done without changing anything.

**Tested on:** daily use is on Windows. The automated tests are set up to run on Windows, Linux and Mac. Full setup and start at login have not been tested on Linux or Mac.

## Settings

Your settings, CVs and job database stay in `~/.job-agent`, outside this repo. Set `JOB_AGENT_HOME` to use another folder.

| To change | Edit |
|---|---|
| Search terms, places, job sites, title rules, minimum pay | `config.yaml` |
| Country, currency, time zone | `config.yaml`, `locale` |
| Run times, mail servers | `config.yaml`, then run setup with `--update` |
| AI model | `config.yaml`, then run setup with `--update` |
| What makes a good match | `scoring-guide.md` |
| Your CVs | `cv/` (text or Markdown) |
| Keys and passwords | Hermes' own `.env` file |

Changed mail servers must also be edited in Hermes' `.env`, because setup never overwrites a saved value. Reed covers only the UK, so turn it off elsewhere.

## Everyday commands

Run these with the Python in `.venv` (`.venv\Scripts\python` on Windows, `.venv/bin/python` elsewhere):

| Command | What it does |
|---|---|
| `python agent/fetch_jobs.py --dry-run` | Search and report; save no jobs |
| `python agent/health.py` | Show the health report |
| `python agent/review.py --since 7d` | Show accepted jobs and a sample of rejected ones |
| `python agent/review.py --label <job_key> good` | Label a job |
| `python -m pytest` | Run the tests (first: `pip install -r requirements-dev.txt`) |

## Please note

Some job sites restrict automated searching. Check their terms, and turn off any site in `config.yaml` that you should not search this way.

The scoring step sends your CVs and the job ads to the AI provider you choose.

## License

[MIT](LICENSE)
