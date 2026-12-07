import pytest

import common


def test_example_is_valid(cfg):
    assert common.validate_config(cfg) == []


@pytest.mark.parametrize("path", sorted(common.REQUIRED))
def test_each_missing_setting_is_named(cfg, path):
    group, _, key = path.partition(".")
    if key:
        del cfg[group][key]
    else:
        del cfg[group]
    assert f"{path} is missing" in common.validate_config(cfg)


@pytest.mark.parametrize("path,value,expect", [
    ("locale.timezone", "Mars/Base", "unknown time zone"),
    ("locale.hourly_below", 9999, "must be less than"),
    ("schedule.name", "My Job", "may only use"),
    ("llm.score_threshold", 101, "between 0 and 100"),
    ("llm.score_threshold", "high", "must be a number"),
    ("prefilter.title_exclude", ["("], "bad pattern"),
    ("prefilter.title_core", "(", "bad pattern"),
    ("candidate.scoring_guide", "nope.md", "file not found"),
    ("candidate.cvs", [{"kind": "perm", "file": "nope.md"}], "file not found"),
    ("candidate.cvs", [{"kind": "other", "file": "cv/permanent.md"}], "kind"),
    ("searches.locations", [{"name": "Leeds"}], "needs name"),
    ("locale.country", "USA", "reed only covers the UK"),
    ("locale.adzuna_country", "", "adzuna_country is missing"),
])
def test_wrong_values_are_explained(cfg, path, value, expect):
    group, key = path.split(".")
    cfg[group][key] = value
    assert any(expect in e for e in common.validate_config(cfg))


def test_empty_file():
    assert common.validate_config(None)


def test_missing_config_says_what_to_do(monkeypatch, tmp_path):
    monkeypatch.setattr(common, "CONFIG_PATH", tmp_path / "config.yaml")
    with pytest.raises(common.ConfigError, match="--init"):
        common.load_config()


def test_hermes_folder(monkeypatch, tmp_path):
    monkeypatch.delenv("HERMES_HOME")
    monkeypatch.setattr(common.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(common.sys, "platform", "linux")
    assert common.hermes_home() == tmp_path / ".hermes"
    monkeypatch.setattr(common.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "L"))
    assert common.hermes_home() == tmp_path / "L" / "hermes"


@pytest.mark.parametrize("value,expect", [
    ({"linkedin": {"pause": 5}}, "may only set"),
    ({"linkedin": {"pause_seconds": -1}}, "0 or more"),
    ({"linkedin": {"results_per_search": "ten"}}, "0 or more"),
])
def test_wrong_per_site_values_are_explained(cfg, value, expect):
    cfg["sources"]["jobspy"]["per_site"] = value
    assert any(expect in e for e in common.validate_config(cfg))
