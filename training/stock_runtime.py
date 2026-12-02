"""Server worker; never writes the watcher's directory or replays old sessions."""
from datetime import datetime
import json
from pathlib import Path
import re
import threading

from stock_prices import CN

WATCHER = Path('/opt/stock-watcher/logs')


def market_rows(day):
    path=WATCHER/('market-'+day+'.json')
    if path.is_symlink() or path.resolve().parent!=WATCHER.resolve():raise ValueError('全市场路径不安全')
    with path.open('rb') as stream:raw=stream.read(10000001)
    if len(raw)>10000000:raise ValueError('全市场文件过大')
    data=json.loads(raw)
    if data['date']!=day:raise ValueError('全市场文件不是当日')
    return [dict(code=r['code'],name=r['name'],pct=r.get('pct',r.get('changepercent'))) for r in data['rows']]


def start(server):
    engine=server.stock_engine
    now=datetime.now(CN)
    if not any(r['kind']=='activation' for r in engine.ledger.rows()):
        server.stocks.ingest(baseline=True)
    # Each process start establishes a fresh boundary; failed deployments must not
    # authorize a later restart to replay an already closed session.
    engine.event('activation',now,start_date=now.date().isoformat(),allow_today=(now.hour,now.minute)<(15,30))
    server.stock_evaluation_lock=threading.Lock()
    worker=threading.Thread(target=loop,args=(server,),name='stock-worker',daemon=True)
    worker.start()
    return worker


def evaluate_day(server,now):
    engine=server.stock_engine;day=now.date().isoformat()
    try:
        records=engine.ledger.rows()
        screen=server.stocks.data.latest('screen')
        if screen['as_of']!=day:raise ValueError('等待当日真实筛选文件')
        candidates=dict(re.findall(r'^(\d{6})\s+(\S+)',screen['text'],re.M))
        if not any(r['kind']=='evaluation_start' and r['date']==day for r in records):
            engine.evaluate(candidates,now)
        if not any(r['kind']=='evaluation_done' and r['date']==day for r in engine.ledger.rows()):return
        from stock_trends import generate, backfill
        generate(engine,candidates,now)
        backfill(engine,now)
        from server_push import trends_summary
        records=engine.ledger.rows()
        board=next((r for r in reversed(records) if r['kind']=='trend_board' and r['date']==day),None)
        # Only today's real non-empty board is pushed; the dated key dedupes reruns.
        if board and board['entries']:
            server.stocks.ingest_events([('trends:'+day,'趋势榜：'+trends_summary(board,records),now.isoformat())])
        if not any(r['kind']=='observation_done' and r['date']==day for r in engine.ledger.rows()):
            engine.observe(market_rows(day),now)
            engine.event('observation_done',now)
        engine.backfill(now)
    except Exception:
        import logging
        logging.getLogger(__name__).error('收盘评估未验通；未伪造数据，将检查后续真实输出。')
    finally:server.stock_evaluation_lock.release()


def loop(server):
    engine=server.stock_engine;archive=engine.ledger.path.parent/'stock-briefs';archive.mkdir(exist_ok=True)
    while not server.stop_notifications.is_set():
        now=datetime.now(CN);day=now.date().isoformat()
        try:
            server.stocks.ingest()
            records=engine.ledger.rows();activation=next(r for r in reversed(records) if r['kind']=='activation')
            if now.weekday()==3 and (now.hour,now.minute)==(14,50):
                server.stocks.ingest_events([('thursday-reminder:'+day,'周四定投提醒（原提醒接替；不产生策略信号、不操作真实账户）',now.isoformat())])
            for r in records:
                if r['kind']=='signal' and r.get('shares'):
                    server.stocks.ingest_events([('trade:'+r['hash'],f"策略信号：{'买入' if r['side']=='buy' else '卖出'} {r['code']} {r['shares']}股（规则：{r['rule']}；模拟仓）",r['at'])])
            for kind,when in (('pre',(8,30)),('close',(15,35))):
                key=f'{kind}-{day}'
                if (now.hour,now.minute)!=when or any(r['kind']=='brief_archive' and r['key']==key for r in records):continue
                if now.weekday()>=5:continue
                text=server.stocks.brief(kind)
                dest=archive/(key+'.txt')
                # Archive first, publish one deduplicated event; no watcher writes.
                if not dest.exists():dest.write_text(text,encoding='utf8')
                server.stocks.ingest_events([('scheduled:'+key,'简报生成：'+text,now.isoformat())])
                engine.event('brief_archive',now,key=key,file=dest.name)
            can_run=day>activation['start_date'] or (day==activation['start_date'] and activation['allow_today'])
            if can_run and (now.hour,now.minute)>=(15,30):
                if server.stock_evaluation_lock.acquire(blocking=False):
                    threading.Thread(target=evaluate_day,args=(server,now),name='stock-evaluation',daemon=True).start()
        except Exception:
            # No source bodies or credentials in process logs. API exposes skip reasons.
            import logging
            logging.getLogger(__name__).error('股票任务暂未验通，将重试；未伪造数据。')
        server.stop_notifications.wait(30)
