"""Health and consistency checks for the job agent.

    python agent/health.py            full report; exit 1 if any check fails
    python agent/health.py --hermes   for the daily Hermes --no-agent job: prints nothing when
                                      healthy (silent tick), the report otherwise
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone

import psutil

import common
from common import parse_iso, utcnow


def _c(name, level, detail):
    return {"name": name, "level": level, "detail": detail}


def _recent_runs(conn, days=7):
    since = common.iso(utcnow() - timedelta(days=days))
    return [dict(r) for r in conn.execute(
        "SELECT * FROM runs WHERE started_at >= ? ORDER BY started_at", (since,))]


def check_liveness(conn, cfg, runs):
    now = utcnow()
    uptime_h = (now - datetime.fromtimestamp(psutil.boot_time(), timezone.utc)).total_seconds() / 3600
    interval = cfg["schedule"]["interval_hours"]
    last = conn.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
    if not last:
        return [_c("liveness", "warn", "no runs recorded yet")]
    out = []
    since_last = (now - parse_iso(last["started_at"])).total_seconds() / 3600
    limit = 2 * interval + 0.25
    if since_last > limit and uptime_h > limit:
        out.append(_c("liveness", "fail", f"no run for {since_last:.1f}h while PC up {uptime_h:.1f}h "
                                          "(is the Hermes gateway running? `hermes gateway status`)"))
    ok = conn.execute("SELECT started_at FROM runs WHERE status!='failed' ORDER BY started_at DESC LIMIT 1").fetchone()
    max_h = cfg["health"]["max_hours_without_success"]
    since_ok = (now - parse_iso(ok["started_at"])).total_seconds() / 3600 if ok else float("inf")
    if since_ok > max_h and uptime_h > max_h:
        out.append(_c("liveness", "fail", f"no successful run for {since_ok:.1f}h"))
    missed = sum(1 for a, b in zip(runs, runs[1:])
                 if a["boot_time"] == b["boot_time"]
                 and (parse_iso(b["started_at"]) - parse_iso(a["started_at"])).total_seconds() / 3600 > limit)
    if missed:
        out.append(_c("missed runs", "warn", f"{missed} gap(s) > {limit:.1f}h between runs within one boot (7d)"))
    return out or [_c("liveness", "ok", f"last run {since_last:.1f}h ago ({last['status']})")]


def check_coverage(runs):
    good = [r for r in runs if r["status"] != "failed"]
    gaps = [(a["run_id"], b["run_id"]) for a, b in zip(good, good[1:])
            if parse_iso(b["window_from"]) > parse_iso(a["window_to"]) + timedelta(seconds=1)]
    backwards = [(a["run_id"], b["run_id"]) for a, b in zip(good, good[1:])
                 if parse_iso(b["window_to"]) < parse_iso(a["window_to"])]
    out = []
    if gaps:
        out.append(_c("coverage", "warn", f"{len(gaps)} window gap(s) (lookback cap hit?), e.g. {gaps[0]}"))
    if backwards:
        out.append(_c("coverage", "fail", f"search window went backwards: {backwards[0]}"))
    return out or [_c("coverage", "ok", f"{len(good)} contiguous windows (7d)")]


def check_sources(runs):
    per = {}
    for r in runs:
        for name, s in json.loads(r["stats_json"] or "{}").get("sources", {}).items():
            per.setdefault(name, []).append(s)
    out = check_sites(runs)
    for name, hist in per.items():
        err_rate = sum(1 for s in hist if s.get("error")) / len(hist)
        last3 = hist[-3:]
        if len(last3) == 3 and all(s.get("error") for s in last3):
            out.append(_c(f"source {name}", "fail", f"last 3 runs errored: {last3[-1]['error']}"))
        elif len(last3) == 3 and all(not s.get("error") and s.get("fetched", 0) == 0 for s in last3):
            out.append(_c(f"source {name}", "fail", "0 results for 3 runs (scraper broken or key expired?)"))
        elif err_rate > 0.3:
            out.append(_c(f"source {name}", "warn", f"error rate {err_rate:.0%} over {len(hist)} runs"))
        else:
            out.append(_c(f"source {name}", "ok", f"error rate {err_rate:.0%} over {len(hist)} runs"))
    return out or [_c("sources", "warn", "no source data yet")]


def check_sites(runs):
    """Each site inside JobSpy. One that is blocked or broken is hidden by the others' results."""
    per = {}
    for r in runs:
        sources = json.loads(r["stats_json"] or "{}").get("sources", {})
        for site, s in (sources.get("jobspy", {}).get("sites") or {}).items():
            per.setdefault(site, []).append(s)
    out = []
    for site, hist in per.items():
        name, last3, s = f"source jobspy:{site}", hist[-3:], hist[-1]
        # A search cut short (an error after some jobs came back) is throttling, not a block.
        blocked = [(x["failed"] - x.get("cut_short", 0)) * 2 > x["searches"] for x in last3]
        why = f": {s['error']}" if s["error"] else ""
        cut = s.get("cut_short", 0)
        if len(last3) == 3 and all(x["fetched"] == 0 for x in last3):
            out.append(_c(name, "fail", f"0 results for 3 runs{why}"))
        elif len(last3) == 3 and all(blocked):
            out.append(_c(name, "fail", f"most searches failed in each of the last 3 runs{why}"))
        elif blocked[-1] or s["fetched"] == 0:
            out.append(_c(name, "warn", f"last run: {s['failed'] - cut} of {s['searches']} searches failed, "
                                        f"{s['fetched']} results{why}"))
        elif cut * 2 > s["searches"]:
            out.append(_c(name, "warn", f"throttled: last run {cut} of {s['searches']} searches cut short, "
                                        f"{s['fetched']} results{why}"))
        else:
            out.append(_c(name, "ok", f"last run: {s['fetched']} results, {s['failed']} of {s['searches']} searches failed"
                                      + (f" ({cut} cut short)" if cut else "")))
    return out


def check_queue(conn, cfg):
    q = ("SELECT COUNT(*) FROM decisions WHERE verdict='sent' AND llm_score IS NULL AND attempts < ?")
    waiting = conn.execute(q, (cfg["llm"]["max_attempts"],)).fetchone()[0]
    limit = cfg["llm"]["max_jobs_per_run"]
    level = "warn" if waiting > limit else "ok"
    return [_c("queue", level, f"{waiting} job(s) waiting to be scored; limit is {limit} per run")]


def check_consistency(conn, cfg):
    out = []
    one = lambda q, *a: conn.execute(q, a).fetchone()[0]  # noqa: E731
    exhausted = one("SELECT COUNT(*) FROM decisions WHERE verdict='sent' AND llm_score IS NULL AND attempts>=?",
                    cfg["llm"]["max_attempts"])
    if exhausted:
        out.append(_c("llm scoring", "fail", f"{exhausted} job(s) never scored after {cfg['llm']['max_attempts']} attempts"))
    cutoff = common.iso(utcnow() - timedelta(hours=1))
    week = common.iso(utcnow() - timedelta(days=7))
    unscored = one("SELECT COUNT(*) FROM runs WHERE batch_size>0 AND scored_at IS NULL AND started_at<? AND started_at>=?",
                   cutoff, week)
    if unscored:
        out.append(_c("llm scoring", "fail", f"{unscored} run(s) in 7d whose batch the agent never recorded "
                                             "(LLM/agent failure; jobs are retried automatically)"))
    checks = {
        "emailed job without a score": "SELECT COUNT(*) FROM decisions WHERE emailed=1 AND llm_score IS NULL",
        "score out of range": "SELECT COUNT(*) FROM decisions WHERE llm_score IS NOT NULL AND (llm_score<0 OR llm_score>100)",
        "job without decision": "SELECT COUNT(*) FROM jobs j LEFT JOIN decisions d USING(job_key) WHERE d.job_key IS NULL",
        "dropped job sent to LLM": "SELECT COUNT(*) FROM decisions WHERE verdict='dropped' AND llm_score IS NOT NULL",
    }
    for name, q in checks.items():
        n = one(q)
        if n:
            out.append(_c("consistency", "fail", f"{n} × {name}"))
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        out.append(_c("database", "fail", f"integrity_check: {integrity}"))
    return out or [_c("consistency", "ok", "all invariants hold")]


def check_resources(cfg, runs):
    day = [r for r in runs if parse_iso(r["started_at"]) > utcnow() - timedelta(days=1)]
    cpu = [json.loads(r["stats_json"] or "{}").get("cpu_seconds", 0) for r in day]
    if not cpu:
        return []
    worst = max(cpu)
    lvl = "warn" if worst > cfg["health"]["max_run_cpu_seconds"] else "ok"
    return [_c("resources", lvl, f"max {worst:.0f} CPU-s per run (24h), budget {cfg['health']['max_run_cpu_seconds']}")]


def check_drift(conn, cfg):
    now = utcnow()
    w1, w2 = common.iso(now - timedelta(days=7)), common.iso(now - timedelta(days=14))
    def share(q, a, b):
        n, k = conn.execute(q, (a, b)).fetchone()
        return (k / n, n) if n else (None, 0)
    drop_q = ("SELECT COUNT(*), SUM(d.verdict='dropped') FROM decisions d JOIN jobs j USING(job_key) "
              "WHERE j.first_seen>=? AND j.first_seen<?")
    pass_q = (f"SELECT COUNT(*), SUM(d.llm_score>={int(cfg['llm']['score_threshold'])}) FROM decisions d "
              "JOIN jobs j USING(job_key) WHERE d.llm_score IS NOT NULL AND j.first_seen>=? AND j.first_seen<?")
    out = []
    for label, q in (("pre-filter drop rate", drop_q), ("LLM match rate", pass_q)):
        (cur, n1), (prev, n2) = share(q, w1, common.iso(now)), share(q, w2, w1)
        if cur is not None and prev is not None and n1 >= 50 and n2 >= 50 and abs(cur - prev) > 0.25:
            out.append(_c("drift", "warn", f"{label} {prev:.0%} → {cur:.0%} week on week"))
    return out


def run_checks(conn, cfg) -> list[dict]:
    runs = _recent_runs(conn)
    return (check_liveness(conn, cfg, runs) + check_coverage(runs) + check_sources(runs)
            + check_consistency(conn, cfg) + check_queue(conn, cfg) + check_resources(cfg, runs) + check_drift(conn, cfg))


def footer(report: list[dict]) -> str:
    conn = common.db()
    since = common.iso(utcnow() - timedelta(days=1))
    n24 = conn.execute("SELECT COUNT(*) FROM runs WHERE started_at>=?", (since,)).fetchone()[0]
    src = [c for c in report if c["name"].startswith("source ")]
    src_ok = sum(1 for c in src if c["level"] == "ok")
    backlog = conn.execute("SELECT COUNT(*) FROM decisions WHERE verdict='sent' AND llm_score IS NULL").fetchone()[0]
    fails = [c for c in report if c["level"] == "fail"]
    head = "✅ healthy" if not fails else f"⚠ {len(fails)} problem(s)"
    return f"{head} · {n24} runs/24h · sources {src_ok}/{len(src)} ok · LLM backlog {backlog}"


def format_report(report: list[dict]) -> str:
    icon = {"ok": "✅", "warn": "⚠️", "fail": "❌"}
    return "\n".join(f"{icon[c['level']]} {c['name']}: {c['detail']}" for c in report)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hermes", action="store_true")
    args = ap.parse_args()
    cfg, conn = common.load_config(), common.db()
    report = run_checks(conn, cfg)
    failed = any(c["level"] == "fail" for c in report)
    if args.hermes:
        if failed:
            print("Job agent health check FAILED\n\n" + format_report(report) + "\n\n" + footer(report))
        return 0
    print(format_report(report))
    print("\n" + footer(report))
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except common.ConfigError as e:
        print(e)
        sys.exit(1)
