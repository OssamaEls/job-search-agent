import subprocess
import sys
from pathlib import Path

import setup


def test_job_names_decide_launcher_names(cfg):
    cfg["schedule"]["name"] = "other-agent"
    assert [s["launcher"] for s in setup.job_specs(cfg)] == ["other_agent_fetch.py", "other_agent_health.py"]


def test_commands(cfg):
    search, health = setup.job_specs(cfg)
    c = setup.create_command(cfg, search, "email")
    assert c[:4] == ["hermes", "cron", "create", "0 15 * * *"] and "--model" in c and "--no-agent" not in c
    assert "--no-agent" in setup.create_command(cfg, health, "email")
    assert setup.update_command(cfg, search, "email", "abc")[:4] == ["hermes", "cron", "edit", "abc"]
    assert "--paused" in setup.create_command(cfg, search, "local", paused=True)


def test_only_needed_secrets(cfg):
    cfg["sources"]["reed"]["enabled"] = cfg["sources"]["adzuna"]["enabled"] = False
    assert not {"REED_API_KEY", "ADZUNA_APP_ID", "ADZUNA_APP_KEY"} & set(setup.wanted_secrets(cfg))


def test_launcher_runs_with_awkward_paths():
    text = setup.launcher_text(Path("/tmp/it's a folder"), "health.py", ["--hermes"])
    compile(text, "launcher", "exec")


def test_secrets_are_added_and_nothing_is_overwritten(cfg, tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("REED_API_KEY=keep", encoding="utf-8")  # no newline at the end
    monkeypatch.setattr(setup, "REPO", tmp_path / "none")
    monkeypatch.setattr("builtins.input", lambda p: "me@example.com")
    monkeypatch.setattr(setup.getpass, "getpass", lambda p: "secret")
    setup.write_secrets(cfg, env)
    got = setup.read_env(env)
    assert got["REED_API_KEY"] == "keep" and got["OPENROUTER_API_KEY"] == "secret"
    assert got["EMAIL_ALLOWED_USERS"] == "me@example.com" and got["EMAIL_IMAP_HOST"] == "imap.gmail.com"
    before = env.read_text(encoding="utf-8")
    setup.write_secrets(cfg, env)
    assert env.read_text(encoding="utf-8") == before


def test_init_keeps_existing_files(tmp_path):
    (tmp_path / "config.yaml").write_text("mine", encoding="utf-8")
    setup.init(tmp_path)
    assert (tmp_path / "config.yaml").read_text(encoding="utf-8") == "mine"
    assert (tmp_path / "scoring-guide.md").exists()


def test_check_changes_nothing(tmp_path):
    import os
    setup.init(tmp_path)
    before = sorted(tmp_path.rglob("*"))
    env = {**os.environ, "JOB_AGENT_HOME": str(tmp_path), "HERMES_HOME": str(tmp_path / "hermes"),
           "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
    r = subprocess.run([sys.executable, str(Path(setup.__file__)), "--check"], env=env, capture_output=True,
                       text=True, encoding="utf-8")
    assert r.returncode == 0 and "Nothing was changed" in r.stdout, r.stdout + r.stderr
    assert sorted(tmp_path.rglob("*")) == before
