"""Unit tests for the HQ_SESSION_COOKIE expiry check (pure logic, no network).

Run: python -m pytest tests/
"""
import datetime as dt
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "scripts"))

import check_hq_session_cookie as chk  # noqa: E402

NOW = dt.datetime(2026, 12, 21, 12, 0, tzinfo=dt.timezone.utc)


def test_age_days_counts_whole_days():
    assert chk.age_days("2026-12-08T11:00:18Z", now=NOW) == 13
    assert chk.age_days("2026-12-21T10:03:13Z", now=NOW) == 0


def test_age_status_thresholds():
    assert chk.age_status(9) == "ok"
    assert chk.age_status(10) == "warn"
    assert chk.age_status(12) == "warn"
    assert chk.age_status(13) == "urgent"
    assert chk.age_status(20) == "urgent"


def test_probe_valid_only_when_hq_serves_the_page():
    assert chk.probe_looks_valid(200, None) is True
    assert chk.probe_looks_valid(302, "/accounts/login/?next=/a/qateam/apps/") is False
    assert chk.probe_looks_valid(302, "/a/qateam/apps/view/abc/") is True
    assert chk.probe_looks_valid(500, None) is False


def test_message_is_silent_when_everything_is_fine():
    assert chk.build_message(3, "ok", True) is None
    assert chk.build_message(None, "ok", None) is None


def test_message_for_each_case():
    assert "10 days old" in chk.build_message(10, "warn", True)
    assert "13 days old" in chk.build_message(13, "urgent", True)
    dead = chk.build_message(2, "ok", False)
    assert "no longer accepted" in dead and "update-prompt" in dead
    assert chk.build_message(3, "ok", True) is None


def test_message_never_contains_a_secret_value():
    text = chk.build_message(14, "urgent", False)
    assert "sessionid=" not in text
