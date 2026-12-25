from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from email.message import Message
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from app.clients import AuthenticationError, OkdeskClient, RemoteServiceError
from app.config import Config, ConfigError
from app.main import run
from app.monitor import IssueMonitor
from app.state import Credentials, MonitorState, StateStore
from app.web import WebOkdeskClient, make_client


BASE = "https://example.invalid"
ENV = dict(OKDESK_URL=BASE, OKDESK_LOGIN="user", OKDESK_PASSWORD="secret",
           TELEGRAM_BOT_TOKEN="test", TELEGRAM_CHAT_ID="123", OKDESK_WEB_ENTITY_ID="12345678")


def reply(data=None, status=200):
    r = Mock(status_code=status, headers={}, text="<html></html>", url=BASE)
    r.json.return_value = data
    return r


def table(ids, pages=1, count=None):
    rows = [
        {"id": "98765432", "type": "tableIssue", "attributes": {
            "sequentialId": n, "title": f"Issue {n}",
            "priority": {"attributes": {"code": "high", "name": "Высокий"}},
            "company": {"attributes": {"sequentialId": 90000}},
        }} for n in ids
    ]
    return reply({"records": {"data": rows}, "total_pages": pages,
                  "total_count": len(rows) if count is None else count})


def session(*pages):
    s = Mock(headers={}, cookies={"okdesk_session_path": "private"})
    s.request.side_effect = [
        reply(), reply({"auth": {"csrfToken": "test-token"}}),
        reply({"redirect": {"redirect_path": "/issues"}}), *pages,
    ]
    return s


class WebTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = StateStore(Path(tmp.name) / "state.json")
        self.store.save(MonitorState(initialized=True, cursor=100, cursor_received=True))
        self.bot = Mock()
        self.client = WebOkdeskClient(BASE, "user", "secret", 15, 12345678)
        self.monitor = IssueMonitor(self.client, self.bot, self.store)

    def test_actual_shape_cookie_csrf_priority_and_reuse(self):
        s = session(table([103, 101, 100]), table([103, 101, 100]))
        with patch("app.web.requests.Session", return_value=s) as factory:
            self.assertEqual(self.monitor.poll_once(), 2)
            self.assertEqual(self.monitor.poll_once(), 0)
        factory.assert_called_once()
        calls = s.request.call_args_list
        self.assertEqual([c.args[0] for c in calls], ["GET", "GET", "POST", "GET", "GET"])
        self.assertEqual(calls[1].args[1], BASE + "/web_api/layouts/auth")
        self.assertEqual(calls[2].kwargs["json"]["user"]["remember_me"], False)
        self.assertEqual(s.headers["X-CSRF-Token"], "test-token")
        self.assertEqual(calls[3].kwargs["params"], {"entity_id": 12345678, "page": 1})
        self.assertTrue(all(not c.kwargs["allow_redirects"] for c in calls))
        self.assertIn("№ заявки: 101", self.bot.send.call_args_list[0].args[0])
        self.assertIn("Уровень: высокий", self.bot.send.call_args.args[0])
        self.assertEqual(self.store.load().received_ids, [103, 101, 100])

    def test_long_outage_and_batch_limit(self):
        first = table(range(175, 125, -1), 21, "1000+")
        second = table(range(125, 75, -1), 21, "1000+")
        s = session(first, second, first, first)
        self.monitor.max_issues_per_cycle = 30
        with patch("app.web.requests.Session", return_value=s):
            self.assertEqual(self.monitor.poll_once(), 30)
            self.assertEqual(self.store.load().cursor, 130)
            self.assertEqual(self.monitor.poll_once(), 30)
        self.assertEqual(self.store.load().cursor, 160)
        self.assertEqual(s.request.call_args_list[4].kwargs["params"]["page"], 2)

    def test_expired_session_mid_scan_restarts_once(self):
        expired = reply({"redirect": {"redirect_path": "/users/sign_in?flash=private"}})
        old = session(table([100]), table([103, 102], 2, 4), expired)
        new = session(table([104, 103, 102, 101]))
        with patch("app.web.requests.Session", side_effect=[old, new]) as factory:
            self.assertEqual(self.monitor.poll_once(), 0)
            self.assertEqual(self.monitor.poll_once(), 4)
            self.assertEqual(factory.call_count, 2)
        old.close.assert_called_once()
        self.assertEqual(self.store.load().cursor, 104)

    def test_no_second_login_on_fresh_session_redirect(self):
        s = session(reply({"redirect": {"redirect_path": "/users/sign_in?flash=private"}}))
        with patch("app.web.requests.Session", return_value=s) as factory:
            with self.assertRaises(AuthenticationError) as err:
                self.monitor.poll_once()
        factory.assert_called_once()
        self.assertNotIn("private", str(err.exception))
        self.assertEqual(self.store.load().cursor, 100)

    def test_no_login_without_csrf(self):
        s = session()
        s.request.side_effect = [reply(), reply({})]
        with patch("app.web.requests.Session", return_value=s):
            with self.assertRaises(AuthenticationError):
                self.monitor.poll_once()
        self.assertEqual(s.request.call_count, 2)

    def test_bad_pages_cannot_advance_state(self):
        for pages in [
            [table([103, 104])], [table([102, 102])], [table([None])],
            [reply({"records": {}})], [table([105], 1, "1000+")],
            [table([105], 2, 3), reply(status=503)],
            [table([105], 2, 3), table([101, 100], 2, 3), table([106], 2, 3)],
            [table([105], 2, 3), table([101, 100], 2, 4)],
        ]:
            c = WebOkdeskClient(BASE, "user", "secret", 15, 12345678)
            with patch("app.web.requests.Session", return_value=session(*pages)):
                with self.assertRaises(RemoteServiceError):
                    IssueMonitor(c, self.bot, self.store).poll_once()
            self.assertEqual(self.store.load().cursor, 100)
            self.bot.send.assert_not_called()

    def test_login_error_no_echo_and_credentials_unchanged(self):
        s = session()
        s.request.side_effect = [reply(), reply({"csrf_token": "abc"}),
                                 reply({"errors": "secret"}, 422)]
        with patch("app.web.requests.Session", return_value=s):
            with self.assertRaises(AuthenticationError) as err:
                self.client.replace_credentials("other", "new")
        self.assertEqual(self.client.login, "user")
        self.assertNotIn("secret", str(err.exception))

    def test_network_errors_hide_request_data(self):
        s = session(requests.ConnectionError("secret"))
        with patch("app.web.requests.Session", return_value=s):
            with self.assertRaises(RemoteServiceError) as err:
                self.monitor.poll_once()
        self.assertNotIn("secret", str(err.exception))

    def test_first_run_does_not_send_history(self):
        self.store.path.unlink()
        with patch("app.web.requests.Session", return_value=session(table([220, 218]))):
            self.assertEqual(self.monitor.poll_once(), 0)
        self.bot.send.assert_not_called()
        self.assertEqual(self.store.load().cursor, 220)

    def test_failed_delivery_resumes_at_unsent_number(self):
        s = session(table([102, 101]), table([102, 101]))
        self.bot.send.side_effect = [None, RemoteServiceError("offline"), None]
        with patch("app.web.requests.Session", return_value=s):
            with self.assertRaises(RemoteServiceError):
                self.monitor.poll_once()
            self.assertEqual(self.store.load().cursor, 101)
            self.assertEqual(self.monitor.poll_once(), 1)
        self.assertEqual(self.store.load().cursor, 102)

    def test_check_never_writes_or_sends(self):
        env = dict(ENV, STATE_PATH=str(self.store.path),
                   CREDENTIALS_PATH=str(self.store.path.with_name("credentials.json")))
        out = io.StringIO()
        with patch.dict(os.environ, env, clear=True), patch("sys.argv", ["main", "--check"]), \
                patch("app.main.TelegramClient") as tg, patch.object(StateStore, "save") as save, \
                patch("app.web.requests.Session", return_value=session(table([102, 101]))), \
                redirect_stdout(out):
            self.assertEqual(run(), 0)
        self.assertIn("cursor=100 newest=102 rows=2 pending=2", out.getvalue())
        save.assert_not_called()
        tg.assert_not_called()

    def test_default_rest_and_invalid_entity(self):
        with patch.dict(os.environ, dict(ENV, OKDESK_WEB_ENTITY_ID=""), clear=True):
            self.assertIsInstance(make_client(Config.from_env(), Credentials("u", "p")), OkdeskClient)
        with patch.dict(os.environ, dict(ENV, OKDESK_WEB_ENTITY_ID="-1"), clear=True):
            with self.assertRaises(ConfigError):
                Config.from_env()

    def test_prepared_requests_use_new_cookie_and_token(self):
        # Exercise real requests.Session cookie handling without contacting a host.
        seen = []

        def respond(adapter, req, **kwargs):
            seen.append(req)
            response = requests.Response()
            response.url = req.url
            response.status_code = 200
            response.request = req
            headers = Message()
            response.raw = SimpleNamespace(_original_response=SimpleNamespace(msg=headers))
            if len(seen) == 1:
                headers.add_header("Set-Cookie", "okdesk_session_path=fresh; Path=/; Secure")
                response._content = b"<html></html>"
            elif len(seen) == 2:
                self.assertEqual(req.headers["Cookie"], "okdesk_session_path=fresh")
                response._content = b'{"data":{"csrf_token":"from-layout"}}'
            elif len(seen) == 3:
                self.assertEqual(req.headers["X-CSRF-Token"], "from-layout")
                self.assertEqual(req.headers["Cookie"], "okdesk_session_path=fresh")
                self.assertEqual(req.headers["ResponseFormat"], "serialized_object")
                self.assertEqual(req.headers["Referer"], BASE + "/users/sign_in")
                self.assertFalse(json.loads(req.body)["user"]["remember_me"])
                headers.add_header("Set-Cookie", "okdesk_session_path=rotated; Path=/; Secure")
                response._content = b'{"redirect":{"redirect_path":"/issues"}}'
            else:
                self.assertEqual(req.headers["Cookie"], "okdesk_session_path=rotated")
                self.assertEqual(req.url, BASE + "/issues/view_types/tables?entity_id=12345678&page=1")
                response._content = json.dumps(table([101]).json()).encode()
            return response

        with patch("requests.adapters.HTTPAdapter.send", new=respond):
            self.assertEqual(self.monitor.poll_once(), 1)
        self.assertEqual(len(seen), 4)
