"""Deliver committed notifications: throttled sends, xianyu burst summaries, bounded retries.

Never log credentials or provider response bodies. Failed pushes stay in the
in-app ledger and retry every 10 minutes up to 6 times before giving up.
"""
import json
import logging
import os
import re
import threading
import time
import urllib.parse
import urllib.request

KEY_ENV = 'ORVYTH_SERVERCHAN_SENDKEY'
POLL_SECONDS = 2
MIN_SEND_INTERVAL = 4.0
RETRY_SECONDS = 600.0
MAX_RETRIES = 6
BURST_LIMIT = 3
# The IP origin in ORVYTH_PUBLIC_ORIGIN cannot complete browser login under
# Secure cookies; the phone-usable entry is the HTTPS domain.
STOCKS_URL = 'https://orvyth.duckdns.org/stocks'
LOG = logging.getLogger('orvyth.push')
# journald only captures stderr; without a handler INFO-level classified logs vanish.
LOG.setLevel(logging.INFO)
LOG.propagate = False
if not LOG.handlers:
    LOG.addHandler(logging.StreamHandler())


def message(kind, content):
    if kind == 'reminder':
        title, lines = 'Orvyth：提醒到时间了', [content.splitlines()[0][:120]]
    elif kind == 'sell':
        title = 'Orvyth：模拟仓卖出信号'
        lines = [content.split('策略信号：', 1)[-1].splitlines()[0][:160]]
    elif kind == 'brief':
        title = 'Orvyth：简报已生成'
        text = content.split('简报生成：', 1)[-1]
        lines = [text.splitlines()[0][:100]]
        numbers = [line.split('；来源时间')[0][:120] for line in text.splitlines()
                   if line.startswith(('沪深300：', '纳斯达克100：'))]
        if numbers:
            lines.append('；'.join(numbers))
    elif kind == 'xianyu':
        text = content.split('闲鱼捡漏：', 1)[-1]
        lines = text.splitlines()
        title = 'Orvyth：闲鱼捡漏 ' + lines[0].split('（阈值')[0][:80]
        lines = lines[:2]
    elif kind == 'trends':
        body = content.split('趋势榜：', 1)[-1]
        return '今日趋势榜', body + '\n详情打开 Orvyth 看 ' + STOCKS_URL
    else:
        return None
    return title, '\n'.join(lines) + '\n详情打开 Orvyth 看'


def trends_summary(board, records):
    """Render today's push body from ledger rows only; never model-generated."""
    valid = {r['hash'] for r in records if r['kind'] == 'trend_board'}
    fills = [r for r in records if r['kind'] == 'trend_backfill' and r['target'] in valid]
    samples = len({(r['target'], r['code']) for r in fills})
    lines = [f"{r['code']} {r['name']} {r['score']:.2f}" for r in board['entries'][:5]]
    if fills:
        parts = []
        for horizon in (1, 3, 5):
            values = [r['return_pct'] for r in fills if r['horizon'] == horizon]
            parts.append(f'{horizon}日 {sum(values) / len(values):+.2f}%' if values else f'{horizon}日 回填积累中')
        lines.append(f'累计样本 {samples}；' + ' / '.join(parts))
    else:
        lines.append(f'累计样本 {samples}；回填积累中')
    lines.append('按公开公式给技术面打分排名 · 不是涨跌预测')
    return '\n'.join(lines)


def xianyu_bucket(triggered):
    return int(triggered // 60)


def xianyu_summary(contents):
    entries = []
    for content in contents:
        lines = content.splitlines()
        match = re.search(r'¥([0-9]+(?:\.[0-9]+)?)（阈值', lines[0] if lines else '')
        entries.append((float(match.group(1)) if match else None, lines[-1] if lines else ''))
    priced = [e for e in entries if e[0] is not None]
    count = len(contents)
    title = f'Orvyth：闲鱼捡漏 {count} 条'
    if priced:
        best = min(priced, key=lambda e: e[0])
        body = f'本轮 {count} 条新捡漏，最低 ¥{best[0]:g}\n{best[1]}\n详情打开 Orvyth 看'
    else:
        body = f'本轮 {count} 条新捡漏\n{entries[0][1]}\n详情打开 Orvyth 看'
    return title, body


class Throttle:
    """Minimum wall-clock gap between consecutive push sends, any channel."""

    def __init__(self, interval=MIN_SEND_INTERVAL, clock=time.monotonic, sleep=time.sleep):
        self.interval, self.clock, self.sleep = interval, clock, sleep
        self.last = None

    def wait(self):
        if self.last is not None:
            remaining = self.interval - (self.clock() - self.last)
            if remaining > 0:
                self.sleep(remaining)
        self.last = self.clock()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def send(title, body):
    key = os.environ.get(KEY_ENV, '').strip()
    if not re.fullmatch(r'SCT[A-Za-z0-9]+', key):
        raise ValueError('push credential unavailable')
    request = urllib.request.Request('https://sctapi.ftqq.com/' + key + '.send',
        data=urllib.parse.urlencode({'title': title, 'desp': body}).encode(), method='POST')
    # URLs, response bodies and exception text can all contain credentials.
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=10) as response:
        result = json.loads(response.read(65536))
    if type(result.get('code')) is not int or result['code'] != 0:
        raise RuntimeError('push rejected')


def prepare(store, owner):
    with store.connect() as db:
        db.execute('CREATE TABLE IF NOT EXISTS server_push_cursor (owner TEXT PRIMARY KEY, last_id INTEGER NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS server_push_attempts (notification_id INTEGER PRIMARY KEY, state TEXT NOT NULL, attempted REAL NOT NULL, retries INTEGER NOT NULL DEFAULT 0, next_retry REAL)')
        columns = {row[1] for row in db.execute('PRAGMA table_info(server_push_attempts)')}
        if 'retries' not in columns:
            db.execute('ALTER TABLE server_push_attempts ADD COLUMN retries INTEGER NOT NULL DEFAULT 0')
        if 'next_retry' not in columns:
            db.execute('ALTER TABLE server_push_attempts ADD COLUMN next_retry REAL')
        db.execute('INSERT OR IGNORE INTO server_push_cursor SELECT ?,COALESCE(MAX(id),0) FROM server_notifications WHERE owner=?', (owner, owner))


def _send(payload, sender, wechat, throttle, notification_id):
    if throttle is not None:
        throttle.wait()
    state = None
    if wechat is not None:
        try:
            if wechat.try_push(*payload):
                state = 'accepted'
        except Exception:
            LOG.warning('wechat_push_attempt_error notification_id=%s', notification_id)
    channel = 'wechat' if state == 'accepted' else 'serverchan'
    if state is None:
        try:
            sender(*payload)
            state = 'accepted'
        except Exception:
            state = 'failed'
    return state, channel


def _record(store, notification_id, state, channel, kind, now):
    with store.connect() as db:
        if state == 'accepted':
            db.execute("UPDATE server_push_attempts SET state='accepted', attempted=?, next_retry=NULL WHERE notification_id=?",
                       (now, notification_id))
        else:
            retries = db.execute('SELECT retries FROM server_push_attempts WHERE notification_id=?',
                                 (notification_id,)).fetchone()[0]
            if retries < MAX_RETRIES:
                db.execute("UPDATE server_push_attempts SET state='retry_wait', attempted=?, retries=retries+1, next_retry=? WHERE notification_id=?",
                           (now, now + RETRY_SECONDS, notification_id))
                state = 'retry_wait'
            else:
                db.execute("UPDATE server_push_attempts SET state='failed', attempted=?, next_retry=NULL WHERE notification_id=?",
                           (now, notification_id))
    LOG.log(logging.INFO if state == 'accepted' else logging.WARNING,
            'wechat_push notification_id=%s kind=%s state=%s channel=%s', notification_id, kind, state, channel)
    return state


def deliver_one(store, owner, notification_id, sender=send, wechat=None, throttle=None):
    with store.connect() as db:
        row = db.execute('SELECT content,kind,owner FROM server_notifications WHERE id=?', (notification_id,)).fetchone()
        if row is None:
            return 'missing'
        if row['owner'] != owner:
            return 'ignored'
        payload = message(row['kind'], row['content'])
        if payload is None:
            return 'ignored'
        kind = row['kind']
        claimed = db.execute("INSERT OR IGNORE INTO server_push_attempts(notification_id,state,attempted) VALUES (?,'sending',?)",
                             (notification_id, time.time())).rowcount
    if not claimed:
        return 'duplicate'
    state, channel = _send(payload, sender, wechat, throttle, notification_id)
    return _record(store, notification_id, state, channel, kind, time.time())


def deliver_bucket(store, owner, bucket, sender, wechat, throttle):
    """Flush one closed xianyu minute: >3 items coalesce into a single summary push."""
    with store.connect() as db:
        rows = db.execute("SELECT id,content FROM server_notifications WHERE owner=? AND kind='xianyu' AND triggered>=? AND triggered<? ORDER BY id",
                          (owner, bucket * 60, (bucket + 1) * 60)).fetchall()
    if not rows:
        return 'missing'
    if len(rows) <= BURST_LIMIT:
        for row in rows:
            deliver_one(store, owner, row['id'], sender, wechat, throttle)
        return 'individual'
    anchor = rows[0]['id']
    payload = xianyu_summary([row['content'] for row in rows])
    now = time.time()
    with store.connect() as db:
        claimed = db.execute("INSERT OR IGNORE INTO server_push_attempts(notification_id,state,attempted) VALUES (?,'sending',?)",
                             (anchor, now)).rowcount
        for row in rows[1:]:
            db.execute("INSERT OR IGNORE INTO server_push_attempts(notification_id,state,attempted) VALUES (?,'merged',?)",
                       (row['id'], now))
    if not claimed:
        return 'duplicate'
    state, channel = _send(payload, sender, wechat, throttle, anchor)
    return _record(store, anchor, state, channel, 'xianyu', time.time())


def retry_due(store, owner, sender, wechat, throttle, now):
    with store.connect() as db:
        rows = db.execute("SELECT notification_id FROM server_push_attempts WHERE state='retry_wait' AND next_retry<=? ORDER BY next_retry LIMIT 100",
                          (now,)).fetchall()
    for row in rows:
        notification_id = row['notification_id']
        with store.connect() as db:
            claimed = db.execute("UPDATE server_push_attempts SET state='sending' WHERE notification_id=? AND state='retry_wait'",
                                 (notification_id,)).rowcount
        if not claimed:
            continue
        with store.connect() as db:
            notification = db.execute('SELECT content,kind,triggered FROM server_notifications WHERE id=? AND owner=?',
                                      (notification_id, owner)).fetchone()
        if notification is None:
            with store.connect() as db:
                db.execute("UPDATE server_push_attempts SET state='failed', next_retry=NULL WHERE notification_id=?", (notification_id,))
            continue
        kind = notification['kind']
        if kind == 'xianyu':
            bucket = xianyu_bucket(notification['triggered'])
            with store.connect() as db:
                contents = [r['content'] for r in db.execute("SELECT content FROM server_notifications WHERE owner=? AND kind='xianyu' AND triggered>=? AND triggered<? ORDER BY id",
                                                             (owner, bucket * 60, (bucket + 1) * 60))]
            payload = xianyu_summary(contents) if len(contents) > BURST_LIMIT else message(kind, notification['content'])
        else:
            payload = message(kind, notification['content'])
        if payload is None:
            with store.connect() as db:
                db.execute("UPDATE server_push_attempts SET state='failed', next_retry=NULL WHERE notification_id=?", (notification_id,))
            continue
        state, channel = _send(payload, sender, wechat, throttle, notification_id)
        _record(store, notification_id, state, channel, kind, time.time())


def process(store, owner, sender=send, wechat=None, throttle=None, now=None):
    now = time.time() if now is None else now
    with store.connect() as db:
        cursor = db.execute('SELECT last_id FROM server_push_cursor WHERE owner=?', (owner,)).fetchone()[0]
        rows = db.execute('SELECT id,kind,triggered FROM server_notifications WHERE owner=? AND id>? ORDER BY id LIMIT 100',
                          (owner, cursor)).fetchall()
    handled_buckets = set()
    advance = cursor
    blocked = False
    for row in rows:
        if row['kind'] == 'xianyu':
            bucket = xianyu_bucket(row['triggered'])
            # Wait for the minute to close so a burst is judged on its full count.
            if (bucket + 1) * 60 > now:
                blocked = True
                continue
            if bucket not in handled_buckets:
                deliver_bucket(store, owner, bucket, sender, wechat, throttle)
                handled_buckets.add(bucket)
        elif deliver_one(store, owner, row['id'], sender, wechat, throttle) == 'missing':
            blocked = True
            continue
        if not blocked:
            advance = row['id']
    with store.connect() as db:
        db.execute('UPDATE server_push_cursor SET last_id=MAX(last_id,?) WHERE owner=?', (advance, owner))
    retry_due(store, owner, sender, wechat, throttle, now)


def start(server):
    if not os.environ.get(KEY_ENV, '').strip():
        return None
    prepare(server.store, server.server_owner)
    throttle = Throttle()
    def loop():
        while not server.stop_notifications.is_set():
            try:
                process(server.store, server.server_owner, wechat=getattr(server, 'wechat_channel', None), throttle=throttle)
            except Exception:
                LOG.warning('wechat_push worker_failed')
            server.stop_notifications.wait(POLL_SECONDS)
    thread = threading.Thread(target=loop, name='wechat-push', daemon=True)
    thread.start()
    return thread