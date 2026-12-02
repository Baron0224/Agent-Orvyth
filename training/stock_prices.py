"""Real daily prices only. Fixture injection belongs to tests, never this adapter."""
from datetime import datetime, timezone, timedelta
import json
from decimal import Decimal
import http.client
import math
import re
import urllib.request
from stock_config import VOLUME_TO_SHARES

CN = timezone(timedelta(hours=8))
FETCH_ATTEMPTS = 3
ABS_PRICE_TOLERANCE = Decimal("0.011")
REL_PRICE_TOLERANCE = Decimal("0.0005")
# Short direct probe only when a PC relay is configured; Tencent path keeps timeout=20.
RELAY_DIRECT_TIMEOUT = 3
EASTMONEY_KLINE = ('https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={secid}'
                   '&klt=101&fqt=1&beg=0&end=20500101&lmt=640'
                   '&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57')


class DataIncomplete(ValueError):
    """Fetching failed; this must never become a price verdict."""


class AdjustmentUnconfirmed(DataIncomplete):
    """The pinned comparison source is unavailable; never substitute it."""


# Calibrated 2026-11-27 against Tencent live volume and turnover (yuan).
# Main/ChiNext/BSE K volume: lots; STAR K volume: shares.


def board(code):
    if code.startswith(('4', '8', '92')): return 'bse'
    if code.startswith(('688', '689')): return 'star'
    if code.startswith(('300', '301')): return 'chinext'
    return 'main'


def symbol(code):
    if not re.fullmatch(r'\d{6}', code): raise ValueError('股票代码需六位数字')
    return ('bj' if board(code) == 'bse' else 'sh' if code.startswith(('6', '000300')) else 'sz') + code


def eastmoney_secid(code):
    sym = symbol(code)
    return ('1.' if sym.startswith('sh') else '0.') + code


def eastmoney_url(code):
    return EASTMONEY_KLINE.format(secid=eastmoney_secid(code))


def read_json(url, timeout=20):
    raw = read_bytes(url, timeout)
    if len(raw) > 4000000: raise DataIncomplete('数据不完整：日线响应超过大小上限')
    try: return json.loads(raw)
    except (ValueError, UnicodeError) as error:
        raise DataIncomplete('数据不完整：日线响应无法完整解析') from error


def read_bytes(url, timeout=20):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            raw = response.read(4000001)
            declared = response.headers.get('Content-Length')
        if len(raw)>4000000 or (declared is not None and len(raw)!=int(declared)):
            raise DataIncomplete('数据不完整：响应过大或响应长度不足')
        return raw
    except (http.client.HTTPException, OSError, ValueError) as error:
        raise DataIncomplete('数据不完整：响应读取失败；'+str(error)) from error


def completed(rows, now):
    today = now.astimezone(CN).date().isoformat()
    return [r for r in rows if r['date'] < today or
            (r['date'] == today and (now.astimezone(CN).hour, now.minute) >= (15, 30))]


def parse(rows):
    try: return _parse(rows)
    except (ValueError, TypeError, IndexError, KeyError) as error:
        raise DataIncomplete('数据不完整：日线字段、日期或价格无效；'+str(error)) from error


def _parse(rows):
    result = []
    for r in rows:
        datetime.strptime(r[0], '%Y-%m-%d')
        values = [float(v) for v in r[1:6]]
        if len(values) != 5 or not all(math.isfinite(v) and v >= 0 for v in values):
            raise ValueError('日线价格或成交量缺失')
        o, c, h, low, v = values
        if min(o, c, h, low) <= 0 or h < max(o,c,low) or low > min(o,c,h):
            raise ValueError('日线开高低收无效')
        result.append(dict(zip(('date','open','close','high','low','volume'), [r[0],o,c,h,low,v])))
    if [r['date'] for r in result] != sorted({r['date'] for r in result}):
        raise DataIncomplete('数据不完整：日线日期重复或乱序')
    return result


def compare(primary, secondary, audit=None):
    dates = [[r['date'] for r in rows] for rows in (primary, secondary)]
    if not primary or len(primary) != len(secondary) or any(d != sorted(set(d)) for d in dates) or dates[0] != dates[1]:
        raise DataIncomplete('数据不完整：'+json.dumps(dict(primary_count=len(primary),secondary_count=len(secondary),primary_only=sorted(set(dates[0])-set(dates[1])),secondary_only=sorted(set(dates[1])-set(dates[0]))),ensure_ascii=False))
    other = {r['date']: r for r in secondary}
    pairs = [(r,other[r['date']]) for r in primary if r['date'] in other]
    if not pairs: raise ValueError('复权未确认：没有已完成的重叠日线')
    # Decimal makes an exact boundary (<=) independent of binary float noise.
    fields = []
    for a,b in pairs:
        for k in ('open','close','high','low'):
            price = Decimal(str(a[k]))
            difference = price - Decimal(str(b[k]))
            allowed = max(ABS_PRICE_TOLERANCE, abs(price)*REL_PRICE_TOLERANCE)
            fields.append(dict(date=a['date'],field=k,primary=a[k],secondary=b[k],
                               difference=float(difference),absolute_difference=float(abs(difference)),
                               allowed_difference=float(allowed),exceeded=abs(difference)>allowed))
    largest = max(fields,key=lambda item:item['absolute_difference'])
    differences = [item for item in fields if item['exceeded']]
    if audit:
        audit(dict(count=len(pairs),max_abs_difference=largest['absolute_difference'],
                   max_difference_detail=largest,absolute_tolerance=float(ABS_PRICE_TOLERANCE),
                   relative_tolerance=float(REL_PRICE_TOLERANCE),price_basis='腾讯主源各字段',
                   status='复权未确认' if differences else '复权已确认'))
    if differences:
        raise ValueError('复权未确认：双源价格不一致：'+json.dumps(differences,ensure_ascii=False))
    return len(pairs)


class Prices:
    def __init__(self, audit, fetch=read_json, relay=None):
        self.audit, self.fetch, self.cache = audit, fetch, {}
        self.relay = relay
        self.verified_day = None
        self.crosschecks = {}

    def verify_main(self, now):
        if self.verified_day == now.date().isoformat():return
        primary=self.get('600000',now)
        self.audit(dict(kind='primary_crosscheck',at=now.isoformat(),date=now.date().isoformat(),source='腾讯前复权 / 东方财富 fqt=1',**self.crosschecks['600000'],status='一致'))
        self.verified_day=now.date().isoformat()

    def _relay_data(self, code, now):
        if self.relay is None:
            return None
        data = self.relay(code, now.date().isoformat())
        if not isinstance(data, dict):
            return None
        inner = data.get('data')
        return inner if isinstance(inner, dict) else None

    def _relay_rows(self, other, now):
        rows=completed(parse([r.split(',') for r in other['klines'][-640:]]),now)
        if not rows:raise DataIncomplete('数据不完整：东方财富无已完成日线')
        return rows[-640:],'东方财富 fqt=1','relay'

    def secondary(self, code, now):
        # Eastmoney fqt=1 is the only permitted adjustment comparison source.
        url = eastmoney_url(code)
        try:
            if self.relay is not None and self.fetch is read_json:
                other = read_json(url, timeout=RELAY_DIRECT_TIMEOUT)['data']
            else:
                other = self.fetch(url)['data']
            rows=completed(parse([r.split(',') for r in other['klines'][-640:]]),now)
            if not rows:raise DataIncomplete('数据不完整：东方财富无已完成日线')
            # The endpoint can ignore lmt; select the requested trailing window.
            return rows[-640:],'东方财富 fqt=1','direct'
        except DataIncomplete as error:
            other = self._relay_data(code, now)
            if other is not None:
                return self._relay_rows(other, now)
            if isinstance(error.__cause__, (OSError, http.client.HTTPException)):
                raise AdjustmentUnconfirmed('复权未确认：东方财富 fqt=1 不可达；'+str(error)) from error
            raise
        except (OSError, http.client.HTTPException) as error:
            other = self._relay_data(code, now)
            if other is not None:
                return self._relay_rows(other, now)
            raise AdjustmentUnconfirmed('复权未确认：东方财富 fqt=1 不可达；'+str(error)) from error
        except (ValueError, KeyError, TypeError, IndexError) as error:
            other = self._relay_data(code, now)
            if other is not None:
                return self._relay_rows(other, now)
            raise DataIncomplete('数据不完整：东方财富 fqt=1 响应不可用；'+str(error)) from error

    def raw(self, code, now=None):
        """Actual unadjusted subsequent prices for fills and next-open comparison."""
        now=(now or datetime.now(CN)).astimezone(CN)
        key=('raw',code,now.date().isoformat(),(now.hour,now.minute)>=(15,30))
        if key not in self.cache:
            sym=symbol(code)
            data=self.fetch('https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param='+sym+',day,,,640,')['data'][sym]
            self.cache[key]=completed(parse(data.get('day',[])),now)
        return self.cache[key]

    def get(self, code, now=None):
        for attempt in range(1, FETCH_ATTEMPTS+1):
            try: return self._get(code, now)
            except (OSError, KeyError, TypeError, IndexError, DataIncomplete) as error:
                status = '复权未确认' if isinstance(error, AdjustmentUnconfirmed) else '数据不完整'
                self.audit(dict(kind='price_fetch',code=code,attempt=attempt,status=status,verify_source='unverified',reason=str(error)))
                if attempt == FETCH_ATTEMPTS:
                    failure = AdjustmentUnconfirmed if isinstance(error, AdjustmentUnconfirmed) else DataIncomplete
                    raise failure(status+'：抓取失败，跳过该股；'+str(error)) from error

    def _get(self, code, now=None):
        now = now or datetime.now(CN)
        local = now.astimezone(CN)
        key = (code, local.date().isoformat(), (local.hour, local.minute) >= (15,30))
        # Only completed rows are cached; never reuse a pre-close response after 15:30.
        if key in self.cache: return self.cache[key]
        sym = symbol(code)
        data = self.fetch('https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param='+sym+',day,,,640,qfq')['data'][sym]
        explicit = 'qfqday' in data
        rows = completed(parse(data['qfqday'] if explicit else data.get('day', [])), now)
        evidence = {'kind':'price_source','code':code,'at':now.isoformat(),'source':'腾讯 qfqday' if explicit else '腾讯 day'}
        if code!='000300' and len(rows)<60:
            raise DataIncomplete('数据不完整：少于策略要求的60根已完成日线，跳过策略评估')
        if code != '000300':
            try:
                secondary,source,verify=self.secondary(code,now)
                count = compare(rows, secondary, audit=evidence.update)
                evidence.update(secondary=source,count=count,status='复权已确认',verify_source=verify)
            except DataIncomplete:
                raise
            except (OSError, KeyError, TypeError):
                raise
            except ValueError as error:
                self.audit({**evidence,'status':'复权未确认','reason':str(error)})
                raise ValueError('复权未确认：'+str(error)) from error
        else: evidence['status'] = '明确前复权序列' if explicit else '指数无需复权'; evidence['verify_source']='direct'
        if code != '000300':
            self.crosschecks[code] = {k:evidence[k] for k in ('count','max_abs_difference','max_difference_detail','absolute_tolerance','relative_tolerance','price_basis','verify_source')}
        self.audit(evidence)
        self.cache[key] = rows
        return rows
