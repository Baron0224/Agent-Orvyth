"""Delivery failures cannot remove notifications or leak credentials."""
import io
import json
from pathlib import Path
import tempfile
import threading
import time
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

    def test_four_categories_only_and_plain_language(self):
        for kind, text in [('reminder', '喝水'), ('sell', '策略信号：卖出 600000 100股（规则：止损；模拟仓）'),
                           ('brief', '简报生成：收盘简报\n沪深300：+1.20%；来源时间旧\n纳斯达克100：-0.30%；来源时间旧'),
                           ('xianyu', '闲鱼捡漏：王国之泪 ¥168（阈值 ¥170）\nhttps://www.goofish.com/item?id=854952950207')]:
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

    def test_failure_preserves_notification_and_waits_for_retry_window(self):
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
            self.assertEqual(db.execute('SELECT state FROM server_push_attempts').fetchone()[0], 'retry_wait')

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
        self.assertIsNone(push.NoRedirect().redirect_request(None, None, None, None, None))
        opener.open.return_value.__enter__.return_value = io.BytesIO(b'{"code":1}')
        with patch.dict('os.environ', {push.KEY_ENV: 'SCTsynthetic'}), patch.object(push.urllib.request, 'build_opener', return_value=opener):
            with self.assertRaises(RuntimeError):
                push.send('标题', '正文')


class WechatFirstPushTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / 'test.sqlite3')
        self.owner = 'synthetic-owner'
        with self.store.connect() as db:
            db.execute("CREATE TABLE server_notifications (id INTEGER PRIMARY KEY, owner TEXT, content TEXT, triggered REAL, read INTEGER DEFAULT 0, kind TEXT DEFAULT 'other')")

    def add(self, kind='reminder', content='喝水'):
        with self.store.connect() as db:
            return db.execute('INSERT INTO server_notifications(owner,content,triggered,kind) VALUES (?,?,0,?)',
                              (self.owner, content, kind)).lastrowid

    def test_wechat_success_skips_serverchan_and_keeps_notification(self):
        push.prepare(self.store, self.owner)
        notification_id = self.add()
        wechat = Mock()
        wechat.try_push.return_value = True
        sender = Mock()
        self.assertEqual(push.deliver_one(self.store, self.owner, notification_id, sender, wechat), 'accepted')
        sender.assert_not_called()
        wechat.try_push.assert_called_once_with(*push.message('reminder', '喝水'))
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT state FROM server_push_attempts').fetchone()[0], 'accepted')
            self.assertEqual(db.execute('SELECT count(*) FROM server_notifications').fetchone()[0], 1)

    def test_wechat_decline_falls_back_to_serverchan(self):
        push.prepare(self.store, self.owner)
        notification_id = self.add()
        wechat = Mock()
        wechat.try_push.return_value = False
        sender = Mock()
        self.assertEqual(push.deliver_one(self.store, self.owner, notification_id, sender, wechat), 'accepted')
        sender.assert_called_once()

    def test_wechat_exception_never_loses_notification(self):
        push.prepare(self.store, self.owner)
        notification_id = self.add()
        wechat = Mock()
        wechat.try_push.side_effect = RuntimeError('SYNTHETIC_WECHAT_ERROR')
        sender = Mock()
        with self.assertLogs('orvyth.push', level='WARNING') as logs:
            self.assertEqual(push.deliver_one(self.store, self.owner, notification_id, sender, wechat), 'accepted')
        self.assertNotIn('SYNTHETIC_WECHAT_ERROR', '\n'.join(logs.output))
        sender.assert_called_once()
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM server_notifications').fetchone()[0], 1)

    def test_both_channels_failing_queues_retry_without_immediate_resend(self):
        push.prepare(self.store, self.owner)
        notification_id = self.add()
        wechat = Mock()
        wechat.try_push.return_value = False
        sender = Mock(side_effect=OSError('SYNTHETIC'))
        self.assertEqual(push.deliver_one(self.store, self.owner, notification_id, sender, wechat), 'retry_wait')
        self.assertEqual(push.deliver_one(self.store, self.owner, notification_id, sender, wechat), 'duplicate')
        self.assertEqual(sender.call_count, 1)
        self.assertEqual(wechat.try_push.call_count, 1)

    def test_process_passes_channel_and_no_channel_keeps_old_behavior(self):
        push.prepare(self.store, self.owner)
        self.add()
        wechat = Mock()
        wechat.try_push.return_value = True
        sender = Mock()
        push.process(self.store, self.owner, sender, wechat)
        sender.assert_not_called()
        self.add('sell', '策略信号：卖出 600000 100股')
        push.process(self.store, self.owner, sender)
        self.assertEqual(sender.call_count, 1)


class RetryQueueTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / 'test.sqlite3')
        self.owner = 'synthetic-owner'
        with self.store.connect() as db:
            db.execute("CREATE TABLE server_notifications (id INTEGER PRIMARY KEY, owner TEXT, content TEXT, triggered REAL, read INTEGER DEFAULT 0, kind TEXT DEFAULT 'other')")
        push.prepare(self.store, self.owner)

    def add(self, kind='reminder', content='喝水'):
        with self.store.connect() as db:
            return db.execute('INSERT INTO server_notifications(owner,content,triggered,kind) VALUES (?,?,0,?)',
                              (self.owner, content, kind)).lastrowid

    def state(self, notification_id):
        with self.store.connect() as db:
            return db.execute('SELECT state,retries FROM server_push_attempts WHERE notification_id=?', (notification_id,)).fetchone()

    def test_retry_fires_after_interval_and_accepts(self):
        notification_id = self.add()
        sender = Mock(side_effect=[OSError('SYNTHETIC'), None])
        push.process(self.store, self.owner, sender)
        self.assertEqual(self.state(notification_id)['state'], 'retry_wait')
        push.process(self.store, self.owner, sender, now=time.time() + push.RETRY_SECONDS + 1)
        self.assertEqual(sender.call_count, 2)
        row = self.state(notification_id)
        self.assertEqual(row['state'], 'accepted')
        self.assertEqual(row['retries'], 1)

    def test_retry_stops_after_six_attempts_and_keeps_notification(self):
        notification_id = self.add()
        sender = Mock(side_effect=OSError('SYNTHETIC'))
        push.process(self.store, self.owner, sender)
        for i in range(push.MAX_RETRIES):
            push.process(self.store, self.owner, sender, now=time.time() + push.RETRY_SECONDS * (i + 1) + 1)
        self.assertEqual(sender.call_count, 1 + push.MAX_RETRIES)
        row = self.state(notification_id)
        self.assertEqual(row['state'], 'failed')
        self.assertEqual(row['retries'], push.MAX_RETRIES)
        push.process(self.store, self.owner, sender, now=time.time() + 10 * push.RETRY_SECONDS)
        self.assertEqual(sender.call_count, 1 + push.MAX_RETRIES)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM server_notifications').fetchone()[0], 1)

    def test_accepted_is_never_repushed(self):
        self.add()
        sender = Mock()
        push.process(self.store, self.owner, sender)
        push.process(self.store, self.owner, sender, now=time.time() + 100000)
        self.assertEqual(sender.call_count, 1)

    def test_throttle_enforces_minimum_gap_between_sends(self):
        clock = [0.0]
        slept = []
        throttle = push.Throttle(interval=4.0, clock=lambda: clock[0], sleep=lambda s: slept.append(s))
        first = self.add()
        second = self.add()
        sender = Mock()
        push.deliver_one(self.store, self.owner, first, sender, throttle=throttle)
        clock[0] = 1.0
        push.deliver_one(self.store, self.owner, second, sender, throttle=throttle)
        self.assertEqual(len(slept), 1)
        self.assertAlmostEqual(slept[0], 3.0)
        clock[0] = 10.0
        third = self.add()
        push.deliver_one(self.store, self.owner, third, sender, throttle=throttle)
        self.assertEqual(len(slept), 1)
        self.assertEqual(sender.call_count, 3)

    def test_throttle_counts_wechat_fallback_as_one_push(self):
        clock = [0.0]
        slept = []
        throttle = push.Throttle(interval=4.0, clock=lambda: clock[0], sleep=lambda s: slept.append(s))
        wechat = Mock()
        wechat.try_push.return_value = False
        sender = Mock()
        first = self.add()
        second = self.add()
        push.deliver_one(self.store, self.owner, first, sender, wechat, throttle=throttle)
        clock[0] = 0.5
        push.deliver_one(self.store, self.owner, second, sender, wechat, throttle=throttle)
        self.assertEqual(sender.call_count, 2)
        self.assertEqual(len(slept), 1)
        self.assertAlmostEqual(slept[0], 3.5)


class XianyuBurstTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / 'test.sqlite3')
        self.owner = 'synthetic-owner'
        with self.store.connect() as db:
            db.execute("CREATE TABLE server_notifications (id INTEGER PRIMARY KEY, owner TEXT, content TEXT, triggered REAL, read INTEGER DEFAULT 0, kind TEXT DEFAULT 'other')")
        push.prepare(self.store, self.owner)
        self.closed_bucket = int(time.time()) // 60 - 2

    def add_xianyu(self, price, item_id, triggered=None):
        content = f'闲鱼捡漏：王国之泪 ¥{price}（阈值 ¥170）\nhttps://www.goofish.com/item?id={item_id}'
        if triggered is None:
            triggered = self.closed_bucket * 60 + 10
        with self.store.connect() as db:
            return db.execute('INSERT INTO server_notifications(owner,content,triggered,kind) VALUES (?,?,?,?)',
                              (self.owner, content, triggered, 'xianyu')).lastrowid

    def states(self):
        with self.store.connect() as db:
            return dict(db.execute('SELECT notification_id,state FROM server_push_attempts').fetchall())

    def test_burst_over_three_coalesces_into_one_summary(self):
        ids = [self.add_xianyu(168, '111'), self.add_xianyu(150, '222'),
               self.add_xianyu(160, '333'), self.add_xianyu(155, '444')]
        sender = Mock()
        push.process(self.store, self.owner, sender)
        self.assertEqual(sender.call_count, 1)
        title, body = sender.call_args.args
        self.assertEqual(title, 'Orvyth：闲鱼捡漏 4 条')
        self.assertIn('本轮 4 条新捡漏，最低 ¥150', body)
        self.assertIn('https://www.goofish.com/item?id=222', body)
        self.assertTrue(body.endswith('详情打开 Orvyth 看'))
        states = self.states()
        self.assertEqual(states[ids[0]], 'accepted')
        self.assertEqual([states[i] for i in ids[1:]], ['merged'] * 3)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM server_notifications WHERE read=0').fetchone()[0], 4)

    def test_burst_summary_goes_through_wechat_first(self):
        for price, item_id in [(168, '111'), (150, '222'), (160, '333'), (155, '444')]:
            self.add_xianyu(price, item_id)
        wechat = Mock()
        wechat.try_push.return_value = True
        sender = Mock()
        push.process(self.store, self.owner, sender, wechat)
        sender.assert_not_called()
        wechat.try_push.assert_called_once()
        title, body = wechat.try_push.call_args.args
        self.assertEqual(title, 'Orvyth：闲鱼捡漏 4 条')

    def test_three_or_fewer_push_individually(self):
        for price, item_id in [(168, '111'), (150, '222'), (160, '333')]:
            self.add_xianyu(price, item_id)
        sender = Mock()
        push.process(self.store, self.owner, sender)
        self.assertEqual(sender.call_count, 3)
        self.assertEqual(sorted(self.states().values()), ['accepted'] * 3)

    def test_open_minute_is_deferred_then_flushed_as_summary(self):
        now = time.time()
        for price, item_id in [(168, '111'), (150, '222'), (160, '333'), (155, '444')]:
            self.add_xianyu(price, item_id, triggered=now)
        sender = Mock()
        push.process(self.store, self.owner, sender, now=now)
        sender.assert_not_called()
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT last_id FROM server_push_cursor').fetchone()[0], 0)
        push.process(self.store, self.owner, sender, now=(int(now) // 60 + 1) * 60 + 1)
        self.assertEqual(sender.call_count, 1)
        self.assertIn('4 条', sender.call_args.args[0])

    def test_other_kinds_are_neither_merged_nor_deferred(self):
        now = time.time()
        with self.store.connect() as db:
            for i in range(4):
                db.execute('INSERT INTO server_notifications(owner,content,triggered,kind) VALUES (?,?,?,?)',
                           (self.owner, '喝水', now, 'reminder'))
        sender = Mock()
        push.process(self.store, self.owner, sender, now=now)
        self.assertEqual(sender.call_count, 4)

    def test_open_xianyu_bucket_does_not_block_other_kinds(self):
        now = time.time()
        self.add_xianyu(168, '111', triggered=now)
        with self.store.connect() as db:
            db.execute('INSERT INTO server_notifications(owner,content,triggered,kind) VALUES (?,?,?,?)',
                       (self.owner, '喝水', now, 'reminder'))
        sender = Mock()
        push.process(self.store, self.owner, sender, now=now)
        self.assertEqual(sender.call_count, 1)
        self.assertEqual(sender.call_args.args[0], 'Orvyth：提醒到时间了')
        push.process(self.store, self.owner, sender, now=now)
        self.assertEqual(sender.call_count, 1)

    def test_summary_failure_retries_as_summary_and_merged_never_repush(self):
        ids = [self.add_xianyu(168, '111'), self.add_xianyu(150, '222'),
               self.add_xianyu(160, '333'), self.add_xianyu(155, '444')]
        sender = Mock(side_effect=[OSError('SYNTHETIC'), None])
        push.process(self.store, self.owner, sender)
        states = self.states()
        self.assertEqual(states[ids[0]], 'retry_wait')
        self.assertEqual([states[i] for i in ids[1:]], ['merged'] * 3)
        push.process(self.store, self.owner, sender, now=time.time() + push.RETRY_SECONDS + 1)
        self.assertEqual(sender.call_count, 2)
        for call in sender.call_args_list:
            self.assertEqual(call.args[0], 'Orvyth：闲鱼捡漏 4 条')
        states = self.states()
        self.assertEqual(states[ids[0]], 'accepted')
        self.assertEqual([states[i] for i in ids[1:]], ['merged'] * 3)

    def test_late_arrivals_in_closed_burst_minute_join_without_second_push(self):
        ids = [self.add_xianyu(168, '111'), self.add_xianyu(150, '222'),
               self.add_xianyu(160, '333'), self.add_xianyu(155, '444')]
        sender = Mock()
        push.process(self.store, self.owner, sender)
        self.assertEqual(sender.call_count, 1)
        late = self.add_xianyu(140, '555')
        with self.store.connect() as db:
            db.execute('UPDATE server_push_cursor SET last_id=?', (ids[0] - 1,))
        push.process(self.store, self.owner, sender)
        self.assertEqual(sender.call_count, 1)
        self.assertEqual(self.states()[late], 'merged')


class SameBatchFixtureTests(unittest.TestCase):
    """Fixture for the observed missing attempt row (production notification 39)."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / 'test.sqlite3')
        self.owner = 'synthetic-owner'
        with self.store.connect() as db:
            db.execute("CREATE TABLE server_notifications (id INTEGER PRIMARY KEY, owner TEXT, content TEXT, triggered REAL, read INTEGER DEFAULT 0, kind TEXT DEFAULT 'other')")
        push.prepare(self.store, self.owner)

    def test_same_batch_two_notifications_both_get_attempts(self):
        with self.store.connect() as db:
            db.execute('INSERT INTO server_notifications(owner,content,triggered,kind) VALUES (?,?,0,?)',
                       (self.owner, '喝水', 'reminder'))
            db.execute('INSERT INTO server_notifications(owner,content,triggered,kind) VALUES (?,?,0,?)',
                       (self.owner, '策略信号：卖出 600000 100股', 'sell'))
        sender = Mock()
        push.process(self.store, self.owner, sender)
        with self.store.connect() as db:
            ids = [r[0] for r in db.execute('SELECT id FROM server_notifications ORDER BY id')]
            attempted = {r[0] for r in db.execute('SELECT notification_id FROM server_push_attempts')}
        self.assertEqual(len(ids), 2)
        self.assertEqual(attempted, set(ids))
        self.assertEqual(sender.call_count, 2)

    def test_concurrent_intake_and_push_never_skips_a_notification(self):
        stop = threading.Event()
        errors = []

        def pusher():
            sender = Mock()
            while not stop.is_set():
                try:
                    push.process(self.store, self.owner, sender)
                except Exception as error:
                    errors.append(error)
                    return
                time.sleep(0.005)

        def inserter(index):
            for i in range(5):
                with self.store.connect() as db:
                    db.execute('INSERT INTO server_notifications(owner,content,triggered,kind) VALUES (?,?,0,?)',
                               (self.owner, f'喝水{index}-{i}', 'reminder'))

        thread = threading.Thread(target=pusher)
        thread.start()
        workers = [threading.Thread(target=inserter, args=(i,)) for i in range(8)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        time.sleep(0.1)
        stop.set()
        thread.join()
        self.assertEqual(errors, [])
        push.process(self.store, self.owner, Mock())
        with self.store.connect() as db:
            ids = {r[0] for r in db.execute('SELECT id FROM server_notifications')}
            attempted = {r[0] for r in db.execute('SELECT notification_id FROM server_push_attempts')}
        self.assertEqual(len(ids), 40)
        self.assertEqual(attempted, ids)


if __name__ == '__main__':
    unittest.main()