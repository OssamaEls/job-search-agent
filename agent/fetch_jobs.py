"""Fetch new jobs, dedupe, pre-filter, and hand a batch to the Hermes agent.

Run by Hermes cron (via the launcher in Hermes' scripts folder) or manually:
    python agent/fetch_jobs.py [--manual] [--dry-run]

The search window always starts at the last successful run, so jobs posted while the
PC was off are picked up on the first run after logon.
Last stdout line is the Hermes contract: {"wakeAgent": false} or
{"wakeAgent": true, "context": {...}}.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone

import psutil
import requests

import common
import health
from common import iso, utcnow

log = common.get_logger("fetch")
HTTP_TIMEOUT = 30


# --------------------------------------------------------------------------- helpers

def norm(s: str | None) -> str:
    s = (s or "").lower()
    s = re.sub(r"\b(ltd|limited|plc|llp|uk|group|inc)\b", "", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def job_key(title: str, company: str, location: str) -> str:
    basis = f"{norm(company)}|{norm(title)}" if norm(company) else f"|{norm(title)}|{norm(location)}"
    return hashlib.sha1(basis.encode()).hexdigest()[:12]


def to_float(x):
    try:
        f = float(x)
        return None if math.isnan(f) or f <= 0 else f
    except (TypeError, ValueError):
        return None


def salary_text(lo, hi, period, currency="£"):
    if not lo and not hi:
        return ""
    fmt = (lambda v: f"{currency}{v:,.0f}") if period != "yearly" else (lambda v: f"{currency}{v / 1000:.0f}k")
    rng = fmt(lo) if lo and (not hi or lo == hi) else f"{fmt(lo or hi)}–{fmt(hi)}"
    unit = {"yearly": "yr", "daily": "day", "hourly": "hr"}.get(period, period)
    return f"{rng}/{unit}"


def make_job(loc_cfg: dict, *, title, company, location, url, source, description="", remote=None, lo=None,
             hi=None, period=None, contract_type=None, posted=None) -> dict:
    title, company, location = (title or "").strip(), (company or "").strip(), (location or "").strip()
    lo, hi = to_float(lo), to_float(hi)
    if period is None and (lo or hi):
        top = hi or lo
        period = ("hourly" if top < loc_cfg["hourly_below"] else "daily" if top < loc_cfg["daily_below"]
                  else "yearly")
    return {
        "job_key": job_key(title, company, location), "title": title, "company": company,
        "location": location, "url": url, "source": source, "remote": remote,
        "salary_min": lo, "salary_max": hi, "salary_period": period,
        "salary_text": salary_text(lo, hi, period, loc_cfg["currency"]), "contract_type": contract_type,
        "posted": posted, "description": (description or "")[:1500],
    }


def search_plan(cfg):
    for term in cfg["searches"]["terms"]:
        for loc in cfg["searches"]["locations"]:
            yield term, loc


# --------------------------------------------------------------------------- sources

def fetch_jobspy(cfg, hours: int, sites: dict) -> list[dict]:
    """Fill `sites` with each site's counts: a blocked site returns no jobs without raising."""
    from jobspy import scrape_jobs  # heavy import; only when enabled

    scfg = cfg["sources"]["jobspy"]
    out, errors = [], []
    google_when = "since yesterday" if hours <= 24 else "in the last 3 days" if hours <= 72 else "in the last week"
    for site in scfg["sites"]:
        over = (scfg.get("per_site") or {}).get(site) or {}
        wanted = over.get("results_per_search", scfg["results_per_search"])
        pause = over.get("pause_seconds", 0)
        # failed: searches that reported an error; cut_short: those of them that still returned jobs
        st = sites[site] = {"fetched": 0, "searches": 0, "failed": 0, "cut_short": 0, "error": None}
        for term, loc in search_plan(cfg):
            q = f"{term} remote" if loc["remote"] else term
            if st["searches"] and pause:
                time.sleep(pause)  # spread requests out: LinkedIn answers bursts with 429
            st["searches"] += 1
            try:
                df = scrape_jobs(
                    site_name=[site], search_term=q, location=loc["name"],
                    distance=loc["distance_miles"] or 50, results_wanted=int(wanted),
                    country_indeed=cfg["locale"]["country"], hours_old=hours, description_format="markdown",
                    fetch_description=bool(scfg.get("fetch_description")),
                    google_search_term=f"{q} jobs in {loc['name']} {google_when}", verbose=0)
            except Exception as e:  # one site/term failing must not stop the rest
                st["failed"] += 1
                st["error"] = f"{type(e).__name__}: {e}"[:200]
                errors.append(f"{site}/{q}: {st['error']}")
                continue
            if site_error := df.attrs.get("errors", {}).get(site):
                st["failed"] += 1
                st["cut_short"] += len(df) > 0
                st["error"] = str(site_error)[:200]
                errors.append(f"{site}/{q}: {st['error']}")
            st["fetched"] += len(df)
            for r in df.to_dict("records"):
                period = {"yearly": "yearly", "daily": "daily", "hourly": "hourly"}.get(str(r.get("interval") or ""), None)
                posted = r.get("date_posted")
                out.append(make_job(
                    cfg["locale"], title=r.get("title"), company=r.get("company"), location=r.get("location"),
                    url=r.get("job_url_direct") or r.get("job_url"), source=f"jobspy:{site}",
                    description=r.get("description") if isinstance(r.get("description"), str) else "",
                    remote=bool(r.get("is_remote")) if r.get("is_remote") is not None else None,
                    lo=r.get("min_amount"), hi=r.get("max_amount"), period=period,
                    contract_type=str(r.get("job_type") or "") or None,
                    posted=str(posted) if posted is not None and str(posted) != "NaT" else None))
    if errors:
        log.warning("jobspy partial errors (%d): %s", len(errors), errors[:5])
        if not out:
            raise RuntimeError(f"all jobspy searches failed: {errors[:3]}")
    return out


def fetch_reed(cfg, window_from: datetime) -> list[dict]:
    key = os.environ.get("REED_API_KEY")
    if not key:
        raise RuntimeError("REED_API_KEY not set")
    out = []
    for term, loc in search_plan(cfg):
        params = {"keywords": f"{term} remote" if loc["remote"] else term,
                  "resultsToTake": cfg["sources"]["reed"]["results_per_search"]}
        if not loc["remote"]:
            params.update(locationName=loc["name"], distanceFromLocation=loc["distance_miles"])
        r = requests.get("https://www.reed.co.uk/api/1.0/search", params=params,
                         auth=(key, ""), timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        for j in r.json().get("results", []):
            try:
                posted = datetime.strptime(j.get("date", ""), "%d/%m/%Y").replace(tzinfo=timezone.utc)
            except ValueError:
                posted = None
            if posted and posted.date() < window_from.date():
                continue  # Reed has no date filter; day granularity, dedupe absorbs overlap
            out.append(make_job(
                cfg["locale"], title=j.get("jobTitle"), company=j.get("employerName"), location=j.get("locationName"),
                url=j.get("jobUrl"), source="reed", description=j.get("jobDescription"),
                lo=j.get("minimumSalary"), hi=j.get("maximumSalary"),
                posted=posted.date().isoformat() if posted else None))
    return out


def fetch_adzuna(cfg, days: int) -> list[dict]:
    app_id, app_key = os.environ.get("ADZUNA_APP_ID"), os.environ.get("ADZUNA_APP_KEY")
    if not (app_id and app_key):
        raise RuntimeError("ADZUNA_APP_ID / ADZUNA_APP_KEY not set")
    country, daily_below = cfg["locale"]["adzuna_country"], cfg["locale"]["daily_below"]
    out = []
    for term, loc in search_plan(cfg):
        params = {"app_id": app_id, "app_key": app_key, "max_days_old": days,
                  "what": f"{term} remote" if loc["remote"] else term,
                  "results_per_page": cfg["sources"]["adzuna"]["results_per_search"],
                  "content-type": "application/json"}
        if not loc["remote"]:
            params.update(where=loc["name"], distance=round(loc["distance_miles"] * 1.609))
        r = requests.get(f"https://api.adzuna.com/v1/api/jobs/{country}/search/1", params=params,
                         timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        for j in r.json().get("results", []):
            ct = j.get("contract_type")
            out.append(make_job(
                cfg["locale"], title=j.get("title"), company=(j.get("company") or {}).get("display_name"),
                location=(j.get("location") or {}).get("display_name"), url=j.get("redirect_url"),
                source="adzuna", description=j.get("description"),
                lo=j.get("salary_min"), hi=j.get("salary_max"),
                period="daily" if ct == "contract" and (to_float(j.get("salary_max")) or 0) < daily_below else None,
                contract_type=ct, posted=(j.get("created") or "")[:10] or None))
    return out


# --------------------------------------------------------------------------- pre-filter

def prefilter(job: dict, pcfg: dict, loc_cfg: dict) -> str | None:
    """Return a drop reason, or None to keep."""
    t = job["title"]
    if not t:
        return "no title"
    if not any(re.search(p, t, re.I) for p in pcfg["title_must_match_any"]):
        return "title: not an engineering role"
    for p in pcfg["title_exclude"]:
        m = re.search(p, t, re.I)
        if m:
            return f"title excluded: {m.group(0).lower()}"
    if not re.search(pcfg.get("title_core", "(?!)"), t, re.I):
        for p in pcfg.get("title_exclude_unless_core", []):
            m = re.search(p, t, re.I)
            if m:
                return f"title excluded: {m.group(0).lower()}"
    cur = loc_cfg["currency"]
    top, period = job["salary_max"] or job["salary_min"], job["salary_period"]
    if top:
        if period == "yearly" and top < pcfg["min_salary"]:
            return f"salary below {cur}{pcfg['min_salary']:,}"
        day = top * loc_cfg["hours_per_day"] if period == "hourly" else top if period == "daily" else None
        if day and day < pcfg["min_day_rate"]:
            return f"day rate below {cur}{pcfg['min_day_rate']}"
    return None


# --------------------------------------------------------------------------- main

def lower_priority(proc: psutil.Process) -> None:
    """Keep the PC responsive while searching."""
    proc.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if sys.platform == "win32" else 10)


def peak_rss_mb(proc: psutil.Process) -> int:
    if sys.platform == "win32":
        return round(proc.memory_info().peak_wset / 2**20)
    import resource
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss  # bytes on macOS, KiB on Linux
    return round(peak / (2**20 if sys.platform == "darwin" else 2**10))


def record_command(run_id: str, scores_file: str) -> str:
    """The exact shell command the agent runs. Full paths, and the private folder is passed
    explicitly because the agent's shell does not inherit the launcher's environment."""
    parts = [sys.executable, str(common.AGENT_DIR / "record_scores.py"), run_id,
             "--file", scores_file, "--home", str(common.HOME)]
    return " ".join(f'"{p}"' for p in parts).replace("\\", "/")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--manual", action="store_true", help="mark this run as manually triggered")
    ap.add_argument("--dry-run", action="store_true", help="fetch and report; write nothing")
    args = ap.parse_args()

    proc = psutil.Process()
    lower_priority(proc)
    common.load_secrets()
    cfg = common.load_config()
    conn = common.db()

    now = utcnow()
    run_id = now.strftime("%Y%m%dT%H%M%SZ")
    interval_h = cfg["schedule"]["interval_hours"]
    cap_from = now - timedelta(days=cfg["schedule"]["lookback_cap_days"])
    last = common.get_state(conn, "last_success")
    window_from = max(common.parse_iso(last), cap_from) if last else now - timedelta(hours=cfg["schedule"]["first_run_hours"])
    window_hours = (now - window_from).total_seconds() / 3600
    prev = conn.execute("SELECT started_at FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
    gap_h = (now - common.parse_iso(prev["started_at"])).total_seconds() / 3600 if prev else None
    trigger = "manual" if args.manual else "catch-up" if gap_h is None or gap_h > 1.5 * interval_h else "scheduled"
    log.info("run %s trigger=%s window_from=%s (%.1fh)", run_id, trigger, iso(window_from), window_hours)

    hours = math.ceil(window_hours) + 1  # small overlap; dedupe absorbs it
    days = max(1, math.ceil(hours / 24))
    sites = {}
    sources = {
        "jobspy": lambda: fetch_jobspy(cfg, hours, sites),
        "reed": lambda: fetch_reed(cfg, window_from),
        "adzuna": lambda: fetch_adzuna(cfg, days),
    }
    fetched, src_stats = [], {}
    for name, fn in sources.items():
        if not cfg["sources"][name].get("enabled", True):
            continue
        t0 = time.perf_counter()
        try:
            jobs = fn()
            src_stats[name] = {"fetched": len(jobs), "error": None}
            fetched.extend(jobs)
        except Exception as e:
            src_stats[name] = {"fetched": 0, "error": f"{type(e).__name__}: {e}"[:300]}
            log.error("source %s failed: %s", name, traceback.format_exc(limit=3))
        if name == "jobspy":
            src_stats[name]["sites"] = sites
        src_stats[name]["seconds"] = round(time.perf_counter() - t0, 1)
        log.info("source %s: %s", name, src_stats[name])

    ok_sources = sum(1 for s in src_stats.values() if not s["error"])
    status = "ok" if ok_sources == len(src_stats) else "partial" if ok_sources else "failed"

    # Dedupe (within batch and against DB, by key and by URL), then pre-filter.
    seen_keys, new_jobs = set(), []
    for j in fetched:
        if j["job_key"] in seen_keys:
            continue
        seen_keys.add(j["job_key"])
        if conn.execute("SELECT 1 FROM jobs WHERE job_key=? OR (url IS NOT NULL AND url=?)",
                        (j["job_key"], j["url"])).fetchone():
            continue
        new_jobs.append(j)
    pcfg = cfg["prefilter"]
    dropped, kept, drop_reasons = 0, 0, {}
    if not args.dry_run:
        for j in new_jobs:
            reason = prefilter(j, pcfg, cfg["locale"])
            conn.execute(
                "INSERT INTO jobs(job_key,url,title,company,location,remote,salary_text,salary_min,salary_max,"
                "salary_period,contract_type,posted,source,description,first_seen,run_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (j["job_key"], j["url"], j["title"], j["company"], j["location"],
                 None if j["remote"] is None else int(j["remote"]), j["salary_text"], j["salary_min"],
                 j["salary_max"], j["salary_period"], j["contract_type"], j["posted"], j["source"],
                 j["description"], iso(now), run_id))
            conn.execute("INSERT INTO decisions(job_key,run_id,verdict,reason) VALUES(?,?,?,?)",
                         (j["job_key"], run_id, "dropped" if reason else "sent", reason))
            if reason:
                dropped += 1
                bucket = reason.split(":")[0]
                drop_reasons[bucket] = drop_reasons.get(bucket, 0) + 1
            else:
                kept += 1
    else:
        for j in new_jobs:
            r = prefilter(j, pcfg, cfg["locale"])
            dropped, kept = dropped + bool(r), kept + (not r)

    # Batch = jobs awaiting an LLM score: retries first, then newest, so fresh jobs never wait behind a queue.
    llm = cfg["llm"]
    pending = conn.execute(
        "SELECT d.job_key, d.attempts FROM decisions d JOIN jobs j USING(job_key) "
        "WHERE d.verdict='sent' AND d.llm_score IS NULL AND d.attempts < ? "
        "ORDER BY d.attempts > 0 DESC, j.first_seen DESC, j.posted DESC LIMIT ?", (llm["max_attempts"], llm["max_jobs_per_run"])).fetchall()
    retries = sum(1 for p in pending if p["attempts"] > 0)
    batch = []
    for p in pending:
        j = dict(conn.execute("SELECT * FROM jobs WHERE job_key=?", (p["job_key"],)).fetchone())
        batch.append({k: j[k] for k in ("job_key", "title", "company", "location", "remote", "salary_text",
                                        "contract_type", "posted", "source", "url", "description")})
        if not args.dry_run:
            conn.execute("UPDATE decisions SET attempts=attempts+1, last_sent_run=? WHERE job_key=?",
                         (run_id, p["job_key"]))

    cpu = proc.cpu_times()
    stats = {
        "sources": src_stats, "fetched": len(fetched), "new": len(new_jobs), "prefilter_dropped": dropped,
        "prefilter_kept": kept, "drop_reasons": drop_reasons, "batch": len(batch), "retries": retries,
        "cpu_seconds": round(cpu.user + cpu.system, 1), "peak_rss_mb": peak_rss_mb(proc),
    }
    ended = utcnow()
    record = {"event": "fetch", "run_id": run_id, "started_at": iso(now), "ended_at": iso(ended),
              "trigger": trigger, "window_from": iso(window_from), "window_to": iso(now),
              "window_hours": round(window_hours, 2), "status": status, **stats}

    if args.dry_run:
        conn.rollback()
        print(json.dumps(record, indent=2))
        return 0

    conn.execute(
        "INSERT INTO runs(run_id,started_at,ended_at,trigger,boot_time,window_from,window_to,status,batch_size,stats_json) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (run_id, iso(now), iso(ended), trigger, iso(datetime.fromtimestamp(psutil.boot_time(), timezone.utc)),
         iso(window_from), iso(now), status, len(batch), json.dumps(stats)))
    if status != "failed":
        common.set_state(conn, "last_success", iso(now))  # only moves forward on success
    conn.commit()
    common.append_run_record(record)
    log.info("run %s done: %s", run_id, json.dumps(stats))

    if not batch:
        print(f"run {run_id}: {status}, {len(new_jobs)} new, nothing to score")
        print(json.dumps({"wakeAgent": False}))
        return 0

    report = health.run_checks(conn, cfg)
    scores_file = (common.SCORES / f"{run_id}.json").as_posix()
    batch_doc = {
        "run_id": run_id, "score_threshold": llm["score_threshold"],
        "excluded_industries": llm.get("excluded_industries", []),
        "cv_files": [{"kind": cv["kind"], "file": common.resolve(cv["file"]).as_posix()} for cv in cfg["candidate"]["cvs"]],
        "scoring_guide": common.resolve(cfg["candidate"]["scoring_guide"]).as_posix(),
        "scores_file": scores_file,
        "record_command": record_command(run_id, scores_file),
        "health_footer": health.footer(report),
        "health_problems": [f"{c['name']}: {c['detail']}" for c in report if c["level"] == "fail"],
        "window": {"from": iso(window_from), "to": iso(now), "hours": round(window_hours, 1)},
        "jobs": batch,
    }
    path = common.BATCHES / f"{run_id}.json"
    path.write_text(json.dumps(batch_doc, ensure_ascii=False, indent=1), encoding="utf-8")
    (common.DATA / "latest_batch.json").write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"run {run_id}: {status}, {len(batch)} jobs to score")
    print(json.dumps({"wakeAgent": True, "context": {
        "run_id": run_id, "batch_file": path.as_posix(),
        "jobs": len(batch), "repo": str(common.REPO)}}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except common.ConfigError as e:
        log.critical("bad config: %s", e)
        print(e, file=sys.stderr)
        sys.exit(1)
    except Exception:
        log.critical("fetch crashed:\n%s", traceback.format_exc())
        common.append_run_record({"event": "crash", "at": iso(utcnow()), "error": traceback.format_exc(limit=5)})
        print(json.dumps({"wakeAgent": False}))
        sys.exit(1)
