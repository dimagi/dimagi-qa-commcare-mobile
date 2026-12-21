# Renewing The HQ_SESSION_COOKIE Secret

The `HQ_SESSION_COOKIE` secret lasts about 14 days. The CommCare mobile suite uses it to look up dev APK versions as an HQ superuser. When it expires, the 2 APK update-prompt tests fail on dev-build runs; the rest of the suite falls back to the HQ password and logs a `::warning::`.

Any HQ superuser's cookie works (for example Nitin's). Changes the tests make in HQ through it show that person's name.

## Steps (Chrome)

1. Open a new Chrome window (a separate profile or Incognito works best) and sign in to [CommCare HQ](https://www.commcarehq.org) with a superuser account.
2. Open the qateam project dashboard once, to check the login works.
3. Open DevTools (F12), go to Application, expand Storage > Cookies and click `https://www.commcarehq.org`.
4. Double-click the Value cell of the `sessionid` row, select all and copy. Copy the value only, not the name.
5. Update the secret: [Settings > Secrets and variables > Actions](https://github.com/dimagi/dimagi-qa-commcare-mobile/settings/secrets/actions), pencil next to `HQ_SESSION_COOKIE`, paste, Update secret. Or from a terminal (prompts for the value): `gh secret set HQ_SESSION_COOKIE --repo dimagi/dimagi-qa-commcare-mobile`
6. Close that window without logging out. Logging out ends the session straight away.

In Firefox the cookie is under DevTools > Storage > Cookies.

## Check

Run the "HQ Session Cookie Check" workflow by hand (Actions tab). It should report that HQ accepts the cookie and that the secret is 0 days old.

## Automatic Reminder

The "HQ Session Cookie Check" workflow runs every day. It posts to Slack when the secret is 10 or more days old (urgent at 13) or when HQ no longer accepts the cookie. It only alerts; renewing stays a manual step.
