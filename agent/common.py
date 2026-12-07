"""Shared paths, config, secrets, SQLite schema and logging for the job agent."""
from __future__ import annotations

import json
import logging
import logging.handlers
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

REPO = Path(__file__).resolve().parent.parent
AGENT_DIR = REPO / "agent"
# Everything private (config, CVs, scoring guide, database) lives here, outside the repo.
HOME = Path(os.environ.get("JOB_AGENT_HOME") or Path.home() / ".job-agent").expanduser().resolve()
CONFIG_PATH = HOME / "config.yaml"
DATA = HOME / "data"
LOGS = DATA / "logs"
BATCHES = DATA / "batches"
SCORES = DATA / "scores"
DB_PATH = DATA / "jobs.db"
RUNS_JSONL = LOGS / "runs.jsonl"


def hermes_home() -> Path:
    """Hermes' own folder: HERMES_HOME if set, otherwise the default for this system."""
    if os.environ.get("HERMES_HOME", "").strip():
        return Path(os.environ["HERMES_HOME"]).expanduser()
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "hermes"
    return Path.home() / ".hermes"


HERMES_ENV = hermes_home() / ".env"


def ensure_dirs() -> None:
    for d in (DATA, LOGS, BATCHES, SCORES):
        d.mkdir(parents=True, exist_ok=True)


class ConfigError(Exception):
    """A setting is missing or wrong. The message says which one and how to fix it."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s)


NUM = (int, float)
# Setting -> accepted type(s). Everything listed here must be present.
REQUIRED = {
    "candidate.scoring_guide": str, "candidate.cvs": list,
    "locale.country": str, "locale.currency": str, "locale.timezone": str,
    "locale.hourly_below": NUM, "locale.daily_below": NUM, "locale.hours_per_day": NUM,
    "schedule.name": str, "schedule.cron": str, "schedule.health_cron": str,
    "schedule.interval_hours": NUM, "schedule.lookback_cap_days": NUM, "schedule.first_run_hours": NUM,
    "searches.terms": list, "searches.locations": list, "sources": dict,
    "prefilter.title_must_match_any": list, "prefilter.title_exclude": list,
    "prefilter.min_salary": NUM, "prefilter.min_day_rate": NUM,
    "llm.provider": str, "llm.model": str, "llm.score_threshold": NUM,
    "llm.max_jobs_per_run": int, "llm.max_attempts": int,
    "email.imap_host": str, "email.smtp_host": str,
    "health.max_hours_without_success": NUM, "health.max_run_cpu_seconds": NUM,
}


def get_setting(cfg: dict, path: str):
    for part in path.split("."):
        cfg = cfg.get(part) if isinstance(cfg, dict) else None
    return cfg


def resolve(path: str) -> Path:
    """A path from the config: absolute, or relative to the private folder."""
    p = Path(path).expanduser()
    return p if p.is_absolute() else HOME / p


def validate_config(cfg) -> list[str]:
    """Return every problem found, so they can all be fixed in one go."""
    if not isinstance(cfg, dict):
        return ["the file is empty or is not a list of settings"]
    errors = []
    for path, kind in REQUIRED.items():
        v = get_setting(cfg, path)
        if v is None:
            errors.append(f"{path} is missing")
        elif not isinstance(v, kind) or isinstance(v, bool):
            names = "a number" if kind in (NUM, int) else {str: "text", list: "a list", dict: "a group"}[kind]
            errors.append(f"{path} must be {names}, not {v!r}")
        elif kind in (str, list) and not v and path != "prefilter.title_exclude":
            errors.append(f"{path} is empty")
    if errors:
        return errors

    for i, cv in enumerate(cfg["candidate"]["cvs"]):
        if not isinstance(cv, dict) or not cv.get("file") or cv.get("kind") not in ("perm", "contract", "any"):
            errors.append(f"candidate.cvs[{i}] needs `file`, and `kind` set to perm, contract or any")
        elif not resolve(cv["file"]).is_file():
            errors.append(f"candidate.cvs[{i}]: file not found: {resolve(cv['file'])}")
    if not resolve(cfg["candidate"]["scoring_guide"]).is_file():
        errors.append(f"candidate.scoring_guide: file not found: {resolve(cfg['candidate']['scoring_guide'])}")
    try:
        ZoneInfo(cfg["locale"]["timezone"])
    except Exception:
        errors.append(f"locale.timezone: unknown time zone {cfg['locale']['timezone']!r} (example: Europe/London)")
    if not cfg["locale"]["hourly_below"] < cfg["locale"]["daily_below"]:
        errors.append("locale.hourly_below must be less than locale.daily_below")
    if not re.fullmatch(r"[a-z0-9-]+", cfg["schedule"]["name"]):
        errors.append("schedule.name may only use a-z, 0-9 and -")
    for i, loc in enumerate(cfg["searches"]["locations"]):
        if (not isinstance(loc, dict) or not loc.get("name") or not isinstance(loc.get("remote"), bool)
                or not isinstance(loc.get("distance_miles"), NUM)):
            errors.append(f"searches.locations[{i}] needs name, distance_miles and remote (true or false)")
    for key in ("title_must_match_any", "title_exclude", "title_exclude_unless_core"):
        for pat in cfg["prefilter"].get(key) or []:
            errors += _regex_error(f"prefilter.{key}", pat)
    if cfg["prefilter"].get("title_core"):
        errors += _regex_error("prefilter.title_core", cfg["prefilter"]["title_core"])
    for name in ("jobspy", "reed", "adzuna"):
        src = cfg["sources"].get(name)
        if not isinstance(src, dict) or not isinstance(src.get("enabled"), bool):
            errors.append(f"sources.{name}.enabled must be true or false")
        elif src["enabled"] and not isinstance(src.get("results_per_search"), int):
            errors.append(f"sources.{name}.results_per_search must be a number")
    if errors:
        return errors
    if not any(cfg["sources"][n]["enabled"] for n in ("jobspy", "reed", "adzuna")):
        errors.append("sources: enable at least one")
    if cfg["sources"]["jobspy"]["enabled"] and not cfg["sources"]["jobspy"].get("sites"):
        errors.append("sources.jobspy.sites is missing")
    for site, over in (cfg["sources"]["jobspy"].get("per_site") or {}).items():
        if not isinstance(over, dict) or set(over) - {"results_per_search", "pause_seconds"}:
            errors.append(f"sources.jobspy.per_site.{site} may only set results_per_search and pause_seconds")
        elif not all(isinstance(v, NUM) and v >= 0 for v in over.values()):
            errors.append(f"sources.jobspy.per_site.{site}: values must be numbers, 0 or more")
    if cfg["sources"]["reed"]["enabled"] and cfg["locale"]["country"].upper() != "UK":
        errors.append("sources.reed only covers the UK; set enabled: false")
    if cfg["sources"]["adzuna"]["enabled"] and not cfg["locale"].get("adzuna_country"):
        errors.append("locale.adzuna_country is missing (a two-letter code such as gb)")
    if not 0 <= cfg["llm"]["score_threshold"] <= 100:
        errors.append("llm.score_threshold must be between 0 and 100")
    return errors


def _regex_error(name: str, pattern) -> list[str]:
    try:
        re.compile(pattern)
        return []
    except (re.error, TypeError) as e:
        return [f"{name}: bad pattern {pattern!r}: {e}"]


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        raise ConfigError(f"No config at {CONFIG_PATH}. Run `python agent/setup.py --init` to create one.")
    try:
        cfg = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ConfigError(f"{CONFIG_PATH} is not valid YAML: {e}") from e
    errors = validate_config(cfg)
    if errors:
        raise ConfigError(f"Fix these in {CONFIG_PATH}:\n  - " + "\n  - ".join(errors))
    return cfg


def load_secrets() -> None:
    """Fill missing env vars from Hermes' .env so keys live in one place."""
    if not HERMES_ENV.exists():
        return
    for line in HERMES_ENV.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def get_logger(name: str = "jobagent") -> logging.Logger:
    ensure_dirs()
    log = logging.getLogger(name)
    if not log.handlers:
        log.setLevel(logging.INFO)
        h = logging.handlers.RotatingFileHandler(LOGS / "agent.log", maxBytes=2_000_000,
                                                 backupCount=5, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        log.addHandler(h)
    return log


def append_run_record(record: dict) -> None:
    ensure_dirs()
    with open(RUNS_JSONL, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


SCHEMA = """
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, started_at TEXT, ended_at TEXT, trigger TEXT, boot_time TEXT,
    window_from TEXT, window_to TEXT, status TEXT, batch_size INTEGER DEFAULT 0,
    scored_at TEXT, emailed INTEGER, stats_json TEXT);
CREATE TABLE IF NOT EXISTS jobs (
    job_key TEXT PRIMARY KEY, url TEXT, title TEXT, company TEXT, location TEXT, remote INTEGER,
    salary_text TEXT, salary_min REAL, salary_max REAL, salary_period TEXT, contract_type TEXT,
    posted TEXT, source TEXT, description TEXT, first_seen TEXT, run_id TEXT);
CREATE TABLE IF NOT EXISTS decisions (
    job_key TEXT PRIMARY KEY REFERENCES jobs(job_key), run_id TEXT, verdict TEXT, reason TEXT,
    attempts INTEGER DEFAULT 0, last_sent_run TEXT, llm_score INTEGER, llm_reason TEXT,
    kind TEXT, emailed INTEGER DEFAULT 0, scored_at TEXT, scored_run TEXT);
CREATE TABLE IF NOT EXISTS labels (job_key TEXT PRIMARY KEY, label TEXT, labelled_at TEXT);
CREATE INDEX IF NOT EXISTS ix_dec_pending ON decisions(verdict, llm_score);
"""


def db() -> sqlite3.Connection:
    ensure_dirs()
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    return conn


def get_state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO state(key, value) VALUES(?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
