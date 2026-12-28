"""
Posts a Slack summary of the latest Maestro/BrowserStack run to
SLACK_CHANNEL_ID (auth via SLACK_BOT_TOKEN). Meant to run as its own CI step
right after run_suite.py, in the same job - it reads reports/latest_results.json
and reports/history.json straight off disk rather than being wired into
run_suite.py, so notifying can be skipped or rerun independently of the test
run itself.

The bot token needs the `files:write` and `chat:write` scopes, and the bot
must already be a member of SLACK_CHANNEL_ID (Slack won't post into a
channel it hasn't been invited to, regardless of scopes).

ONE message per run: the chart PNG uploaded via Slack's current (v2) file
upload flow (files.getUploadURLExternal -> PUT bytes -> files.completeUploadExternal
with channel_id + initial_comment, posting the file and the summary text as a
single message). The "Download HTML report" link points at the GitHub Actions
artifact (REPORT_ARTIFACT_URL, the `actions/upload-artifact` step's own
`artifact-url` output - see maestro-browserstack.yml), NOT a Slack-hosted
copy of the report. This matches the proven pattern in this org's other CI
repos (e2e-parity's post-slack-chart.py, dimagi-qa's hq-smoke-tests.yml) -
Slack has no API to get a permalink for an uploaded file that resolves for
the whole channel WITHOUT that upload itself posting as its own separate
message, so the earlier "upload the HTML report to Slack first" approach
here always produced two messages per run (the bare file-share, then the
chart+summary linking to it). Since a GitHub Actions artifact URL already
resolves for anyone with repo access with no separate post needed, this
sidesteps the problem entirely instead of working around it.

START MESSAGE: `--start` posts an "In progress" message when a run begins (the
workflows' slack-start job) and hands its ts to the later call as
SLACK_START_TS. The result then replaces that message's text, with the chart
in it, and a short result reply (with failed-tests.txt) and the AI analysis go
in its thread, since an edit alone notifies nobody - the same
shape as the Connect suites (dimagi-qa-ccc). Without SLACK_START_TS the result
is posted as its own message, as described above.

Usage: python scripts/slack_notify.py [--start]
"""
import json
import os
import pathlib
import sys
import tempfile
import time

import requests
from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(__file__))
import report_generator

SLACK_API = "https://slack.com/api"
REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
REPORTS_DIR = report_generator.REPORTS_DIR


def _slack_post(method, token, **kwargs):
    resp = requests.post(f"{SLACK_API}/{method}", headers={"Authorization": f"Bearer {token}"}, **kwargs)
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Slack API {method} failed: {data}")
    return data


def upload_files(token, channel_id, file_paths, initial_comment=None, thread_ts=None):
    """Reserve+upload+finalize one or more files via Slack's v2 flow as a
    SINGLE message, shared into channel_id so their permalinks are actually
    accessible to the channel (an unshared upload is private to the bot).
    Each file gets its own files.getUploadURLExternal reservation (Slack
    requires that per-file), but they're all finalized together in ONE
    files.completeUploadExternal call passing every {id, title} - that's
    what makes Slack render them as ONE message with N attachments instead
    of N separate messages. If initial_comment is given, it's posted as
    that single message's text - otherwise it's a bare file-share with no
    text. UPDATE, confirmed live (2026-08-08, real Slack failure, run #43):
    this used to be a single-file-only helper called once per notification;
    see build_message()'s own header for why the failed-tests table moved
    out of initial_comment and into its own uploaded file instead of
    growing this function into a second separate call (which would have
    reproduced the exact "two messages" bug this replaces).
    channel_id=None uploads privately, for showing the file in a message block;
    thread_ts posts the files as a reply."""
    entries = []
    for file_path in file_paths:
        file_path = pathlib.Path(file_path)
        data = file_path.read_bytes()
        reserve = _slack_post("files.getUploadURLExternal", token,
                               data={"filename": file_path.name, "length": len(data)})
        put_resp = requests.post(reserve["upload_url"], files={"file": (file_path.name, data)})
        put_resp.raise_for_status()
        entries.append({"id": reserve["file_id"], "title": file_path.name})

    complete_kwargs = {"files": json.dumps(entries)}
    if channel_id:
        complete_kwargs["channel_id"] = channel_id
    if thread_ts:
        complete_kwargs["thread_ts"] = thread_ts
    if initial_comment:
        complete_kwargs["initial_comment"] = initial_comment
    complete = _slack_post("files.completeUploadExternal", token, data=complete_kwargs)
    return complete["files"]


def _gh_run_url():
    """GITHUB_* vars are set automatically in every Actions step - see
    https://docs.github.com/actions/learn-github-actions/variables#default-environment-variables.
    Empty outside CI (e.g. local testing), not an error."""
    server = os.environ.get("GITHUB_SERVER_URL", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return ""


# Friendly names for GitHub's raw event names, shown on the card's trigger line
# ("Scheduled trigger"). Any other event becomes "<Event name> trigger".
_EVENT_LABELS = {
    "schedule": "Scheduled trigger",
    "workflow_dispatch": "Manual trigger",
    "repository_dispatch": "HQ deploy/release trigger",
}
_EVENT_ICONS = {
    "schedule": ":alarm_clock:",
    "workflow_dispatch": ":raised_hand:",
    "repository_dispatch": ":rocket:",  # HQ deploy / release relay
}


def render_failed_tests_txt(failed_results, out_path):
    """Writes the Workflow|Test table for every failed result to a plain
    .txt file. UPDATE, confirmed live (2026-08-08, real Slack failure, run
    #43 with 100 failures, screenshots + a screen recording from the user):
    this table used to be embedded directly in the message's own
    initial_comment as a ``` fenced block - Slack renders that fenced block
    as a bordered/grey-background snippet-style box INSIDE the message,
    which looked right for smaller failure counts, but once this repo's own
    earlier truncation (MAX_FAILED_LISTED) was removed to stop silently
    hiding failures, a ~100-row table pushed the initial_comment past
    Slack's length threshold for a single post. Confirmed live: Slack
    responded by splitting the ONE logical post into TWO separate messages
    (each showing the same header/stats and, since the file attachment is
    tied to the post as a whole, the SAME chart image attached again) - and
    the split point landed mid-table, severing the closing ``` from its
    opening fence, so BOTH halves fell back to plain unstyled text instead
    of the intended grey box. Moving the table into its own uploaded .txt
    file fixes both symptoms at once: Slack renders a small text file as a
    genuine bordered/grey-background snippet preview (the exact look this
    replaces), and the message's own initial_comment stays short regardless
    of how many tests failed, so it can no longer trigger Slack's own
    length-based auto-split."""
    workflow_width = max(len(r["workflow"]) for r in failed_results)
    header = f"{'Workflow'.ljust(workflow_width)} | Test"
    lines = [header, "-" * len(header)]
    for r in failed_results:
        name = report_generator.display_name(r["name"], r["workflow"])
        lines.append(f"{r['workflow'].ljust(workflow_width)} | {name}")
    pathlib.Path(out_path).write_text("\n".join(lines) + "\n", encoding="utf-8")


ARTIFACTS_DIR = REPO_ROOT / "artifacts"


def missing_groups():
    """Names of matrix groups that produced no results artifact, and how many were expected.

    Run 37398101404 (2026-10-06): group-a and group-b crashed before running a single flow, only
    group-c reported, and Slack posted a green "100% (82/82)" for what was really 82 of 154 -
    nothing marked the card as partial. The matrix (MATRIX_JSON, the prepare job's output) says
    which groups were expected; each reporting group leaves artifacts/<prefix>-<name>/latest_results.json.
    Returns ([], 0) when the matrix isn't provided (e.g. a local run), i.e. no completeness claim."""
    try:
        expected = [m["name"] for m in json.loads(os.environ.get("MATRIX_JSON", ""))["include"]]
    except (ValueError, KeyError, TypeError):
        return [], 0
    reported_dirs = [d.name for d in ARTIFACTS_DIR.glob("*") if (d / "latest_results.json").exists()]
    missing = [n for n in expected if not any(d.endswith(f"-{n}") for d in reported_dirs)]
    return missing, len(expected)


def find_parent_ts(token, channel_id, marker, attempts=4):
    """ts of the message just posted for this run, so the AI analysis can be threaded under it.
    Same approach as the sibling repos' Slack steps: look through the channel's recent history for a
    message from the last 5 minutes whose text carries the run marker (files.completeUploadExternal
    does not return the message ts). Needs the bot's history scope; returns None if unavailable."""
    for attempt in range(attempts):
        time.sleep(2 + attempt * 2)  # Slack indexes the new message a moment after the upload completes
        try:
            history = _slack_get("conversations.history", token, params={"channel": channel_id, "limit": 15})
            now = time.time()
            for msg in history.get("messages", []):
                if now - float(msg.get("ts", 0)) < 300 and marker in (msg.get("text", "") or ""):
                    return msg["ts"]
        except Exception as exc:  # noqa: BLE001
            print(f"Could not read channel history for the AI analysis thread: {exc}")
            return None
    return None


def _slack_get(method, token, **kwargs):
    resp = requests.get(f"{SLACK_API}/{method}", headers={"Authorization": f"Bearer {token}"}, **kwargs)
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Slack API {method} failed: {data.get('error')}")
    return data


def post_ai_analysis(token, channel_id, thread_ts=None):
    """After the run's card is posted: reply in its thread with reports/ai_failure_report.md, if the
    AI failure analyst produced one. thread_ts is the card's ts when known (it was the start
    message); otherwise the card is looked up. Best effort - never raises."""
    try:
        import ai_failure_analyst
        if not ai_failure_analyst.REPORT_PATH.exists():
            return
        run_number = os.environ.get("GITHUB_RUN_NUMBER", "")
        marker = f"Run #{run_number}" if run_number else "Test Summary"
        thread_ts = thread_ts or find_parent_ts(token, channel_id, marker)
        ai_failure_analyst.post_to_slack(token, channel_id, thread_ts=thread_ts, run_label=marker)
    except Exception as exc:  # noqa: BLE001
        print(f"AI analysis Slack post skipped: {type(exc).__name__}: {exc}")


def _header_lines(icon, suffix=""):
    """The lines every state of a run's message opens with: title, dev-build banner, who ran it.
    Keep "Run #N" in the title: post_ai_analysis() can find the message by that marker."""
    workflow = os.environ.get("GITHUB_WORKFLOW", "Maestro BrowserStack QA")
    event = os.environ.get("GITHUB_EVENT_NAME", "manual")
    event_label = _EVENT_LABELS.get(event, event.replace("_", " ").capitalize() + " trigger")
    trigger_icon = _EVENT_ICONS.get(event, ":zap:")
    run_number = os.environ.get("GITHUB_RUN_NUMBER", "?")
    tag = (os.environ.get("RUN_TAG") or "ALL").upper()
    ref = os.environ.get("GITHUB_REF_NAME", "?")
    actor = os.environ.get("GITHUB_ACTOR", "?")
    return [
        f"{icon} :bar_chart: *[{tag}] {workflow} — Run #{run_number}*{suffix}",
        # The Sunday run (and any manual "Dev build (master)" run) tests commcare-android's
        # master, not a release: say so up front so its failures aren't read as release
        # regressions in the main channel (Akanksha, PR #18 review).
        *([":construction: *DEV BUILD of commcare-android master* (upcoming version, not a release)"]
          if os.environ.get("APK_SOURCE_EFFECTIVE") == "Dev build (master)" else []),
        f"{trigger_icon} {event_label} · :bust_in_silhouette: *{actor}* · :seedling: *{ref}*",
    ]


def build_status_message(icon, status, run_url, start_epoch=None):
    """A run's message while it has no results: in progress, cancelled, or none produced."""
    lines = [*_header_lines(icon), status]
    if start_epoch:
        # Slack shows <!date^EPOCH^{format}|fallback> in each reader's own timezone.
        lines.append(f":clock3: Started: <!date^{start_epoch}^{{date_short_pretty}} at {{time}}|started>")
    if run_url:
        lines.append(f"<{run_url}|:link: View run>")
    return "\n".join(lines)


def post_start(token, channel_id):
    """Post the "In progress" message and give its ts to the workflow (GITHUB_OUTPUT)."""
    text = build_status_message(":hourglass_flowing_sand:", ":construction: Status: *In progress*", _gh_run_url(),
                                os.environ.get("START_EPOCH") or int(time.time()))
    ts = _slack_post("chat.postMessage", token, data={
        "channel": channel_id, "text": text, "unfurl_links": "false", "unfurl_media": "false"})["ts"]
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            out.write(f"ts={ts}\n")
    print(f"Posted the start message (ts={ts}).")


def update_message(token, channel_id, ts, text, image_id=None, image_alt=""):
    """Replace a message's text, showing an already-uploaded image under it if given."""
    payload = {"channel": channel_id, "ts": ts, "text": text}
    if image_id:
        payload["blocks"] = json.dumps([
            {"type": "section", "text": {"type": "mrkdwn", "text": text}},
            {"type": "image", "slack_file": {"id": image_id}, "alt_text": image_alt},
        ])
    _slack_post("chat.update", token, data=payload)


def build_result_reply(counts, failed_results, report_artifact_url, missing=(), expected=0):
    """The short result posted in the run's thread: editing the start message notifies nobody."""
    if missing:
        icon, result = ":warning:", f"INCOMPLETE ({expected - len(missing)} of {expected} test groups reported)"
    elif counts["failed"]:
        icon, result = ":x:", "FAILED"
    else:
        icon, result = ":white_check_mark:", "PASSED"
    lines = [f"{icon} Result: *{result}* - {counts['passed']} passed, {counts['failed']} failed, "
             f"{counts['skipped']} skipped, {counts['rerun']} rerun"]
    if failed_results:
        lines.append(":red_circle: Failed tests: see failed-tests.txt")
    if report_artifact_url:
        lines.append(f"<{report_artifact_url}|:page_facing_up: Download HTML report>")
    return "\n".join(lines)


def post_reply(token, channel_id, ts, text):
    _slack_post("chat.postMessage", token, data={
        "channel": channel_id, "thread_ts": ts, "text": text, "unfurl_links": "false", "unfurl_media": "false"})


def finish_start_message(token, channel_id, ts, message, chart_path, thread_files, reply):
    """Turn the start message into the result card: chart in the message, and one reply in its
    thread with the short result and thread_files.
    Returns False if the message couldn't be updated at all (e.g. someone deleted it), so the
    caller posts a new one. Once it is updated nothing here raises: the result is already out."""
    updated = False
    try:
        image_id = upload_files(token, None, [chart_path])[0]["id"]
        # Slack rejects a block whose image it hasn't finished processing: retry briefly.
        for _ in range(5):
            try:
                update_message(token, channel_id, ts, message, image_id, "Pass rate chart for this run")
                updated = True
                break
            except Exception as exc:  # noqa: BLE001
                print(f"Chart not accepted in the message yet: {exc}")
                time.sleep(3)
    except Exception as exc:  # noqa: BLE001
        print(f"Could not upload the chart for the message: {exc}")
    if not updated:
        try:
            update_message(token, channel_id, ts, message)
        except Exception as exc:  # noqa: BLE001
            print(f"Could not update the start message, posting a new one: {exc}")
            return False
        thread_files = [*thread_files, chart_path]
    if thread_files:
        try:
            upload_files(token, channel_id, thread_files, initial_comment=reply, thread_ts=ts)
            return True
        except Exception as exc:  # noqa: BLE001
            print(f"::warning::Could not add {', '.join(p.name for p in thread_files)} to the thread: {exc}")
    try:
        post_reply(token, channel_id, ts, reply)
    except Exception as exc:  # noqa: BLE001
        print(f"::warning::Could not post the result reply in the thread: {exc}")
    return True


def close_start_message(token, channel_id, ts, icon, status):
    """A run that ends without results must not stay "In progress". No-op without a start message."""
    if ts:
        update_message(token, channel_id, ts, build_status_message(icon, status, _gh_run_url()))
        post_reply(token, channel_id, ts, status)


def build_message(counts, failed_results, report_artifact_url, run_url, missing=(), expected=0,
                  failed_list_where="see attached failed-tests.txt"):
    status_icon = ":white_check_mark:" if counts["failed"] == 0 else ":x:"
    if missing:
        status_icon = ":warning:"  # never a green check on a run that is missing groups

    version_path = REPORTS_DIR / "apk_version.txt"
    apk_version = version_path.read_text(encoding="utf-8").strip() if version_path.exists() else None
    android_version = os.environ.get("ANDROID_VERSION")
    run_duration = os.environ.get("RUN_DURATION")
    # Short, emoji-led header in the style of the Connect suite's card (user request,
    # 30 Nov 2026). Same facts as the earlier one-sentence header ("... Run #N Test
    # Summary Charts triggered by X event" / "Triggered by A · on branch B · for apk
    # ver C · on android ver D · with total runtime E" / "Pass rate ... Rerun: N"),
    # one short line per group.
    build_line = []
    if apk_version:
        build_line.append(f":package: APK *{apk_version}*")
    if android_version:
        build_line.append(f":iphone: Android *{android_version}*")
    if run_duration:
        build_line.append(f":stopwatch: *{run_duration}*")

    lines = [
        *_header_lines(status_icon, " (test summary chart)"),
        *([" · ".join(build_line)] if build_line else []),
        *([f":warning: *INCOMPLETE RUN* - only {expected - len(missing)} of {expected} test groups "
           f"reported results (missing: {', '.join(missing)}). The numbers below cover only the groups "
           f"that reported - do not read them as the whole suite."] if missing else []),
        "",
        f":dart: *Pass rate {counts['pass_rate']:.1f}%*  ·  :1234: Total *{counts['total']}*",
        # Skipped uses the Connect card's orange ⏭ (as a shortcode, like the others); Rerun uses
        # 🔃 because Slack draws 🔁 as the same orange box.
        (f":white_check_mark: Passed *{counts['passed']}*  |  :x: Failed *{counts['failed']}*  |  "
         f":black_right_pointing_double_triangle_with_vertical_bar: Skipped *{counts['skipped']}*  |  :arrows_clockwise: Rerun *{counts['rerun']}*"),
        # *Passed* counts first-attempt passes only and *Rerun* tests that passed on the retry;
        # the rate counts both, over a Total that includes skipped tests
        # (report_generator.py: pass_rate). Say so, since Passed alone won't add up to it.
        "_(Pass rate = (Passed + Rerun) ÷ Total; Skipped counts as not passed)_",
    ]

    if failed_results:
        # UPDATE, confirmed live (2026-08-08, real Slack failure, run #43,
        # 100 failures): this used to embed the whole table inline here as
        # a ``` fenced block. See render_failed_tests_txt()'s own header for
        # the full story - a long table pushed this message past Slack's
        # length threshold, causing a silent auto-split into two posts (one
        # extra chart image, one broken/unstyled table). The table itself
        # now lives in its own uploaded .txt file (a real bordered/grey
        # snippet preview, closer to what a fenced block was going for
        # anyway) - this line is just a short pointer to it.
        lines.append("")
        lines.append(f":red_circle: *Failed Tests* ({len(failed_results)}) - {failed_list_where}")

    links = []
    if report_artifact_url:
        links.append(f"<{report_artifact_url}|:page_facing_up: Download HTML report>")
    if run_url:
        links.append(f"<{run_url}|:link: View run artifact>")
    if links:
        lines.append("")
        lines.append("  ·  ".join(links))

    return "\n".join(lines)


def main():
    load_dotenv(REPO_ROOT / ".env")
    token = os.environ["SLACK_BOT_TOKEN"]
    channel_id = os.environ["SLACK_CHANNEL_ID"]
    if "--start" in sys.argv[1:]:
        post_start(token, channel_id)
        return
    start_ts = os.environ.get("SLACK_START_TS", "")

    if os.environ.get("MATRIX_RESULT") == "cancelled":
        # The test groups were stopped (e.g. the run was cancelled to free BrowserStack slots).
        # Whatever little was merged (often just the HQ-only update-content-check) is not a result,
        # and a new "cancelled" card is just noise - only close the start message, if there is one.
        print("Run was cancelled/aborted - not posting a result to Slack.")
        close_start_message(token, channel_id, start_ts, ":no_entry_sign:", ":no_entry_sign: Status: *Cancelled*")
        return

    results_path = REPORTS_DIR / "latest_results.json"
    # UPDATE, confirmed live (2026-08-08, run 31256655977, force-cancelled
    # mid-run): merge_reports.py raises (rather than writing this file) when
    # every matrix job's own artifact was cancelled before uploading any
    # results - if that happens, history.json is untouched THIS run, and
    # history[-1] below would silently be a STALE entry from whatever
    # earlier run last completed successfully, posted as if it were this
    # run's real result. Bail out honestly instead of doing that.
    if not results_path.exists():
        print(f"{results_path} doesn't exist - this run produced no results (likely "
              f"cancelled or crashed before merge_reports.py could run) - skipping "
              f"notification rather than posting stale history data.")
        close_start_message(token, channel_id, start_ts, ":warning:",
                            ":warning: Status: *No results* - the run ended without producing any, check it on GitHub")
        return

    history = report_generator.load_history()
    if not history:
        print("reports/history.json is empty - nothing to notify about.")
        close_start_message(token, channel_id, start_ts, ":warning:",
                            ":warning: Status: *No results* - the run ended without producing any, check it on GitHub")
        return
    counts = history[-1]

    results = json.loads(results_path.read_text(encoding="utf-8"))
    failed_results = [r for r in results if r["status"] == "failed"]

    report_artifact_url = os.environ.get("REPORT_ARTIFACT_URL", "")
    if not report_artifact_url:
        print("REPORT_ARTIFACT_URL not set - the message will have no 'Download HTML report' "
              "link (set it from the actions/upload-artifact step's `artifact-url` output).")

    missing, expected = missing_groups()
    if missing:
        print(f"INCOMPLETE: {len(missing)} of {expected} groups produced no results: {', '.join(missing)}")
    message_args = (counts, failed_results, report_artifact_url, _gh_run_url(), missing, expected)

    with tempfile.TemporaryDirectory() as tmp:
        chart_path = pathlib.Path(tmp) / "slack-chart.png"
        report_generator.render_chart_png(counts, history, chart_path)
        # UPDATE, per explicit request: Slack always renders a message's
        # own text FIRST, then every attached file below it in upload
        # order - there's no way to interleave text between attachments.
        # failed-tests.txt used to be uploaded SECOND (after the chart), so
        # its card rendered at the very bottom, well past the chart image,
        # far from the "see attached failed-tests.txt" pointer right next
        # to the Failed Tests count. Uploading it FIRST puts its card
        # immediately after the message text instead - as close to that
        # pointer as Slack's fixed text-then-attachments layout allows.
        files_to_upload = []
        if failed_results:
            failed_txt_path = pathlib.Path(tmp) / "failed-tests.txt"
            render_failed_tests_txt(failed_results, failed_txt_path)
            files_to_upload.append(failed_txt_path)
        if start_ts and not finish_start_message(
                token, channel_id, start_ts,
                build_message(*message_args, failed_list_where="see failed-tests.txt in the thread"),
                chart_path, files_to_upload,
                build_result_reply(counts, failed_results, report_artifact_url, missing, expected)):
            start_ts = ""
        files_to_upload.append(chart_path)
        # Both files finalized in ONE files.completeUploadExternal call (see
        # upload_files()'s own header) - this is what keeps it to a single
        # Slack message instead of one per file.
        if not start_ts:
            upload_files(token, channel_id, files_to_upload, initial_comment=build_message(*message_args))

    post_ai_analysis(token, channel_id, thread_ts=start_ts or None)

    print("Posted Slack notification.")


if __name__ == "__main__":
    main()
