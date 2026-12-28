"""Unit tests for scripts/slack_notify.py: the card text and which Slack calls a run makes.

Run: python -m pytest tests/
No network: Slack calls are faked.
"""
import json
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


# --- Start message ("In progress") and turning it into the result ---

class FakeSlack:
    """Records Slack calls; `fail` names calls that should raise."""

    def __init__(self, fail=()):
        self.calls, self.fail = [], fail

    def post(self, method, token, data=None, **kwargs):
        self.calls.append((method, data))
        if method in self.fail or (method == "chat.update" and "blocks" in data and "blocks" in self.fail):
            raise RuntimeError(f"{method} failed")
        return {"ts": "111.222"}

    def upload(self, token, channel_id, file_paths, initial_comment=None, thread_ts=None):
        self.calls.append(("upload", dict(channel=channel_id, names=[p.name for p in file_paths],
                                          comment=initial_comment, thread_ts=thread_ts)))
        if "upload" in self.fail:
            raise RuntimeError("upload failed")
        return [{"id": "F1"}]

    def of(self, method):
        return [data for name, data in self.calls if name == method]


@pytest.fixture
def run_main(card, monkeypatch, tmp_path):
    def run(*argv, fail=(), results=True, counts=COUNTS, **env):
        slack = FakeSlack(fail)
        monkeypatch.setattr(slack_notify, "load_dotenv", lambda *a: None)
        monkeypatch.setattr(slack_notify, "_slack_post", slack.post)
        monkeypatch.setattr(slack_notify, "upload_files", slack.upload)
        monkeypatch.setattr(slack_notify, "post_ai_analysis",
                            lambda token, channel, thread_ts=None: slack.calls.append(("ai", thread_ts)))
        monkeypatch.setattr(slack_notify.time, "sleep", lambda s: None)
        monkeypatch.setattr(slack_notify.report_generator, "load_history", lambda: [counts])
        monkeypatch.setattr(slack_notify.report_generator, "render_chart_png", lambda *a: None)
        monkeypatch.setattr(sys, "argv", ["slack_notify.py", *argv])
        for name in ("SLACK_START_TS", "MATRIX_RESULT", "MATRIX_JSON", "START_EPOCH"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
        for name, value in dict(SLACK_BOT_TOKEN="t", SLACK_CHANNEL_ID="C1", **env).items():
            monkeypatch.setenv(name, value)
        if results:
            (tmp_path / "latest_results.json").write_text(json.dumps(
                [{"workflow": "login", "name": "login_01",
                  "status": "failed" if counts["failed"] else "passed"}]), encoding="utf-8")
        slack_notify.main()
        return slack
    return run


def test_start_posts_in_progress_and_outputs_its_ts(run_main, tmp_path):
    slack = run_main("--start", START_EPOCH="1798440000")
    [(method, data)] = slack.calls
    assert method == "chat.postMessage" and data["channel"] == "C1"
    for fact in ["[ALL]", "Run #259", "Scheduled trigger", "*kbo001*", "*main*", "In progress", "<!date^1798440000^"]:
        assert fact in data["text"], fact
    assert (tmp_path / "output").read_text() == "ts=111.222\n"


def test_result_replaces_the_start_message_and_threads_the_rest(run_main):
    slack = run_main(SLACK_START_TS="9.9")
    [update] = slack.of("chat.update")
    assert update["ts"] == "9.9" and "Pass rate 97.2%" in update["text"] and "in the thread" in update["text"]
    assert json.loads(update["blocks"])[1]["slack_file"] == {"id": "F1"}
    chart, thread = slack.of("upload")
    assert chart["channel"] is None  # private: must not post a message of its own
    assert (thread["names"], thread["thread_ts"]) == (["failed-tests.txt"], "9.9")
    assert "Result: *FAILED* - 34 passed, 1 failed, 0 skipped, 1 rerun" in thread["comment"]
    assert slack.of("chat.postMessage") == []  # one reply, not two
    assert slack.of("ai") == ["9.9"]


def test_a_green_run_also_gets_a_result_reply(run_main):
    slack = run_main(SLACK_START_TS="9.9", counts={**COUNTS, "failed": 0})
    [reply] = slack.of("chat.postMessage")
    assert reply["thread_ts"] == "9.9" and "Result: *PASSED*" in reply["text"]
    assert "failed-tests.txt" not in reply["text"]


def test_an_incomplete_run_is_not_called_passed(card):
    reply = slack_notify.build_result_reply({**COUNTS, "failed": 0}, [], "", ["group-b"], 3)
    assert "INCOMPLETE (2 of 3 test groups reported)" in reply and "PASSED" not in reply


def test_the_result_reply_survives_a_failed_file_upload(run_main):
    slack = run_main(SLACK_START_TS="9.9", fail=("upload",))
    assert "Result: *FAILED*" in slack.of("chat.postMessage")[0]["text"]


def test_chart_goes_in_the_thread_if_slack_rejects_it_in_the_message(run_main):
    slack = run_main(SLACK_START_TS="9.9", fail=("blocks",))
    assert "blocks" not in slack.of("chat.update")[-1]
    assert slack.of("upload")[-1]["names"] == ["failed-tests.txt", "slack-chart.png"]
    assert slack.of("upload")[-1]["thread_ts"] == "9.9"


@pytest.mark.parametrize("env, fail", [({}, ()), ({"SLACK_START_TS": "9.9"}, ("chat.update",))])
def test_result_is_a_new_message_without_a_usable_start_message(run_main, env, fail):
    slack = run_main(fail=fail, **env)
    post = slack.of("upload")[-1]
    assert post["channel"] == "C1" and post["thread_ts"] is None
    assert post["names"] == ["failed-tests.txt", "slack-chart.png"]
    assert "see attached failed-tests.txt" in post["comment"]
    assert slack.of("ai") == [None]


@pytest.mark.parametrize("env, results, status", [
    ({"MATRIX_RESULT": "cancelled"}, True, "Cancelled"), ({}, False, "No results")])
def test_a_run_without_results_does_not_stay_in_progress(run_main, env, results, status):
    slack = run_main(SLACK_START_TS="9.9", results=results, **env)
    [(method, data), (reply_method, reply)] = slack.calls
    assert reply_method == "chat.postMessage" and reply["thread_ts"] == "9.9" and status in reply["text"]
    assert method == "chat.update" and status in data["text"] and "In progress" not in data["text"]
    assert run_main(results=results, **env).calls == []  # no start message: post nothing, as before
