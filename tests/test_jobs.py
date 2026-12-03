import sys

import psutil
import pytest

import common
import fetch_jobs as f


def job(cfg, title="Backend Engineer", **kw):
    return f.make_job(cfg["locale"], title=title, company=kw.pop("company", "Acme Ltd"), location="Leeds",
                      url="https://example.com/1", source="test", **kw)


def test_same_job_from_two_sites_has_the_same_key():
    assert f.job_key("Backend Engineer", "Acme Ltd", "Leeds") == f.job_key("backend engineer ", "ACME", "Manchester")


def test_without_a_company_the_location_matters():
    assert f.job_key("Engineer", "", "Leeds") != f.job_key("Engineer", "", "York")


def test_job_key_never_changes():
    # A change here would make every saved job look new, and email it again.
    assert f.job_key("Backend Engineer", "Acme Ltd", "Leeds") == "eb8a4bc6a2b0"


@pytest.mark.parametrize("pay,period", [(60, "hourly"), (450, "daily"), (60000, "yearly")])
def test_pay_period_is_guessed(cfg, pay, period):
    assert job(cfg, lo=pay)["salary_period"] == period


def test_pay_period_limits_are_settings(cfg):
    cfg["locale"].update(hourly_below=5000, daily_below=50000)
    assert job(cfg, lo=4000)["salary_period"] == "hourly"


def test_currency_is_a_setting(cfg):
    cfg["locale"]["currency"] = "€"
    assert job(cfg, lo=50000, hi=60000)["salary_text"] == "€50k–€60k/yr"


@pytest.mark.parametrize("title,kept", [
    ("Backend Engineer", True), ("Sales Engineer", False), ("Office Manager", False),
    ("Test Engineer", False), ("Backend Test Engineer", True), ("", False)])
def test_title_filter(cfg, title, kept):
    assert (f.prefilter(job(cfg, title), cfg["prefilter"], cfg["locale"]) is None) == kept


@pytest.mark.parametrize("pay,kept", [(None, True), (30000, False), (40000, True), (200, False), (300, True),
                                      (20, False), (50, True)])
def test_pay_filter(cfg, pay, kept):
    assert (f.prefilter(job(cfg, lo=pay), cfg["prefilter"], cfg["locale"]) is None) == kept


def test_adzuna_uses_the_country_setting(cfg, monkeypatch):
    urls = []

    class Reply:
        def raise_for_status(self): pass
        def json(self): return {"results": []}

    monkeypatch.setenv("ADZUNA_APP_ID", "x")
    monkeypatch.setenv("ADZUNA_APP_KEY", "x")
    monkeypatch.setattr(f.requests, "get", lambda url, **kw: urls.append(url) or Reply())
    cfg["locale"]["adzuna_country"] = "de"
    f.fetch_adzuna(cfg, 1)
    assert urls and all("/jobs/de/" in u for u in urls)


def test_priority_and_memory_work_on_this_system(monkeypatch):
    calls = []

    class Proc:
        def nice(self, n): calls.append(n)

    f.lower_priority(Proc())
    assert calls == [psutil.BELOW_NORMAL_PRIORITY_CLASS if sys.platform == "win32" else 10]
    assert 5 < f.peak_rss_mb(psutil.Process()) < 5000


def test_record_command_uses_full_paths():
    cmd = f.record_command("run1", "/x/scores.json")
    assert (common.AGENT_DIR / "record_scores.py").as_posix() in cmd
    assert common.HOME.as_posix() in cmd and "\\" not in cmd
