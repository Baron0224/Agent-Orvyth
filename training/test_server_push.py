"""Delivery failures cannot remove notifications or leak credentials."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from browser_store import Store
from stock_module import Stocks
import server_push as push


class PushTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / 'test.sqlite3')
        self.owner = 'synthetic-owner'
        with self.store.connect() as db:
            db.execute("CREATE TABLE server_notifications (id INTEGER PRIMARY KEY, owner TEXT, content TEXT, triggered REAL, read INTEGER DEFAULT 0, kind TEXT DEFAULT 'other')")

    def add(self, kind, content='合成事件', owner=None):
        with self.store.connect() as db:
            return db.execute('INSERT INTO server_notifications(owner,content,triggered,kind) VALUES (?,?,0,?)',
                              (owner or self.owner, content, kind)).lastrowid

    def test_three_categories_only_and_plain_language(self):
        for kind, text in [('reminder', '喝水'), ('sell', '策略信号：卖出 600000 100股（规则：止损；模拟仓）'),
                           ('brief', '简报生成：收盘简报\n沪深300：+1.20%；来源时间旧\n纳斯达克100：-0.30%；来源时间旧')]:
            title, body = push.message(kind, text)
            self.assertNotIn('\n', title)
            self.assertTrue(body.endswith('详情打开 Orvyth 看'))
            self.assertLessEqual(len(body.splitlines()), 3)
        for kind in ('buy', 'other', 'screen', 'index'):
            self.assertIsNone(push.message(kind, 'not forwarded'))

    def test_existing_history_is_not_replayed_and_read_does_not_cancel_delivery(self):
        self.add('brief')
        push.prepare(self.store, self.owner)
        current = self.add('reminder')
        self.add('sell', owner='other')
        self.add('other')
        with self.store.connect() as db:
            db.execute('UPDATE server_notifications SET read=1 WHERE id=?', (current,))
        sender = Mock()
        push.process(self.store, self.owner, sender)
        push.prepare(self.store, self.owner)
        push.process(self.store, self.owner, sender)
        self.assertEqual(sender.call_count, 1)

    def test_failure_preserves_notification_and_is_not_retried_or_logged_verbatim(self):
        push.prepare(self.store, self.owner)
        notification_id = self.add('reminder')
        sender = Mock(side_effect=OSError('SYNTHETIC_PRIVATE_ERROR'))
        with self.assertLogs('orvyth.push', level='WARNING') as logs:
            push.process(self.store, self.owner, sender)
        self.assertNotIn('SYNTHETIC_PRIVATE_ERROR', '\n'.join(logs.output))
        push.process(self.store, self.owner, sender)
        self.assertEqual(sender.call_count, 1)
        self.assertEqual(push.deliver_one(self.store, self.owner, notification_id, sender), 'duplicate')
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM server_notifications').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT state FROM server_push_attempts').fetchone()[0], 'failed')

    def test_stock_event_classification_and_dedup(self):
        stocks = Stocks(self.store, self.owner)
        events = [('a', '简报生成：收盘简报', '2026-11-30'),
                  ('b', '策略信号：卖出 600000 100股', '2026-11-30'),
                  ('c', '策略信号：买入 600001 100股', '2026-11-30'),
                  ('d', '指数异动：合成输入', '2026-11-30')]
        self.assertEqual(stocks.ingest_events(events), 4)
        self.assertEqual(stocks.ingest_events(events), 0)
        with self.store.connect() as db:
            self.assertEqual([r[0] for r in db.execute('SELECT kind FROM server_notifications ORDER BY id')], ['brief', 'sell', 'other', 'other'])

    def test_send_requires_api_acceptance_and_blocks_redirects(self):
        opener = Mock()
        opener.open.return_value.__enter__ = Mock(return_value=io.BytesIO(b'{"code":0}'))
        opener.open.return_value.__exit__ = Mock()
        with patch.dict('os.environ', {push.KEY_ENV: 'SCTsynthetic'}), patch.object(push.urllib.request, 'build_opener', return_value=opener):
            push.send('标题', '正文')
            request = opener.open.call_args.args[0]
            self.assertEqual(request.get_method(), 'POST')
            self.assertNotIn('SCTsynthetic', request.data.decode())
        self.assertIsNone(push.NoRedirect().redirect_request(None, None, None, None, None, None))
        opener.open.return_value.__enter__.return_value = io.BytesIO(b'{"code":1}')
        with patch.dict('os.environ', {push.KEY_ENV: 'SCTsynthetic'}), patch.object(push.urllib.request, 'build_opener', return_value=opener):
            with self.assertRaises(RuntimeError):
                push.send('标题', '正文')


if __name__ == '__main__':
    unittest.main()
