"""Retired fork features leave config blocks behind in live configs until they are cleaned up.

A leftover top-level ``checkins:`` block (supervisor check-ins) or ``cron.review`` block (reviewed
cron delivery) must not break loading the config, structure validation, or setting sibling keys.
"""


def test_leftover_retired_blocks_load_validate_and_leave_sibling_keys_settable(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "checkins:\n  enabled: false\n"
        "cron:\n  max_parallel_jobs: 8\n  review:\n    excluded_threads:\n      - '255600'\n",
        encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    from hermes_cli import config

    loaded = config.load_config()
    assert not isinstance(loaded, config.FailedConfigRead)
    assert loaded["cron"]["max_parallel_jobs"] == 8
    assert config.validate_config_structure(loaded) == []
    assert config._validate_config_key("cron.max_parallel_jobs") == (True, None)
