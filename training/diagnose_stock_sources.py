"""Isolated evidence capture; never starts the app or strategy engine."""
import hashlib
import http.client
import json
from pathlib import Path
import sys
import time
import urllib.request
from datetime import datetime
import stock_prices as prices


def run(destination, code="688981"):
    root = Path(destination)
    root.mkdir(parents=True, exist_ok=False)
    summaries = []
    for number in range(1, 11):
        folder = root / f'{number:02d}'
        folder.mkdir()
        requests = []
        result = dict(run=number, at=datetime.now(prices.CN).isoformat(), requests=requests)

        def capture(url, text=False):
            raw = b''
            entry = dict(url=url)
            requests.append(entry)
            try:
                with urllib.request.urlopen(url, timeout=25) as response:
                    entry.update(status=response.status, headers=dict(response.headers))
                    try: raw = response.read()
                    except http.client.IncompleteRead as error:
                        raw = error.partial
                        raise prices.DataIncomplete('数据不完整：HTTP响应截断') from error
                return raw.decode('utf8') if text else json.loads(raw)
            except Exception as error:
                entry['error'] = repr(error)
                raise
            finally:
                name = f'response-{len(requests):02d}.bin'
                (folder / name).write_bytes(raw)
                entry.update(file=name, bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())

        # No alternate comparison source is permitted.
        adapter = prices.Prices(lambda event: None, fetch=capture)
        now = datetime.now(prices.CN)
        primary = secondary = []
        try:
            sym = prices.symbol(code)
            data = capture('https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param='+sym+',day,,,640,qfq')['data'][sym]
            primary = prices.completed(prices.parse(data.get('qfqday', data.get('day', []))), now)
            secondary, source, verify = adapter.secondary(code, now)
            result['secondary_source'] = source
            for label, rows in (('primary', primary), ('secondary', secondary)):
                result[label] = dict(count=len(rows), first=rows[0]['date'] if rows else None, last=rows[-1]['date'] if rows else None, dates=[r['date'] for r in rows])
                (folder / (label+'.json')).write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding='utf8')
            if len(primary) != 640 or len(secondary) != 640:
                raise prices.DataIncomplete(f'数据不完整：{code}预期640根，实际{len(primary)}/{len(secondary)}')
            result['count'] = prices.compare(primary, secondary)
            result['status'] = '一致'
        except Exception as error:
            result.update(status='数据不完整' if isinstance(error, (prices.DataIncomplete,OSError,KeyError,TypeError,IndexError)) else '价格核对失败', error=str(error))
        other = {r['date']: r for r in secondary}
        result['differences'] = [dict(date=a['date'], primary=a, secondary=other.get(a['date']), deltas={k:a[k]-other[a['date']][k] for k in ('open','close','high','low')} if a['date'] in other else None) for a in primary if a['date'] not in other or any(a[k] != other[a['date']][k] for k in ('open','close','high','low'))]
        (folder / 'manifest.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
        summaries.append(result)
        print(json.dumps(dict(run=number,status=result['status'],counts=[len(primary),len(secondary)],error=result.get('error'),requests=[dict(bytes=r['bytes'],sha256=r['sha256']) for r in requests]),ensure_ascii=False),flush=True)
        time.sleep(1)
    (root/'summary.json').write_text(json.dumps(summaries,ensure_ascii=False,indent=2),encoding='utf8')


if __name__ == '__main__':
    run(sys.argv[1], sys.argv[2] if len(sys.argv)>2 else "688981")
