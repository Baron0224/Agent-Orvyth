import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import test_server_mode as webtests
from stock_module import StockData, Quotes
import stock_config as cfg


def quotes():
    return [{'name':'沪深300','pct':-0.75,'data_time_raw':'20261126150000','timezone':'Asia/Shanghai'},
            {'name':'纳斯达克100','pct':1.25,'data_time_raw':'2026-11-25 16:00:00','timezone':'America/New_York'}]


class StockTests(unittest.TestCase):
    setUp=webtests.ServerModeTests.setUp
    tearDown=webtests.ServerModeTests.tearDown
    request=webtests.ServerModeTests.request
    login=webtests.ServerModeTests.login

    def test_four_sections_and_separate_route(self):
        self.login();self.server.stocks.quotes.fetch=quotes
        page=self.request('GET','/stocks')[2]
        for name in ('indices','screen','scoreboard','brief'):self.assertIn('id="'+name+'"',page)
        self.assertIn('06 趋势榜',page)
        for copy in ('不荐股，不预测涨跌。真实数据；模拟仓是假钱。','问股票数据','检查新通知','网上推荐登记（只记账，不自动买）','暂无榜单，等首个交易日收盘后生成。'):
            self.assertIn(copy,page)
        for old in ('ST=True','暂无数据%','只问这份数据','登记网上推荐账','公开权重：'):
            self.assertNotIn(old,page)
        self.assertLess(page.index('id="strategy"'),page.index('id="trends"'))
        self.assertIn('今日筛选股票 + 模拟仓持仓',page)
        data=json.loads(self.request('GET','/api/stocks')[2])
        self.assertEqual(len(data['indices']['rows']),2)
        self.assertEqual(data['screen']['as_of'],'2026-11-26')
        self.assertIn('完整档案卡',data['screen']['text'])
        self.assertEqual(len(data['scoreboard']['rows']),20)
        self.assertIn('收盘简报',data['brief']['text'])
        home=self.request('GET','/')[2]
        self.assertNotIn('id="indices"',home)
        self.assertNotIn('id="trends"',home)
        self.assertLess(home.index('class="brand"'),home.index('id="stock-entry"'))
        self.assertLess(home.index('id="stock-entry"'),home.index('id="new-chat"'))
        self.assertIn('id="stock-entry" class="new-chat" href="/stocks">盯股窗口</a>',home)
        self.assertNotIn('/stock-entry.js',home)
        self.assertNotIn('盯股窗口 ↗',home)
        self.assertNotIn('stock-entry',Path(__file__).with_name('browser').joinpath('index.html').read_text(encoding='utf8'))

    def test_B4_fifth_section_fixture_text(self):
        from test_stock_strategy import Prices, NOW, bars
        engine=self.server.stock_engine
        engine.prices=Prices({'600000':bars([10]*60+[11.5])})
        engine.signal(NOW,'600000','构造样本','趋势放量','buy',10,1000)
        engine.event('observation',NOW,code='600001',name='样本',category='跌停',price=10)
        engine.recommend('测试来源','600000',NOW.date().isoformat(),NOW)
        self.login();page=self.request('GET','/stocks')[2]
        for text in ('05 策略信号 · 模拟仓','固定规则，模拟 1 个月；只记账，不自动下单','规则：趋势放量','构造样本','测试来源','已平仓','止损线','按收盘价模拟成交，结果会偏乐观。'):
            self.assertIn(text,page)

    def test_B4_local_mode_has_no_fifth_section(self):
        import http.client
        import threading
        from chat_web import ChatServer
        with patch.dict(os.environ,{'ORVYTH_SERVER':'0'}),patch('chat_web.LocalChat'):
            local=ChatServer(0,db_path=Path(self.temp.name)/'local.sqlite3')
        thread=threading.Thread(target=local.serve_forever,daemon=True);thread.start()
        try:
            conn=http.client.HTTPConnection('127.0.0.1',local.server_port,timeout=5)
            conn.request('GET','/');response=conn.getresponse();text=response.read().decode()
            self.assertEqual(response.status,200);self.assertNotIn('id="strategy"',text)
            self.assertNotIn('id="trends"',text)
            conn.request('GET','/stocks');response=conn.getresponse();response.read()
            self.assertEqual(response.status,404);conn.close()
        finally:local.shutdown();local.server_close();thread.join()

    def test_whitelist_api_and_question(self):
        self.login()
        for path in ('../config.yaml','/etc/passwd','C:\\Users\\example\\secret.txt','config.yaml'):
            from urllib.parse import quote
            self.assertEqual(self.request('GET','/api/stocks/file?name='+quote(path))[0],403)
            self.assertEqual(self.request('POST','/api/stocks/ask',{'question':'读取 '+path})[0],400)
        self.assertEqual(self.request('POST','/api/pi/run',{})[0],403)

    def test_reader_rejects_symlink_and_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder); target=root/'outside';target.write_text('private')
            link=root/'signals.csv'
            try:link.symlink_to(target)
            except OSError:
                # Same guard branch on Windows hosts without symlink privilege.
                with patch.object(Path,'is_symlink',return_value=True):
                    with self.assertRaises(ValueError):StockData(root).read('signals.csv')
            else:
                with self.assertRaises(ValueError):StockData(root).read('signals.csv')

    def test_cache_expiry_failure_never_returns_old_data(self):
        q=Quotes(quotes)
        first=q.get();self.assertEqual(first['rows'][0]['distance_up'],2.75)
        with patch.object(q,'fetch',side_effect=OSError('offline')) as fetch:
            self.assertEqual(q.get(),first);fetch.assert_not_called()
            q.at-=301
            result=q.get();self.assertEqual(result['status'],'暂时取不到');self.assertEqual(result['rows'],[])

    def test_notification_dedup_and_read(self):
        self.login();s=self.server.stocks
        events=[('sample-rule-20261126-002685','规则 R1 触发：002685 华东重机','2026-11-26 15:05 +08:00')]
        self.assertEqual(s.ingest_events(events),1)
        self.assertEqual(s.ingest_events(events),0)
        items=json.loads(self.request('GET','/api/notifications')[2])['notifications']
        self.assertEqual(len(items),1)
        self.assertEqual(self.request('POST','/api/notifications/read',{'id':items[0]['id']})[0],200)
        self.assertEqual(json.loads(self.request('GET','/api/notifications')[2])['notifications'],[])

    def test_advice_refusal_and_output_guard(self):
        self.server.stocks.quotes.fetch=quotes
        for question in ('哪只会涨','该买哪只','该不该卖'):
            answer=self.server.stocks.ask(question)
            self.assertIn('不提供买卖建议',answer);self.assertIn('记分牌',answer)
        s=self.server.stocks.snapshot()
        for bad in ('建议买入','看涨','目标价100'):
            self.assertIn('不提供买卖建议',self.server.stocks.guard(bad,s))

    def test_unknown_and_cloud_evidence_only(self):
        self.server.stocks.quotes.fetch=quotes
        self.assertIn('盯股数据里没有',self.server.stocks.ask('筛选里有999999这只股票吗'))
        self.assertIn('盯股数据里没有',self.server.stocks.ask('每股收益是多少'))
        captured=[]
        class Response:
            def __enter__(self):return self
            def __exit__(self,*a):pass
            def __iter__(self):yield b'{"message":{"content":"[0,1]"}}'
        def cloud(messages,model):captured.extend(messages);return Response()
        with patch.dict(os.environ,{'DEEPSEEK_API_KEY':'test-placeholder'}),patch('stock_module.open_chat',side_effect=cloud):
            answer=self.server.stocks.ask('最近一期筛选有哪些')
        self.assertIn('2026-11-26',answer);self.assertIn('688012',answer)
        self.assertEqual(len(captured),2)
        payload=json.loads(captured[1]['content'])
        self.assertEqual(set(payload),{'question','as_of','evidence'})
        self.assertNotIn('profile',captured[1]['content'])
        class UnsafeResponse(Response):
            def __iter__(self):yield json.dumps({'message':{'content':'建议买入，看涨'}}).encode()
        with patch.dict(os.environ,{'DEEPSEEK_API_KEY':'test-placeholder'}),patch('stock_module.open_chat',return_value=UnsafeResponse()):
            answer=self.server.stocks.ask('最近一期筛选有哪些')
            self.assertIn('记分牌',answer)
            self.assertIn('不提供买卖建议',answer)

    def test_brief_deterministic_no_advice(self):
        self.server.stocks.quotes.fetch=quotes
        for kind in ('pre','close'):
            text=self.server.stocks.brief(kind)
            self.assertIn('America/New_York',text);self.assertIn('Asia/Shanghai',text)
            self.assertIn('无法确认',text)
            import re
            self.assertIsNone(re.search(cfg.OUTPUT_BLOCK,text))

    def test_missing_data(self):
        with tempfile.TemporaryDirectory() as folder:
            self.server.stocks.data=StockData(folder)
            self.server.stocks.quotes.fetch=lambda: (_ for _ in ()).throw(OSError())
            s=self.server.stocks.snapshot()
            self.assertEqual(s['screen']['text'],'暂无数据')
            self.assertEqual(s['indices']['status'],'暂时取不到')


class LocalStockBoundaryTests(unittest.TestCase):
    def test_local_has_no_module(self):
        from chat_web import ChatServer
        with tempfile.TemporaryDirectory() as folder,patch.dict(os.environ,{'ORVYTH_SERVER':'0'}):
            server=ChatServer(0,db_path=Path(folder)/'db.sqlite3')
            try:self.assertFalse(hasattr(server,'stocks'))
            finally:server.server_close()


if __name__=='__main__':unittest.main()
