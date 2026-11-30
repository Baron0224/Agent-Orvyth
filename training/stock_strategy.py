"""Deterministic paper accounting. No model, news, real broker or historical replay."""
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import os
from pathlib import Path
import threading

from stock_prices import CN, VOLUME_TO_SHARES, board
from stock_config import STRATEGY as POLICY

CAPITAL = POLICY['capital']
MAX_WEIGHT = POLICY['max_weight']
MAX_HOLDINGS = POLICY['max_holdings']
COMMISSION = POLICY['commission']
MIN_COMMISSION = POLICY['minimum_commission']
STAMP_TAX = POLICY['sell_stamp_tax']
RULES = ('趋势放量','超跌反弹','突破新高','均线金叉','缩量回踩')
METHOD = '每日15:30后评估；当日真实收盘价模拟成交（实盘买不到，结果偏乐观）；成交额按成交量×单位倍率×收盘价估算；量比=当日量/前5日均量'
PRODUCTION = Path('/opt/orvyth/data/stock-ledger.jsonl')


def money(n):
    return float(Decimal(str(n)).quantize(Decimal('.01'), rounding=ROUND_HALF_UP))


def digest(row):
    return hashlib.sha256(json.dumps(row,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()).hexdigest()


class Ledger:
    """Only append is exposed; backfills are new events, never file rewrites."""
    def __init__(self, path, fixture=False):
        self.path = Path(path).resolve()
        prod = PRODUCTION.resolve()
        if fixture and (self.path == prod or prod.parent in self.path.parents):
            raise ValueError('fixture 禁止指向生产账本目录')
        self.fixture = fixture
        self.lock = threading.RLock()
        self.path.parent.mkdir(parents=True,exist_ok=True)

    def rows(self):
        with self.lock:
            if not self.path.exists(): return []
            rows, previous = [], '0'*64
            for line in self.path.read_text(encoding='utf8').splitlines():
                row = json.loads(line)
                hashed = row.pop('hash')
                if row['prev_hash'] != previous or digest(row) != hashed:
                    raise ValueError('账本哈希链不一致，停止引擎')
                row['hash'] = hashed; rows.append(row); previous = hashed
            return rows

    def append(self, item):
        with self.lock:
            rows = self.rows()
            record = {**item,'fixture':self.fixture,'prev_hash':rows[-1]['hash'] if rows else '0'*64}
            record['hash'] = digest(record)
            # O_APPEND never seeks, truncates, edits or deletes a signal.
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                with os.fdopen(fd,'a',encoding='utf8',newline='\n') as stream:
                    stream.write(json.dumps(record,ensure_ascii=False,allow_nan=False)+'\n');stream.flush();os.fsync(stream.fileno())
            except BaseException: raise
            return record


def metrics(bars):
    close = [r['close'] for r in bars]; volume = [r['volume'] for r in bars]
    avg = lambda n: sum(close[-n:])/n
    return dict(ma5=avg(5),ma10=avg(10),ma20=avg(20),momentum=close[-1]/close[-21]-1,
                ratio=volume[-1]/(sum(volume[-6:-1])/5) if sum(volume[-6:-1]) else 0,
                avg_volume=sum(volume[-20:])/20,
                prev5=sum(close[-6:-1])/5,prev20=sum(close[-21:-1])/20)


def buy_rules(code, bars):
    m = metrics(bars); c = bars[-1]['close']; v = bars[-1]['volume']
    multiplier = VOLUME_TO_SHARES.get(board(code))
    tests = (c > m['ma20'] and m['ma5'] > m['ma10'] > m['ma20'] and m['momentum'] > 0 and m['ratio'] >= POLICY['volume_ratio'],
             c/bars[-2]['close']-1 <= -POLICY['drop']+1e-10 and m['ratio'] >= POLICY['volume_ratio'] and multiplier is not None and v*multiplier*c >= POLICY['minimum_amount'],
             c > max(r['close'] for r in bars[-60:-1]) and m['ratio'] >= POLICY['volume_ratio'],
             m['prev5'] <= m['prev20'] and m['ma5'] > m['ma20'],
             m['momentum'] > 0 and m['ma20'] <= c <= m['ma20']*(1+POLICY['pullback_band']) and v < m['avg_volume'])
    return [r for r,hit in zip(RULES,tests) if hit], m


def limit_rate(code, name):
    b = board(code)
    if 'ST' in name.upper(): return .05
    if b == 'bse': return .30
    if b in ('star','chinext'): return .20
    return .10


class Engine:
    def __init__(self, ledger, prices, notify=lambda events: None):
        self.ledger,self.prices,self.notify = ledger,prices,notify
        self.lock = threading.RLock()

    def state(self):
        cash,positions,closed = CAPITAL,{},[]
        for r in self.ledger.rows():
            if r['kind'] != 'signal' or not r.get('shares'): continue
            code,n,p,fee = r['code'],r['shares'],r['price'],r['fee']
            if r['side'] == 'buy':
                cash = money(cash-n*p-fee)
                positions[code] = dict(code=code,name=r['name'],shares=n,buy=p,date=r['date'],cost=n*p+fee,realized=0,taken=False)
            else:
                cash = money(cash+n*p-fee)
                pos = positions[code]; pos['shares'] -= n;pos['realized'] += n*p-fee
                if r['rule'] == '止盈': pos['taken'] = True
                if not pos['shares']:
                    closed.append(money(pos['realized']-pos['cost'])); del positions[code]
        return dict(cash=cash,positions=positions,closed=closed)

    def event(self, kind, now, **fields):
        return self.ledger.append(dict(kind=kind,at=now.isoformat(),date=now.date().isoformat(),**fields))

    def signal(self, now, code, name, rule, side, price, shares=0, reason=''):
        gross = money(price*shares)
        fee = money(max(MIN_COMMISSION,gross*COMMISSION)+(gross*STAMP_TAX if side=='sell' else 0)) if shares else 0
        row = self.event('signal',now,code=code,name=name,rule=rule,side=side,price=price,shares=shares,fee=fee,reason=reason,method=METHOD)
        if shares: self.notify([('trade:'+row['hash'],f'策略信号：{ "买入" if side=="buy" else "卖出"} {code} {name} {shares}股（规则：{rule}；模拟仓）',now.isoformat())])
        return row

    def evaluate(self, candidates, now=None):
        now = (now or datetime.now(CN)).astimezone(CN)
        if (now.hour,now.minute) < (15,30): raise ValueError('15:30之前不许评估')
        day = now.date().isoformat()
        with self.lock:
            records = self.ledger.rows()
            if any(r['kind']=='evaluation_start' and r['date']==day for r in records):
                return # A crash is never replayed into duplicate trades.
            if hasattr(self.prices,'verify_main'):self.prices.verify_main(now)
            index = self.prices.get('000300',now)
            if len(index)<20 or index[-1]['date'] != day:
                self.event('skip',now,reason='沪深300无当日日线：休市或数据未到，不评估、不记观察账');return
            opened = index[-1]['close'] > sum(r['close'] for r in index[-20:])/20
            self.event('evaluation_start',now,market_open=opened,index=index[-1]['close'],index_ma20=sum(r['close'] for r in index[-20:])/20)
            state = self.state(); universe = {**candidates,**{k:p['name'] for k,p in state['positions'].items()}}
            available, hits = {},[]
            for code,name in sorted(universe.items()):
                try:
                    bars = self.prices.get(code,now)
                    if len(bars)<60 or bars[-1]['date']!=day or bars[-1]['volume']<=0:
                        self.event('skip',now,code=code,reason='数据不足：需含今日的60根日线，或今日停牌');continue
                    available[code]=bars
                    rules,m = buy_rules(code,bars)
                    if board(code) not in VOLUME_TO_SHARES:
                        self.event('skip',now,code=code,reason='成交量单位未校准：跳过超跌反弹成交额条件')
                    if rules and not opened:
                        self.event('skip',now,code=code,reason='大盘开关暂停买信号',matched_rules=rules)
                    if opened:
                        for rule in rules: hits.append((code,name,rule,m['momentum']))
                except (OSError,ValueError,KeyError,TypeError) as error:
                    self.event('skip',now,code=code,reason=str(error))
            # Sells first; T+1 is enforced using the original purchase date.
            for code,pos in state['positions'].items():
                if code not in available or pos['date']>=day:continue
                bars=available[code];c=bars[-1]['close'];m=metrics(bars)
                rule = '止损' if c < pos['buy']*(1-POLICY['stop_loss']) else '破位' if c < m['ma20'] else '止盈' if c >= pos['buy']*(1+POLICY['take_profit']) and not pos['taken'] else None
                if rule:
                    n=pos['shares']
                    if rule=='止盈': n=(n//2//100)*100 or n
                    self.signal(now,code,pos['name'],rule,'sell',c,n)
            hits.sort(key=lambda h:(-h[3],RULES.index(h[2]),h[0]))
            for code,name,rule,_ in hits:
                s=self.state();c=available[code][-1]['close'];reason=''
                equity=s['cash']+sum(p['shares']*(available[k][-1]['close'] if k in available else p['buy']) for k,p in s['positions'].items())
                budget=min(equity*MAX_WEIGHT,s['cash']); n=int(budget/c/100)*100
                while n and n*c+max(MIN_COMMISSION,n*c*COMMISSION)>budget:n-=100
                if not opened: reason='大盘开关暂停买信号成交'
                elif code in s['positions']:reason='已有持仓：单股不重复加仓'
                elif len(s['positions'])>=MAX_HOLDINGS:reason='同时持仓已达3只'
                elif not n:reason='金额不足一手（含费用）'
                self.signal(now,code,name,rule,'buy',c,0 if reason else n,reason)
            self.event('evaluation_done',now)

    def backfill(self, now=None):
        now=now or datetime.now(CN)
        with self.lock:
            records=self.ledger.rows(); done={(r['target'],r['horizon']) for r in records if r['kind']=='backfill'}
            for r in records:
                if r['kind'] not in ('signal','recommendation','observation'):continue
                try: bars=getattr(self.prices,'raw',self.prices.get)(r['code'],now)
                except (OSError,ValueError,KeyError,TypeError):continue
                future=[b for b in bars if b['date']>r['date']]
                horizons=(1,3,5,20) if r['kind']=='recommendation' else (1,) if r['kind']=='signal' and r['side']=='sell' else (1,3,5)
                for horizon in horizons:
                    if len(future)<horizon or (r['hash'],horizon) in done:continue
                    b=future[horizon-1]
                    self.event('backfill',now,target=r['hash'],horizon=horizon,result_date=b['date'],return_pct=(b['close']/r['price']-1)*100,next_open=future[0]['open'])

    def recommend(self, source, code, date, now=None):
        now=(now or datetime.now(CN)).astimezone(CN)
        if not isinstance(source,str) or not 0<len(source.strip())<=80:raise ValueError('来源名需1至80字')
        if not isinstance(code,str) or not isinstance(date,str):raise ValueError('需填写股票代码和日期')
        datetime.strptime(date,'%Y-%m-%d')
        with self.lock:
            if any(r['kind']=='recommendation' and (r['source'],r['code'],r['date'])==(source.strip(),code,date) for r in self.ledger.rows()):
                raise ValueError('该来源、股票、日期已登记')
            bars=self.prices.get(code,now)
            bar=next((b for b in bars if b['date']==date),None)
            if bar is None:raise ValueError('登记日期没有已完成真实日线')
            return self.ledger.append(dict(kind='recommendation',at=now.isoformat(),date=date,source=source.strip(),code=code,price=bar['close']))

    def observe(self, market, now=None):
        """Market rows only nominate; completed verified daily bars confirm limits."""
        now=(now or datetime.now(CN)).astimezone(CN);day=now.date().isoformat()
        index=self.prices.get('000300',now)
        if (now.hour,now.minute)<(15,30) or not index or index[-1]['date']!=day:return
        with self.lock:
            rows=self.ledger.rows();seen={(r['date'],r['code'],r['category']) for r in rows if r['kind']=='observation'}
            previous={r['code'] for r in rows if r['kind']=='observation' and r['category']=='跌停'}
            for item in market:
                code,name=item['code'],item['name'];rate=limit_rate(code,name)
                if abs(float(item.get('pct') or 0)) < rate*100-1 and code not in previous:continue
                try:
                    bars=self.prices.get(code,now)
                    if len(bars)<6 or bars[-1]['date']!=day:
                        self.event('skip',now,code=code,reason='观察账：上市前5个交易日或日线不足');continue
                    last=bars[-1];prev=bars[-2]['close']
                    up=money(prev*(1+rate));down=money(prev*(1-rate));category=None
                    if abs(last['close']-up)<=.011:category='涨停'
                    elif abs(last['close']-down)<=.011:category='跌停'
                    elif last['close']>last['open'] and all(abs(bars[-i]['close']-money(bars[-i-1]['close']*(1-rate)))<=.011 for i in (2,3)):
                        category='连续跌停≥2天后首日收阳'
                    if category and (day,code,category) not in seen:
                        self.event('observation',now,code=code,name=name,category=category,price=last['close'],source='盯股全市场输出候选 + 腾讯日线；day以东方财富fqt=1确认')
                except (ValueError,OSError,KeyError,TypeError) as error:
                    self.event('skip',now,code=code,reason='观察账：'+str(error))

    def snapshot(self):
        rows=self.ledger.rows();s=self.state();signals=[r for r in rows if r['kind']=='signal']
        market=next((r for r in reversed(rows) if r['kind']=='evaluation_start'),None)
        value=0
        for code,p in s['positions'].items():
            try:
                b=self.prices.get(code);current=b[-1]['close'] if b else None
            except (OSError,ValueError,KeyError,TypeError):current=None
            p.update(current=current,stop=p['buy']*(1-POLICY['stop_loss']),take=p['buy']*(1+POLICY['take_profit']),
                     pnl=money((current-p['buy'])*p['shares']) if current is not None else None,
                     stop_distance_pct=(current/(p['buy']*(1-POLICY['stop_loss']))-1)*100 if current is not None else None,
                     take_distance_pct=(p['buy']*(1+POLICY['take_profit'])/current-1)*100 if current else None)
            value+=p['shares']*(current if current is not None else p['buy'])
        return dict(method=METHOD,capital=CAPITAL,market=market,signals=signals,state=s,
                    used_pct=value/(value+s['cash'])*100,pnl=money(value+s['cash']-CAPITAL),
                    wins=sum(v>0 for v in s['closed']),losses=sum(v<0 for v in s['closed']),
                    observations=[r for r in rows if r['kind']=='observation'],recommendations=[r for r in rows if r['kind']=='recommendation'],
                    backfills=[r for r in rows if r['kind']=='backfill'],skips=[r for r in rows if r['kind']=='skip'])
