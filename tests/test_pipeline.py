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
