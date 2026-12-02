"""Xianyu intake: token gate, idempotent ledger/notification, env-off zero diff."""
import http.client
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from browser_store import Store
from chat_web import ChatServer
import server_push as push
import xianyu_intake as intake


def alert_payload(item_id='854952950207', **over):
    base = dict(item_id=item_id, title='塞尔达王国之泪卡带 现货', price=168,
                game='王国之泪', threshold=170,
                link=f'https://www.goofish.com/item?id={item_id}',
                discovered_at='2026-12-02T21:00:00+08:00')
    base.update(over)
    return base


class IntakeUnitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / 'test.sqlite3')
        self.owner = 'synthetic-owner'
        self.ledger = Path(temp.name) / 'xianyu-alerts.jsonl'
        with self.store.connect() as db:
            db.execute("CREATE TABLE server_notifications (id INTEGER PRIMARY KEY, owner TEXT, content TEXT, triggered REAL, read INTEGER DEFAULT 0, kind TEXT DEFAULT 'other')")

    def notifications(self):
        with self.store.connect() as db:
            return db.execute('SELECT content,kind FROM server_notifications ORDER BY id').fetchall()

    def ledger_lines(self):
        if not self.ledger.exists():
            return []
        return [json.loads(line) for line in self.ledger.read_text(encoding='utf-8').splitlines() if line.strip()]

    def test_record_writes_ledger_and_notification_once(self):
        result = intake.record_alert(self.store, self.owner, alert_payload(), self.ledger)
        self.assertFalse(result['duplicate'])
        rows = self.notifications()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['kind'], 'xianyu')
        self.assertIn('王国之泪', rows[0]['content'])
        self.assertIn('¥168', rows[0]['content'])
        self.assertIn('https://www.goofish.com/item?id=854952950207', rows[0]['content'])
        lines = self.ledger_lines()
        self.assertEqual(len(lines), 1)
        for field in ('item_id', 'title', 'price', 'game', 'threshold', 'link', 'discovered_at', 'uploaded_at'):
            self.assertIn(field, lines[0])
        self.assertEqual(lines[0]['discovered_at'], '2026-12-02T21:00:00+08:00')
        self.assertTrue(lines[0]['uploaded_at'].endswith('+08:00'))

    def test_duplicate_id_is_idempotent(self):
        intake.record_alert(self.store, self.owner, alert_payload(), self.ledger)
        again = intake.record_alert(self.store, self.owner, alert_payload(price=150), self.ledger)
        self.assertTrue(again['duplicate'])
        self.assertEqual(len(self.notifications()), 1)
        self.assertEqual(len(self.ledger_lines()), 1)
        self.assertEqual(self.ledger_lines()[0]['price'], 168)

    def test_ledger_self_heals_when_line_missing(self):
        intake.record_alert(self.store, self.owner, alert_payload(), self.ledger)
        self.ledger.unlink()
        again = intake.record_alert(self.store, self.owner, alert_payload(), self.ledger)
        self.assertTrue(again['duplicate'])
        self.assertEqual(len(self.notifications()), 1)
        self.assertEqual(len(self.ledger_lines()), 1)

    def test_validation_rejects_bad_payloads(self):
        bad = [alert_payload(item_id='abc'), alert_payload(item_id=''), alert_payload(price=0),
               alert_payload(price=-5), alert_payload(price=True), alert_payload(price='168'),
               alert_payload(threshold=0), alert_payload(title=''), alert_payload(game=''),
               alert_payload(link='https://evil.com/item?id=854952950207'),
               alert_payload(link='http://www.goofish.com/item?id=854952950207'),
               alert_payload(link='https://www.goofish.com/item?id=999'),
               alert_payload(discovered_at='not-a-date'),
               alert_payload(discovered_at='2026-12-02T21:00:00'), 'not a dict']
        for payload in bad:
            with self.assertRaises(ValueError):
                intake.record_alert(self.store, self.owner, payload, self.ledger)
        self.assertEqual(self.notifications(), [])
        self.assertEqual(self.ledger_lines(), [])

    def test_different_ids_append(self):
        intake.record_alert(self.store, self.owner, alert_payload('111'), self.ledger)
        intake.record_alert(self.store, self.owner, alert_payload('222'), self.ledger)
        self.assertEqual(len(self.notifications()), 2)
        self.assertEqual([line['item_id'] for line in self.ledger_lines()], ['111', '222'])

    def test_push_category_registered_and_wechat_first(self):
        intake.record_alert(self.store, self.owner, alert_payload(), self.ledger)
        content = self.notifications()[0]['content']
        title, body = push.message('xianyu', content)
        self.assertIn('王国之泪', title)
        self.assertIn('¥168', title)
        self.assertNotIn('\n', title)
        self.assertIn('https://www.goofish.com/item?id=854952950207', body)
        self.assertTrue(body.endswith('详情打开 Orvyth 看'))
        self.assertLessEqual(len(body.splitlines()), 3)
        push.prepare(self.store, self.owner)
        with self.store.connect() as db:
            notification_id = db.execute('SELECT id FROM server_notifications').fetchone()[0]
        wechat = Mock()
        wechat.try_push.return_value = True
        sender = Mock()
        self.assertEqual(push.deliver_one(self.store, self.owner, notification_id, sender, wechat), 'accepted')
        sender.assert_not_called()
        wechat.try_push.assert_called_once_with(title, body)


class IntakeHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.password = secrets.token_urlsafe(32)
        self.token = secrets.token_urlsafe(32)
        self.environment = patch.dict(os.environ, {'ORVYTH_SERVER': '1', 'ORVYTH_ACCESS_PASSWORD': self.password,
                                                   'ORVYTH_LOGIN_LOCK_SECONDS': '1', 'ORVYTH_LOGIN_MAX_FAILURES': '5'})
        self.environment.start()
        self.no_local = patch('chat_web.LocalChat', side_effect=AssertionError('local model invoked'))
        self.no_local.start()
        self.server = ChatServer(0, db_path=Path(self.temp.name) / 'browser.sqlite3')
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join()
        self.no_local.stop(); self.environment.stop(); self.temp.cleanup()

    def raw(self, method, path, headers, body=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
        conn.request(method, path, body, headers)
        response = conn.getresponse(); data = response.read().decode(); status = response.status
        conn.close(); return status, data

    def post_alert(self, payload, token=None, extra=None):
        headers = {'Content-Type': 'application/json'}
        if token is not None:
            headers['Authorization'] = 'Bearer ' + token
        headers.update(extra or {})
        return self.raw('POST', '/api/xianyu/alerts', headers, json.dumps(payload))

    def cookie(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
        conn.request('POST', '/login', urlencode({'password': self.password}),
                     {'Origin': self.server.origin, 'Content-Type': 'application/x-www-form-urlencoded'})
        response = conn.getresponse(); response.read()
        value = response.getheader('Set-Cookie').split(';')[0]
        conn.close(); return value

    def enable(self, token=None):
        self.server.xianyu_enabled = True
        self.server.xianyu_token = self.token if token is None else token

    def test_env_off_zero_diff_with_unknown_route(self):
        self.assertFalse(self.server.xianyu_enabled)
        for path in ('/api/xianyu/alerts', '/api/bogus-nonexistent'):
            status, _ = self.raw('POST', path, {'Content-Type': 'application/json'}, '{}')
            self.assertEqual(status, 403)
        for path in ('/api/xianyu/alerts', '/api/bogus-nonexistent'):
            status, data = self.raw('POST', path, {'Content-Type': 'application/json', 'Origin': self.server.origin}, '{}')
            self.assertEqual(status, 401)
            self.assertIn('请先登录', data)
        cookie = self.cookie()
        for path in ('/api/xianyu/alerts', '/api/bogus-nonexistent'):
            status, data = self.raw('POST', path, {'Content-Type': 'application/json', 'Cookie': cookie, 'Origin': self.server.origin}, '{}')
            self.assertEqual(status, 404)
            self.assertIn('接口不存在', data)
        self.assertFalse((self.server.store.path.parent / 'xianyu-alerts.jsonl').exists())

    def test_token_gate_none_wrong_right_and_unconfigured(self):
        self.enable(token='')
        self.assertEqual(self.post_alert(alert_payload(), token=self.token)[0], 503)
        self.enable()
        self.assertEqual(self.post_alert(alert_payload())[0], 401)
        self.assertEqual(self.post_alert(alert_payload(), token='wrong')[0], 401)
        status, data = self.post_alert(alert_payload(), token=self.token)
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(data)['duplicate'])
        self.assertNotIn(self.token, data)
        self.assertNotIn('wrong', self.post_alert(alert_payload(), token='wrong')[1])

    def test_bearer_exempt_from_origin_and_cookie_checks(self):
        self.enable()
        for extra in ({}, {'Origin': 'https://chatgpt.com'}, {'Cookie': 'orvyth_access=bogus', 'Sec-Fetch-Site': 'cross-site'}):
            status, data = self.post_alert(alert_payload(item_id='777'), token=self.token, extra=extra)
            self.assertEqual(status, 200)
            self.assertNotIn(self.token, data)

    def test_http_duplicate_id_single_notification_and_ledger_line(self):
        self.enable()
        first = self.post_alert(alert_payload(), token=self.token)
        second = self.post_alert(alert_payload(), token=self.token)
        self.assertEqual(first[0], 200)
        self.assertEqual(second[0], 200)
        self.assertFalse(json.loads(first[1])['duplicate'])
        self.assertTrue(json.loads(second[1])['duplicate'])
        with self.server.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM server_notifications WHERE kind='xianyu'").fetchone()[0], 1)
        ledger = self.server.store.path.parent / 'xianyu-alerts.jsonl'
        self.assertEqual(len(ledger.read_text(encoding='utf-8').strip().splitlines()), 1)

    def test_oversize_and_invalid_body_rejected(self):
        self.enable()
        big = json.dumps(alert_payload(title='x' * (intake.MAX_BODY_BYTES + 100)))
        try:
            status, _ = self.raw('POST', '/api/xianyu/alerts',
                                 {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + self.token}, big)
            self.assertEqual(status, 400)
        except (ConnectionAbortedError, ConnectionResetError, http.client.RemoteDisconnected):
            pass  # 服务端拒绝超大请求体并断开，等同于不接受。
        self.assertEqual(self.post_alert(alert_payload(price=-1), token=self.token)[0], 400)
        self.assertEqual(self.post_alert(alert_payload(item_id='abc'), token=self.token)[0], 400)
        with self.server.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM server_notifications').fetchone()[0], 0)

    def test_env_on_wiring_from_environment(self):
        with patch.dict(os.environ, {'ORVYTH_XIANYU_INTAKE': '1', 'ORVYTH_XIANYU_TOKEN': self.token}):
            other = ChatServer(0, db_path=Path(self.temp.name) / 'wired.sqlite3')
            try:
                self.assertTrue(other.xianyu_enabled)
                self.assertEqual(other.xianyu_token, self.token)
                self.assertEqual(other.xianyu_ledger, other.store.path.parent / 'xianyu-alerts.jsonl')
            finally:
                other.server_close()
        with patch.dict(os.environ, {'ORVYTH_XIANYU_INTAKE': '0', 'ORVYTH_XIANYU_TOKEN': self.token}):
            other = ChatServer(0, db_path=Path(self.temp.name) / 'off.sqlite3')
            try:
                self.assertFalse(other.xianyu_enabled)
                self.assertEqual(other.xianyu_token, '')
            finally:
                other.server_close()


if __name__ == '__main__':
    unittest.main()