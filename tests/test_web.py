from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError
from urllib.response import addinfourl

import ticket_alarm_client as alarm
from tests.test_ticket_alarm_client import client_config


BASE = "https://example.invalid"


def reply(payload, *, status=200, headers=None):
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    meta = Message()
    for name, value in (headers or {}).items():
        meta[name] = value
    r = addinfourl(io.BytesIO(raw), meta, BASE, status)
    r.msg = "mock"
    return r


def login():
    return [
        reply(b"<html></html>", headers={"Set-Cookie": "session=first; Path=/; Secure"}),
        reply({"data": {"attributes": {"csrfToken": "layout-token"}}}),
        reply({"redirect": {"redirect_path": "/issues"}},
              headers={"Set-Cookie": "session=next; Path=/; Secure"}),
    ]


def table(*ids):
    rows = [
        {"id": "800000", "type": "tableIssue",
         "attributes": {"sequentialId": n, "company": {"attributes": {"sequentialId": 99999}}}}
        for n in ids
    ]
    return reply({"records": {"data": rows}, "total_count": len(rows)})


class WebTests(unittest.TestCase):
    def setUp(self):
        # Exercise the real urllib opener, redirect policy and CookieJar offline.
        for item in (patch("urllib.request.getproxies", return_value={}),
                     patch("ticket_alarm_client.urlopen", side_effect=AssertionError("REST called"))):
            item.start()
            self.addCleanup(item.stop)
        handler = patch("urllib.request.HTTPSHandler.https_open")
        self.http = handler.start()
        self.addCleanup(handler.stop)
        self.cfg = replace(client_config(), okdesk_url=BASE, web_entity_id=1234, tracked_issue_ids=())
        self.client = alarm.OkdeskClient(self.cfg)

    def test_login_sequence_cookie_rotation_and_reuse(self):
        self.http.side_effect = [*login(), table(92, 91), table(93, 92)]
        self.assertEqual(self.client.latest_issue_id(), 92)
        self.assertEqual(self.client.latest_issue_id(), 93)
        req = [call.args[0] for call in self.http.call_args_list]
        self.assertEqual([r.get_method() for r in req], ["GET", "GET", "POST", "GET", "GET"])
        self.assertEqual(req[0].full_url, BASE + "/users/sign_in")
        self.assertEqual(req[1].full_url, BASE + "/web_api/layouts/auth")
        self.assertEqual(req[2].full_url, BASE + "/web_api/sessions")
        self.assertEqual(json.loads(req[2].data), {
            "user": {"login": "operator", "password": "secret", "remember_me": False}
        })
        headers = {k.lower(): v for k, v in req[2].header_items()}
        self.assertEqual(headers["x-csrf-token"], "layout-token")
        self.assertEqual(headers["responseformat"], "serialized_object")
        self.assertEqual(headers["cookie"], "session=first")
        self.assertEqual(headers["referer"], BASE + "/users/sign_in")
        self.assertEqual(headers["origin"], BASE)
        self.assertEqual(req[3].get_header("Cookie"), "session=next")
        self.assertEqual(req[3].full_url, BASE + "/issues/view_types/tables?entity_id=1234&page=1")

    def test_expired_session_renews_once(self):
        self.http.side_effect = [
            *login(), table(80), reply({"redirect": {"redirect_path": "/users/sign_in?flash=test"}}),
            *login(), table(81),
        ]
        self.assertEqual(self.client.latest_issue_id(), 80)
        self.assertEqual(self.client.latest_issue_id(), 81)
        self.assertEqual(self.http.call_count, 9)

    def test_401_then_rejected_session_is_bounded(self):
        self.http.side_effect = [*login(), table(80), reply({}, status=401),
                                 *login(), reply({}, status=401)]
        self.client.latest_issue_id()
        with self.assertRaises(alarm.AuthenticationError):
            self.client.latest_issue_id()
        self.assertEqual(self.http.call_count, 9)

    def test_missing_csrf_or_cookie_stops_before_password(self):
        for initial in ([login()[0], reply({})], [reply(b""), login()[1]]):
            self.http.reset_mock()
            self.http.side_effect = initial
            with self.assertRaises(alarm.AuthenticationError):
                self.client.latest_issue_id()
            self.assertEqual(self.http.call_count, 2)

    def test_http_and_json_login_redirects_are_not_followed(self):
        for auth in [reply({}, status=302, headers={"Location": "https://other.invalid/"}),
                     reply({"redirect": {"redirect_path": "/users/sign_in"}}),
                     reply({"redirect": {"redirect_path": "https://other.invalid/issues"}}),
                     reply({"errors": ["secret"]}, status=422)]:
            self.http.reset_mock()
            self.http.side_effect = [*login()[:2], auth]
            with self.assertRaises(alarm.ClientError) as error:
                self.client.latest_issue_id()
            self.assertNotIn("secret", str(error.exception))
            self.assertEqual(self.http.call_count, 3)

    def test_bad_table_never_uses_global_row_id_or_decreases_state(self):
        self.http.side_effect = [*login(), table(True), table(1, 5), reply({}),
                                 reply(b"invalid"), table(), table(8)]
        state = alarm.MonitorState(9)
        for _ in range(4):
            snap, errors = alarm.fetch_snapshot(self.client, ())
            self.assertEqual(len(errors), 1)
            self.assertIsNone(snap.latest_issue_id)
            self.assertEqual(alarm.evaluate_snapshot(state, snap, ()).state, state)
        for _ in range(2):
            snap, errors = alarm.fetch_snapshot(self.client, ())
            self.assertFalse(errors)
            self.assertFalse(alarm.evaluate_snapshot(state, snap, ()).alerts)

    def test_error_suppresses_secrets(self):
        self.http.side_effect = URLError("secret")
        with self.assertRaises(alarm.ClientError) as ctx:
            self.client.latest_issue_id()
        self.assertNotIn("secret", str(ctx.exception))

    def test_check_reports_live_and_saved_numbers_without_sound_or_writes(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "alarm_client.json"
            (path.parent / "sound.wav").write_bytes(b"RIFF")
            cfg = dict(login="test", password="secret", audio_file="sound.wav",
                       okdesk_url=BASE, web_entity_id=1234)
            path.write_text(json.dumps(cfg), encoding="utf-8")
            self.http.side_effect = [*login(), table(551)]
            out = io.StringIO()
            with patch("sys.argv", ["alarm", "--config", str(path), "--check"]), \
                    patch.object(alarm.AlarmController, "start") as sound, \
                    patch("ticket_alarm_client.write_state") as save, redirect_stdout(out):
                self.assertEqual(alarm.main(), 0)
            self.assertIn("#551", out.getvalue())
            self.assertNotIn("secret", out.getvalue())
            sound.assert_not_called()
            save.assert_not_called()
            for value in (True, -1, "1234"):
                cfg["web_entity_id"] = value
                path.write_text(json.dumps(cfg), encoding="utf-8")
                with self.assertRaises(alarm.ClientError):
                    alarm.load_config(path)

    def test_config_does_not_strip_password_or_log_it(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            (path.parent / "alarm.wav").write_bytes(b"RIFF")
            path.write_text(json.dumps({
                "login": "test", "password": " fake-password ", "audio_file": "alarm.wav",
                "web_entity_id": 1234,
            }), encoding="utf-8")
            cfg = alarm.load_config(path)
        self.assertEqual(cfg.password, " fake-password ")
        self.assertNotIn("fake-password", repr(cfg))

    def test_web_login_failure_not_replayed_for_each_tracked_issue(self):
        self.http.side_effect = [*login(), reply({"redirect": {"redirect_path": "/users/sign_in"}})]
        with self.assertRaises(alarm.AuthenticationError):
            alarm.fetch_snapshot(self.client, (100, 101))
        self.assertEqual(self.http.call_count, 4)

    def test_web_issue_starts_sound_once_and_preserves_saved_comments(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "alarm_state.json"
            alarm.write_state(path, alarm.MonitorState(50, {40: 9}))
            self.http.side_effect = [*login(), table(51), table(51)]
            with patch.object(alarm, "Thread"), patch.object(alarm, "AlarmController") as sound, \
                    patch.object(alarm, "Event") as shutdown, patch.object(alarm, "log"):
                shutdown.return_value.wait.side_effect = [False, KeyboardInterrupt]
                with self.assertRaises(KeyboardInterrupt):
                    alarm.run(replace(self.cfg, state_file=path))
            sound.return_value.start.assert_called_once()
            sound.return_value.close.assert_called_once()
            self.assertEqual(alarm.read_state(path), alarm.MonitorState(51, {40: 9}))

    def test_web_comment_ids_ignore_drafts_status_and_duplicate_events(self):
        first = reply({
            "draftedComments": [{"commentId": 200}],
            "historyEvents": [
                {"record": {"id": 5000, "commentId": 12}},
                {"record": {"id": 5001, "status": "done"}},
                {"record": {"id": 5002, "commentId": "12"}},
                {"record": {"id": 5003, "commentId": 8}},
            ],
        })
        second = reply({"historyEvents": [
            {"record": {"id": 5004, "commentId": 13}},
            {"record": {"id": 5005, "commentId": 12}},
        ]})
        self.http.side_effect = [*login(), table(65), first, table(65), second]
        client = self.client
        snapshot, errors = alarm.fetch_snapshot(client, (42,))
        self.assertFalse(errors)
        self.assertEqual(snapshot.comment_ids[42], (8, 12))
        req = self.http.call_args_list[4].args[0]
        self.assertEqual(req.full_url, BASE + "/issues/42/history_events?filters%5Bcontain_files%5D=false")
        self.assertEqual(req.get_header("Referer"), BASE + "/issues/42")
        baseline = alarm.evaluate_snapshot(alarm.MonitorState(65), snapshot, (42,))
        self.assertFalse(baseline.alerts)
        self.assertEqual(baseline.state.comment_ids, {42: 12})
        snapshot, errors = alarm.fetch_snapshot(client, (42,))
        self.assertFalse(errors)
        update = alarm.evaluate_snapshot(baseline.state, snapshot, (42,))
        self.assertEqual(update.alerts, ("1 new comment on issue #42",))

    def test_unavailable_comments_do_not_block_issues_or_other_comments(self):
        self.http.side_effect = [
            *login(), table(91), reply({}, status=403),
            reply({"historyEvents": [{"record": {"commentId": 5}}]}),
        ]
        snap, errors = alarm.fetch_snapshot(self.client, (42, 43))
        self.assertEqual(len(errors), 1)
        self.assertEqual(snap.comment_ids, {43: (5,)})
        before = alarm.MonitorState(90, {42: 100, 43: 4})
        result = alarm.evaluate_snapshot(before, snap, (42, 43))
        self.assertEqual(result.alerts, ("New issue #91", "1 new comment on issue #43"))
        self.assertEqual(result.state.comment_ids, {42: 100, 43: 5})

    def test_malformed_history_does_not_create_baseline(self):
        self.http.side_effect = [
            *login(), table(41), reply({"draftedComments": []}),
            reply({"historyEvents": [{"record": {"commentId": True}}]}),
        ]
        snap, errors = alarm.fetch_snapshot(self.client, (42, 43))
        self.assertEqual(len(errors), 2)
        self.assertEqual(snap.comment_ids, {})

    def test_layout_header_and_session_expiry_during_history(self):
        page, _, signed_in = login()
        layout = reply(b"", headers={"X-CSRF-Token": "header-token"})
        self.http.side_effect = [
            page, layout, signed_in, table(99),
            reply({"redirect": {"redirect_path": BASE + "/users/sign_in?flash=test"}}),
            *login(), reply({"historyEvents": [{"record": {"commentId": 155}}]}),
        ]
        snap, errors = alarm.fetch_snapshot(self.client, (42,))
        self.assertFalse(errors)
        self.assertEqual(snap, alarm.RemoteSnapshot(99, {42: (155,)}))
        self.assertEqual(self.http.call_args_list[2].args[0].get_header("X-csrf-token"), "header-token")
