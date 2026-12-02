"""Xianyu radar intake: append-only ledger + idempotent in-app notification.

The VPS never touches Xianyu; the PC radar uploads already-discovered alerts.
Dedup and notification share one SQLite transaction so a retry can never
produce a second notification; the JSONL ledger self-heals on duplicate.
"""
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import threading
import time
from urllib.parse import parse_qs, urlsplit

INTAKE_ENV = 'ORVYTH_XIANYU_INTAKE'
TOKEN_ENV = 'ORVYTH_XIANYU_TOKEN'
MAX_BODY_BYTES = 64 * 1024
LEDGER_NAME = 'xianyu-alerts.jsonl'
CN = timezone(timedelta(hours=8))
ITEM_ID_RE = re.compile(r'\d{1,32}')
_LEDGER_LOCK = threading.Lock()


def _text(value, label, limit):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{label}不能为空')
    if len(value) > limit:
        raise ValueError(f'{label}过长')
    return value


def _number(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f'{label}必须是正数')
    return value


def _validate(payload):
    if not isinstance(payload, dict):
        raise ValueError('请求格式不正确')
    item_id = payload.get('item_id')
    if not isinstance(item_id, str) or not ITEM_ID_RE.fullmatch(item_id):
        raise ValueError('商品编号不正确')
    title = _text(payload.get('title'), '标题', 1000)
    game = _text(payload.get('game'), '游戏', 100)
    price = _number(payload.get('price'), '价格')
    threshold = _number(payload.get('threshold'), '阈值')
    link = payload.get('link')
    try:
        parsed = urlsplit(link)
        host = parsed.hostname or ''
        valid_link = (parsed.scheme == 'https' and (host == 'goofish.com' or host.endswith('.goofish.com'))
                      and parsed.path == '/item' and parse_qs(parsed.query).get('id', [''])[0] == item_id)
    except (ValueError, AttributeError):
        valid_link = False
    if not valid_link:
        raise ValueError('链接不正确')
    discovered = payload.get('discovered_at')
    try:
        stamp = datetime.fromisoformat(discovered)
    except (ValueError, TypeError):
        raise ValueError('发现时间不正确') from None
    if stamp.tzinfo is None:
        raise ValueError('发现时间必须带时区')
    return dict(item_id=item_id, title=title, price=price, game=game, threshold=threshold,
                link=link, discovered_at=stamp.astimezone(CN).isoformat())


def _ledger_ids(path):
    ids = set()
    try:
        with open(path, encoding='utf-8') as stream:
            for line in stream:
                if line.strip():
                    try:
                        ids.add(json.loads(line)['item_id'])
                    except (ValueError, KeyError, TypeError):
                        pass
    except OSError:
        pass
    return ids


def _append_ledger(path, record):
    with _LEDGER_LOCK:
        path = Path(path)
        if record['item_id'] in _ledger_ids(path):
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'a', encoding='utf-8') as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        return True


def record_alert(store, owner, payload, ledger_path):
    record = _validate(payload)
    with store.connect() as db:
        db.execute('CREATE TABLE IF NOT EXISTS xianyu_alert_ids (owner TEXT NOT NULL, item_id TEXT NOT NULL, PRIMARY KEY (owner, item_id))')
        fresh = db.execute('INSERT OR IGNORE INTO xianyu_alert_ids VALUES (?,?)', (owner, record['item_id'])).rowcount
        if fresh:
            content = f"闲鱼捡漏：{record['game']} ¥{record['price']}（阈值 ¥{record['threshold']}）\n{record['link']}"
            db.execute("INSERT INTO server_notifications(owner,content,triggered,kind) VALUES (?,?,?,'xianyu')",
                       (owner, content, time.time()))
    record['uploaded_at'] = datetime.now(CN).isoformat()
    _append_ledger(ledger_path, record)
    return {'ok': True, 'duplicate': not fresh, 'item_id': record['item_id']}