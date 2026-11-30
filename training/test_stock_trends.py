from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from stock_prices import CN
from stock_strategy import Engine, Ledger
from stock_trends import score, generate, backfill, snapshot, section, NOTICE

NOW=datetime(2026,11,27,16,tzinfo=CN)


def bars(close=100, high=100, volume=1):
    return [dict(date=(NOW-timedelta(days=60-i)).date().isoformat(),open=close,close=close,
                 high=max(high,close),low=close,volume=volume) for i in range(61)]


class TestPrices:
    def get(self,code,now=None):return bars()
    def raw(self,code,now=None):return [dict(r,open=1000,close=1000,high=1000,low=1000) for r in bars()]


class TrendTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.ledger=Ledger(Path(self.tmp.name)/'trends.jsonl',fixture=True)
        self.engine=Engine(self.ledger,TestPrices())

    def test_ma_boolean_full_and_zero(self):
        self.assertEqual(score(bars())['components']['ma'],0)
        rising=bars()
        for i,r in enumerate(rising):r.update(open=100+i,close=100+i,high=100+i,low=100+i)
        self.assertEqual(score(rising)['components']['ma'],30)

    def test_momentum_full_zero_middle(self):
        for close,expected in ((120,30),(90,0),(110,15)):
            data=bars();data[-1].update(close=close,high=max(close,100),low=min(close,100))
            self.assertAlmostEqual(score(data)['components']['momentum'],expected)

    def test_volume_full_zero_middle(self):
        for volume,expected in ((2,20),(0,0),(1,10)):
            data=bars();data[-1]['volume']=volume
            self.assertAlmostEqual(score(data)['components']['volume'],expected)

    def test_high_distance_full_zero_middle(self):
        for close,expected in ((100,20),(80,0),(90,10)):
            self.assertAlmostEqual(score(bars(close=close,high=100))['components']['high'],expected)

    def test_board_top20_dedup_holdings_raw_price_and_backfill(self):
        # Holdings join the same candidate dictionary; duplicate code counts once.
        self.engine.signal(NOW-timedelta(days=1),'600000','持仓','趋势放量','buy',100,100)
        self.engine.event('evaluation_done',NOW)
        names={f'60000{i}':str(i) for i in range(10)}
        names.update({f'6000{i:02d}':str(i) for i in range(25)})
        generate(self.engine,names,NOW)
        board=snapshot(self.ledger)['latest']
        self.assertEqual(board['universe_count'],25)
        self.assertEqual(len(board['entries']),20)
        self.assertEqual([r['rank'] for r in board['entries']],list(range(1,21)))
        self.assertEqual(board['entries'][0]['price'],1000)
        original=self.ledger.path.read_bytes();generate(self.engine,names,NOW)
        self.assertEqual(self.ledger.path.read_bytes(),original)
        future=[dict(date=day,open=1000,close=1000+i*10,high=1100,low=1000,volume=1) for i,day in enumerate(('2026-11-30','2026-12-01','2026-12-02','2026-12-03','2026-12-04'),1)]
        self.engine.prices.raw=lambda code,now=None:bars()+future
        later=NOW+timedelta(days=10);backfill(self.engine,later)
        result=snapshot(self.ledger)
        self.assertEqual(result['samples'],20);self.assertEqual(result['top10_5d_samples'],10)
        self.assertAlmostEqual(result['top10_5d_average'],5)
        fills=[r for r in self.ledger.rows() if r['kind']=='trend_backfill']
        self.assertEqual(len(fills),60)
        self.assertEqual({r['horizon'] for r in fills},{1,3,5})
        self.assertTrue(self.ledger.path.read_bytes().startswith(original))
        before=self.ledger.path.read_bytes();backfill(self.engine,later)
        self.assertEqual(self.ledger.path.read_bytes(),before)
        self.assertIn(NOTICE,section(result))

    def test_skips_no_history_and_no_preclose_or_weekend_board(self):
        generate(self.engine,{'600000':'样本'},NOW)
        self.assertIsNone(snapshot(self.ledger)['latest'])
        self.engine.event('evaluation_done',NOW)
        generate(self.engine,{},NOW.replace(hour=14));self.assertIsNone(snapshot(self.ledger)['latest'])
        generate(self.engine,{},NOW+timedelta(days=1));self.assertIsNone(snapshot(self.ledger)['latest'])
        self.engine.prices.get=lambda code,now=None:bars() if code=='000300' else bars()[-10:]
        generate(self.engine,{'600000':'短历史'},NOW)
        data=snapshot(self.ledger)
        self.assertEqual(len(data['latest']['skips']),1)
        self.assertIn('跳过1只',section(data))
        self.assertEqual(data['latest']['entries'],[])


if __name__=='__main__':unittest.main()
