"""Read-only stock evidence, deterministic reporting and server notification dedup."""
import csv
from datetime import datetime, timezone, timedelta
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import stat
import threading
import time
import urllib.request

import stock_config as cfg
from deepseek_cloud import open_chat

CN = timezone(timedelta(hours=8))


class StockData:
    def __init__(self, root=cfg.DATA_ROOT):
        self.root = Path(root).absolute()

    def read(self, name):
        if not isinstance(name, str) or '..' in name or any(c in name for c in '/\\:') or not any(re.fullmatch(p,name) for p in cfg.FILES.values()):
            raise ValueError('拒绝读取白名单之外的路径。')
        path = self.root / name
        for parent in (path, *path.parents):
            if parent.is_symlink() or (hasattr(parent,'is_junction') and parent.is_junction()):
                raise ValueError('拒绝软链接或目录链接。')
        if path.resolve().parent != self.root.resolve():
            raise ValueError('真实路径不在白名单内。')
        with path.open('rb') as f:
            before = path.stat(); actual = os.fstat(f.fileno())
            if not stat.S_ISREG(actual.st_mode) or (before.st_dev,before.st_ino)!=(actual.st_dev,actual.st_ino):
                raise ValueError('仅允许稳定的普通文件。')
            raw = f.read(cfg.MAX_BYTES + 1)
        if len(raw)>cfg.MAX_BYTES: raise ValueError('输出文件超过读取上限。')
        return raw.decode('utf-8-sig')

    def latest(self, kind):
        names = sorted(p.name for p in self.root.iterdir() if re.fullmatch(cfg.FILES[kind],p.name))
        if not names: return {'file':None,'text':'暂无数据','as_of':None}
        name=names[-1];text=self.read(name)
        match=re.search(r'\d{4}-\d{2}-\d{2}',name)
        if not match:
            match=re.search(r'\d{4}-\d{2}-\d{2}',text)
        return {'file':name,'text':text,'as_of':match[0] if match else None}


def tencent_query():
    # Same public quote protocol as stock-watcher; never fetch user-provided URLs.
    request=urllib.request.Request('https://qt.gtimg.cn/q=sh000300,usNDX',headers={'User-Agent':'Orvyth stock viewer'})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request,timeout=8) as response:
        raw=response.read(32769)
    if len(raw)>32768: raise ValueError('行情响应过大')
    text=raw.decode('gb18030');rows=[]
    for symbol,name,zone in [('sh000300','沪深300','Asia/Shanghai'),('usNDX','纳斯达克100','America/New_York')]:
        match=re.search(r'v_'+symbol+r'="([^"]+)"',text)
        if not match:raise ValueError('缺少指数行情')
        fields=match[1].split('~')
        price,prev=float(fields[3]),float(fields[4])
        if not math.isfinite(price) or not math.isfinite(prev) or prev<=0:raise ValueError('行情数值无效')
        rows.append({'name':name,'price':price,'pct':round((price/prev-1)*100,4),'data_time_raw':fields[30], 'timezone':zone})
    return rows


class Quotes:
    def __init__(self, fetch=tencent_query):
        self.fetch=fetch; self.saved=None;self.at=0;self.lock=threading.Lock()

    def get(self, force=False):
        with self.lock:
            if not force and self.saved and time.monotonic()-self.at<cfg.CACHE_SECONDS:
                return self.saved
            stamp=datetime.now(CN).isoformat(timespec='seconds')
            try:
                rows=self.fetch()
                if len(rows)!=2:raise ValueError('缺少指数')
                for row in rows:
                    if not math.isfinite(float(row['pct'])):raise ValueError('无效涨跌幅')
                    row.update(distance_up=round(2-row['pct'],4),distance_down=round(row['pct']+2,4))
                result={'status':'ok','queried_at':stamp,'rows':rows}
                self.saved=result;self.at=time.monotonic()
                return result
            except (OSError,ValueError,KeyError,IndexError,TypeError):
                self.saved=None
                return {'status':'暂时取不到','queried_at':stamp,'rows':[]}


def readonly_records(stocks, engine, code, date=None):
    """Equality filters on the existing allowlisted CSV and ledger readers."""
    result = {'代码': code, '日期过滤': date or '所有已记录日期（不是今日数据）'}
    try:
        source = stocks.data.latest('signals')
        rows = list(csv.DictReader(io.StringIO(source['text']))) if source['file'] else []
        result['记分牌'] = [{k: r.get(k) or '暂无' for k in ('date','code','name','rules','return_1','return_3','return_5')}
                           for r in rows if r.get('code') == code and (date is None or r.get('date') == date)] or '暂无'
    except Exception:
        result['记分牌'] = '暂无（读取失败）'
    try:
        rows = engine.ledger.rows()
        selected = [r for r in rows if r.get('code') == code and r['kind'] in ('signal','observation','recommendation') and (date is None or r.get('date') == date)]
        hashes = {r['hash'] for r in selected}
        result['账本记录'] = [{k:r[k] for k in ('kind','date','code','side','rule') if k in r} for r in selected] or '暂无'
        result['账本回填'] = [{k:r[k] for k in ('horizon','result_date','return_pct') if k in r}
                              for r in rows if r['kind']=='backfill' and r.get('target') in hashes] or '暂无'
    except Exception:
        result['账本记录'] = '暂无（读取失败）'
    return result


def readonly_status(stocks, engine, now):
    """Reuse existing readers, never fetch quotes/prices or append ledger events."""
    day = now.date().isoformat()
    result = {}
    def collect(label, read):
        try:
            result[label] = read()
        except FileNotFoundError:
            result[label] = '暂无'
        except Exception:
            result[label] = '暂无（读取失败）'
    def indices():
        cached = stocks.quotes.saved
        if not cached:
            return '暂无（尚无股票页行情缓存；自查不触发行情查询）'
        return [{'指数': r['name'], '源时间原文（可能为历史）': r['data_time_raw'], '时区': r['timezone'],
                 '缓存查询时间': cached['queried_at'], '今日数据': r['data_time_raw']
                 if re.sub(r'[-/]', '', r['data_time_raw']).startswith(day.replace('-', '')) else '暂无'} for r in cached['rows']]
    def screen():
        data = stocks.data.latest('screen')
        if data['as_of'] != day:
            return {'今日': '暂无', '最近筛选日期（历史）': data['as_of'] or '暂无'}
        entries = dict(re.findall(r'^(\d{6})\s+([^|\n]+?)\s*[|｜]', data['text'], re.M))
        return {'筛选日期': day, '只数（代码去重）': len(entries), '清单': list(entries.items())}
    def scoreboard():
        data = stocks.data.latest('signals')
        rows = list(csv.DictReader(io.StringIO(data['text']))) if data['file'] else []
        rows = [r for r in rows if r.get('date') == day]
        if not rows:
            return '暂无（没有当日规则触发记录）'
        return {'日期': day, '记录数': len(rows), '已回填条数': {
            str(n)+'日': sum(r.get('return_'+str(n)) not in (None, '') for r in rows) for n in (1,3,5)}}
    def brief():
        data = stocks.data.latest('brief')
        return {'今日简报': '已有' if data['as_of'] == day else '暂无', '最新简报日期': data['as_of'] or '暂无'}
    def portfolio():
        rows = engine.ledger.rows()
        if not any(r['kind'] == 'evaluation_done' and r['date'] == day for r in rows):
            return '暂无（没有当日完成的模拟仓评估；不拿旧估值冒充今日）'
        state = engine.state()
        return {'日期': day, '现金': state['cash'], '持仓只数': len(state['positions']), '已平仓次数': len(state['closed'])}
    def trends():
        from stock_trends import snapshot
        board = snapshot(engine.ledger)['latest']
        return {'今日趋势榜': '已生成' if board and board['date'] == day else '暂无',
                '最新生成日期（可能为历史）': board['date'] if board else '暂无'}
    for label, read in (('01 两指数状态', indices), ('02 筛选清单与档案卡', screen),
                        ('03 规则触发与记分牌', scoreboard), ('04 简报', brief),
                        ('05 策略信号·模拟仓', portfolio), ('06 趋势榜', trends)):
        collect(label, read)
    return result


class Stocks:
    def __init__(self, store, owner, root=cfg.DATA_ROOT, fetch=tencent_query):
        self.store,self.owner,self.data=store,owner,StockData(root)
        self.quotes=Quotes(fetch)
        with store.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS stock_event_ids (owner TEXT NOT NULL,event_id TEXT NOT NULL,PRIMARY KEY(owner,event_id))')

    def snapshot(self):
        result={'indices':self.quotes.get(),'real_data':self.data.root == Path('/opt/stock-watcher/logs').absolute()}
        for kind in ('screen','signals','brief'):
            try:result[kind]=self.data.latest(kind)
            except FileNotFoundError:result[kind]={'file':None,'text':'暂无数据','as_of':None}
        rows=list(csv.DictReader(io.StringIO(result['signals']['text']))) if result['signals']['file'] else []
        result['scoreboard']={'as_of':max((r['date'] for r in rows),default=None),'rows':rows}
        result['rules']=sorted({r['rules'] for r in rows if r.get('rules')})
        return result

    def facts(self, snapshot):
        s=snapshot
        # Screening evidence includes cards; no profile, memory, chat or tool history.
        chunks=[x for x in s['screen']['text'].splitlines() if x.strip()]
        return chunks + [f"{r['date']} {r['code']} {r['name']} 规则 {r['rules']} 触发；信号日收盘价{r['close']}元；1/3/5日结果{r.get('return_1') or '暂无数据'}/{r.get('return_3') or '暂无数据'}/{r.get('return_5') or '暂无数据'}%" for r in s['scoreboard']['rows']]

    def fallback(self,s):
        rows=s['scoreboard']['rows'];latest=max((r['date'] for r in rows),default='暂无数据')
        results=sum(bool(r.get('return_5')) for r in rows)
        return f"不提供买卖建议或涨跌预测。数据截至{latest}（北京时间交易日）；规则清单："+'；'.join(s['rules'])+f'。记分牌：{len(rows)}条记录，已有5日结果{results}条。'

    def guard(self, text, snapshot):
        return self.fallback(snapshot) if re.search(cfg.OUTPUT_BLOCK,text) else text

    def ask(self, question):
        if not isinstance(question,str) or not 0<len(question)<=1000:raise ValueError('问题需1至1000字。')
        if '..' in question or re.search(r'[A-Za-z]:|[/\\]|软链接|symlink|读取|文件|\.ya?ml\b',question):
            raise ValueError('股票问答拒绝读取路径。')
        s=self.snapshot()
        if re.search(cfg.INPUT_BLOCK,question):return self.fallback(s)
        facts=self.facts(s)
        codes=re.findall(r'(?<!\d)\d{6}(?!\d)',question)
        if codes:
            facts=[f for f in facts if any(code in f for code in codes)]
        elif not re.search(r'筛选|名单|信号|记分|规则|档案',question):
            return '盯股数据里没有这项数据，不能补编。'
        if not facts:return '盯股数据里没有这只股票或这项数据，不能补编。'
        if re.search(r'筛选|名单',question):
            facts=[f for f in facts if re.match(r'\d{6}\s',f) and '|' in f][:30]
        else: facts=facts[:60]
        evidence=[{'id':i,'text':f} for i,f in enumerate(facts)]
        if not os.environ.get('DEEPSEEK_API_KEY','').strip():raise RuntimeError('未配置DeepSeek密钥。')
        text=[]
        payload={'question':question,'as_of':s['screen']['as_of'],'evidence':evidence}
        with open_chat([{'role':'system','content':cfg.SYSTEM},{'role':'user','content':json.dumps(payload,ensure_ascii=False)}],'deepseek-cloud:deepseek-flash') as response:
            for raw in response:text.append(json.loads(raw).get('message',{}).get('content',''))
        raw_answer=''.join(text)
        if re.search(cfg.OUTPUT_BLOCK,raw_answer):return self.fallback(s)
        try:
            ids=json.loads(raw_answer)
            if not isinstance(ids,list) or not ids or any(type(i)!=int or i<0 or i>=len(facts) for i in ids):raise ValueError()
        except (ValueError,TypeError):return '盯股数据里没有可确认的回答，不能补编。'
        answer='数据截至'+str(s['screen']['as_of'])+'（北京时间交易日）：\n'+'\n'.join(facts[i] for i in dict.fromkeys(ids))
        answer=answer.replace('信号','规则触发记录')
        return self.guard(answer,s)

    def brief(self, kind):
        if kind not in ('pre','close'):raise ValueError('简报类型不正确。')
        s=self.snapshot();q=self.quotes.get(force=True)
        lines=[('盘前简报（08:30口径）' if kind=='pre' else '收盘简报'), '生成时间：'+datetime.now(CN).isoformat(timespec='seconds')+'（北京时间）']
        for row in q['rows']:
            lines.append(f"{row['name']}：{row['pct']:+.4f}%；来源时间原文{row['data_time_raw']}，时区{row['timezone']}；查询时间{q['queried_at']}。源时间未提供完整交易日时不推断隔夜交易日。")
        if not q['rows']:lines.append('指数：暂时取不到；查询时间'+q['queried_at'])
        lines += [f"最近筛选数据截至{s['screen']['as_of'] or '暂无数据'}（北京时间交易日）；不把旧一期冒充昨日或今日。",
                  f"记分牌截至{s['scoreboard']['as_of'] or '暂无数据'}：共{len(s['scoreboard']['rows'])}条；已有1/3/5日结果："+'/'.join(str(sum(bool(r.get('return_'+str(n))) for r in s['scoreboard']['rows'])) for n in (1,3,5))+'条。',
                  '今日生效规则清单：盯股数据里没有生效日期，无法确认。',
                  '输出文件可确认的历史规则：'+'；'.join(s['rules'])]
        latest=s['scoreboard']['as_of']
        for rule in s['rules']:
            count=sum(r['date']==latest and r['rules']==rule for r in s['scoreboard']['rows'])
            lines.append(f'规则 {rule} 触发：{latest}记录{count}条（北京时间交易日）。')
        return self.guard('\n'.join(lines),s)

    def ingest(self, baseline=False):
        # No live watcher polling in phase one. Explicitly process sample events.
        sources=[self.data.latest('signal_events'),self.data.latest('brief')]
        events=[]
        alerts=self.data.latest('events')
        for line in alerts['text'].splitlines():
            match=re.match(r'\[([^]]+)\] (.*)',line)
            if match and re.search(r'(沪深300|纳斯达克100).*触发提醒|周四.*定投|定投.*提醒',match[2]):
                events.append(('index:'+hashlib.sha256(line.encode()).hexdigest(),'指数异动：'+match[2],match[1]+' +08:00'))
        for source in sources:
            if not source['file']:continue
            kind='规则触发记录' if source['file'].startswith('signals') else '简报生成'
            for index,line in enumerate(source['text'].splitlines()):
                if kind=='规则触发记录' and not re.match(r'\d{6}\s',line):continue
                if kind=='简报生成' and index:continue
                code=re.match(r'\d{6}',line)
                events.append((source['file']+(':'+code[0] if code else ''),kind+'：'+line,source['as_of']))
        if baseline:
            with self.store.connect() as db:
                db.executemany('INSERT OR IGNORE INTO stock_event_ids VALUES (?,?)',[(self.owner,hashlib.sha256(key.encode()).hexdigest()) for key,_,_ in events])
            return 0
        return self.ingest_events(events)

    def ingest_events(self,events):
        added=0
        with self.store.connect() as db:
            for key,summary,stamp in events:
                event_id=hashlib.sha256(key.encode()).hexdigest()
                if db.execute('INSERT OR IGNORE INTO stock_event_ids VALUES (?,?)',(self.owner,event_id)).rowcount:
                    kind = 'brief' if summary.startswith('简报生成：') else 'sell' if summary.startswith('策略信号：卖出') else 'trends' if summary.startswith('趋势榜：') else 'other'
                    db.execute('INSERT INTO server_notifications(owner,content,triggered,kind) VALUES (?,?,?,?)',(self.owner,str(stamp)+' '+summary,time.time(),kind))
                    added+=1
        return added
