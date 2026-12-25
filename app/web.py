"""Read a configured Okdesk issue table using a private in-memory web session."""
from __future__ import annotations

import logging
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

import requests

from .clients import AuthenticationError, OkdeskClient, RemoteServiceError
from .config import Config
from .state import Credentials

LOG = logging.getLogger(__name__)
LOGIN = "/users/sign_in"
TABLE = "/issues/view_types/tables"
MAX_PAGES = 100
Issue = dict[str, Any]


class _Expired(AuthenticationError):
    """A table request was redirected to the login page."""


class LoginPage(HTMLParser):
    token = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta" and a.get("name") == "csrf-token":
            self.token = a.get("content")
        if tag == "input" and a.get("name") == "authenticity_token" and not self.token:
            self.token = a.get("value")


def json_token(obj, depth=0):
    if depth > 6 or not isinstance(obj, dict):
        return None
    for key in ("csrf_token", "csrfToken", "authenticity_token"):
        if isinstance(obj.get(key), str) and obj[key]:
            return obj[key]
    for value in obj.values():
        token = json_token(value, depth + 1)
        if token:
            return token
    return None


def _request(session, method, url, timeout, **kwargs):
    try:
        return session.request(method, url, timeout=timeout, allow_redirects=False, **kwargs)
    except requests.RequestException:
        # Error strings can contain a URL or private data.
        raise RemoteServiceError("Okdesk web request failed") from None


def _status(response, stage):
    status = response.status_code
    if stage == "tables" and (status == 401 or (
        status in (301, 302, 303, 307, 308)
        and urlsplit(response.headers.get("Location", "")).path.rstrip("/") == LOGIN
    )):
        raise _Expired("Okdesk login required")
    if status != 200:
        message = f"Okdesk {stage} returned HTTP {status}"
        if status in (401, 403, 422, 429):
            raise AuthenticationError(message)
        raise RemoteServiceError(message)


def _object(response, stage):
    _status(response, stage)
    try:
        obj = response.json()
    except ValueError:
        raise RemoteServiceError(f"Okdesk {stage}: expected JSON") from None
    if not isinstance(obj, dict):
        raise RemoteServiceError(f"Okdesk {stage}: expected an object")
    if obj.get("error") or obj.get("errors") or obj.get("success") is False:
        raise AuthenticationError(f"Okdesk {stage}: request rejected")
    redirect = obj.get("redirect")
    if redirect is not None:
        path = redirect.get("redirect_path") if isinstance(redirect, dict) else None
        if not isinstance(path, str) or not path:
            raise AuthenticationError(f"Okdesk {stage}: unexpected redirect")
        dest = urlsplit(path)
        route = dest.path.rstrip("/") or "/"
        if stage == "tables" and route == LOGIN:
            raise _Expired("Okdesk login required")
        # Redirects are inspected only. Credentials never follow a redirect.
        if (stage != "sessions" or dest.scheme not in ("", "https")
                or (dest.netloc and dest.netloc != urlsplit(response.url).netloc)
                or not (route in ("/", "/dashboard", "/home", "/issues")
                        or route.startswith("/issues/"))):
            raise AuthenticationError(f"Okdesk {stage}: login or manual action required")
    return obj


def _issue(row: Any) -> Issue:
    fields = row.get("attributes") if isinstance(row, dict) else None
    if not isinstance(fields, dict):
        raise RemoteServiceError("Missing issue attributes")
    number, title = fields.get("sequentialId"), fields.get("title")
    if type(number) is not int or number <= 0 or "title" not in fields:
        raise RemoteServiceError("Invalid issue number or missing title")
    if title is not None and not isinstance(title, str):
        raise RemoteServiceError("Invalid issue title")
    priority = fields.get("priority")
    attrs = priority.get("attributes") if isinstance(priority, dict) else None
    if priority is not None and not isinstance(attrs, dict):
        raise RemoteServiceError("Unexpected priority format")
    return {"id": number, "title": title, "priority": attrs}


class WebOkdeskClient:
    def __init__(self, base_url: str, login: str, password: str, timeout: int, entity_id: int):
        self.base_url = base_url
        self.login, self.password = login, password
        self.timeout = (5, timeout)
        self.entity_id = entity_id
        self.session: requests.Session | None = None

    def _login(self, session, login, password):
        page = _request(session, "GET", self.base_url + LOGIN, self.timeout)
        _status(page, "sign_in")
        parser = LoginPage()
        parser.feed(page.text)
        token = page.headers.get("X-CSRF-Token") or parser.token
        session.headers.update({
            "Accept": "application/json",
            "Referer": self.base_url + LOGIN,
            "X-Requested-With": "XMLHttpRequest",
            "ResponseFormat": "serialized_object",
        })
        if token:
            session.headers["X-CSRF-Token"] = token
        layout = _request(session, "GET", self.base_url + "/web_api/layouts/auth", self.timeout)
        _status(layout, "layouts/auth")
        try:
            info = layout.json()
        except ValueError:
            info = None
        token = layout.headers.get("X-CSRF-Token") or json_token(info) or token
        if not token or not session.cookies:
            raise AuthenticationError("Missing CSRF token or cookies; no credentials sent")
        session.headers["X-CSRF-Token"] = token
        auth = _request(
            session, "POST", self.base_url + "/web_api/sessions", self.timeout,
            headers={"Origin": self.base_url},
            json={"user": {"login": login, "password": password, "remember_me": False}},
        )
        obj = _object(auth, "sessions")
        session.headers["X-CSRF-Token"] = auth.headers.get("X-CSRF-Token") or json_token(obj) or token
        session.headers["Referer"] = self.base_url + "/issues"

    def _page(self, session, page):
        response = _request(
            session, "GET", self.base_url + TABLE, self.timeout,
            params={"entity_id": self.entity_id, "page": page},
        )
        obj = _object(response, "tables")
        if response.headers.get("X-CSRF-Token"):
            session.headers["X-CSRF-Token"] = response.headers["X-CSRF-Token"]
        records = obj.get("records")
        rows = records.get("data") if isinstance(records, dict) else None
        if not isinstance(rows, list):
            raise RemoteServiceError("Okdesk tables: missing records.data")
        return [_issue(row) for row in rows], obj.get("total_pages"), obj.get("total_count")

    def replace_credentials(self, login: str, password: str) -> None:
        if not login or not password:
            raise AuthenticationError("Missing Okdesk credentials")
        candidate = requests.Session()
        try:
            self._login(candidate, login, password)
            self._page(candidate, 1)  # HTTP 200 alone does not confirm login.
        except Exception:
            candidate.close()
            raise
        if self.session is not None:
            self.session.close()
        self.session = candidate
        self.login, self.password = login, password

    def issues_since(self, cursor: int | None) -> list[Issue]:
        # Restart the whole scan once if an established session expired mid-page.
        if self.session is not None:
            try:
                return self._read(self.session, cursor)
            except _Expired:
                LOG.info("Okdesk web session expired; renewing once")
                self.session.close()
                self.session = None
        candidate = requests.Session()
        try:
            self._login(candidate, self.login, self.password)
            self.session = candidate
            return self._read(candidate, cursor)
        except RemoteServiceError as exc:
            # A schema or order error must not cause a fresh login on every poll.
            if self.session is None or isinstance(exc, AuthenticationError):
                self.session = None
                candidate.close()
            raise
        except Exception:
            self.session = None
            candidate.close()
            raise

    def _read(self, session, cursor):
        # Validate every page before any alert or cursor update.
        result = []
        total_pages = total_count = None
        for page in range(1, MAX_PAGES + 1):
            rows, pages, count = self._page(session, page)
            if not rows:
                if page == 1 and count in (0, "0", None):
                    return []
                raise RemoteServiceError("Unexpected empty page in Okdesk table")
            for row in rows:
                if result and row["id"] >= result[-1]["id"]:
                    raise RemoteServiceError(
                        "Issue order changed. Sort the Okdesk table by number descending"
                    )
                result.append(row)
            if page == 1:
                total_pages, total_count = pages, count
                first_ids = [row["id"] for row in rows]
            elif pages != total_pages or count != total_count:
                raise RemoteServiceError("Okdesk pagination changed during scan")
            if cursor is None or result[-1]["id"] <= cursor + 1:
                break
            if type(pages) is not int or pages < page:
                raise RemoteServiceError("Incomplete or changing Okdesk pagination")
            if page == pages:
                if str(count) == str(len(result)):
                    break
                raise RemoteServiceError("Table history ends before the saved cursor")
        else:
            raise RemoteServiceError("Table scan limit reached before the saved cursor")
        if page > 1:
            head, _, _ = self._page(session, 1)
            if first_ids != [row["id"] for row in head]:
                raise RemoteServiceError("First page changed during scan; retry later")
        return result


def make_client(config: Config, credentials: Credentials) -> OkdeskClient | WebOkdeskClient:
    args = (config.okdesk_url, credentials.login, credentials.password, config.request_timeout_seconds)
    if config.web_entity_id is not None:
        return WebOkdeskClient(*args, entity_id=config.web_entity_id)
    return OkdeskClient(*args)
