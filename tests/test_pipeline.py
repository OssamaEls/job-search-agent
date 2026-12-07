"""Search -> batch -> save scores -> health, with fake search results and no internet."""
import json
import os
import subprocess
import sys
from datetime import timedelta

import common
import fetch_jobs as f
import health


def fake_search(monkeypatch, cfg, titles):
    jobs = [f.make_job(cfg["locale"], title=t, company=f"Company {i}", location="Leeds",
                       url=f"https://example.com/{i}", source="test") for i, t in enumerate(titles)]
    monkeypatch.setattr(f, "fetch_jobspy", lambda *a: [])
    monkeypatch.setattr(f, "fetch_reed", lambda *a: list(jobs))
    monkeypatch.setattr(f, "fetch_adzuna", lambda *a: list(jobs))
    monkeypatch.setattr(f, "lower_priority", lambda p: None)


def search(monkeypatch, capsys, *args):
    monkeypatch.setattr(sys, "argv", ["fetch_jobs.py", *args])
    assert f.main() == 0
    return capsys.readouterr().out


def record(run_id, scores):
    path = common.SCORES / f"{run_id}.json"
    path.write_text(json.dumps(scores), encoding="utf-8")
    # Same command the agent is told to run, from another folder and without JOB_AGENT_HOME.
    env = {k: v for k, v in os.environ.items() if k != "JOB_AGENT_HOME"}
    return subprocess.run([sys.executable, str(common.AGENT_DIR / "record_scores.py"), run_id, "--file", str(path),
                           "--home", str(common.HOME)], capture_output=True, text=True, env=env,
                          cwd=str(common.HOME))


def test_whole_pipeline(monkeypatch, capsys, conn, cfg):
    fake_search(monkeypatch, cfg, ["Backend Engineer", "Sales Engineer", "Platform Engineer"])
    ctx = json.loads(search(monkeypatch, capsys).splitlines()[-1])
    assert ctx["wakeAgent"] is True and ctx["context"]["jobs"] == 2

    batch = json.loads(open(ctx["context"]["batch_file"], encoding="utf-8").read())
    assert batch["scoring_guide"].endswith("scoring-guide.md")
    assert [c["kind"] for c in batch["cv_files"]] == ["perm", "contract"]
    run_id, keys = batch["run_id"], [j["job_key"] for j in batch["jobs"]]

    bad = record(run_id, [{"job_key": keys[0], "score": 150}])
    assert bad.returncode == 2 and "out of range" in bad.stdout
    assert conn.execute("SELECT COUNT(*) FROM decisions WHERE llm_score IS NOT NULL").fetchone()[0] == 0

    ok = record(run_id, [{"job_key": keys[0], "score": 90, "kind": "perm", "reason": "fits"},
                         {"job_key": keys[1], "score": 10, "kind": "perm", "reason": "no"}])
    assert ok.returncode == 0 and ok.stdout.startswith("OK: stored 2 scores"), ok.stdout + ok.stderr
    assert conn.execute("SELECT SUM(emailed) FROM decisions").fetchone()[0] == 1
    assert not [c for c in health.run_checks(conn, cfg) if c["level"] == "fail"]

    # The same jobs again: nothing new, so the AI model is not called.
    later = f.utcnow() + timedelta(seconds=5)  # run IDs are made from the time, to the second
    monkeypatch.setattr(f, "utcnow", lambda: later)
    assert json.loads(search(monkeypatch, capsys).splitlines()[-1]) == {"wakeAgent": False}


def test_dry_run_saves_nothing(monkeypatch, capsys, conn, cfg):
    fake_search(monkeypatch, cfg, ["Backend Engineer"])
    search(monkeypatch, capsys, "--dry-run")
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_health_notices_jobs_that_were_never_scored(conn, cfg):
    conn.execute("INSERT INTO jobs(job_key) VALUES('a')")
    conn.execute("INSERT INTO decisions(job_key,verdict,attempts) VALUES('a','sent',?)", (cfg["llm"]["max_attempts"],))
    assert any(c["level"] == "fail" and "never scored" in c["detail"] for c in health.check_consistency(conn, cfg))


def test_health_notices_a_dead_source():
    runs = [{"stats_json": json.dumps({"sources": {"reed": {"fetched": 0, "error": None}}})}] * 3
    assert health.check_sources(runs)[0]["level"] == "fail"


def test_newest_jobs_are_scored_first_but_retries_come_before_them(monkeypatch, capsys, conn, cfg):
    cfg["llm"]["max_jobs_per_run"] = 2
    monkeypatch.setattr(common, "load_config", lambda: cfg)
    for key, seen, attempts in (("old", "2026-01-01", 0), ("new", "2026-01-03", 0), ("retry", "2026-01-02", 1)):
        conn.execute("INSERT INTO jobs(job_key,first_seen) VALUES(?,?)", (key, seen))
        conn.execute("INSERT INTO decisions(job_key,verdict,attempts) VALUES(?,'sent',?)", (key, attempts))
    conn.commit()
    fake_search(monkeypatch, cfg, [])
    ctx = json.loads(search(monkeypatch, capsys).splitlines()[-1])["context"]
    with open(ctx["batch_file"], encoding="utf-8") as fh:
        assert [j["job_key"] for j in json.load(fh)["jobs"]] == ["retry", "new"]


def test_a_blocked_site_is_counted(monkeypatch, cfg):
    import jobspy
    import pandas as pd

    def fake(site_name, **kw):
        if site_name == ["linkedin"]:
            df = pd.DataFrame()
            df.attrs["errors"] = {"linkedin": "429"}
            return df
        return pd.DataFrame([{"title": "Backend Engineer", "company": "A", "location": "Leeds"}])

    monkeypatch.setattr(jobspy, "scrape_jobs", fake)
    sites = {}
    jobs = f.fetch_jobspy(cfg, 24, sites)
    n = sites["indeed"]["searches"]
    assert len(jobs) == n and sites["indeed"] == {"fetched": n, "searches": n, "failed": 0, "cut_short": 0, "error": None}
    assert sites["linkedin"] == {"fetched": 0, "searches": n, "failed": n, "cut_short": 0, "error": "429"}


def test_per_site_overrides_and_cut_short(monkeypatch, cfg):
    import jobspy
    import pandas as pd

    calls, sleeps = [], []

    def fake(site_name, results_wanted, **kw):
        calls.append((site_name[0], results_wanted))
        df = pd.DataFrame([{"title": "Backend Engineer", "company": "A", "location": "Leeds"}])
        if site_name == ["linkedin"]:
            df.attrs["errors"] = {"linkedin": "429"}  # page 1 came back, page 2 was refused
        return df

    monkeypatch.setattr(jobspy, "scrape_jobs", fake)
    monkeypatch.setattr(f.time, "sleep", sleeps.append)
    cfg["sources"]["jobspy"]["per_site"] = {"linkedin": {"results_per_search": 10, "pause_seconds": 15}}
    sites = {}
    f.fetch_jobspy(cfg, 24, sites)
    n = sites["linkedin"]["searches"]
    assert {c for c in calls if c[0] == "linkedin"} == {("linkedin", 10)}
    assert {c for c in calls if c[0] == "indeed"} == {("indeed", cfg["sources"]["jobspy"]["results_per_search"])}
    assert sleeps == [15] * (n - 1)  # no pause before a site's first search, none for indeed
    assert sites["linkedin"]["failed"] == sites["linkedin"]["cut_short"] == n


def site_runs(*stats):
    return [{"stats_json": json.dumps({"sources": {"jobspy": {"fetched": 9, "error": None, "sites": {
        "x": dict(zip(("fetched", "searches", "failed", "error", "cut_short"), s))}}}})} for s in stats]


def test_health_levels_for_each_site():
    def level(*stats):
        return health.check_sites(site_runs(*stats))[0]["level"]

    good, blocked, dead, partial = (9, 4, 0, None), (2, 4, 3, "429"), (0, 4, 4, "429"), (8, 4, 1, "429")
    assert level(good) == "ok" and level(partial) == "ok"
    assert level(blocked) == "warn" and level(good, good, dead) == "warn"
    assert level(blocked, blocked, blocked) == "fail" and level(dead, dead, dead) == "fail"
    assert health.check_sites([{"stats_json": json.dumps({"sources": {"jobspy": {}}})}]) == []  # older runs
    throttled = (130, 14, 13, "429", 13)  # results came back, but most searches stopped after page 1
    assert level(throttled, throttled, throttled) == "warn" and level((130, 14, 3, "429", 3)) == "ok"
