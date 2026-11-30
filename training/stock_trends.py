"""Verified daily technical ranking; append-only boards and raw-price returns."""
from datetime import datetime
from html import escape
from stock_config import TREND_POLICY as POLICY
from stock_prices import CN
from stock_strategy import metrics

SCOPE = '范围：当日筛选清单各组去重 + 模拟仓持仓；不是全市场排名'
NOTICE = '按公式给技术面打分，不是预测涨跌；每天记账验证。'


def score(bars):
    if len(bars)<60:raise ValueError('趋势榜需至少60根已完成日线')
    if sum(r['volume'] for r in bars[-6:-1])<=0:raise ValueError('前5日平均成交量为零，无法计算量比')
    m=metrics(bars);high=max(r['high'] for r in bars[-60:])
    distance=max(0,1-bars[-1]['close']/high)
    bull=m['ma5']>m['ma10']>m['ma20'];w=POLICY['weights']
    clamp=lambda x:max(0,min(1,x))
    parts=dict(ma=w['ma']*int(bull),momentum=w['momentum']*clamp(m['momentum']/POLICY['momentum_full']),
               volume=w['volume']*clamp(m['ratio']/POLICY['volume_full']),
               high=w['high']*clamp(1-distance/POLICY['high_distance_zero']))
    return dict(score=sum(parts.values()),components=parts,ma_bull=bull,ma5=m['ma5'],ma10=m['ma10'],ma20=m['ma20'],
                momentum_pct=m['momentum']*100,volume_ratio=m['ratio'],high60=high,distance_pct=distance*100)


def generate(engine, candidates, now):
    now=now.astimezone(CN);day=now.date().isoformat()
    with engine.lock:
        records=engine.ledger.rows()
        if any(r['kind']=='trend_board' and r['date']==day for r in records):return
        if now.weekday()>=5 or (now.hour,now.minute)<(15,30):return
        if not any(r['kind']=='evaluation_done' and r['date']==day for r in records):return
        index=engine.prices.get('000300',now)
        if not index or index[-1]['date']!=day:return
        universe={**candidates,**{k:p['name'] for k,p in engine.state()['positions'].items()}}
        scored=[];skips=[]
        for code,name in sorted(universe.items()):
            try:
                bars=engine.prices.get(code,now)
                if not bars or bars[-1]['date']!=day or bars[-1]['volume']<=0:
                    raise ValueError('缺少当日完整交易日线或停牌')
                detail=score(bars)
                raw=engine.prices.raw(code,now)
                close=next((b['close'] for b in raw if b['date']==day),None)
                if close is None or close<=0:raise ValueError('缺少当日不复权真实收盘价')
                scored.append(dict(code=code,name=name,date=day,price=close,**detail))
            except (OSError,ValueError,KeyError,TypeError,IndexError) as error:
                skips.append(dict(code=code,name=name,reason=str(error)))
        scored.sort(key=lambda r:(-r['score'],r['code']))
        top=[dict(row,rank=i+1) for i,row in enumerate(scored[:POLICY['top']])]
        # One atomic hash-chain record commits the whole board; a restart cannot
        # leave half a board or duplicate individual entries.
        engine.event('trend_board',now,entries=top,skips=skips,universe_count=len(universe),
                     scope=SCOPE,policy=POLICY,price_source='腾讯不复权真实收盘价',score_source='腾讯前复权；东方财富fqt=1核对')


def backfill(engine, now):
    with engine.lock:
        records=engine.ledger.rows()
        done={(r['target'],r['code'],r['horizon']) for r in records if r['kind']=='trend_backfill'}
        for board in records:
            if board['kind']!='trend_board':continue
            for entry in board['entries']:
                pending=[n for n in board['policy']['horizons'] if (board['hash'],entry['code'],n) not in done]
                if not pending:continue
                try:bars=engine.prices.raw(entry['code'],now)
                except (OSError,ValueError,KeyError,TypeError):continue
                future=[r for r in bars if r['date']>board['date']]
                for horizon in pending:
                    if len(future)<horizon:continue
                    row=future[horizon-1]
                    engine.event('trend_backfill',now,target=board['hash'],code=entry['code'],rank=entry['rank'],
                                 horizon=horizon,result_date=row['date'],return_pct=(row['close']/entry['price']-1)*100)


def snapshot(ledger):
    records=ledger.rows();boards=[r for r in records if r['kind']=='trend_board']
    valid={r['hash'] for r in boards}
    fills=[r for r in records if r['kind']=='trend_backfill' and r['target'] in valid]
    samples=len({(r['target'],r['code']) for r in fills})
    top10=[r['return_pct'] for r in fills if r['horizon']==5 and r['rank']<=10]
    return dict(latest=boards[-1] if boards else None,samples=samples,top10_5d_samples=len(top10),
                top10_5d_average=sum(top10)/len(top10) if top10 else None)


def section(data):
    board=data['latest'];w=(board['policy'] if board else POLICY)['weights'];average=data['top10_5d_average']
    lines=['范围：今日筛选股票 + 模拟仓持仓，不是全市场排名。',
           f"打分：均线 {w['ma']} + 20日涨幅 {w['momentum']} + 量比 {w['volume']} + 距新高 {w['high']}。",
           f"累计样本 {data['samples']}；前 10 名 5 日平均涨跌：{average:+.2f}%。" if average is not None else f"累计样本 {data['samples']}；前 10 名 5 日平均涨跌：暂无。"]
    if not board:lines.append('暂无榜单，等首个交易日收盘后生成。')
    else:
        lines.append(f"榜单日期：{board['date']}；范围内{board['universe_count']}只，展示前{len(board['entries'])}名；记账收盘价为不复权真实价")
        for r in board['entries']:
            lines.append(f"{r['rank']} | {r['code']} {r['name']} | 总分{r['score']:.2f} | 均线多头{'是' if r['ma_bull'] else '否'}（MA5/10/20={r['ma5']:.2f}/{r['ma10']:.2f}/{r['ma20']:.2f}） | 20日涨幅{r['momentum_pct']:+.4f}% | 日线量比{r['volume_ratio']:.2f} | 距60日最高价{r['high60']:.2f}的距离{r['distance_pct']:.2f}%")
        lines.append(f"跳过{len(board['skips'])}只")
        lines.extend(f"{r['code']} {r['name']}：{r['reason']}" for r in board['skips'])
    return '<section id="trends"><h2>06 趋势榜</h2><p>'+NOTICE+'</p><pre class="content">'+escape('\n'.join(lines))+'</pre></section>'
