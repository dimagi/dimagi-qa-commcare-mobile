"""Unit tests for scripts/slack_notify.py's build_message() card text.

Run: python -m pytest tests/
No network: only the message text is built.
"""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "scripts"))

import slack_notify  # noqa: E402

COUNTS = dict(pass_rate=97.2, passed=34, rerun=1, total=36, failed=1, skipped=0)
FAILED = [{"workflow": "login", "name": "login_01"}]


@pytest.fixture
def card(monkeypatch, tmp_path):
    monkeypatch.setattr(slack_notify, "REPORTS_DIR", tmp_path)
    (tmp_path / "apk_version.txt").write_text("2.65.0", encoding="utf-8")
    for name, value in dict(GITHUB_WORKFLOW="Maestro BrowserStack QA", GITHUB_EVENT_NAME="schedule",
                            GITHUB_RUN_NUMBER="259", RUN_TAG="all", GITHUB_REF_NAME="main",
                            GITHUB_ACTOR="kbo001", ANDROID_VERSION="16.0", RUN_DURATION="34m").items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("APK_SOURCE_EFFECTIVE", raising=False)

    def build(**kwargs):
        return slack_notify.build_message(COUNTS, FAILED, "https://report", "https://run", **kwargs)
    return build


def test_the_card_keeps_every_fact_and_the_run_marker(card):
    text = card()
    # post_ai_analysis() finds the posted card by this marker to thread the AI analysis under it.
    assert "Run #259" in text.splitlines()[0]
    for fact in ["[ALL]", "Maestro BrowserStack QA", "Scheduled trigger", "*kbo001*", "*main*",
                 "APK *2.65.0*", "Android *16.0*", "*34m*", "Pass rate 97.2%", "Total *36*",
                 "Passed *34*", "Failed *1*", "Skipped *0*", "Rerun *1*",
                 "Pass rate = (Passed + Rerun) ÷ Total; Skipped counts as not passed", "Failed Tests* (1)",
                 "<https://report|", "<https://run|"]:
        assert fact in text, fact


def test_the_total_is_shown_once(card):
    assert card().count("36") == 1


def test_icons_are_slack_shortcodes(card):
    text = card()
    assert ":black_right_pointing_double_triangle_with_vertical_bar: Skipped" in text
    # Slack draws :repeat: as the same orange box as Skipped's icon, so Rerun must not use it.
    assert ":arrows_clockwise: Rerun" in text and ":repeat:" not in text
    assert "⏭" not in text


@pytest.mark.parametrize("event, label", [
    ("schedule", "Scheduled trigger"),
    ("workflow_dispatch", "Manual trigger"),
    ("repository_dispatch", "HQ deploy/release trigger"),
    ("pull_request", "Pull request trigger"),
])
def test_every_trigger_reads_as_a_trigger(card, monkeypatch, event, label):
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    assert label in card()


def test_dev_build_and_incomplete_run_banners(card, monkeypatch):
    monkeypatch.setenv("APK_SOURCE_EFFECTIVE", "Dev build (master)")
    text = card(missing=["group-b"], expected=3)
    assert text.startswith(":warning:")
    assert "DEV BUILD of commcare-android master" in text
    assert "INCOMPLETE RUN* - only 2 of 3 test groups" in text
