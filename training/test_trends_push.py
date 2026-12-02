"""Trends push fixtures: one dated push from the real ledger, never an old or empty board."""
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import threading
import types
import unittest
from unittest.mock import Mock

from browser_store import Store
from stock_module import Stocks
from stock_prices import CN
from stock_strategy import Engine, Ledger
from stock_trends import backfill as trends_backfill
import server_push as push
from stock_runtime import evaluate_day

NOW = datetime(2026, 11, 27, 16, tzinfo=CN)
FORBIDDEN = ('推荐', '会涨', '可买', '值得关注')


def bars(end, close=100, volume=1):
    return [dict(date=(end - timedelta(days=60 - i)).date().isoformat(), open=close, close=close,
                 high=close, low=close, volume=volume) for i in range(61)]


class FakePrices:
    def __init__(self, end):
        self.end = end
        self.future = []

    def get(self, code, now=None):
        return bars(self.end)

    def raw(self, code, now=None):
        return [dict(r, close=1000) for r in bars(self.end)] + self.future


class TrendsPushTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / 'test.sqlite3')
        self.owner = 'synthetic-owner'
        with self.store.connect() as db:
            db.execute("CREATE TABLE server_notifications (id INTEGER PRIMARY KEY, owner TEXT, content TEXT, triggered REAL, read INTEGER DEFAULT 0, kind TEXT DEFAULT 'other')")
        self.ledger = Ledger(Path(temp.name) / 'ledger.jsonl', fixture=True)
        self.prices = FakePrices(NOW)
        self.engine = Engine(self.ledger, self.prices)
        self.stocks = Stocks(self.store, self.owner, root=temp.name)
        self.screen = {'as_of': NOW.date().isoformat(),
                       'text': '\n'.join(f'60000{i} 样本{i}' for i in range(6))}
        self.stocks.data = types.SimpleNamespace(latest=lambda kind: self.screen)
        self.server = types.SimpleNamespace(stock_engine=self.engine, stocks=self.stocks,
                                            stock_evaluation_lock=threading.Lock())
        push.prepare(self.store, self.owner)

    def seed_done(self, when):
        for kind in ('evaluation_start', 'evaluation_done', 'observation_done'):
            self.engine.event(kind, when)

    def run_batch(self, when):
        self.server.stock_evaluation_lock.acquire()
        evaluate_day(self.server, when)
        self.assertFalse(self.server.stock_evaluation_lock.locked())

    def notifications(self, kind='trends'):
        with self.store.connect() as db:
            return db.execute('SELECT id,content FROM server_notifications WHERE owner=? AND kind=? ORDER BY id',
                              (self.owner, kind)).fetchall()

    def board(self, day):
        return next(r for r in reversed(self.ledger.rows()) if r['kind'] == 'trend_board' and r['date'] == day)

    def test_board_generates_exactly_one_trends_push_matching_ledger(self):
        self.seed_done(NOW)
        self.run_batch(NOW)
        rows = self.notifications()
        self.assertEqual(len(rows), 1)
        board = self.board(NOW.date().isoformat())
        self.assertEqual(len(board['entries']), 6)
        sender = Mock()
        push.process(self.store, self.owner, sender)
        self.assertEqual(sender.call_count, 1)
        title, body = sender.call_args.args
        self.assertEqual(title, '今日趋势榜')
        lines = body.splitlines()
        self.assertEqual(lines[:5], [f"{r['code']} {r['name']} {r['score']:.2f}" for r in board['entries'][:5]])
        self.assertEqual(lines[5], '累计样本 0；回填积累中')
        self.assertEqual(lines[6], '按公开公式给技术面打分排名 · 不是涨跌预测')
        self.assertEqual(lines[7], '详情打开 Orvyth 看 ' + push.STOCKS_URL)
        self.assertEqual(len(lines), 8)
        for word in FORBIDDEN:
            self.assertNotIn(word, body)
            self.assertNotIn(word, rows[0]['content'])

    def test_empty_board_is_not_pushed(self):
        self.seed_done(NOW)
        self.prices.get = lambda code, now=None: bars(NOW) if code == '000300' else bars(NOW)[-10:]
        self.run_batch(NOW)
        self.assertEqual(self.board(NOW.date().isoformat())['entries'], [])
        self.assertEqual(self.notifications(), [])

    def test_failed_evaluation_is_not_pushed(self):
        self.screen = dict(self.screen, as_of=(NOW - timedelta(days=1)).date().isoformat())
        self.run_batch(NOW)
        self.assertEqual(self.notifications(), [])
        self.assertFalse(any(r['kind'] == 'trend_board' for r in self.ledger.rows()))

    def test_old_board_is_never_pushed_as_today(self):
        self.seed_done(NOW)
        yesterday = NOW - timedelta(days=1)
        self.engine.event('trend_board', yesterday, entries=[dict(code='600000', name='样本', rank=1, score=88.0)],
                          skips=[], universe_count=1, policy={'horizons': (1, 3, 5)})
        self.prices.end = yesterday
        self.run_batch(NOW)
        self.assertEqual(self.notifications(), [])

    def test_same_day_rerun_keeps_single_push(self):
        self.seed_done(NOW)
        self.run_batch(NOW)
        self.run_batch(NOW)
        self.run_batch(NOW + timedelta(minutes=5))
        self.assertEqual(len(self.notifications()), 1)
        sender = Mock()
        push.process(self.store, self.owner, sender)
        push.process(self.store, self.owner, sender)
        self.assertEqual(sender.call_count, 1)

    def test_record_line_numbers_match_ledger_backfill(self):
        self.seed_done(NOW)
        self.run_batch(NOW)
        self.prices.future = [dict(date=day, open=1000, close=1000 + i * 10, high=1100, low=1000, volume=1)
                              for i, day in enumerate(('2026-11-30', '2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04'), 1)]
        later = NOW + timedelta(days=10)
        trends_backfill(self.engine, later)
        self.prices.end = later
        self.screen = dict(self.screen, as_of=later.date().isoformat())
        self.seed_done(later)
        self.run_batch(later)
        rows = self.notifications()
        self.assertEqual(len(rows), 2)
        records = self.ledger.rows()
        valid = {r['hash'] for r in records if r['kind'] == 'trend_board'}
        fills = [r for r in records if r['kind'] == 'trend_backfill' and r['target'] in valid]
        samples = len({(r['target'], r['code']) for r in fills})
        self.assertEqual(samples, 6)
        expected = []
        for horizon in (1, 3, 5):
            values = [r['return_pct'] for r in fills if r['horizon'] == horizon]
            expected.append(f'{horizon}日 {sum(values) / len(values):+.2f}%')
        sender = Mock()
        push.process(self.store, self.owner, sender)
        self.assertEqual(sender.call_count, 2)
        title, body = sender.call_args.args
        self.assertEqual(body.splitlines()[5], f'累计样本 {samples}；' + ' / '.join(expected))
        self.assertIn('1日 +1.00%', body)
        self.assertIn('3日 +3.00%', body)
        self.assertIn('5日 +5.00%', body)

    def test_partial_horizons_show_accumulating_placeholder(self):
        board = dict(entries=[dict(code='600000', name='样本', score=88.0)], hash='b1')
        records = [dict(kind='trend_board', hash='b1'),
                   dict(kind='trend_backfill', target='b1', code='600000', horizon=1, return_pct=1.5)]
        body = push.trends_summary(board, records)
        self.assertEqual(body.splitlines()[1], '累计样本 1；1日 +1.50% / 3日 回填积累中 / 5日 回填积累中')

    def test_trends_push_goes_wechat_first(self):
        self.seed_done(NOW)
        self.run_batch(NOW)
        push.prepare(self.store, self.owner)
        wechat = Mock()
        wechat.try_push.return_value = True
        sender = Mock()
        push.process(self.store, self.owner, sender, wechat)
        sender.assert_not_called()
        wechat.try_push.assert_called_once()
        title, body = wechat.try_push.call_args.args
        self.assertEqual(title, '今日趋势榜')
        self.assertTrue(body.endswith(push.STOCKS_URL))


if __name__ == '__main__':
    unittest.main()