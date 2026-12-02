"""Deliver committed notifications to WeChat; never retry or log credentials."""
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
LOG = logging.getLogger('orvyth.push')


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
    else:
        return None
    return title, '\n'.join(lines) + '\n详情打开 Orvyth 看'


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
        db.execute('CREATE TABLE IF NOT EXISTS server_push_attempts (notification_id INTEGER PRIMARY KEY, state TEXT NOT NULL, attempted REAL NOT NULL)')
        db.execute('INSERT OR IGNORE INTO server_push_cursor SELECT ?,COALESCE(MAX(id),0) FROM server_notifications WHERE owner=?', (owner, owner))


def deliver_one(store, owner, notification_id, sender=send, wechat=None):
    with store.connect() as db:
        row = db.execute('SELECT content,kind FROM server_notifications WHERE id=? AND owner=?', (notification_id, owner)).fetchone()
        if row is None or (payload := message(row['kind'], row['content'])) is None:
            return 'ignored'
        claimed = db.execute("INSERT OR IGNORE INTO server_push_attempts VALUES (?,'sending',?)", (notification_id, time.time())).rowcount
    if not claimed:
        return 'duplicate'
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
    with store.connect() as db:
        db.execute('UPDATE server_push_attempts SET state=? WHERE notification_id=?', (state, notification_id))
    LOG.log(logging.INFO if state == 'accepted' else logging.WARNING,
            'wechat_push notification_id=%s kind=%s state=%s channel=%s', notification_id, row['kind'], state, channel)
    return state


def process(store, owner, sender=send, wechat=None):
    with store.connect() as db:
        cursor = db.execute('SELECT last_id FROM server_push_cursor WHERE owner=?', (owner,)).fetchone()[0]
        ids = [r[0] for r in db.execute('SELECT id FROM server_notifications WHERE owner=? AND id>? ORDER BY id LIMIT 100', (owner, cursor))]
    for notification_id in ids:
        deliver_one(store, owner, notification_id, sender, wechat)
        with store.connect() as db:
            db.execute('UPDATE server_push_cursor SET last_id=MAX(last_id,?) WHERE owner=?', (notification_id, owner))


def start(server):
    if not os.environ.get(KEY_ENV, '').strip():
        return None
    prepare(server.store, server.server_owner)
    def loop():
        while not server.stop_notifications.is_set():
            try:
                process(server.store, server.server_owner, wechat=getattr(server, 'wechat_channel', None))
            except Exception:
                LOG.warning('wechat_push worker_failed')
            server.stop_notifications.wait(POLL_SECONDS)
    thread = threading.Thread(target=loop, name='wechat-push', daemon=True)
    thread.start()
    return thread
