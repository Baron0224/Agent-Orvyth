import json
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from stock_prices import CN, completed, compare
from stock_strategy import Ledger, Engine, PRODUCTION, buy_rules

NOW=datetime(2026,11,27,16,tzinfo=CN)


def bars(closes=None, volume=1000000):
    closes=closes or [10]*61
    return [dict(date=(NOW-timedelta(days=len(closes)-1-i)).date().isoformat(),open=c,close=c,high=c,low=c,volume=volume) for i,c in enumerate(closes)]


class Prices:
    def __init__(self, stocks=None, market=True):
        self.stocks=stocks or {};self.market=market
    def get(self,code,now=None):
        if code=='000300':return bars([10]*60+[11 if self.market else 9])
        return self.stocks.get(code,bars())


class StrategyTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.ledger=Ledger(Path(self.tmp.name)/'ledger.jsonl',fixture=True)

    def test_B1_buy_rules_true_and_false(self):
        flat=bars()
        for rule in ('趋势放量','超跌反弹','突破新高','均线金叉','缩量回踩'):
            self.assertNotIn(rule,buy_rules('600000',flat)[0],rule)
        trend=bars([10+i*.1 for i in range(61)]);trend[-1]['volume']=2000000
        self.assertIn('趋势放量',buy_rules('600000',trend)[0])
        self.assertIn('突破新高',buy_rules('600000',trend)[0])
        drop=bars([10]*60+[9.4]);drop[-1]['volume']=2000000
        self.assertIn('超跌反弹',buy_rules('600000',drop)[0])
        cross=bars([10]*55+[9]*5+[15])
        self.assertIn('均线金叉',buy_rules('600000',cross)[0])
        pull=bars([9]*40+[10]*20+[10.1]);pull[-1]['volume']=500000
        self.assertIn('缩量回踩',buy_rules('600000',pull)[0])
        # Boundary: no volume amplification and no high break do not fire.
        trend[-1]['volume']=1000000
        self.assertNotIn('趋势放量',buy_rules('600000',trend)[0])
        self.assertNotIn('突破新高',buy_rules('600000',trend)[0])

    def test_B1_market_gate_and_B2_fourth_holding(self):
        trend=bars([10+i*.1 for i in range(61)]);trend[-1]['volume']=2000000
        names={f'60000{i}':str(i) for i in range(4)}
        p=Prices(dict.fromkeys(names,trend),market=False);e=Engine(self.ledger,p)
        e.evaluate(names,NOW)
        self.assertEqual(e.state()['positions'],{})
        self.assertFalse(any(r['kind']=='signal' for r in self.ledger.rows()))
        other=Ledger(Path(self.tmp.name)/'open.jsonl',fixture=True);e=Engine(other,Prices(dict.fromkeys(names,trend)))
        e.evaluate(names,NOW)
        self.assertEqual(len(e.state()['positions']),3)
        self.assertTrue(any(r.get('reason')=='同时持仓已达3只' for r in other.rows()))
        before=other.path.read_bytes();e.evaluate(names,NOW);self.assertEqual(before,other.path.read_bytes())

    def test_B2_sell_stop_profit_break_and_T1(self):
        for index,(close,history,expected,remaining) in enumerate(((9.2,10,'止损',0),(11.5,10,'止盈',500),(9.8,10,'破位',0))):
            ledger=Ledger(Path(self.tmp.name)/f'sell{index}.jsonl',fixture=True)
            e=Engine(ledger,Prices({'600000':bars([history]*60+[close])}))
            e.signal(NOW-timedelta(days=1),'600000','样本','趋势放量','buy',10,1000)
            e.evaluate({},NOW)
            sells=[r for r in ledger.rows() if r['kind']=='signal' and r['side']=='sell']
            self.assertEqual(sells[0]['rule'],expected)
            self.assertEqual(e.state()['positions'].get('600000',{}).get('shares',0),remaining)
            if expected=='止盈':self.assertTrue(e.state()['positions']['600000']['taken'])
        ledger=Ledger(Path(self.tmp.name)/'t1.jsonl',fixture=True);e=Engine(ledger,Prices({'600000':bars([10]*60+[8])}))
        e.signal(NOW,'600000','样本','趋势放量','buy',10,100)
        e.evaluate({},NOW);self.assertEqual(e.state()['positions']['600000']['shares'],100)

    def test_B3_append_chain_backfill_and_fixture_guard(self):
        e=Engine(self.ledger,Prices())
        e.signal(NOW-timedelta(days=10),'600000','样本','趋势放量','buy',10,0,'只记账')
        original=self.ledger.path.read_bytes();e.backfill(NOW)
        self.assertTrue(self.ledger.path.read_bytes().startswith(original))
        self.assertEqual(len([r for r in self.ledger.rows() if r['kind']=='backfill']),3)
        with self.assertRaises(ValueError):Ledger(PRODUCTION,fixture=True)
        with self.assertRaises(ValueError):Ledger(PRODUCTION.parent/'another.jsonl',fixture=True)
        text=self.ledger.path.read_text(encoding='utf8').replace('趋势放量','篡改记录')
        self.ledger.path.write_text(text,encoding='utf8')
        with self.assertRaises(ValueError):self.ledger.rows()

    def test_cutoff_secondary_and_short_data(self):
        b=bars();self.assertEqual(len(completed(b,NOW.replace(hour=15,minute=29))),60)
        self.assertEqual(len(completed(b,NOW.replace(hour=15,minute=30))),61)
        self.assertEqual(compare(b,b),61)
        wrong=bars([11]*61)
        with self.assertRaises(ValueError):compare(b,wrong)
        with self.assertRaises(ValueError):compare([],[])
        e=Engine(self.ledger,Prices({'920002':b[-1:]}));e.evaluate({'920002':'样本'},NOW)
        self.assertEqual(e.state()['positions'],{})
        self.assertTrue(any(r['kind']=='skip' for r in self.ledger.rows()))


if __name__=='__main__':unittest.main()
