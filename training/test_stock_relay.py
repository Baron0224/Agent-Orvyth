"""Relay branch, manifest/storage and unchanged-constant assertions (rulings ②③⑤)."""
from datetime import datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import stock_relay
from stock_prices import (CN, ABS_PRICE_TOLERANCE, REL_PRICE_TOLERANCE, FETCH_ATTEMPTS,
                          AdjustmentUnconfirmed, DataIncomplete, Prices, compare,
                          eastmoney_url, read_json)


def em_payload(code='600000', days=5, end='2026-11-28'):
    base = datetime.strptime(end, '%Y-%m-%d')
    klines = [f'{(base - timedelta(days=days - 1 - i)).date().isoformat()},10,10,10,10,1' for i in range(days)]
    return {'rc': 0, 'data': {'code': code, 'klines': klines}}


class ConstantTests(unittest.TestCase):
    def test_tolerances_attempts_and_eastmoney_url_unchanged(self):
        self.assertEqual(ABS_PRICE_TOLERANCE, Decimal('0.011'))
        self.assertEqual(REL_PRICE_TOLERANCE, Decimal('0.0005'))
        self.assertEqual(FETCH_ATTEMPTS, 3)
        expected = ('https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={secid}'
                    '&klt=101&fqt=1&beg=0&end=20500101&lmt=640'
                    '&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57')
        for code, secid in (('600000', '1.600000'), ('000300', '1.000300'),
                            ('688981', '1.688981'), ('300750', '0.300750'), ('920002', '0.920002')):
            self.assertEqual(eastmoney_url(code), expected.format(secid=secid))

    def test_compare_boundary_still_max_absolute_and_relative(self):
        rows = [dict(date=f'2026-11-{d:02d}', open=200, close=200, high=200, low=200, volume=1) for d in range(1, 5)]
        for difference, passed in ((0.1, True), (0.101, False)):
            other = [dict(r, close=200 - difference) for r in rows]
            if passed:
                self.assertEqual(compare(rows, other), 4)
            else:
                with self.assertRaises(ValueError):
                    compare(rows, other)
        base10 = [dict(date=f'2026-11-{d:02d}', open=10, close=10, high=10, low=10, volume=1) for d in range(1, 5)]
        low10 = [dict(r, close=9.989) for r in base10]
        self.assertEqual(compare(base10, low10), 4)


class SecondaryRelayTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 28, 16, 0, tzinfo=CN)

    def test_direct_success_marks_direct(self):
        fetch = Mock(return_value=em_payload())
        adapter = Prices(Mock(), fetch=fetch)
        rows, source, verify = adapter.secondary('600000', self.now)
        self.assertEqual((source, verify), ('东方财富 fqt=1', 'direct'))
        self.assertEqual(len(rows), 5)

    def test_direct_failure_falls_back_to_relay(self):
        def fetch(url):
            raise DataIncomplete('数据不完整：响应读取失败；timed out')
        seen = []
        def relay(code, day):
            seen.append((code, day))
            return em_payload(code)
        adapter = Prices(Mock(), fetch=fetch, relay=relay)
        rows, source, verify = adapter.secondary('600000', self.now)
        self.assertEqual(verify, 'relay')
        self.assertEqual(seen, [('600000', '2026-11-28')])
        self.assertEqual(len(rows), 5)

    def test_relay_missing_keeps_unconfirmed_and_never_substitutes(self):
        def fetch(url):
            try:
                raise OSError('unreachable')
            except OSError as error:
                raise DataIncomplete('数据不完整：响应读取失败；unreachable') from error
        adapter = Prices(Mock(), fetch=fetch, relay=lambda code, day: None)
        with self.assertRaises(AdjustmentUnconfirmed):
            adapter.secondary('600000', self.now)

    def test_relay_day_mismatch_returns_none_and_skips(self):
        def fetch(url):
            raise DataIncomplete('数据不完整：响应读取失败；timed out')
        days = []
        def relay(code, day):
            days.append(day)
            return None  # read_response returns None when landed day != evaluation day
        adapter = Prices(Mock(), fetch=fetch, relay=relay)
        with self.assertRaises(DataIncomplete):
            adapter.secondary('688981', self.now)
        self.assertEqual(days, ['2026-11-28'])

    def test_tencent_path_untouched_and_verify_source_recorded(self):
        base = datetime(2026, 11, 28)
        dates = [(base - timedelta(days=639 - i)).date().isoformat() for i in range(640)]
        calls = []
        def fetch(url):
            calls.append(url)
            if 'gtimg.cn' in url:
                return {'data': {'sh600000': {'qfqday': [[d, 10, 10, 10, 10, 1] for d in dates]}}}
            raise DataIncomplete('数据不完整：响应读取失败；timed out')
        relay_payload = {'data': {'klines': [f'{d},10,10,10,10,1' for d in dates]}}
        evidence = []
        adapter = Prices(evidence.append, fetch=fetch, relay=lambda code, day: relay_payload)
        rows = adapter._get('600000', self.now)
        self.assertEqual(len(rows), 640)
        self.assertTrue(any('gtimg.cn' in u and 'qfq' in u for u in calls))
        source_row = next(e for e in evidence if e.get('kind') == 'price_source')
        self.assertEqual(source_row['verify_source'], 'relay')
        self.assertEqual(source_row['status'], '复权已确认')

    def test_failed_fetch_audit_marks_unverified(self):
        evidence = []
        adapter = Prices(evidence.append, fetch=Mock(side_effect=DataIncomplete('截断')))
        adapter._get = Mock(side_effect=DataIncomplete('截断'))
        with self.assertRaises(DataIncomplete):
            adapter.get('688981', self.now)
        fetch_rows = [e for e in evidence if e.get('kind') == 'price_fetch']
        self.assertTrue(fetch_rows)
        self.assertTrue(all(e['verify_source'] == 'unverified' for e in fetch_rows))


class RelayStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.day = '2026-11-28'

    def tearDown(self):
        self.temp.cleanup()

    def test_store_upload_keeps_raw_byte_for_byte_and_counts(self):
        raw = json.dumps(em_payload('600000'), ensure_ascii=False, separators=(',', ':'))
        payload = {'day': self.day, 'results': [
            {'code': '600000', 'ok': True, 'raw': raw},
            {'code': '688981', 'ok': False, 'error': 'Timeout'},
            {'code': '300750', 'ok': True, 'raw': 'not json'},
        ]}
        result = stock_relay.store_upload(payload, root=self.root)
        self.assertEqual((result['stored'], result['failed'], result['rejected']), (1, 1, 1))
        landed = self.root / self.day / '600000.json'
        self.assertEqual(landed.read_bytes(), raw.encode('utf-8'))
        self.assertEqual(stock_relay.landed_codes(self.day, self.root), {'600000'})
        self.assertFalse((self.root / self.day / '600000.json.tmp').exists())

    def test_read_response_day_match_path_safety_and_size(self):
        raw = json.dumps(em_payload('600000'), ensure_ascii=False)
        stock_relay.store_upload({'day': self.day, 'results': [{'code': '600000', 'ok': True, 'raw': raw}]}, root=self.root)
        self.assertIsInstance(stock_relay.read_response('600000', self.day, self.root), dict)
        self.assertIsNone(stock_relay.read_response('600000', '2026-11-27', self.root))
        self.assertIsNone(stock_relay.read_response('../evil', self.day, self.root))
        self.assertIsNone(stock_relay.read_response('600000', '../../etc', self.root))
        link = self.root / self.day / '000300.json'
        try:
            link.symlink_to(self.root / self.day / '600000.json')
        except (OSError, NotImplementedError):
            self.skipTest('symlink unsupported')
        self.assertIsNone(stock_relay.read_response('000300', self.day, self.root))

    def test_read_response_rejects_oversize_and_bad_structure(self):
        directory = self.root / self.day
        directory.mkdir(parents=True)
        (directory / '600000.json').write_bytes(b'{' + b' ' * (stock_relay.MAX_RAW_BYTES + 1))
        self.assertIsNone(stock_relay.read_response('600000', self.day, self.root))
        (directory / '688981.json').write_text(json.dumps({'data': {'klines': 'not a list'}}), encoding='utf-8')
        self.assertIsNone(stock_relay.read_response('688981', self.day, self.root))


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.day = '2026-11-28'

    def tearDown(self):
        self.temp.cleanup()

    def fake_server(self, positions=None, records=None):
        server = Mock()
        server.stocks.data.latest.return_value = {'as_of': self.day, 'text': '600000 浦发银行\n688981 中芯国际\n'}
        server.stock_engine.state.return_value = {'positions': positions or {'300750': {'name': '宁德时代'}}}
        server.stock_engine.ledger.rows.return_value = records or []
        return server

    def test_essential_order_groups_and_landed_removal(self):
        server = self.fake_server()
        market = [{'code': '920002', 'name': '万达轴承', 'pct': 30.0},
                  {'code': '600519', 'name': '贵州茅台', 'pct': 1.0}]
        with patch('stock_runtime.market_rows', return_value=market), \
             patch.dict(os.environ, {'RELAY_EXTRA_CODES': '000001, 688981'}):
            stock_relay.store_upload({'day': self.day, 'results': [
                {'code': '600000', 'ok': True, 'raw': json.dumps(em_payload('600000'))}]}, root=self.root)
            data = stock_relay.manifest(server, root=self.root, day=self.day)
        self.assertEqual(data['day'], self.day)
        self.assertEqual(data['queue'], 'essential')
        # self-check -> candidates -> holdings -> extras; observation never here.
        self.assertEqual([(c['code'], c['group']) for c in data['codes']],
                         [('000300', 'self_check'), ('688981', 'candidate'),
                          ('300750', 'holding'), ('000001', 'extra')])
        self.assertEqual(data['count'], 4)
        for entry in data['codes']:
            self.assertIn('fqt=1', entry['url'])
            self.assertEqual(entry['url'], eastmoney_url(entry['code']))

    def test_observation_batches_rotate_and_skip_landed(self):
        server = self.fake_server(positions={})
        server.stocks.data.latest.side_effect = OSError('no screen')
        market = [{'code': f'{i:06d}', 'name': '测试票', 'pct': 11.0} for i in range(1, 46)]
        with patch('stock_runtime.market_rows', return_value=market):
            first = stock_relay.manifest(server, root=self.root, day=self.day, queue='observation')
            self.assertEqual([c['code'] for c in first['codes']], [f'{i:06d}' for i in range(1, 21)])
            self.assertTrue(all(c['group'] == 'observation' for c in first['codes']))
            stock_relay.store_upload({'day': self.day, 'results': [
                {'code': '000021', 'ok': True, 'raw': json.dumps(em_payload('000021'))}]}, root=self.root)
            second = stock_relay.manifest(server, root=self.root, day=self.day, queue='observation')
            self.assertEqual([c['code'] for c in second['codes']], [f'{i:06d}' for i in range(22, 41)])
            third = stock_relay.manifest(server, root=self.root, day=self.day, queue='observation')
            self.assertEqual([c['code'] for c in third['codes']],
                             [f'{i:06d}' for i in range(41, 46)] + [f'{i:06d}' for i in range(1, 16)])
            fourth = stock_relay.manifest(server, root=self.root, day=self.day, queue='observation')
            self.assertEqual([c['code'] for c in fourth['codes']],
                             [f'{i:06d}' for i in range(16, 36) if i != 21])

    def test_observation_queue_excludes_essential_codes(self):
        server = self.fake_server(positions={})
        market = [{'code': '688981', 'name': '中芯国际', 'pct': 11.0},
                  {'code': '920002', 'name': '万达轴承', 'pct': 30.0}]
        with patch('stock_runtime.market_rows', return_value=market):
            essential = stock_relay.manifest(server, root=self.root, day=self.day)
            observation = stock_relay.manifest(server, root=self.root, day=self.day, queue='observation')
        self.assertIn('688981', {c['code'] for c in essential['codes']})
        self.assertEqual([c['code'] for c in observation['codes']], ['920002'])

    def test_invalid_queue_rejected(self):
        with self.assertRaises(ValueError):
            stock_relay.manifest(self.fake_server(), root=self.root, day=self.day, queue='bogus')

    def test_manifest_self_check_first_even_without_files(self):
        server = self.fake_server()
        server.stocks.data.latest.side_effect = OSError('no screen')
        with patch('stock_runtime.market_rows', side_effect=OSError('no market')):
            data = stock_relay.manifest(server, root=self.root, day=self.day)
        self.assertEqual([c['code'] for c in data['codes']][:2], ['000300', '600000'])
        self.assertTrue(all(c['group'] == 'self_check' for c in data['codes'][:2]))


if __name__ == '__main__':
    unittest.main()