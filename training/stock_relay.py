"""PC relay (server side): Eastmoney fetch manifest and landed raw responses.

The VPS cannot reach Eastmoney reliably; a PC in China fetches the same pinned
fqt=1 kline URL and uploads the untouched response text. This module only builds
the manifest and stores/reads landed responses; it never fetches prices itself
and never alters the Tencent path or the comparison tolerances.
"""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import stat

from stock_prices import CN, eastmoney_url

RELAY_ROOT = Path('/opt/orvyth/data/relay')
MAX_RAW_BYTES = 4000000
MAX_UPLOAD_BYTES = 128 * 1024 * 1024
OBS_BATCH_SIZE = 20
QUEUES = ('essential', 'observation')
GROUP_ORDER = ('self_check', 'candidate', 'holding', 'observation', 'extra')
SELF_CHECK_CODES = ('600000', '000300')
CODE_RE = re.compile(r'\d{6}')
DAY_RE = re.compile(r'\d{4}-\d{2}-\d{2}')


def _validate_code(code):
    if not isinstance(code, str) or not CODE_RE.fullmatch(code):
        raise ValueError('股票代码需六位数字')
    return code


def _validate_day(day):
    if not isinstance(day, str) or not DAY_RE.fullmatch(day):
        raise ValueError('交易日格式不正确')
    datetime.strptime(day, '%Y-%m-%d')
    return day


def _day_dir(root, day):
    root = Path(root)
    directory = root / day
    if directory.resolve().parent != root.resolve():
        raise ValueError('中转路径不安全')
    return directory


def landed_codes(day, root=RELAY_ROOT):
    directory = Path(root) / day
    if not directory.is_dir():
        return set()
    result = set()
    for path in directory.iterdir():
        if path.suffix == '.json' and CODE_RE.fullmatch(path.stem) and path.is_file() and not path.is_symlink():
            result.add(path.stem)
    return result


def read_response(code, day, root=RELAY_ROOT):
    """Parsed Eastmoney response for code on the evaluation trading day, or None."""
    try:
        _validate_code(code)
        _validate_day(day)
        directory = Path(root) / day
        path = directory / (code + '.json')
        if path.is_symlink() or path.resolve().parent != directory.resolve():
            return None
        with path.open('rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                return None
            raw = stream.read(MAX_RAW_BYTES + 1)
        if len(raw) > MAX_RAW_BYTES:
            return None
        data = json.loads(raw.decode('utf-8'))
        if not isinstance(data, dict) or not isinstance(data.get('data'), dict) or not isinstance(data['data'].get('klines'), list):
            return None
        return data
    except (OSError, ValueError, UnicodeError):
        return None


def store_upload(payload, root=RELAY_ROOT):
    if not isinstance(payload, dict):
        raise ValueError('请求格式不正确')
    day = _validate_day(payload.get('day'))
    results = payload.get('results')
    if not isinstance(results, list):
        raise ValueError('结果格式不正确')
    directory = _day_dir(root, day)
    directory.mkdir(parents=True, exist_ok=True)
    stored, failed, rejected = [], [], []
    for item in results:
        if not isinstance(item, dict):
            rejected.append(None)
            continue
        code = item.get('code')
        try:
            _validate_code(code)
        except ValueError:
            rejected.append(code)
            continue
        if not item.get('ok'):
            failed.append(code)
            continue
        raw = item.get('raw')
        if not isinstance(raw, str) or not raw or len(raw.encode('utf-8')) > MAX_RAW_BYTES:
            rejected.append(code)
            continue
        try:
            data = json.loads(raw)
            if not isinstance(data, dict) or not isinstance(data.get('data'), dict) or not isinstance(data['data'].get('klines'), list):
                raise ValueError('响应结构不正确')
        except (ValueError, UnicodeError):
            rejected.append(code)
            continue
        target = directory / (code + '.json')
        temporary = directory / (code + '.json.tmp')
        with open(temporary, 'w', encoding='utf-8', newline='') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        stored.append(code)
    return dict(day=day, stored=len(stored), failed=len(failed), rejected=len(rejected), codes=stored)


def _obs_cursor(root):
    try:
        return json.loads((Path(root) / 'obs-cursor.json').read_text(encoding='utf-8')).get('last')
    except (OSError, ValueError):
        return None


def manifest(server, root=RELAY_ROOT, day=None, queue='essential'):
    if queue not in QUEUES:
        raise ValueError('队列只能是 essential 或 observation')
    day = day or datetime.now(CN).date().isoformat()
    _validate_day(day)
    groups = {group: {} for group in GROUP_ORDER}
    try:
        screen = server.stocks.data.latest('screen')
        if screen.get('as_of') == day:
            for code, name in re.findall(r'^(\d{6})\s+(\S+)', screen['text'], re.M):
                groups['candidate'].setdefault(code, name)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        for code, position in server.stock_engine.state()['positions'].items():
            groups['holding'].setdefault(code, position.get('name', ''))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        from stock_runtime import market_rows
        from stock_strategy import limit_rate
        records = server.stock_engine.ledger.rows()
        previous = {r['code'] for r in records if r['kind'] == 'observation' and r.get('category') == '跌停'}
        for row in market_rows(day):
            code = row['code']
            rate = limit_rate(code, row['name'])
            if abs(float(row.get('pct') or 0)) >= rate * 100 - 1 or code in previous:
                groups['observation'].setdefault(code, row['name'])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    for code in SELF_CHECK_CODES:
        groups['self_check'].setdefault(code, '')
    for code in os.environ.get('RELAY_EXTRA_CODES', '').split(','):
        code = code.strip()
        if CODE_RE.fullmatch(code):
            groups['extra'].setdefault(code, '')
    # A code belongs to its highest-priority group only, so queues never overlap.
    assigned = {}
    for group in GROUP_ORDER:
        for code, name in groups[group].items():
            if code not in assigned:
                assigned[code] = [group, name]
            elif not assigned[code][1] and name:
                assigned[code][1] = name
    landed = landed_codes(day, root)
    if queue == 'essential':
        ordered = [code for code in sorted(assigned, key=lambda c: (GROUP_ORDER.index(assigned[c][0]), c))
                   if assigned[code][0] != 'observation' and code not in landed]
    else:
        universe = sorted(code for code in assigned if assigned[code][0] == 'observation')
        ordered = []
        if universe:
            last = _obs_cursor(root)
            start = universe.index(last) + 1 if last in universe else 0
            batch = [universe[(start + i) % len(universe)] for i in range(min(OBS_BATCH_SIZE, len(universe)))]
            Path(root).mkdir(parents=True, exist_ok=True)
            temporary = Path(root) / 'obs-cursor.json.tmp'
            temporary.write_text(json.dumps({'last': batch[-1]}), encoding='utf-8')
            os.replace(temporary, Path(root) / 'obs-cursor.json')
            ordered = [code for code in batch if code not in landed]
    codes = [dict(code=code, name=assigned[code][1], group=assigned[code][0], url=eastmoney_url(code))
             for code in ordered]
    return dict(day=day, queue=queue, count=len(codes), codes=codes)