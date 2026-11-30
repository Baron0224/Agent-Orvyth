"""Server rendered fifth block: inspectable without JavaScript or model text."""
from html import escape
from datetime import datetime
from stock_prices import CN


def number(value, signed=False):
    if value is None:return '待回填'
    return format(float(value), '+.2f' if signed else '.2f')


def amount(value):
    if value is None:return '待回填'
    value=float(value)
    if abs(value)>=100000000:return f'{value/100000000:.2f} 亿元'
    if abs(value)>=10000:return f'{value/10000:.2f} 万元'
    return f'{value:.2f} 元'


def section(data):
    m=data['market'];s=data['state']
    lines=['按收盘价模拟成交，结果会偏乐观。']
    if m:
        lines.append(f"大盘开关：沪深300 {number(m['index'])} / MA20 {number(m['index_ma20'])}；买信号{'开' if m['market_open'] else '停'}；截至 {m['date']}")
    else:lines.append('大盘开关：未评估')
    today=datetime.now(CN).date().isoformat()
    lines[-1]+='｜今日信号：'+('有' if any(r['date']==today for r in data['signals']) else '无')
    for r in data['signals']:
        if r['date']==today:lines.append(f"{r['at']} 策略信号：{'买入' if r['side']=='buy' else '卖出'} {r['code']} {r['name']} {number(r['price'])}元（规则：{r['rule']}）；已记账；{r['shares']}股；费用{number(r['fee'])}元；{r['reason']}")
    lines.append(f"模拟仓：总资金 {amount(data['capital'])}，现金 {amount(s['cash'])}，已用 {data['used_pct']:.2f}%，盈亏 {amount(data['pnl'])}")
    for p in s['positions'].values():
        lines.append(f"{p['code']} {p['name']} {p['shares']}股；买入价{number(p['buy'])}；现价{number(p['current'])}；持仓价差盈亏{amount(p['pnl'])}；止损线{number(p['stop'])}（距离{number(p['stop_distance_pct'])}%）；止盈线{number(p['take'])}（距离{number(p['take_distance_pct'])}%）")
    lines.append(f"战绩：信号 {len(data['signals'])}，已平仓 {len(s['closed'])}，赢 {data['wins']} / 输 {data['losses']}")
    returns={(r['target'],r['horizon']):r['return_pct'] for r in data['backfills']}
    lines.append('买信号记分牌（含未成交信号）')
    for r in data['signals']:
        if r['side']!='buy':continue
        results=' / '.join(f"{n}日：{returns[(r['hash'],n)]:+.2f}%" if (r['hash'],n) in returns else f'{n}日：待回填' for n in (1,3,5))
        next_open=next((b['next_open'] for b in data['backfills'] if b['target']==r['hash']),None)
        lines.append(f"{r['date']} {r['code']} 规则：{r['rule']}；{results}；次日开盘价：{number(next_open)}")
    def summary(items,horizons=(1,3,5)):
        if not any((r['hash'],n) in returns for r in items for n in horizons):return '/'.join(map(str,horizons))+' 日待回填'
        return '；'.join(f"{n}日平均{sum(v)/len(v):+.2f}%（{len(v)}条）" if (v:=[returns[(r['hash'],n)] for r in items if (r['hash'],n) in returns]) else f'{n}日待回填' for n in horizons)
    lines.append('观察账（永不自动买）')
    for category in ('跌停','涨停','连续跌停≥2天后首日收阳'):
        items=[r for r in data['observations'] if r['category']==category]
        lines.append(f"{'连续跌停' if category.startswith('连续跌停') else category}：今日 {sum(r['date']==(m['date'] if m else '') for r in items)}，累计 {len(items)}，{summary(items)}")
    lines.append('网上推荐登记（只记账，不自动买）')
    for source in sorted({r['source'] for r in data['recommendations']}):
        items=[r for r in data['recommendations'] if r['source']==source]
        lines.append(f'{source}：{len(items)}条；{summary(items,(1,3,5,20))}')
    if data['skips']:lines.append('最近跳过原因：'+str(data['skips'][-1].get('reason')))
    return '<section id="strategy"><h2>05 策略信号 · 模拟仓</h2><p>固定规则，模拟 1 个月；只记账，不自动下单</p><pre class="content">'+escape('\n'.join(lines))+'</pre><form id="recommend"><label>来源<input name="source" maxlength="80" required></label><label>代码<input name="code" pattern="[0-9]{6}" required></label><label>日期<input name="date" type="date" required></label><button>登记</button></form><p id="recommend-result"></p></section>'
