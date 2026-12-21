"""
Early warning for the HQ_SESSION_COOKIE secret, which expires about 14 days after
someone last set it (it is a real HQ `sessionid`, so it cannot be refreshed by a job).

Two independent checks, one Slack message when either needs attention:

1. Age: how long ago the secret was last updated, read from GitHub's secret
   metadata (never the value). Needs SECRET_AGE_TOKEN, a fine-grained token with
   repository permission "Secrets: read" (GITHUB_TOKEN cannot read secret
   metadata). Without it this check is skipped and says so.
2. Live probe: does HQ still accept the cookie? Catches a cookie that died early
   (for example someone logged that session out). Needs HQ_SESSION_COOKIE.

Alerts only; it never changes a secret and never logs a secret value.

Env: GITHUB_REPOSITORY, SECRET_AGE_TOKEN (optional), HQ_SESSION_COOKIE,
HQ_BASE_URL (default https://www.commcarehq.org), HQ_DOMAIN (default qateam),
WARN_AFTER_DAYS (10), URGENT_AFTER_DAYS (13), SLACK_BOT_TOKEN + SLACK_CHANNEL_ID
(optional: print only when unset), DRY_RUN=1 to print instead of posting.

Exit code is 0 even when an alert is raised (the alert is the Slack message), 1 only
when the check itself could not run.
"""
import datetime as dt
import json
import os
import sys

import requests

SECRET_NAME = "HQ_SESSION_COOKIE"
RENEW_DOC = "https://github.com/dimagi/dimagi-qa-commcare-mobile/blob/main/docs/hq_session_cookie_renewal.md"


def age_days(updated_at, now=None):
    """Whole days since an ISO-8601 timestamp such as 2026-12-08T11:00:18Z."""
    now = now or dt.datetime.now(dt.timezone.utc)
    updated = dt.datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
    return (now - updated).days


def age_status(days, warn_after=10, urgent_after=13):
    """'ok', 'warn' or 'urgent' for a cookie that is `days` old."""
    if days >= urgent_after:
        return "urgent"
    if days >= warn_after:
        return "warn"
    return "ok"


def probe_looks_valid(status_code, location):
    """True when HQ served the page; False when it bounced to the login page."""
    if status_code in (301, 302, 303, 307, 308):
        return "login" not in (location or "").lower()
    return status_code == 200


def fetch_secret_age(repo, token):
    resp = requests.get(
        f"https://api.github.com/repos/{repo}/actions/secrets/{SECRET_NAME}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        timeout=30,
    )
    resp.raise_for_status()
    return age_days(resp.json()["updated_at"])


def probe_cookie(base_url, domain, cookie):
    resp = requests.get(
        f"{base_url}/a/{domain}/apps/",
        cookies={"sessionid": cookie},
        allow_redirects=False,
        timeout=30,
    )
    return probe_looks_valid(resp.status_code, resp.headers.get("Location"))


def build_message(days, status, probe_ok):
    """Slack text, or None when there is nothing to say."""
    lines = []
    if probe_ok is False:
        lines.append(
            f":rotating_light: *{SECRET_NAME} is no longer accepted by HQ.* The 2 APK update-prompt "
            "tests will fail on dev-build runs until it is renewed."
        )
    if status == "urgent":
        lines.append(f":rotating_light: *{SECRET_NAME} is {days} days old* - it expires at about 14 days. Renew it today.")
    elif status == "warn":
        lines.append(f":warning: *{SECRET_NAME} is {days} days old* - it expires at about 14 days. Renew it in the next few days.")
    if not lines:
        return None
    lines.append(f"How to renew (about 2 minutes, any HQ superuser): {RENEW_DOC}")
    return "\n".join(lines)


def post_slack(text, token, channel):
    resp = requests.post(
        "https://slack.com/api/chat.postMessage",
        headers={"Authorization": f"Bearer {token}"},
        json={"channel": channel, "text": text},
        timeout=30,
    )
    resp.raise_for_status()
    body = resp.json()
    if not body.get("ok"):
        raise RuntimeError(f"Slack refused the message: {body.get('error')}")


def main():
    env = os.environ
    days, status = None, "ok"
    token = env.get("SECRET_AGE_TOKEN")
    if token:
        days = fetch_secret_age(env["GITHUB_REPOSITORY"], token)
        status = age_status(days, int(env.get("WARN_AFTER_DAYS", 10)), int(env.get("URGENT_AFTER_DAYS", 13)))
        print(f"{SECRET_NAME} is {days} days old -> {status}")
    else:
        print("::warning::SECRET_AGE_TOKEN not set - skipping the age check (the live probe still runs).")

    probe_ok = None
    cookie = env.get(SECRET_NAME)
    if cookie:
        probe_ok = probe_cookie(env.get("HQ_BASE_URL", "https://www.commcarehq.org"), env.get("HQ_DOMAIN", "qateam"), cookie)
        print(f"HQ accepts the cookie: {probe_ok}")
    else:
        print(f"::warning::{SECRET_NAME} not available to this job - skipping the live probe.")

    message = build_message(days, status, probe_ok)
    if message is None:
        print("Nothing to report.")
        return 0
    print(message)
    slack_token, channel = env.get("SLACK_BOT_TOKEN"), env.get("SLACK_CHANNEL_ID")
    if env.get("DRY_RUN") == "1" or not (slack_token and channel):
        print("(not posted: DRY_RUN or Slack not configured)")
        return 0
    post_slack(message, slack_token, channel)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 - surface any failure as a red check
        print(f"::error::cookie check could not run: {exc}")
        sys.exit(1)
