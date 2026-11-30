"""
CommCareHQ session client for the pre-steps that Maestro flows can't do on-device:
marking a build Released/In Test, creating a new build, setting custom properties,
and configuring the "Manage Update Settings" prompt behavior.

PROVENANCE - every endpoint below was read directly out of the dimagi/commcare-hq
source (not guessed), specifically:
    corehq/apps/app_manager/views/releases.py  -> release_build(), save_copy(), paginate_releases()
    corehq/apps/app_manager/views/settings.py  -> edit_commcare_profile(), PromptSettingsUpdateView
    corehq/apps/app_manager/views/download.py  -> DownloadCCZ (extends DownloadMultimediaZip)
    corehq/apps/app_manager/urls.py            -> url names/paths for all of the above
    corehq/apps/app_manager/forms.py + const.py -> PromptUpdateSettingsForm field choices
    corehq/apps/app_manager/models/applications.py -> SavedAppBuild.releases_list_json()
        (confirms each release's own build id comes back as plain `id`, the same value
        used as `saved_app_id` elsewhere in this file)
The local commcare-mobile/commcare-hq checkout had no working tree (git status showed
everything staged as deleted) when this was written, so these were fetched directly
from https://github.com/dimagi/commcare-hq/blob/master/... instead - re-verify if HQ's
release-listing/download views ever change shape.
All of these require a logged-in Django session with edit-apps permission on the
domain (there is no token-based REST API for release management) - the same kind of
account used to browse CommCareHQ in a normal desktop browser.

CAVEAT ON LOGIN - HQLoginView is a django-two-factor-auth wizard (multi-step form,
not a plain username/password POST). `login()` below handles this generically by
echoing back whatever hidden fields the login page actually renders (so it doesn't
need to hardcode the wizard's step-prefix). Confirmed working live against the
qateam domain with HQ_WEB_USER_EMAIL/HQ_WEB_USER_PASSWORD (2026-08-06, no 2FA
prompt encountered for that account) - if SSO is enforced or the wizard shape
differs for a different account, use the HQ_SESSION_COOKIE escape hatch instead
(see login() docstring).
"""
import datetime
import html
import json
import os
import re
import time
import requests

DEFAULT_BASE_URL = os.environ.get("HQ_BASE_URL", "https://www.commcarehq.org")
LATEST_APK_VALUE = "latest"  # corehq/apps/app_manager/const.py
LATEST_APP_VALUE = 0  # corehq/apps/app_manager/const.py
# Sentinel for set_prompt_update_settings()'s apk_version param - resolved via
# find_dev_apk_version() at call time instead of a literal version string, so
# callers never hardcode a specific pre-release build (e.g. "2.65.0/latest")
# that goes stale the moment a newer dev/alpha build ships. See
# find_dev_apk_version()'s own docstring for the full citation.
DEV_APK_VALUE = "AUTO_DEV_BUILD"

_HIDDEN_INPUT_RE = re.compile(
    r'<input[^>]*type=["\']hidden["\'][^>]*name=["\']([^"\']+)["\'][^>]*value=["\']([^"\']*)["\']',
    re.IGNORECASE,
)


# Nightly run 37398101404 (2026-10-06, schedule on main) lost group-a and
# group-b entirely - 0 of their ~110 flows ran - because install-code
# resolution crashed on the very first HQ errors it met, before any Maestro
# test started: group-b got "409 Conflict" from releases/release/<build>/
# (mark_build_status) and group-a got "500 Internal Server Error" from
# odk/<build>/short_odk_media_url/ (get_app_install_code). The three groups
# resolve the same shared apps at the same second, so the 409 is most likely
# two groups releasing the same build at once, and the 500 a transient HQ /
# short-URL-service error. Neither call had any retry. The unaffected group-c
# finished green, so the report showed 82 instead of 154 results.
HQ_RETRY_ATTEMPTS = 4
HQ_RETRY_BASE_SECONDS = 5
_TRANSIENT_HQ_STATUSES = (500, 502, 503, 504)


class HQClient:
    def __init__(self, base_url=None, domain=None):
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.domain = domain or os.environ.get("HQ_DOMAIN", "qateam")
        self.session = requests.Session()
        self.session.headers["Referer"] = self.base_url

    # ------------------------------------------------------------------ auth
    def login(self, username=None, password=None):
        """
        Log in with either a pre-captured session cookie (recommended, since the
        two-factor login wizard is fragile to script blind) or username/password.

        Cookie escape hatch: set HQ_SESSION_COOKIE to the value of the `sessionid`
        cookie from a real logged-in browser session (DevTools > Application >
        Cookies on commcarehq.org). This skips the form-login dance entirely.

        The cookie is checked first and, once expired (14 days after it was
        captured), the password login runs instead, so a stale cookie no
        longer fails the whole run (30 Nov 2026: every CommCare group failed on
        an expired cookie). The fallback account is HQ_WEB_USER_EMAIL /
        HQ_WEB_USER_PASSWORD: HQ_API_USERNAME is a Google sign-in account and
        HQ_API_PASSWORD is an API key, which only HQ's REST API accepts, not
        the app-manager pages this client uses. The web user is not a
        superuser, so find_dev_apk_version() needs a live cookie.
        """
        cookie = os.environ.get("HQ_SESSION_COOKIE")
        if cookie and self._try_cookie(cookie):
            return self

        # No HQ_API_USERNAME/PASSWORD fallback: that pair can never log in to these pages
        # (Google sign-in account + API key), so it would only replace the clear error
        # below with a misleading "login did not redirect" one.
        username = username or os.environ.get("HQ_WEB_USER_EMAIL")
        password = password or os.environ.get("HQ_WEB_USER_PASSWORD")
        if not username or not password:
            raise RuntimeError(
                "No live HQ_SESSION_COOKIE and no HQ_WEB_USER_EMAIL/HQ_WEB_USER_PASSWORD set."
            )
        return self._password_login(username, password)

    def _try_cookie(self, cookie):
        """Use the captured session cookie if HQ still accepts it."""
        self.session.cookies.set("sessionid", cookie, domain=_domain_of(self.base_url))
        # UPDATE (2026-08-24), confirmed live: the username/password path
        # below primes a real csrftoken cookie as a side effect of its
        # own GET to /accounts/login/ before ever POSTing anything, but
        # this cookie escape hatch skipped straight to returning with
        # only `sessionid` set - the first POST any caller made right
        # after (e.g. set_prompt_update_settings) got a spurious 403
        # (missing/stale CSRF cookie), not a real permission error. A
        # throwaway GET here closes that gap the same way the normal
        # path already does.
        self.session.get(self.base_url)
        # Only a 200 on the domain dashboard counts as a live session. A redirect (to the
        # login page, or to an SSO / two-factor page), a 403 or a 5xx all fall back to the
        # password login, with the status logged so an HQ outage is not mistaken for expiry.
        check = self.session.get(f"{self.base_url}/a/{self.domain}/dashboard/", allow_redirects=False)
        if check.status_code == 200:
            return True
        where = check.headers.get("Location", "")
        reason = (f"HQ answered {check.status_code}" + (f" -> {where}" if where else "")
                  + " for the dashboard with HQ_SESSION_COOKIE")
        print(f"{reason}; logging in with HQ_WEB_USER_EMAIL instead.")
        # A GitHub Actions annotation, so a quietly green run still shows that the cookie needs
        # renewing: the web user is not a superuser, so prompted-update scenarios lose their
        # find_dev_apk_version() dev-build lookup until it is.
        print(f"::warning title=HQ_SESSION_COOKIE not accepted::{reason}. Renew the HQ_SESSION_COOKIE "
              "secret (sessionid of the superuser account on commcarehq.org): until then dev-build "
              "lookups for the prompted-update scenarios fail.")
        self.session.cookies.clear()
        return False

    def _password_login(self, username, password):
        login_url = f"{self.base_url}/accounts/login/"
        page = self.session.get(login_url)
        page.raise_for_status()

        fields = dict(_HIDDEN_INPUT_RE.findall(page.text))
        fields["auth-username"] = username
        fields["auth-password"] = password

        resp = self.session.post(login_url, data=fields, headers=self._csrf_headers(), allow_redirects=True)
        resp.raise_for_status()
        if "login" in resp.url and "auth-password" in resp.text:
            raise RuntimeError(
                "HQ login did not redirect away from the login page - credentials, "
                "SSO enforcement, or the two-factor wizard's field names likely need "
                "adjustment."
            )
        return self

    def _csrf_headers(self):
        token = self.session.cookies.get("csrftoken")
        return {"X-CSRFToken": token} if token else {}

    # ------------------------------------------------------------- app actions
    def _apps_url(self, path):
        return f"{self.base_url}/a/{self.domain}/apps/{path}"

    def _reports_url(self, path):
        return f"{self.base_url}/a/{self.domain}/reports/{path}"

    def _settings_url(self, path):
        return f"{self.base_url}/a/{self.domain}/settings/{path}"

    def mark_build_status(self, app_id, saved_app_id, is_released):
        """
        Release or un-release ("In Test") a specific saved build.
        POST /a/<domain>/apps/view/<app_id>/releases/release/<saved_app_id>/
        Source: corehq/apps/app_manager/views/releases.py:release_build()
        """
        url = self._apps_url(f"view/{app_id}/releases/release/{saved_app_id}/")
        for attempt in range(1, HQ_RETRY_ATTEMPTS + 1):
            try:
                resp = self.session.post(
                    url,
                    data={"is_released": "true" if is_released else "false", "ajax": "true"},
                    headers=self._csrf_headers(),
                )
            except (requests.ConnectionError, requests.Timeout) as exc:
                if attempt == HQ_RETRY_ATTEMPTS:
                    raise
                self._backoff("mark_build_status", attempt, type(exc).__name__)
                continue
            if resp.status_code == 409 or resp.status_code in _TRANSIENT_HQ_STATUSES:
                # 409: a concurrent request (another CI group releasing the
                # same shared build) beat this one. If the build is already in
                # the wanted state the goal is met; otherwise retry.
                if resp.status_code == 409 and self._build_has_released_state(
                        app_id, saved_app_id, is_released):
                    return {"already_in_requested_state": True}
                if attempt == HQ_RETRY_ATTEMPTS:
                    resp.raise_for_status()
                self._backoff("mark_build_status", attempt, f"HTTP {resp.status_code}")
                continue
            resp.raise_for_status()
            data = resp.json()
            if data.get("error"):
                raise RuntimeError(f"mark_build_status failed: {data['error']}")
            return data

    def _backoff(self, what, attempt, reason):
        wait = HQ_RETRY_BASE_SECONDS * attempt
        print(f"[hq_client] {what} attempt {attempt}/{HQ_RETRY_ATTEMPTS} failed ({reason}); "
              f"retrying in {wait}s")
        time.sleep(wait)

    def _build_has_released_state(self, app_id, saved_app_id, is_released):
        try:
            builds = self.list_releases(app_id, only_show_released=False, limit=50)
        except Exception:
            return False
        return any(b.get("id") == saved_app_id and bool(b.get("is_released")) == bool(is_released)
                   for b in builds)

    def create_new_build(self, app_id, comment=""):
        """
        Create a new build ("Make New Version") of the app.
        POST /a/<domain>/apps/save/<app_id>/
        Source: corehq/apps/app_manager/views/releases.py:save_copy()
        Returns the response JSON, which includes the new saved_app under "saved_app".
        """
        url = self._apps_url(f"save/{app_id}/")
        resp = self.session.post(url, data={"comment": comment}, headers=self._csrf_headers())
        resp.raise_for_status()
        data = resp.json()
        if data.get("error_html"):
            raise RuntimeError(f"create_new_build failed: {data['error_html']}")
        return data

    def get_module_search_config(self, app_id, module_unique_id):
        """
        Read-only: a module's current Case Search config (search_config),
        in the STORED shape - the same shape GET /a/<domain>/apps/source/
        <app_id>/ already returns (get_custom_properties's own endpoint,
        reused here). Raises ValueError if the module isn't found.

        Master Mobile Plan (2026) > Form Submissions > "Casesearch Checkbox
        1/2" (rows 55-56): added to safely read the CURRENT state of a
        module's search properties before mutating it - critical because
        this repo isn't the only editor of these apps (confirmed live,
        2026-09-16: a colleague's own manual App Builder edits landed
        real version-history entries on this exact app/module around the
        same time this was built), so a hardcoded snapshot from whenever
        this method was written would risk clobbering someone else's real,
        concurrent change on revert.
        """
        resp = self.session.get(self._apps_url(f"source/{app_id}/"))
        resp.raise_for_status()
        data = resp.json()
        for m in data.get("modules", []):
            if m.get("unique_id") == module_unique_id:
                return m.get("search_config") or {}
        raise ValueError(f"Module {module_unique_id!r} not found in app {app_id!r}")

    @staticmethod
    def _search_property_stored_to_input(prop, lang="en"):
        """
        Convert one CaseSearchProperty from its STORED shape (as returned by
        get_module_search_config/get_app source) into the INPUT shape
        set_module_search_properties()/edit_module_detail_screens expects -
        see that method's own citation for the full source reference on
        which 'appearance' value produces which stored shape.
        """
        ret = {
            "name": prop["name"],
            "label": (prop.get("label") or {}).get(lang, ""),
            "hint": (prop.get("hint") or {}).get(lang, ""),
        }
        input_ = prop.get("input_")
        itemset = prop.get("itemset") or {}
        appearance = prop.get("appearance")
        if input_ in ("checkbox", "select", "select1") and itemset.get("nodeset"):
            fixture = json.dumps({
                "instance_id": itemset.get("instance_id"),
                "nodeset": itemset.get("nodeset"),
                "label": itemset.get("label"),
                "value": itemset.get("value"),
                "sort": itemset.get("sort"),
            })
            if input_ == "checkbox":
                ret["appearance"] = "checkbox"
            else:
                ret["appearance"] = "fixture"
                ret["is_multiselect"] = (input_ == "select")
            ret["fixture"] = fixture
        elif appearance in ("barcode_scan", "address"):
            ret["appearance"] = appearance
        elif input_ in ("date", "daterange"):
            ret["appearance"] = input_
        if prop.get("default_value"):
            ret["default_value"] = prop["default_value"]
        if prop.get("hidden"):
            ret["hidden"] = prop["hidden"]
        if prop.get("exclude"):
            ret["exclude"] = prop["exclude"]
        return ret

    def set_module_search_properties(self, app_id, module_unique_id, properties, current_search_config=None):
        """
        Overwrite a module's Case Search properties list. REPLACES the
        whole list (properties not included are dropped), same
        replace-not-merge caveat as set_custom_properties - always read the
        module's current search_config first (get_module_search_config) and
        pass every property you want to KEEP, converted via
        _search_property_stored_to_input, plus whatever you're adding/
        changing.

        `properties` must already be in the INPUT shape (plain string
        label/hint, appearance-based fixture encoding) -
        _search_property_stored_to_input() converts a property from the
        STORED shape if you're round-tripping an existing one unchanged.

        `current_search_config` (the STORED dict from
        get_module_search_config) supplies the other top-level search
        config fields (auto_launch, default_search, default_properties,
        etc.) unchanged - omit to use this method's own safe defaults
        (matching a module with no non-default search settings).

        POST /a/<domain>/apps/edit_module_detail_screens/<app_id>/<module_unique_id>/
        Body is FORM-encoded (not raw JSON) with each top-level param a
        separate form field, and the 'search_properties' field itself a
        JSON-encoded STRING (confirmed live 2026-09-16 - a first attempt
        posting one raw JSON blob got "Unknown detail type 'None'", because
        the view reads params via dimagi.utils.web.json_request(request.POST),
        which json.loads() the STRING VALUE of each individual form field,
        not the request body as a whole).
        Source: corehq/apps/app_manager/views/modules.py:
        edit_module_detail_screens() -> _gather_and_update_search_properties()
        -> _update_search_properties() (docstring there gives the exact
        per-property shape mapping used above).
        """
        csc = current_search_config or {}
        search_properties = {
            "title_label": (csc.get("title_label") or {}).get("en", ""),
            "description": (csc.get("description") or {}).get("en", ""),
            "properties": properties,
            "auto_launch": csc.get("auto_launch", False),
            "default_search": csc.get("default_search", False),
            "search_button_display_condition": csc.get("search_button_display_condition", ""),
            "blacklisted_owner_ids_expression": csc.get("blacklisted_owner_ids_expression", ""),
            "default_properties": [
                {"property": p["property"], "defaultValue": p["defaultValue"]}
                for p in csc.get("default_properties", [])
            ],
            "custom_sort_properties": csc.get("custom_sort_properties", []),
            "data_registry": csc.get("data_registry", ""),
            "data_registry_workflow": csc.get("data_registry_workflow", ""),
            "additional_registry_cases": csc.get("additional_registry_cases", []),
            "custom_related_case_property": csc.get("custom_related_case_property", ""),
            "inline_search": csc.get("inline_search", False),
            "instance_name": csc.get("instance_name", ""),
            "include_all_related_cases": csc.get("include_all_related_cases", False),
            "search_on_clear": csc.get("search_on_clear", False),
        }
        url = self._apps_url(f"edit_module_detail_screens/{app_id}/{module_unique_id}/")
        fields = {"type": "case", "search_properties": json.dumps(search_properties)}
        resp = self.session.post(url, data=fields, headers=self._csrf_headers())
        resp.raise_for_status()
        data = resp.json()
        if data.get("error"):
            raise RuntimeError(f"set_module_search_properties failed: {data['error']}")
        return data

    def set_custom_properties(self, app_id, properties: dict):
        """
        Set the app's Advanced Settings > Custom Properties (e.g. the
        num-views-before-reducing-frequency / logenabled keys used by several
        Prompted Updates and Trigger Device Logs test cases).
        POST /a/<domain>/apps/edit_commcare_profile/<app_id>/
        Body is JSON (not form-encoded) - see edit_commcare_profile() source.
        Note: this REPLACES the full custom_properties dict, it doesn't merge.
        Source: corehq/apps/app_manager/views/settings.py:edit_commcare_profile()
        """
        url = self._apps_url(f"edit_commcare_profile/{app_id}/")
        headers = self._csrf_headers()
        headers["Content-Type"] = "application/json"
        resp = self.session.post(
            url, data=json.dumps({"custom_properties": properties}), headers=headers
        )
        resp.raise_for_status()
        return resp.json()

    def get_app_properties(self, app_id):
        """
        Read-only counterpart to set_app_properties() below - returns the
        app's DRAFT `profile.properties` dict (real, NAMED CommCare Profile
        Settings such as cc-maps-default-layer, cc-autosync-freq, etc. -
        NOT the free-form `profile.custom_properties` dict get_custom_
        properties() reads).

        Added for Master Mobile Plan (2026) > Form Submissions > "Geoservice
        1" (Default Map Tileset), per this row's own coverage_matrix.csv
        citation: `cc-maps-default-layer` lives under `profile.properties`,
        confirmed against corehq/apps/app_manager/static/app_manager/json/
        commcare-profile-settings.yml - the same GET /a/<domain>/apps/
        source/<app_id>/ endpoint get_custom_properties()/edit_module_attr()
        already read back from, just a different top-level key of the same
        response.
        """
        resp = self.session.get(self._apps_url(f"source/{app_id}/"))
        resp.raise_for_status()
        return resp.json().get("profile", {}).get("properties", {})

    def set_app_properties(self, app_id, properties: dict):
        """
        Set real, NAMED CommCare Profile Settings under Advanced Settings >
        "Android Settings" / "CommCare Settings" etc. (e.g.
        cc-maps-default-layer, the "Default Map Tileset" dropdown) - NOT
        the free-form custom_properties dict set_custom_properties() above
        writes.

        POST /a/<domain>/apps/edit_commcare_profile/<app_id>/ - the SAME
        endpoint set_custom_properties() posts to, just a different
        top-level JSON key: {"properties": {...}} instead of
        {"custom_properties": {...}}.

        `properties` itself IS a true per-key MERGE into
        app.profile['properties'] - confirmed live (2026-09-17) that a
        POST of {"properties": {"cc-maps-default-layer": "terrain"}} left
        every one of the app's other ~30 profile.properties keys
        (cc-autosync-freq, cc-show-saved, unsent-time-limit, etc.)
        byte-identical to before the call.

        DANGEROUS CONFIRMED BUG (2026-09-17), found live the hard way: the
        `custom_properties` side of edit_commcare_profile() is NOT
        similarly tolerant of omission - a POST that includes "properties"
        but leaves "custom_properties" out of the body entirely does NOT
        leave profile.custom_properties untouched. Real evidence: this
        exact class of call (against BASIC_TESTS_NS_COPY, made by an
        earlier version of this method that posted bare
        {"properties": {...}} with no "custom_properties" key at all) was
        immediately followed by a fresh GET /a/<domain>/apps/source/
        <app_id>/ showing profile.custom_properties had become `{}` -
        wiping cc-auto-form-save-on-pause, logenabled, and every other
        real custom property this app had, silently (a 200 response, no
        error). The endpoint evidently treats a missing "custom_properties"
        key as "set it to {}", not "leave it alone" - the opposite of what
        this method's own docstring assumed before this was caught (see
        set_custom_properties()'s own sibling caveat: it already documents
        that ITS OWN "custom_properties" key replaces-not-merges; this is
        the same replace behavior, just triggered by omission rather than
        an explicit empty dict).

        FIX: this method now defensively reads the app's CURRENT
        custom_properties (via get_custom_properties(), a plain GET, right
        before posting) and echoes them back unchanged in the same POST
        body, every single call - so "set_app_properties never touches
        custom_properties" is actually true in practice, not just assumed.
        Any caller that already knows it's about to change custom_properties
        too should call set_custom_properties() separately/afterward rather
        than fighting this echo-back.
        """
        current_custom_properties = self.get_custom_properties(app_id)
        url = self._apps_url(f"edit_commcare_profile/{app_id}/")
        headers = self._csrf_headers()
        headers["Content-Type"] = "application/json"
        resp = self.session.post(
            url,
            data=json.dumps({
                "properties": properties,
                "custom_properties": current_custom_properties,
            }),
            headers=headers,
        )
        resp.raise_for_status()
        return resp.json()

    def edit_module_attr(self, app_id, module_unique_id, attr, value):
        """
        Edit one (supported) attribute of a module and save the app's DRAFT
        content - i.e. Master Mobile Plan (2026) > Update > "Make a change"
        (save without building). Deliberately defaults callers to `attr="comment"`-
        style usage: `comment` is a plain, non-language-keyed, purely-internal
        annotation field (not rendered anywhere in the mobile app's own UI,
        unlike `name` which sets a real on-device menu label another Maestro
        flow might tap by text) - the safest possible "trivial content change"
        to make against a shared QA app.

        POST /a/<domain>/apps/edit_module_attr/<app_id>/<module_unique_id>/<attr>/
        Body: {<attr>: value} (form-encoded, plain X-CSRFToken header - same
        convention as every other POST in this file).
        Source: corehq/apps/app_manager/views/modules.py:edit_module_attr()
        - confirmed live 2026-09-01: `attr="comment"` maps straight to
        `module.comment = request.POST.get('comment')` then `app.save(resp)`,
        no language/lang-cookie involvement (unlike `attr="name"`, which is
        `module["name"][lang] = ...`). Also confirmed live that `app.save()`
        unconditionally bumps the app's own draft `version` counter even when
        the posted value is byte-identical to what's already saved - so this
        doesn't need a fresh/unique value each call to register as a real
        "pending change" for check_for_phone_triggered_build() below to react to.
        Returns the parsed JSON response (`{"update": {"app-version": N}, ...}`).
        """
        url = self._apps_url(f"edit_module_attr/{app_id}/{module_unique_id}/{attr}/")
        resp = self.session.post(url, data={attr: value}, headers=self._csrf_headers())
        resp.raise_for_status()
        return resp.json()

    def check_for_phone_triggered_build(self, app_id, username, include_media=False):
        """
        Master Mobile Plan (2026) > Update > "Check for new build" - the
        on-device step ("log back in / sync, HQ should auto-generate a new
        build") turns out to have NO real device dependency at all: the
        product mechanism it's testing is CommCareHQ's own
        `autogenerate_build()` (corehq/apps/app_manager/tasks.py), which
        fires synchronously whenever ANY client fetches the app's live/draft
        ODK profile (not a specific build's profile) with its version ahead
        of the latest saved build's version - confirmed live 2026-09-01 by
        reading corehq/apps/app_manager/views/download.py's
        download_odk_profile()/download_odk_media_profile() source directly:
        `if not request.app.copy_of: autogenerate_build(request.app, username)`.
        A real Android device hits this same URL as part of its own OTA
        update check - the "phone" in the test case's name is just whichever
        client happens to request this URL, and a plain authenticated GET
        satisfies that identically to a real device, no Maestro/Appium
        session needed.

        GET /a/<domain>/apps/download/<app_id>/profile.ccpr?username=<username>
        (or media_profile.ccpr if include_media=True)
        Source: corehq/apps/app_manager/download_urls.py (url names
        'download_odk_profile'/'download_odk_media_profile') +
        corehq/apps/app_manager/views/download.py + tasks.py:autogenerate_build()
        (comment text: "Auto-generated by a phone update. Will expire after
        next build if not marked released. Generated by {username}.").

        Confirmed live end-to-end 2026-09-01, repeatedly, against the real
        "Update Test Alternate" app (qateam/7e8e7e8857f7466495888a37952e7ad0):
        after an edit_module_attr() call bumps the app's draft version ahead
        of its newest saved build's version, this call reliably produces a
        brand new, unreleased build whose build_comment starts with exactly
        "Auto-generated by a phone update." - matching the sheet's own
        expected text and its "Do NOT star this build" note.

        CAVEAT, confirmed live: the build creation itself is asynchronous
        (autogenerate_build_task is queued via Celery's `.delay(...)`, not
        created inline in this request's response) - typically ready within
        a few seconds, but callers must poll list_releases() rather than
        assume it's already there the instant this call returns (see
        scripts/run_update_content_change_check.py's own poll loop).

        CAVEAT, also confirmed live: the `...Generated by {username}.` tail
        of the auto-build's comment did NOT reliably reflect the `username`
        passed here across repeated back-to-back calls during this method's
        own testing (it sometimes came back "Generated by user unknown
        user." even with a distinct username passed) - root cause not fully
        isolated (candidates: the serial_task Celery dedup key being keyed
        only on app_id+version, or edge/CDN caching on this frequently-hit
        mobile-OTA endpoint). Callers should assert only the comment's fixed
        "Auto-generated by a phone update" PREFIX and the build's newness/
        is_released=False, never the embedded username - which is exactly
        what run_update_content_change_check.py's own assertions do.

        Returns the raw profile.ccpr response text (XML) - callers that want
        to assert the new build actually appeared should re-call
        list_releases() and check the newest entry, same as this method's
        own live verification did.
        """
        path = "media_profile.ccpr" if include_media else "profile.ccpr"
        url = self._apps_url(f"download/{app_id}/{path}")
        resp = self.session.get(url, params={"username": username})
        resp.raise_for_status()
        return resp.text

    def get_custom_properties(self, app_id):
        """
        Read-only counterpart to set_custom_properties() - returns the app's
        DRAFT `profile.custom_properties` dict as HQ currently has it saved,
        without touching anything. Added for Master Mobile Plan (2026) >
        Support Menus > "Menu 2", whose own sheet pre-requisite ("verify the
        app does NOT have logenabled=on_demand set") was previously only
        ASSUMED true by the on-device flow (no on-device way to introspect an
        app-builder setting) - this lets a pre-step actively VERIFY it
        instead, without the risk of set_custom_properties's own
        REPLACE-not-merge behavior accidentally wiping the app's other
        existing custom properties just to check one value.

        GET /a/<domain>/apps/source/<app_id>/ (app_source() view, same
        endpoint edit_module_attr()'s own live verification already used to
        read back a module's `comment` field - see that method's docstring).
        Source: corehq/apps/app_manager/views/apps.py:app_source().
        """
        resp = self.session.get(self._apps_url(f"source/{app_id}/"))
        resp.raise_for_status()
        return resp.json().get("profile", {}).get("custom_properties", {})

    def create_mobile_worker(self, username, password):
        """
        Master Mobile Plan (2026) > Form Submissions > "Active/Inactive/
        Deactivated users login" (rows 60-62): these need a dedicated mobile
        worker this program can safely toggle active/inactive without
        touching CC_TEST_USERNAME/HQ_MOBILE_WORKER_USERNAME's own accounts
        (both load-bearing for many other flows). Idempotent: if `username`
        already exists (active or inactive), returns its existing user_id
        instead of erroring, so re-running this is safe.

        POST /a/<domain>/settings/users/commcare/ (MobileWorkerListView),
        dispatched via its jQuery-RMI `create_mobile_worker` action -
        requires the `Djng-Remote-Method` header (not a query param/body
        field) plus `X-Requested-With: XMLHttpRequest` (JSONResponseMixin's
        own is_ajax() gate), with a raw JSON body (not form-encoded) whose
        top-level `user` key holds the new account's fields.
        Source: corehq/apps/users/views/mobile/users.py:MobileWorkerListView.
        create_mobile_worker() (self.request.POST reassigned from the raw
        JSON body, then run through NewMobileWorkerForm - only `username`/
        `new_password` are required, everything else optional).
        """
        existing = self.find_commcare_user(username, active=True) or self.find_commcare_user(username, active=False)
        if existing:
            return existing["user_id"]

        url = self._settings_url("users/commcare/")
        resp = self.session.post(
            url,
            data=json.dumps({"user": {"username": username, "password": password}}),
            headers={
                **self._csrf_headers(),
                "Djng-Remote-Method": "create_mobile_worker",
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/json",
                "Referer": url,
            },
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("error"):
            raise RuntimeError(f"create_mobile_worker({username!r}) failed: {data['error']}")
        return data["user_id"]

    def find_commcare_user(self, username, active=True):
        """
        Look up a mobile worker's user_id/is_active by username. Only
        searches active-only or inactive-only per call (HQ's own
        paginate_mobile_workers endpoint has no "search both" mode) - a
        caller unsure of current state should try both, as create_mobile_worker()
        above does.

        GET /a/<domain>/settings/users/commcare/json/?query=&showDeactivatedUsers=
        Source: corehq/apps/users/views/mobile/users.py:paginate_mobile_workers()
        (query_string_query against base_username, so bare `username` -
        without the @domain.commcarehq.org suffix - matches).
        """
        resp = self.session.get(self._settings_url("users/commcare/json/"), params={
            "query": username,
            "limit": 10,
            "page": 1,
            "showDeactivatedUsers": "false" if active else "true",
        })
        resp.raise_for_status()
        for user in resp.json().get("users", []):
            if user.get("username") == username:
                return user
        return None

    def set_commcare_user_active(self, user_id, is_active):
        """
        Activate/deactivate a mobile worker by user_id (from
        create_mobile_worker()/find_commcare_user() above).

        POST /a/<domain>/settings/users/commcare/activate/<user_id>/
        POST /a/<domain>/settings/users/commcare/deactivate/<user_id>/
        Source: corehq/apps/users/views/mobile/users.py:activate_commcare_user()/
        deactivate_commcare_user() (both just call _modify_user_status(),
        which needs no POST body beyond CSRF - the desired state is baked
        into which of the two URLs is hit).
        """
        action = "activate" if is_active else "deactivate"
        url = self._settings_url(f"users/commcare/{action}/{user_id}/")
        resp = self.session.post(url, headers=self._csrf_headers())
        resp.raise_for_status()
        data = resp.json()
        if data.get("error"):
            raise RuntimeError(f"set_commcare_user_active({user_id!r}, {is_active!r}) failed: {data['error']}")
        return data

    def list_releases(self, app_id, only_show_released=True, limit=5):
        """
        List an app's builds, newest first, each as a dict including at least
        `_id` (the build's own doc id, usable as saved_app_id/DownloadCCZ's
        app_id) and a duplicate `id` key with the identical value - confirmed
        live 2026-08-20 that `_id` is the one to rely on by convention (it's
        the raw Couch doc id every other HQ API in this file keys builds by),
        but confirmed AGAIN live 2026-08-31 (PR #1 review) that a plain `id`
        key is also present with the same value, so code reading either one
        (e.g. get_app_install_code/download_latest_ccz's own `chosen["id"]`)
        is not a bug - just document which key is the "canonical" one to key
        off of if a future caller needs a single convention to follow.
        `version`, and `is_released`.
        GET /a/<domain>/apps/view/<app_id>/releases/json/?limit=&only_show_released=&page=1
        Source: corehq/apps/app_manager/views/releases.py:paginate_releases()
        """
        url = self._apps_url(f"view/{app_id}/releases/json/")
        resp = self.session.get(url, params={
            "limit": limit,
            "only_show_released": "true" if only_show_released else "false",
            "page": 1,
        })
        resp.raise_for_status()
        return resp.json()["apps"]

    def get_app_install_code(self, app_id, saved_app_id=None, release_first=True, max_commcare_version=None,
                              include_media=True):
        """
        Return the short alphanumeric "Enter app code on installation screen"
        code shown in HQ's Releases page "Download to Android > Online
        Install" panel (the same code flows/common/install_app_by_code.yaml's
        APP_CODE param expects) - e.g. "455h9iR" for "[Master] Basic Tests".

        If `saved_app_id` isn't given, uses the app's single most recent
        build (whether or not it's released), matching what the Releases
        page's top accordion (the "Publish" button's target) shows - UNLESS
        `max_commcare_version` is given, in which case the newest build
        whose own `build_spec.version` requirement is <= it is used instead.

        `max_commcare_version` matters because a build's minimum-CommCare-
        version requirement is enforced HARD by the online-install ("Enter
        Code") path: confirmed live (2026-08-08, date_widgets validation
        runs 31247897876/31248486050/31249076393) that dismissing the
        resulting "The application requires CommCare version X..." dialog
        ("I'LL UPDATE LATER") does NOT let the install proceed - it loops
        back to the same dialog no matter how many times Start Install is
        retapped. (install_app_as_web_user.yaml's CCZ-based install doesn't
        hit this same hard block, which is why this never surfaced before -
        confirmed on Date Widgets: top build v40 requires CommCare 2.64.0,
        which doesn't exist as a GitHub release yet, while v38 only requires
        2.62.0.) Callers should pass the actual CommCare APK version under
        test (e.g. from download_apk.resolve()'s release tag).

        `release_first=True` (default) marks that build Released before
        generating the code, matching the "click Publish where the release
        toggle is on for the existing top build" action confirmed live
        against HQ's own UI/DevTools (2026-08-08) - NOT because the endpoint
        below technically requires it (confirmed live it also works against
        an unreleased build), but because that's the deliberate action this
        was asked to automate, and a released build is what a real "Online
        Install" user is expected to land on.

        `include_media=True` (default) requests the "short_odk_media_url"
        code rather than the app-only "short_odk_url" one - confirmed live
        (2026-08-08) that the no-media code installs an app fine but then
        gets permanently stuck on CommCareVerificationActivity's "Some of
        your application's multimedia has not been installed... press
        retry" screen (id/screen_multimedia_retry) whenever the app has real
        media references (seen on "Performance Testing"/menu_badges) - NOT
        a timing issue, retrying never helps, and it reproduces identically
        across multiple different builds of the same app. Requesting media
        for an app that has none should be a safe no-op (there's simply
        nothing to fetch), so True is the default rather than something
        callers must remember to opt into per app - re-verify against a
        media-less app (e.g. Date Widgets) if this default is ever
        suspected of causing a regression.

        Source: static/webpack/app_manager/app_manager.bundle.js (minified,
        no non-minified source available locally) - the release-manager
        Knockout view model's `base_url`/`generate_short_url`/
        `parse_bitly_url`/`get_odk_url_type` functions:
            n.base_url = () => "/a/" + domain + "/apps/odk/" + id + "/"
            n.generate_short_url = (type) => ajax({url: base_url()+type+"/?profile="+build_profile})
            n.parse_bitly_url = (url) => last path segment of url (word chars only)
            n.get_odk_url_type = () => include_media() ? "short_odk_media_url" : "short_odk_url"
        where `id` is the BUILD's own doc id (saved_app_id) - confirmed
        live: GET /a/<domain>/apps/odk/<saved_app_id>/<url_type>/?profile=
        returns a bare bit.ly URL body (e.g. "https://bit.ly/3U0MUXW"); the
        code is that URL's last path segment.
        """
        if saved_app_id is None:
            if max_commcare_version is None:
                releases = self.list_releases(app_id, only_show_released=False, limit=1)
                if not releases:
                    raise RuntimeError(f"App {app_id} has no builds at all - nothing to release/code.")
                chosen = releases[0]
            else:
                releases = self.list_releases(app_id, only_show_released=False, limit=20)
                ceiling = _version_tuple(max_commcare_version)
                chosen = next(
                    (r for r in releases if _version_tuple(r["build_spec"]["version"]) <= ceiling),
                    None,
                )
                if chosen is None:
                    raise RuntimeError(
                        f"App {app_id} has no build (of its {len(releases)} most recent) requiring "
                        f"CommCare <= {max_commcare_version} - every candidate needs a newer APK "
                        f"than the one under test."
                    )
            saved_app_id = chosen["id"]
            already_released = chosen["is_released"]
        else:
            already_released = None

        if release_first and not already_released:
            self.mark_build_status(app_id, saved_app_id, is_released=True)

        url_type = "short_odk_media_url" if include_media else "short_odk_url"
        url = self._apps_url(f"odk/{saved_app_id}/{url_type}/")
        for attempt in range(1, HQ_RETRY_ATTEMPTS + 1):
            try:
                resp = self.session.get(url, params={"profile": ""})
            except (requests.ConnectionError, requests.Timeout) as exc:
                if attempt == HQ_RETRY_ATTEMPTS:
                    raise
                self._backoff("get_app_install_code", attempt, type(exc).__name__)
                continue
            if resp.status_code in _TRANSIENT_HQ_STATUSES and attempt < HQ_RETRY_ATTEMPTS:
                self._backoff("get_app_install_code", attempt, f"HTTP {resp.status_code}")
                continue
            break
        resp.raise_for_status()
        match = re.match(r"^https?://.*/(\w+)/?$", resp.text.strip())
        if not match:
            raise RuntimeError(f"Could not parse an app code out of {url_type} response: {resp.text!r}")
        return match.group(1)

    def download_ccz(self, build_id, dest_path, poll_seconds=3, timeout_seconds=180):
        """
        Download a specific build's CCZ (NOT the master app_id - `build_id`
        is a release's own id, e.g. from list_releases()'s `id` field or
        create_new_build()'s saved_app.id).

        GET /a/<domain>/apps/download/<build_id>/CommCare.ccz does NOT stream
        the file - confirmed live (2026-08-06), it always kicks off an async
        soil/celery job (build_application_zip) and returns
        {"download_id", "download_url", ...} even when a cached copy already
        exists. `download_url` is a status-poll endpoint (soil's
        ajax_job_poll) that renders an HTML fragment; once the job's done,
        that fragment contains a "Download File Now" link
        (/downloads/temp/<download_id>?get_file) which is the only URL that
        actually streams bytes. Source: corehq/apps/app_manager/views/
        download.py:DownloadCCZ + corehq/ex-submodules/soil/{__init__,views,util}.py.
        """
        trigger_url = self._apps_url(f"download/{build_id}/CommCare.ccz")
        resp = self.session.get(trigger_url)
        resp.raise_for_status()
        poll_url = self.base_url + resp.json()["download_url"]

        deadline = time.monotonic() + timeout_seconds
        file_url = None
        while True:
            poll_resp = self.session.get(poll_url)
            poll_resp.raise_for_status()
            match = re.search(r'href="([^"]*\?get_file[^"]*)"', poll_resp.text)
            if match:
                file_url = match.group(1)
                break
            if time.monotonic() > deadline:
                raise TimeoutError(f"CCZ for build {build_id} not ready after {timeout_seconds}s")
            time.sleep(poll_seconds)

        if not file_url.startswith("http"):
            file_url = self.base_url + file_url
        with self.session.get(file_url, stream=True) as file_resp:
            file_resp.raise_for_status()
            if os.path.isdir(dest_path):
                # DownloadCCZ's own filename ("{domain} - {app name} -
                # v{version}.ccz", from its Content-Disposition header) beats
                # any name we'd invent - matches this repo's existing
                # resources/*.ccz naming convention and stays correct as new
                # versions get released.
                filename = _filename_from_content_disposition(file_resp.headers.get("Content-Disposition"))
                dest_path = os.path.join(dest_path, filename or f"{build_id}.ccz")
            with open(dest_path, "wb") as f:
                for chunk in file_resp.iter_content(chunk_size=1 << 20):
                    f.write(chunk)
        return dest_path

    def download_multimedia_zip(self, app_id, dest_path, poll_seconds=3, timeout_seconds=180):
        """
        Download the app's CURRENT DRAFT multimedia zip (all real media files
        the top build's own multimedia_map references) - added for Master
        Mobile Plan (2026) > Multimedia > "MM2", which needs a real, exactly-
        one-file-missing repair zip built locally (see
        scripts/appium_mm2_scenario.py's own module docstring).

        Same async soil-job/poll shape as download_ccz() (GET triggers a
        Celery task and returns {"download_id", "download_url", ...}; poll
        download_url's HTML fragment for a "Download File Now" link) -
        CommCareHQ's DownloadMultimediaZip view (corehq/apps/hqmedia/views.py)
        uses the exact same DownloadBase/soil framework, just a different
        trigger URL: GET /a/<domain>/apps/download/<app_id>/multimedia/commcare.zip
        Source: corehq/apps/hqmedia/urls.py (mounted under app_manager/urls.py's
        `download/<app_id>/multimedia/` prefix) + views.py:DownloadMultimediaZip.

        IMPORTANT, confirmed live 2026-09-07: this zip can contain files the
        CURRENT top build no longer actually references (orphaned assets
        from old builds/tests) - it is NOT the same as "exactly what a
        fresh no-media install's missing-media prompt will ask for". Cross-
        check against a real no-media install's own prompt text before
        assuming every file in this zip is still required (see
        appium_mm2_scenario.py's own citation of this exact gap).
        """
        trigger_url = self._apps_url(f"download/{app_id}/multimedia/commcare.zip")
        resp = self.session.get(trigger_url)
        resp.raise_for_status()
        poll_url = self.base_url + resp.json()["download_url"]

        deadline = time.monotonic() + timeout_seconds
        file_url = None
        while True:
            poll_resp = self.session.get(poll_url)
            poll_resp.raise_for_status()
            match = re.search(r'href="([^"]*\?get_file[^"]*)"', poll_resp.text)
            if match:
                file_url = match.group(1)
                break
            if time.monotonic() > deadline:
                raise TimeoutError(f"Multimedia zip for app {app_id} not ready after {timeout_seconds}s")
            time.sleep(poll_seconds)

        if not file_url.startswith("http"):
            file_url = self.base_url + file_url
        with self.session.get(file_url, stream=True) as file_resp:
            file_resp.raise_for_status()
            with open(dest_path, "wb") as f:
                for chunk in file_resp.iter_content(chunk_size=1 << 20):
                    f.write(chunk)
        return dest_path

    def download_latest_ccz(self, app_id, dest_path, released_only=True):
        """Convenience wrapper: list_releases() + download_ccz() for whatever
        is currently the newest (optionally released-only) build."""
        releases = self.list_releases(app_id, only_show_released=released_only, limit=1)
        if not releases:
            raise RuntimeError(
                f"No {'released ' if released_only else ''}builds found for app {app_id}"
            )
        return self.download_ccz(releases[0]["id"], dest_path)

    def set_prompt_update_settings(self, app_id, app_prompt="on", apk_prompt="on",
                                    apk_version=LATEST_APK_VALUE, app_version=LATEST_APP_VALUE):
        """
        Configure the "Manage Update Settings" tab (Prompt Updates to App/CommCare
        = off/on/forced, and which build version to prompt towards).
        POST /a/<domain>/apps/view/<app_id>/update_prompts/
        Source: corehq/apps/app_manager/views/settings.py:PromptSettingsUpdateView
                corehq/apps/app_manager/forms.py:PromptUpdateSettingsForm

        UPDATE (2026-08-20), confirmed live (first real dispatch of this
        method - every prior hq_setup/prompted_updates/*.json call site had
        an unfilled placeholder app_id until today, so this was never
        actually exercised before): the original URL here
        ("update_prompts/<app_id>/") 404'd. Checked commcare-hq's real
        corehq/apps/app_manager/urls.py directly - `update_prompts/$` is
        registered INSIDE `app_urls`, and that whole list is included via
        `url(r'^view/(?P<app_id>[\\w-]+)/', include(app_urls))` - the exact
        same `view/<app_id>/` prefix mark_build_status's own (already
        correct, already confirmed working) URL uses for `releases/release/
        <saved_app_id>/`, which lives in that same app_urls list. Fixed to
        match. (create_new_build's `save/<app_id>/` and
        set_custom_properties's `edit_commcare_profile/<app_id>/` are
        registered separately, NOT inside app_urls - confirmed those two
        did not need this same fix.)
        app_prompt/apk_prompt must be one of "off", "on", "forced".

        UPDATE (2026-08-24): apk_version accepts the DEV_APK_VALUE sentinel
        ("AUTO_DEV_BUILD") in place of a literal version string - resolved via
        find_dev_apk_version() right before POSTing, so callers never hardcode
        a specific pre-release build number that goes stale next release.
        """
        assert app_prompt in ("off", "on", "forced")
        assert apk_prompt in ("off", "on", "forced")
        if apk_version == DEV_APK_VALUE:
            apk_version = self.find_dev_apk_version(app_id)
        url = self._apps_url(f"view/{app_id}/update_prompts/")
        resp = self.session.post(
            url,
            data={
                "app_prompt": app_prompt,
                "apk_prompt": apk_prompt,
                "apk_version": apk_version,
                "app_version": app_version,
            },
            headers=self._csrf_headers(),
        )
        resp.raise_for_status()

        # UPDATE (2026-08-24), per direct user instruction: verify the save
        # actually took before any on-device Maestro retry loop burns its
        # budget assuming a propagation delay - a 200 here only means the
        # form POST didn't error, not that HQ saved the values we expect
        # (e.g. PromptUpdateSettingsForm could silently reject/coerce a
        # value). Read the same page find_dev_apk_version() already reads
        # and compare its rendered `selected` option against what we just
        # asked for; raise loudly and immediately if they don't match,
        # rather than let a real misconfiguration masquerade as "device just
        # hasn't caught up yet" across 4+ minutes of on-device retries.
        actual = self.get_prompt_update_settings(app_id)
        expected = {"apk_prompt": apk_prompt, "apk_version": str(apk_version), "app_prompt": app_prompt}
        mismatches = {
            k: {"expected": v, "actual": actual.get(k)}
            for k, v in expected.items() if str(actual.get(k)) != str(v)
        }
        if mismatches:
            raise RuntimeError(
                f"set_prompt_update_settings for app {app_id} did not take effect as HQ now "
                f"reports it: {mismatches} - HQ may have rejected/coerced part of the POST "
                f"silently. Fix the HQ config before retrying the on-device flow, since no "
                f"amount of login/logout retrying will help a genuinely wrong setting."
            )
        return resp

    def create_device_log_request(self, domain, username):
        """
        Master Mobile Plan (2026) > Trigger device logs > "Device Logs 2" -
        "Device Log info": a plain Django-admin "add" form, not an app
        action, so it doesn't take an app_id.
        GET/POST /admin/ota/devicelogrequest/add/
        Standard django.contrib.admin add view - unlike the /a/<domain>/apps/
        endpoints above (which accept the session's csrftoken cookie as a
        bare X-CSRFToken header), django.contrib.admin's CsrfViewMiddleware
        needs the page's own embedded csrfmiddlewaretoken form field plus a
        same-origin Referer, confirmed live 2026-08-27 (a bare header-only
        POST was never tried against this endpoint - this is the working
        shape, found by reading the real add-form's fields first rather than
        guessing). Success is a 302 redirect to the changelist
        (/admin/ota/devicelogrequest/); the admin re-renders the same form
        (200) on validation failure. DeviceLogRequest enforces a unique-
        together(domain, username) constraint - confirmed live 2026-08-27,
        re-submitting the same pair re-renders the form with errorlist text
        "Device log request with this Domain and Username already exists."
        The test case's actual intent is "a request is pending for this
        domain/user", which already holds in that case, so it's treated as
        success (idempotent), not a failure.
        """
        url = f"{self.base_url}/admin/ota/devicelogrequest/add/"
        get_resp = self.session.get(url)
        get_resp.raise_for_status()
        token_match = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', get_resp.text)
        if not token_match:
            raise RuntimeError("create_device_log_request: csrfmiddlewaretoken not found on add form")
        resp = self.session.post(
            url,
            data={
                "csrfmiddlewaretoken": token_match.group(1),
                "domain": domain,
                "username": username,
                "_save": "Save",
            },
            headers={"Referer": url},
            allow_redirects=False,
        )
        if resp.status_code == 302:
            return {"domain": domain, "username": username, "redirect": resp.headers.get("Location"),
                    "already_existed": False}
        if resp.status_code == 200 and "already exists" in resp.text:
            return {"domain": domain, "username": username, "already_existed": True}
        raise RuntimeError(
            f"create_device_log_request failed: expected a 302 redirect to the changelist, "
            f"got {resp.status_code} (form likely re-rendered with validation errors)"
        )

    def get_prompt_update_settings(self, app_id):
        """
        Read back the Manage Update Settings tab's actually-SAVED values
        (not just what we last POSTed) by parsing which <option> in each
        <select> carries the `selected` attribute - confirmed live the
        releases page always pre-fills the form with the app's real saved
        values (e.g. right after a teardown POST of apk_prompt=off, an
        immediate GET showed `<option value="off" selected>` on that
        select), not a blank/default-only render. Same GET/regex approach
        as find_dev_apk_version() - see that method's own docstring for the
        full page-shape citation.
        """
        url = self._apps_url(f"view/{app_id}/releases/")
        resp = self.session.get(url)
        resp.raise_for_status()
        result = {}
        for field in ("apk_prompt", "apk_version", "app_prompt", "app_version"):
            select_match = re.search(
                rf'<select[^>]*name=["\']{field}["\'][^>]*>(.*?)</select>',
                resp.text, re.DOTALL | re.IGNORECASE,
            )
            if not select_match:
                result[field] = None
                continue
            selected_match = re.search(
                r'<option[^>]*value=["\']([^"\']*)["\'][^>]*selected[^>]*>',
                select_match.group(1), re.IGNORECASE,
            )
            result[field] = selected_match.group(1) if selected_match else None
        return result

    def find_dev_apk_version(self, app_id, label_substring="(dev)"):
        """
        Return the `value` of whichever <option> in the "Manage Update
        Settings" tab's apk_version <select> has `label_substring` in its
        visible label (e.g. a "CommCare 2.66.0 (dev)" option) - so callers
        never hardcode a specific pre-release version number that goes stale
        the moment a newer dev/alpha build ships (see DEV_APK_VALUE).

        UPDATE (2026-08-24), confirmed live (first real dispatch of this
        method 404'd... actually 405'd): GET
        /a/<domain>/apps/view/<app_id>/update_prompts/ is POST-only
        (PromptSettingsUpdateView's `dispatch` is wrapped in
        `@method_decorator(no_conflict_require_POST, name='dispatch')`,
        corehq/apps/app_manager/views/settings.py) - it's the form's SAVE
        target, not where it's rendered. Checked commcare-hq source
        directly: the "Manage Update Settings" tab is actually rendered as
        part of the Releases page - GET /a/<domain>/apps/view/<app_id>/releases/
        (view_app -> view_generic(release_manager=True) ->
        get_releases_context(), corehq/apps/app_manager/views/apps.py +
        view_generic.py + releases.py:197) - whose template
        (app_manager/partials/releases/releases.html) renders
        `prompt_settings_form` via `{% crispy prompt_settings_form %}`
        (django-crispy-forms renders real server-side <select>/<option>
        HTML, not client-side JS templating, so a plain GET+regex works).
        The apk_version <select> is present in that HTML even when
        apk_prompt is currently "off" - PromptUpdateSettingsForm only
        CSS-hides it then (`style="display: none;"`,
        corehq/apps/app_manager/forms.py), never omits it from the DOM.
        Source: corehq/apps/app_manager/views/apps.py:view_app
                corehq/apps/app_manager/views/view_generic.py
                corehq/apps/app_manager/views/releases.py:get_releases_context
                corehq/apps/app_manager/forms.py:PromptUpdateSettingsForm
        NOTE: option-label format assumption ("CommCare {label}", the label
        itself coming from live CommCareBuildConfig data, not source code -
        confirmed live only informally, see
        setup_02_commcare_version_plus_one.json's own "2.65.0/latest 'dev'"
        citation) - if HQ's labeling convention ever changes, this fails
        loudly (see the "no option ... found" error below) rather than
        silently resolving the wrong build.

        UPDATE (2026-08-24): alpha/dev/pre-release CommCare versions are only
        rendered as visible <option> choices in this page for a SUPERUSER
        session - confirmed live (see
        hq_setup/updates_2_49/setup_02_commcare_version_plus_one.json's own
        citation: a regular web-user's dropdown tops out at "2.63.1/latest",
        128 options, while a superuser session shows 131 options, including
        "2.64.0/latest" ("alpha") and "2.65.0/latest" ("dev")).

        UPDATE (2026-08-24, corrected same day per direct user instruction):
        this repo's existing HQ_SESSION_COOKIE / HQ_API_USERNAME+PASSWORD ARE
        themselves a superuser account's credentials - there is no separate,
        lower-privileged "regular automation account" for this domain. So
        this method just reuses self.session (the same already-authenticated
        session set_prompt_update_settings's POST already uses) - no second
        session or separate superuser-only env var needed. (An earlier
        version of this method introduced a distinct HQ_SUPERUSER_SESSION_COOKIE
        env var/throwaway session for this - removed, it was solving a
        privilege split that doesn't actually exist here.)
        """
        url = self._apps_url(f"view/{app_id}/releases/")
        resp = self.session.get(url)
        resp.raise_for_status()

        select_match = re.search(
            r'<select[^>]*name=["\']apk_version["\'][^>]*>(.*?)</select>',
            resp.text, re.DOTALL | re.IGNORECASE,
        )
        if not select_match:
            raise RuntimeError(
                f"Could not find an apk_version <select> on {url} - "
                f"the settings page shape may have changed."
            )
        options = re.findall(
            r'<option[^>]*value=["\']([^"\']*)["\'][^>]*>([^<]*)</option>',
            select_match.group(1), re.IGNORECASE,
        )
        matches = [
            (value, html.unescape(label).strip())
            for value, label in options
            if label_substring.lower() in label.lower()
        ]
        if not matches:
            raise RuntimeError(
                f"No apk_version option containing {label_substring!r} found on {url} "
                f"({len(options)} option(s) total) - has the dev/alpha build shipped yet, "
                f"or did HQ's labeling convention change?"
            )
        if len(matches) > 1:
            raise RuntimeError(
                f"{len(matches)} apk_version options contain {label_substring!r} on {url}: "
                f"{matches} - narrow label_substring to disambiguate."
            )
        value, label = matches[0]
        print(f"[hq_client] resolved apk_version {label_substring!r} -> {value!r} ({label!r})")
        return value

    def find_recent_submission(self, username, form_path_contains=None, after=None, limit=500):
        """
        Search the Submit History report (what a human would use at
        /a/<domain>/reports/submit_history/) for the most recent form
        submitted by `username`, optionally filtered to one whose
        module>form breadcrumb contains `form_path_contains` (case-
        insensitive substring, e.g. "Markdown" or "Repeats") and submitted
        after the `after` datetime (tz-aware or naive-UTC) - use this to
        make sure you're looking at the submission a just-completed Maestro
        run produced, not an older one from a previous run.

        Returns a dict with keys `form_id` (parsed out of the "View Form"
        link, usable with get_form_metadata), `submitted_by`, `time`
        (raw display string), `path` (the module>form breadcrumb), or None
        if nothing matched within `limit` most-recent submissions overall.

        Source: corehq/apps/reports/standard/inspect.py:SubmitHistory - a
        GenericTabularReport subclass (ajax_pagination = True), served as
        JSON via corehq/apps/reports/dispatcher.py's AllowedRenderings.JSON
        rendering (`json/<report_slug>/` path prefix, confirmed against
        corehq/apps/reports/const.py) - same datatables-style
        iDisplayStart/iDisplayLength/aaData shape used by many other HQ
        reports, not something specific to this one. `sSearch` (DataTables'
        usual server-side search param) does NOT filter this endpoint -
        confirmed live 2026-09-10: passing sSearch="Markdown" still returned
        iTotalDisplayRecords == iTotalRecords (34981) and unfiltered rows -
        so a wide `limit` is genuinely the only lever available here, not a
        missed shortcut.

        UPDATE (2026-09-10), confirmed live (CI run 34448685828, group-c
        job): this call's own default of 50 (the two hardcoded call sites
        in run_form_submission_history_check.py/run_multimedia_form_data_
        check.py) missed a real, successful "Markdown" submission entirely
        - find_recent_submission(..., limit=50) returned None hours after
        the submission happened, while a manual re-check against the SAME
        domain (qateam has 34981 total submissions) with limit=1000 found
        it immediately (submitted_by='test1 "test one"', time='Sep 10, 2026
        13:40:06 IST', well within the run's own window). Root cause: this
        domain's Submit History is shared, high-traffic (3 parallel
        maestro-tests groups all submitting as the same `test1` CC_TEST_
        USERNAME for hours), and this check runs as one of the LAST steps
        in its job - by the time it runs, 50+ *other* submissions (any
        flow, any group) have landed after the target one, pushing it past
        a 50-row page. Confirmed live limit=200 already finds it in <1s;
        limit=2000 gets a 400 Bad Request (HQ caps iDisplayLength somewhere
        between 1000-2000) - 500 is comfortable headroom under that cap
        while staying fast (~1-1.5s measured).
        """
        url = self._reports_url("json/submit_history/")
        resp = self.session.get(url, params={"iDisplayStart": 0, "iDisplayLength": limit})
        resp.raise_for_status()
        rows = resp.json()["aaData"]

        for view_link, submitted_by, time_str, path in rows:
            if username not in submitted_by:
                continue
            if form_path_contains and form_path_contains.lower() not in path.lower():
                continue
            match = re.search(r"/reports/form_data/([\w-]+)/", view_link)
            if not match:
                continue
            if after is not None:
                submitted_at = _parse_hq_display_time(time_str)
                if submitted_at is not None and submitted_at < after:
                    continue
            return {
                "form_id": match.group(1),
                "submitted_by": html.unescape(submitted_by),
                "time": time_str,
                "path": html.unescape(path),
            }
        return None

    def get_form_metadata(self, form_id):
        """
        Return the Form Metadata tab's key/value pairs (timeStart, timeEnd,
        appVersion, deviceID, received_on, server_modified_on, location,
        etc.) for one submitted form, plus `has_multimedia` (whether the
        form's own multimedia block on this page lists any attachments).
        `location` is always present as a key (confirmed live 2026-08-31,
        PR #1 review) - HQ renders it as the literal string "---" when no
        geopoint was captured, not by omitting the <dt> pair entirely, which
        is what scripts/verify_submission.py's --require-location flag
        checks for.

        Source: corehq/apps/reports/views.py:_get_form_metadata_context()
        (called directly inside FormDataView's own GET, not a separate
        lazy/AJAX tab - confirmed live the whole dl/dt/dd metadata table is
        already present in FormDataView's first HTML response) - GET
        /a/<domain>/reports/form_data/<form_id>/.
        """
        url = self._reports_url(f"form_data/{form_id}/")
        resp = self.session.get(url)
        resp.raise_for_status()
        html = resp.text

        meta_section = html.split('id="form-metadata"', 1)[-1]
        meta_section = meta_section.split('id="form-xml"', 1)[0]
        pairs = re.findall(
            r'<dt title="([^"]+)">\s*[^<]*</dt>\s*<dd>\s*(.*?)\s*</dd>',
            meta_section,
            re.DOTALL,
        )
        metadata = {}
        for key, raw_value in pairs:
            time_match = re.search(r"datetime='([^']+)'", raw_value)
            metadata[key] = time_match.group(1) if time_match else re.sub(r"<[^>]+>", "", raw_value).strip()

        has_multimedia = bool(re.search(r'multimedia|\.(jpg|jpeg|png|mp3|mp4|3gp)"', html, re.IGNORECASE))
        metadata["has_multimedia"] = has_multimedia
        return metadata

    def get_form_answers(self, form_id):
        """
        Return {question_label: answer_text} for every question on a
        submitted form's Form Data page - added for Master Mobile Plan
        (2026) > Multimedia > "Photo Verification", whose real check is "the
        question appears unanswered" (not a metadata field - the actual
        submitted answer value/response text).

        CAVEAT, confirmed live 2026-09-07: an EARLIER version of this method
        parsed the page's `question_response_map` JSON blob (embedded in
        `initial-page-data`) instead - that map is populated for text/
        select/numeric-style questions, but comes back as a bare `{}` for a
        form whose questions are media widgets (Image/Audio/Video capture-or-
        choose), which is exactly the question TYPE "Take a photo"/"Choose
        Image" are. Confirmed against a real Photo 2 submission
        (form_id 529c2e38-be89-43a4-859a-3540b5b0f5d4): question_response_map
        was `{}` even though the form genuinely has those 2 questions.

        Source instead: the page's own `<table class="table table-bordered
        form-data-table">` (the same human-readable Question/Response table
        a manual tester reads) - confirmed live to render EVERY question
        type generically, including unanswered media questions (an empty
        `<div class="form-data-readable form-data-raw">` for the response
        cell). Each question is one `<td title="/data/<path>">` containing a
        `form-data-readable` label span, immediately followed by its sibling
        response `<td>`.  Keyed by the human-readable label (e.g. "Take a
        photo"), matching what test cases reference, not the raw XPath.
        """
        url = self._reports_url(f"form_data/{form_id}/")
        resp = self.session.get(url)
        resp.raise_for_status()
        page_html = resp.text

        table_match = re.search(
            r'<table class="table table-bordered form-data-table">(.*?)</table>',
            page_html, re.DOTALL,
        )
        if not table_match:
            return {}
        table = table_match.group(1)

        cells = re.findall(r"<td\b[^>]*>(.*?)</td>", table, re.DOTALL)
        answers = {}
        # Cells alternate (label_cell, response_cell) pairs per row, skipping
        # the header <tr> (which uses <th>, not <td>, so it never enters this
        # list at all).
        for label_cell, response_cell in zip(cells[0::2], cells[1::2]):
            label_match = re.search(
                r'form-data-readable">\s*(.*?)\s*</span>', label_cell, re.DOTALL,
            )
            if not label_match:
                continue
            label = html.unescape(label_match.group(1)).strip()
            response_match = re.search(
                r'form-data-raw">\s*(.*?)\s*</div>', response_cell, re.DOTALL,
            )
            answers[label] = html.unescape(response_match.group(1)).strip() if response_match else ""
        return answers

    def get_form_attachments(self, form_id):
        """
        Return a list of {question_label, filename, url, size_bytes} for
        every real file attachment on a submitted form - added for Master
        Mobile Plan (2026) > Multimedia > "Image Resize 27/28" and "Capture
        8", whose real checks are "verify you can download the attachments"
        and "verify [attachments] are not corrupted" (i.e. non-empty,
        present, real files) rather than eyeballing rendered image quality.

        Source: FormDataView's own `#form-attachments` tab-pane (confirmed
        live 2026-09-07 against a real submission with audio/image/signature
        attachments) - each row is a `<tr>` with the question's `title`
        attribute (`/data/<question>`), its `form-data-readable` label span,
        and a real download link/img `src` of the form
        `/a/<domain>/api/form_attachment/v1/<form_id>/<filename>` - the same
        authenticated-session-servable URL a human clicking "Download" on
        that tab would hit. `size_bytes` is fetched via a HEAD request's
        real Content-Length (confirmed live: 200, real byte count) - an
        objective presence/non-corruption signal, not a rendered-quality
        judgment.
        """
        url = self._reports_url(f"form_data/{form_id}/")
        resp = self.session.get(url)
        resp.raise_for_status()
        page_html = resp.text

        attachments_section = page_html.split('id="form-attachments"', 1)
        if len(attachments_section) < 2:
            return []
        section = attachments_section[1].split('id="form-xml"', 1)[0]

        rows = re.findall(r"<tr><td>(.*?)</td></tr>", section, re.DOTALL)
        results = []
        for row in rows:
            label_match = re.search(
                r'form-data-readable">\s*(.*?)\s*</span>', row, re.DOTALL,
            )
            url_match = re.search(r'(?:href|src)="([^"]*/api/form_attachment/v1/[^"]+)"', row)
            if not label_match or not url_match:
                continue
            attachment_url = url_match.group(1)
            if not attachment_url.startswith("http"):
                attachment_url = self.base_url + attachment_url
            filename = attachment_url.rsplit("/", 1)[-1]
            size_bytes = None
            head_resp = self.session.head(attachment_url)
            if head_resp.ok:
                content_length = head_resp.headers.get("Content-Length")
                size_bytes = int(content_length) if content_length is not None else None
            results.append({
                "question_label": html.unescape(label_match.group(1)).strip(),
                "filename": filename,
                "url": attachment_url,
                "size_bytes": size_bytes,
            })
        return results


# Timezone abbreviations this domain's Submit History display has actually
# been observed to use, mapped to their fixed UTC offset. "IST" here is
# India Standard Time (UTC+5:30) - confirmed against this project's own
# configured timezone, not a guess. Add more entries only once confirmed
# live against real displayed data, same standard as everything else in
# this file.
_HQ_DISPLAY_TZ_OFFSETS = {
    "IST": datetime.timedelta(hours=5, minutes=30),
}


def _parse_hq_display_time(time_str):
    """Parses SubmitHistory's "Aug 08, 2026 19:46:10 IST" display format
    into a UTC-aware datetime. Returns None (rather than raising) on an
    unrecognized format or an unmapped timezone abbreviation, since callers
    treat this as a best-effort recency filter, not a hard requirement.

    UPDATE (2026-09-17), per code review: this used to silently DROP the
    trailing timezone abbreviation and return a NAIVE datetime as if it
    were already UTC. A caller building its own "after" cutoff via
    datetime.utcnow() (genuinely UTC) and comparing it against that naive-
    but-actually-IST value was off by the full +5:30 offset - e.g. a
    submission from 5 minutes ago could read as "13:40:06" and silently
    fail an `after`-cutoff-within-the-last-N-minutes check that should have
    included it, since the naive value looked ~5.5h earlier than its real
    UTC time. Now returns a proper UTC-aware datetime instead, so it can
    only be compared against another UTC-aware value - see this module's
    own callers (find_recent_submission) and scripts/verify_submission.py /
    scripts/run_form_submission_history_check.py for the matching fix on
    the `after` side."""
    match = re.match(r"(\w+ \d{1,2}, \d{4} \d{1,2}:\d{2}:\d{2})\s+(\w+)", time_str)
    if not match:
        return None
    offset = _HQ_DISPLAY_TZ_OFFSETS.get(match.group(2))
    if offset is None:
        return None
    try:
        naive_local = datetime.datetime.strptime(match.group(1), "%b %d, %Y %H:%M:%S")
    except ValueError:
        return None
    return (naive_local - offset).replace(tzinfo=datetime.timezone.utc)


def resolve_app_codes(registry, base_url=None, username=None, password=None, max_commcare_version=None):
    """
    Resolve {"APP_CODE_<KEY>": code} for every entry in `registry` (see
    scripts/app_registry.py's APP_REGISTRY) - meant to be called once per
    run_suite.py invocation, right before uploading to BrowserStack, so every
    flow gets a code for whatever the CURRENT top build is instead of a
    literal that goes stale the next time someone cuts a version.

    Each registry value is either a 2-tuple (domain, app_id) - resolves to
    the app's current top build, same as always - or a 3-tuple (domain,
    app_id, saved_app_id) - pins resolution to that EXACT build instead,
    bypassing "current top build"/max_commcare_version selection entirely.
    Added (2026-08-10) for Recovery Measures' "Test One/Two/Three" builds,
    which are specific, already-cut versions a flow must address by name,
    not whatever happens to be newest today (see app_registry.py's own
    RU_TEST_ONE/TWO/THREE comment for the full citation).

    A 4th tuple element (release_first, default True) on a pinned 3-tuple
    entry opts OUT of the usual re-release attempt - use False when the
    pinned build is already confirmed released, to avoid ever calling
    mark_build_status on it (some older apps hit a real HQ platform
    migration error on that call - see app_registry.py's MOBILE2_47 entry
    for the full citation).

    Logs in once per distinct domain (a HQClient's session/CSRF token isn't
    reusable across domains needing separate permission checks) rather than
    once per app, since several registry entries commonly share a domain.

    Defaults to HQ_WEB_USER_EMAIL/HQ_WEB_USER_PASSWORD (not login()'s own
    HQ_API_USERNAME/PASSWORD default) since that's the account confirmed to
    work without a 2FA prompt (see login()'s own CAVEAT ON LOGIN docstring).

    `max_commcare_version` should be the actual CommCare APK version under
    test (see get_app_install_code's own docstring for why - a build newer
    than what's installed can never finish an online/Enter-Code install).
    Ignored for pinned (3-tuple) entries, since a specific build was already
    hand-picked and isn't subject to that selection logic.
    """
    username = username or os.environ.get("HQ_WEB_USER_EMAIL")
    password = password or os.environ.get("HQ_WEB_USER_PASSWORD")
    clients = {}
    codes = {}
    for key, entry in registry.items():
        domain, app_id = entry[0], entry[1]
        pinned_saved_app_id = entry[2] if len(entry) > 2 else None
        # UPDATE (2026-08-21), confirmed live via a real HQ platform error
        # ("mobile UCR restore version... needs to be updated to V2.0" - an
        # app-level migration blocker some older apps hit, not something
        # this repo can push through): a 4th tuple element lets a pinned
        # entry opt OUT of the release_first re-release attempt entirely
        # (default True, unchanged for every existing entry) - use False
        # for a build that's already confirmed released, to avoid ever
        # calling mark_build_status on it at all.
        release_first = entry[3] if len(entry) > 3 else True
        if domain not in clients:
            clients[domain] = HQClient(base_url=base_url, domain=domain).login(
                username=username, password=password,
            )
        if pinned_saved_app_id:
            codes[f"APP_CODE_{key}"] = clients[domain].get_app_install_code(
                app_id, saved_app_id=pinned_saved_app_id, release_first=release_first,
            )
        else:
            codes[f"APP_CODE_{key}"] = clients[domain].get_app_install_code(
                app_id, max_commcare_version=max_commcare_version,
            )
    return codes


def _version_tuple(v):
    return tuple(int(p) for p in v.split("."))


def _domain_of(url):
    return re.sub(r"^https?://", "", url).split("/")[0]


def _filename_from_content_disposition(header):
    if not header:
        return None
    match = re.search(r'filename="([^"]+)"', header)
    return match.group(1) if match else None


def run_pre_step(spec: dict, client: HQClient = None, current_apk_version: str = None):
    """
    Execute a declarative list of HQ actions, e.g. loaded from an hq_setup/*.json
    companion file for a Maestro flow:
        {"actions": [
            {"type": "mark_build_status", "app_id": "...", "saved_app_id": "...", "is_released": true},
            {"type": "create_new_build", "app_id": "...", "comment": "auto QA build"}
        ]}

    `current_apk_version` substitutes for the "$CURRENT_APK_VERSION" sentinel
    in any action's `apk_version` field (same convention as "$LAST_BUILD_ID"
    below) - e.g. a teardown spec that restores apk_version to whatever this
    run's actual under-test CommCare release was, instead of a value only the
    caller (scripts/run_suite.py's own resolved apk_commcare_version) knows.
    """
    client = client or HQClient().login()
    dispatch = {
        "mark_build_status": client.mark_build_status,
        "create_new_build": client.create_new_build,
        "set_custom_properties": client.set_custom_properties,
        "set_prompt_update_settings": client.set_prompt_update_settings,
        "get_prompt_update_settings": client.get_prompt_update_settings,
        "create_device_log_request": client.create_device_log_request,
        "edit_module_attr": client.edit_module_attr,
        "check_for_phone_triggered_build": client.check_for_phone_triggered_build,
    }
    results = []
    last_build_id = None
    for action in spec.get("actions", []):
        action = dict(action)
        action_type = action.pop("type")
        if action_type not in dispatch:
            raise ValueError(f"Unknown HQ pre-step action type: {action_type}")
        if action.get("saved_app_id") == "$LAST_BUILD_ID":
            if not last_build_id:
                raise ValueError("$LAST_BUILD_ID used but no prior create_new_build result available")
            action["saved_app_id"] = last_build_id
        if action.get("apk_version") == "$CURRENT_APK_VERSION":
            if not current_apk_version:
                raise ValueError("$CURRENT_APK_VERSION used but no current_apk_version was given")
            action["apk_version"] = current_apk_version
        result = dispatch[action_type](**action)
        if action_type == "create_new_build":
            # NOTE: field name assumed from releases.py:save_copy()'s
            # `{"saved_app": copy_json}` response shape - not exercised against
            # a live response in this environment, verify the key on first use.
            last_build_id = (result.get("saved_app") or {}).get("id")
        results.append(result)
    return results


if __name__ == "__main__":
    import argparse
    import pathlib
    from dotenv import load_dotenv

    load_dotenv(pathlib.Path(__file__).resolve().parent.parent / ".env")

    parser = argparse.ArgumentParser(description="Run a JSON-declared HQ pre-step file, or download a CCZ.")
    parser.add_argument("spec_file", nargs="?", help="Path to an hq_setup/*.json file")
    parser.add_argument("--domain", default=os.environ.get("HQ_DOMAIN", "qateam"))
    parser.add_argument("--download-ccz", metavar="APP_ID",
                         help="Download an app's newest build as a CCZ instead of running a pre-step "
                              "(mutually exclusive with spec_file). APP_ID is the master app's id, e.g. "
                              "from its HQ 'Releases' page URL - .../apps/view/<APP_ID>/releases/.")
    parser.add_argument("--out", help="Destination path for --download-ccz.")
    parser.add_argument("--include-unreleased", action="store_true",
                         help="With --download-ccz, allow the newest build even if not yet Released "
                              "(default: released builds only, matching what a device would actually "
                              "auto-update to).")
    parser.add_argument("--web-user", action="store_true",
                         help="Log in with HQ_WEB_USER_EMAIL/HQ_WEB_USER_PASSWORD instead of "
                              "HQ_API_USERNAME/HQ_API_PASSWORD.")
    args = parser.parse_args()

    if args.download_ccz and args.spec_file:
        parser.error("--download-ccz and spec_file are mutually exclusive")
    if args.download_ccz and not args.out:
        parser.error("--download-ccz requires --out")

    if args.web_user:
        username = os.environ.get("HQ_WEB_USER_EMAIL")
        password = os.environ.get("HQ_WEB_USER_PASSWORD")
        client = HQClient(domain=args.domain).login(username=username, password=password)
    else:
        client = HQClient(domain=args.domain).login()

    if args.download_ccz:
        path = client.download_latest_ccz(args.download_ccz, args.out, released_only=not args.include_unreleased)
        print(f"Downloaded to {path}")
    else:
        if not args.spec_file:
            parser.error("spec_file is required unless --download-ccz is given")
        with open(args.spec_file) as f:
            spec = json.load(f)
        out = run_pre_step(spec, client=client)
        print(json.dumps(out, indent=2, default=str))
