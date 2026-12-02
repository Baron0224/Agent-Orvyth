import unittest
from unittest.mock import Mock, patch
from stock_prices import CN, AdjustmentUnconfirmed, DataIncomplete, Prices, compare, parse, read_json
from datetime import datetime


def rows():
    return [dict(date=f'2026-11-{day:02d}',open=10,close=10,high=10,low=10,volume=1) for day in range(1,5)]


class IntegrityTests(unittest.TestCase):
    def test_only_requested_recent_window_is_validated(self):
        from datetime import timedelta
        now=datetime(2026,11,28,tzinfo=CN)
        recent=[[(now-timedelta(days=640-i)).date().isoformat(),10,10,10,10,1] for i in range(640)]
        klines=['1999-11-10,-1,-1,-1,-1,1']+[','.join(map(str,r)) for r in recent]
        fetch=Mock(return_value={'data':{'klines':klines}})
        adapter=Prices(Mock(),fetch=fetch)
        result,source,verify=adapter.secondary('600000',now)
        self.assertEqual(len(result),640)
        self.assertEqual(source,'东方财富 fqt=1')
        self.assertEqual(verify,'direct')
        klines[-1]='2026-11-27,-1,-1,-1,-1,1'
        with self.assertRaises(DataIncomplete):adapter.secondary('600000',now)

    def test_pinned_source_unavailable_retries_without_substitution(self):
        now=datetime(2026,11,28,tzinfo=CN)
        from datetime import timedelta
        raw=[[(now-timedelta(days=70-i)).date().isoformat(),10,10,10,10,1] for i in range(65)]
        urls=[];audit=[]
        def fetch(url):
            urls.append(url)
            if 'eastmoney.com' in url:raise TimeoutError('comparison unavailable')
            self.assertIn('gtimg.cn',url)
            return {'data':{'sh600000':{'qfqday':raw}}}
        adapter=Prices(audit.append,fetch=fetch)
        with self.assertRaisesRegex(AdjustmentUnconfirmed,'跳过该股'):
            adapter.get('600000',now)
        self.assertEqual(sum('eastmoney.com' in u for u in urls),3)
        self.assertTrue(all('gtimg.cn' in u or 'eastmoney.com' in u for u in urls))
        self.assertEqual(audit[-1]['status'],'复权未确认')
        self.assertFalse(adapter.cache)

    def test_truncated_json_and_http_body(self):
        with patch('stock_prices.read_bytes',return_value=b'{"data":'):
            with self.assertRaises(DataIncomplete): read_json('unused')
        response=Mock(); response.read.return_value=b'{}'; response.headers={'Content-Length':'100'}
        with patch('stock_prices.urllib.request.urlopen') as request:
            request.return_value.__enter__.return_value=response
            with self.assertRaises(DataIncomplete): read_json('unused')
        with self.assertRaises(DataIncomplete): parse([['2026-11-01',10]])

    def test_missing_and_shifted_dates_precede_price_verdict(self):
        original = rows()
        cases = [original[:-1], original[1:], original[::-1], [original[0]]*4, [], [dict(r,date='2026-10-01') if i==0 else r for i,r in enumerate(original)]]
        for damaged in cases:
            with self.subTest(damaged=damaged), self.assertRaises(DataIncomplete):
                compare([dict(r,close=99) for r in original], damaged)

    def test_prices_only_after_structure_and_absolute_floor(self):
        self.assertEqual(compare(rows(),rows()),4)
        altered = rows(); altered[0]['close'] += .012
        with self.assertRaisesRegex(ValueError,'2026-11-01'):
            compare(rows(),altered)

    def test_relative_tolerance_boundary_audit_and_wrong_adjustment(self):
        primary=[dict(r,open=200,close=200,high=200,low=200) for r in rows()]
        for difference,passed in ((.1,True),(.101,False),(12,False)):
            other=[dict(r,close=200-difference) for r in primary]
            evidence={}
            if passed:self.assertEqual(compare(primary,other,audit=evidence.update),4)
            else:
                with self.assertRaises(ValueError):compare(primary,other,audit=evidence.update)
            self.assertAlmostEqual(evidence['max_abs_difference'],difference)
            self.assertEqual(evidence['max_difference_detail']['allowed_difference'],.1)
        low=rows();low[0]['close']=9.989
        self.assertEqual(compare(rows(),low),4)
        with self.assertRaises(DataIncomplete):compare(primary,primary[:-1])

    def test_retry_and_exhaustion_audit(self):
        audit=Mock(); adapter=Prices(audit)
        adapter._get=Mock(side_effect=[DataIncomplete('截断'),rows()])
        self.assertEqual(adapter.get('688981'),rows())
        self.assertEqual(adapter._get.call_count,2)
        adapter._get=Mock(side_effect=DataIncomplete('错位'))
        with self.assertRaisesRegex(DataIncomplete,'跳过该股'):
            adapter.get('688981')
        self.assertEqual(adapter._get.call_count,3)
        self.assertEqual(audit.call_args.args[0]['status'],'数据不完整')


if __name__ == '__main__':
    unittest.main()
