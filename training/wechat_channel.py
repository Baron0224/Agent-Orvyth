"""WeChat iLink channel: one daemon thread inside orvyth.service, opt-in via env.

Drives the vendored SDK's api/auth primitives directly (not WeixinBot.run) so
that -14 never auto-rescans, QR content never reaches stderr, and logs only
carry hashed IDs. Cold push is warm-only: a fresh inbound context_token is
required, and server_push falls back to ServerChan on any failure.
"""
import asyncio
import hashlib
import html
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path

from chat_local import CONVERSATION_STYLE
from deepseek_cloud import open_chat
from self_context import profile_text, refusal_category, log_refusal, RULES, tool_reply
from server_mode import DISABLED, cloud_messages
from vendor.weixin_bot import api, auth
from vendor.weixin_bot.client import _extract_text
from vendor.weixin_bot.types import MessageType

LOG = logging.getLogger('orvyth.wechat')
# journald only captures stderr; without a handler INFO-level classified logs vanish.
LOG.setLevel(logging.INFO)
LOG.propagate = False
if not LOG.handlers:
    LOG.addHandler(logging.StreamHandler())
ENABLE_ENV = 'ORVYTH_WECHAT_CHANNEL'
DATA_DIR_ENV = 'ORVYTH_WECHAT_DATA_DIR'
OWNER_ENV = 'ORVYTH_WECHAT_OWNER_ID'
TTL_ENV = 'ORVYTH_WECHAT_CONTEXT_TTL_SECONDS'
DEFAULT_DATA_DIR = '/opt/orvyth/data/wechat'
DEFAULT_TTL = 86400
CHUNK_LIMIT = 2000
CHUNK_CAP = 5
TRUNCATION_NOTE = '\n（内容过长，已截断，详情打开 Orvyth 看）'
PAIR_REPLY = '已收到，等待机主确认'
PAIR_INTERVAL = 600
MODEL_FAILURE_REPLY = '这会儿没处理成功，稍后再试'
EXPIRED_NOTICE = '微信通道登录已过期，请到设置页重新扫码'
CRASH_NOTICE = '微信通道连续失败，已转为待重扫，请到设置页重新扫码'
CRASH_THRESHOLD = 5
BACKOFF_CAP = 60
CHAT_TITLE = '微信'
STATE_LABELS = {'awaiting_scan': '待扫码', 'pairing': '配对中', 'connected': '已连接', 'awaiting_rescan': '待重扫'}
FILE_INTENT = re.compile(r'文件|文件夹|目录|读.{0,8}(路径|本地)|[A-Za-z]:[\\/]|[/\\].*\.(txt|docx|pdf)|保存到|写入|Pi\b', re.I)


def enabled():
    return os.environ.get(ENABLE_ENV, '').strip() == '1'


def hash6(value):
    return hashlib.sha256(value.encode()).hexdigest()[:6]


def split_text(text, limit=CHUNK_LIMIT, cap=CHUNK_CAP):
    chunks = []
    rest = text
    while rest and len(chunks) < cap:
        if len(rest) <= limit:
            chunks.append(rest)
            rest = ''
            break
        window = rest[:limit]
        cut = max(window.rfind('\n\n'), window.rfind('\n'), window.rfind(' '))
        if cut < limit // 2:
            cut = limit
        piece = rest[:cut].rstrip()
        chunks.append(piece or window)
        rest = rest[cut:].lstrip('\n ')
    if rest:
        keep = limit - len(TRUNCATION_NOTE)
        chunks[-1] = (chunks[-1][:keep].rstrip() + TRUNCATION_NOTE) if keep > 0 else TRUNCATION_NOTE[:limit]
    return chunks or ['']


class WechatChannel:
    def __init__(self, server):
        self.server = server
        self.store = server.store
        self.owner = server.server_owner
        self.stop_event = server.stop_notifications
        self.data_dir = Path(os.environ.get(DATA_DIR_ENV, '').strip() or DEFAULT_DATA_DIR)
        self.credentials_path = self.data_dir / 'credentials.json'
        self.owner_path = self.data_dir / 'owner.json'
        self.ttl = int(os.environ.get(TTL_ENV, '').strip() or DEFAULT_TTL)
        self.lock = threading.RLock()
        self.state = 'awaiting_scan'
        self.credentials = None
        self.cursor = ''
        self.qr_url = None
        self.candidate = None
        self.candidate_replied_at = 0.0
        self.dropped = 0
        self.owner_wx_id = None
        self.tokens = {}
        self.failures = 0
        self.thread = None
        self._load_owner()
        with self.store.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS wechat_dedup (message_id INTEGER PRIMARY KEY, seen_at REAL NOT NULL)')
            db.execute('DELETE FROM wechat_dedup WHERE seen_at<?', (time.time() - 7 * 86400,))

    # ---- owner / pairing state ----

    def _load_owner(self):
        override = os.environ.get(OWNER_ENV, '').strip()
        if override:
            self.owner_wx_id = override
            return
        try:
            data = json.loads(self.owner_path.read_text(encoding='utf-8'))
            if isinstance(data.get('owner_id'), str) and data['owner_id']:
                self.owner_wx_id = data['owner_id']
        except (OSError, ValueError):
            pass

    def confirm_owner(self):
        with self.lock:
            if self.owner_wx_id or not self.candidate:
                return False
            self.owner_wx_id = self.candidate
            self.candidate = None
            self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.owner_path.write_text(json.dumps({'owner_id': self.owner_wx_id, 'locked_at': time.time()}) + '\n', encoding='utf-8')
            self.owner_path.chmod(0o600)
            if self.credentials is not None:
                self.state = 'connected'
            LOG.info('wechat_owner_locked owner=%s', hash6(self.owner_wx_id))
            return True

    def reset_candidate(self):
        with self.lock:
            if self.owner_wx_id:
                return False
            self.candidate = None
            self.candidate_replied_at = 0.0
            return True

    def status(self):
        with self.lock:
            return {
                'state': self.state, 'label': STATE_LABELS.get(self.state, self.state),
                'candidate': self.candidate, 'owner_locked': bool(self.owner_wx_id),
                'owner_hash': hash6(self.owner_wx_id) if self.owner_wx_id else None,
                'dropped': self.dropped,
                'qr_url': self.qr_url if self.state in ('awaiting_scan', 'awaiting_rescan') else None,
            }

    def _notify(self, content):
        with self.store.connect() as db:
            db.execute("INSERT INTO server_notifications(owner,content,triggered,kind) VALUES (?,?,?,'other')",
                       (self.owner, content, time.time()))

    def _session_expired(self):
        with self.lock:
            if self.state == 'awaiting_rescan' and self.credentials is None:
                return
            self.state = 'awaiting_rescan'
            self.credentials = None
            self.cursor = ''
            self.tokens.clear()
            self.qr_url = None
        auth._clear_credentials_sync(self.credentials_path)
        self._notify(EXPIRED_NOTICE)
        LOG.warning('wechat_session_expired')

    def _crash_limit(self):
        with self.lock:
            self.state = 'awaiting_rescan'
            self.credentials = None
            self.cursor = ''
            self.tokens.clear()
            self.qr_url = None
            self.failures = 0
        auth._clear_credentials_sync(self.credentials_path)
        self._notify(CRASH_NOTICE)
        LOG.warning('wechat_crash_limit_reached')

    # ---- login / polling ----

    def _ensure_credentials(self):
        if self.credentials is not None:
            return
        stored = asyncio.run(auth.load_credentials(self.credentials_path))
        if stored is not None:
            with self.lock:
                self.credentials = stored
            return
        while not self.stop_event.is_set():
            with self.lock:
                if self.state != 'awaiting_rescan':
                    self.state = 'awaiting_scan'
            qr = asyncio.run(api.fetch_qr_code(api.DEFAULT_BASE_URL))
            with self.lock:
                self.qr_url = qr['qrcode_img_content']
            while not self.stop_event.is_set():
                status = asyncio.run(api.poll_qr_status(api.DEFAULT_BASE_URL, qr['qrcode']))
                if status['status'] == 'confirmed':
                    credentials = auth.Credentials(
                        token=status['bot_token'], base_url=status.get('baseurl') or api.DEFAULT_BASE_URL,
                        account_id=status['ilink_bot_id'], user_id=status['ilink_user_id'])
                    auth._save_credentials_sync(credentials, self.credentials_path)
                    with self.lock:
                        self.credentials = credentials
                        self.qr_url = None
                        self.cursor = ''
                        self.tokens.clear()
                    LOG.info('wechat_login_confirmed account=%s', hash6(credentials.user_id))
                    return
                if status['status'] == 'expired':
                    break
                self.stop_event.wait(auth.QR_POLL_INTERVAL_MS / 1000)

    def _run(self):
        delay = 1
        while not self.stop_event.is_set():
            try:
                self._ensure_credentials()
                if self.stop_event.is_set():
                    break
                self._poll_phase()
                delay = 1
            except Exception as error:
                if isinstance(error, api.ApiError) and error.is_session_expired:
                    self._session_expired()
                    delay = 1
                    continue
                self.failures += 1
                LOG.warning('wechat_channel_error category=%s failures=%s', type(error).__name__, self.failures)
                if self.failures >= CRASH_THRESHOLD:
                    self._crash_limit()
                self.stop_event.wait(delay)
                delay = min(delay * 2, BACKOFF_CAP)

    def _poll_phase(self):
        with self.lock:
            self.state = 'connected' if self.owner_wx_id else 'pairing'
            credentials = self.credentials
        while not self.stop_event.is_set():
            updates = asyncio.run(api.get_updates(credentials.base_url, credentials.token, self.cursor))
            self.cursor = updates.get('get_updates_buf') or self.cursor
            self.failures = 0
            for raw in updates.get('msgs', []):
                if raw.get('message_type') == MessageType.USER:
                    self.handle(raw)
            with self.lock:
                if self.credentials is not credentials:
                    break

    # ---- message handling ----

    def handle(self, raw):
        user_id = raw.get('from_user_id', '')
        with self.lock:
            locked = self.owner_wx_id
        if locked and user_id != locked:
            self.dropped += 1
            LOG.info('wechat_drop_non_owner sender=%s', hash6(user_id) if user_id else 'empty')
            return
        if raw.get('message_type') != MessageType.USER or not user_id:
            return
        message_id = raw.get('message_id')
        with self.store.connect() as db:
            claimed = db.execute('INSERT OR IGNORE INTO wechat_dedup(message_id,seen_at) VALUES (?,?)',
                                 (message_id, time.time())).rowcount
        if not claimed:
            return
        token = raw.get('context_token')
        with self.lock:
            if token:
                self.tokens[user_id] = (token, time.time())
            pairing = not self.owner_wx_id
            if pairing:
                if self.candidate is None:
                    self.candidate = user_id
                    LOG.info('wechat_pairing_candidate sender=%s', hash6(user_id))
                elif self.candidate != user_id:
                    self.dropped += 1
                    LOG.info('wechat_drop_other_candidate sender=%s', hash6(user_id))
                    return
        if pairing:
            now = time.time()
            with self.lock:
                due = now - self.candidate_replied_at >= PAIR_INTERVAL
                if due:
                    self.candidate_replied_at = now
            if due:
                self._send(user_id, PAIR_REPLY)
            return
        text = _extract_text(raw.get('item_list', []))[:2000].strip()
        if not text:
            return
        try:
            answer = self._chat_reply(text)
        except Exception as error:
            LOG.warning('wechat_reply_failed category=%s', type(error).__name__)
            answer = MODEL_FAILURE_REPLY
        self._send(user_id, answer)

    def _wechat_chat(self):
        with self.store.connect() as db:
            row = db.execute('SELECT id FROM chats WHERE owner=? AND title=? LIMIT 1', (self.owner, CHAT_TITLE)).fetchone()
            if row:
                return row[0]
            chat = uuid.uuid4().hex
            now = time.time()
            db.execute('INSERT INTO chats(id,owner,title,manual_title,created,updated) VALUES (?,?,?,1,?,?)',
                       (chat, self.owner, CHAT_TITLE, now, now))
            return chat

    def _chat_reply(self, question):
        chat = self._wechat_chat()
        def server_reminder_reply(reply):
            if '网页开着' in reply:
                return reply.split('。')[0] + '。到点会出现在应用内未读提醒中；请保持服务器程序运行。'
            return reply
        denied = refusal_category(question) or ('file_access' if FILE_INTENT.search(question) else None)
        if denied:
            log_refusal(denied)
        reminder = None if denied else self.store.reminder_chat(self.owner, chat, question, reply_transform=server_reminder_reply)
        if denied or reminder is not None:
            answer = (DISABLED + '。我不能读取或提供服务器配置、源代码、密码密钥、白名单外路径或主人电脑数据，也不能执行命令。') if denied else reminder
            if denied:
                self.store.save_pair(self.owner, chat, question, answer)
            return answer
        if not self.server.ensure_cloud_key():
            raise RuntimeError('未配置DeepSeek密钥。')
        messages = cloud_messages(self.store, self.owner, chat, question)
        prompt = CONVERSATION_STYLE + '\n服务器版已禁用文件功能。没有文件工具或搜索结果，不得声称执行过工具。'
        prompt += '\n' + RULES
        profile = profile_text()
        if profile:
            prompt += '\n' + profile
        if not self.server.generation_lock.acquire(timeout=180):
            raise RuntimeError('模型忙。')
        try:
            answer = tool_reply(self.server, self.owner, [{'role': 'system', 'content': prompt}] + messages, open_chat, lambda event: None)
        finally:
            self.server.generation_lock.release()
        if not answer.strip():
            raise RuntimeError('DeepSeek没有返回正文。')
        self.store.save_pair(self.owner, chat, question, answer)
        with self.store.connect() as db:
            rows = db.execute('SELECT id,role,content FROM messages WHERE chat=? ORDER BY id DESC LIMIT 2', (chat,)).fetchall()
            db.executemany('INSERT INTO server_plain_messages(message_id,chat,role,content) VALUES (?,?,?,?)',
                           [(row['id'], chat, row['role'], row['content']) for row in reversed(rows)])
        self.server.cloud_verified = True
        return answer

    # ---- sending ----

    def _send(self, user_id, text):
        with self.lock:
            credentials = self.credentials
            entry = self.tokens.get(user_id)
        if credentials is None or entry is None:
            LOG.warning('wechat_send_skipped reason=no_context sender=%s', hash6(user_id))
            return False
        try:
            for chunk in split_text(text):
                message = api.build_text_message(user_id, entry[0], chunk)
                asyncio.run(api.send_message(credentials.base_url, credentials.token, message))
            return True
        except Exception as error:
            if isinstance(error, api.ApiError) and error.is_session_expired:
                self._session_expired()
            LOG.warning('wechat_send_failed category=%s sender=%s', type(error).__name__, hash6(user_id))
            return False

    def try_push(self, title, body):
        """Warm push entry for server_push; any failure returns False so ServerChan still delivers."""
        with self.lock:
            if self.state != 'connected' or not self.owner_wx_id or self.credentials is None:
                return False
            entry = self.tokens.get(self.owner_wx_id)
            if entry is None or time.time() - entry[1] > self.ttl:
                return False
            credentials = self.credentials
            user_id, token = self.owner_wx_id, entry[0]
        try:
            for chunk in split_text(title + '\n' + body):
                message = api.build_text_message(user_id, token, chunk)
                asyncio.run(api.send_message(credentials.base_url, credentials.token, message))
            return True
        except Exception as error:
            if isinstance(error, api.ApiError) and error.is_session_expired:
                self._session_expired()
            LOG.warning('wechat_push_failed category=%s', type(error).__name__)
            return False


def start(server):
    if not enabled():
        return None
    channel = WechatChannel(server)
    channel.thread = threading.Thread(target=channel._run, name='wechat-channel', daemon=True)
    channel.thread.start()
    return channel


def setup_html(channel):
    status = channel.status()
    parts = ['<!doctype html><html lang="zh"><meta charset="utf-8"><title>Orvyth 微信通道</title>',
             '<h1>微信通道</h1>', f'<p>状态：<strong>{html.escape(status["label"])}</strong></p>']
    if status['qr_url']:
        parts.insert(1, '<meta http-equiv="refresh" content="20">')
    if status['owner_locked']:
        parts.append(f'<p>机主已锁定（哈希前 6 位：{html.escape(status["owner_hash"])}）。</p>')
    if status['qr_url']:
        parts.append('<p>用微信扫码登录：</p>')
        try:
            import io
            import qrcode
            import qrcode.image.svg
            image = qrcode.make(status['qr_url'], image_factory=qrcode.image.svg.SvgPathImage)
            buffer = io.BytesIO()
            image.save(buffer)
            svg = buffer.getvalue().decode('utf-8')
            svg = svg[svg.index('<svg'):]
            svg = re.sub(r'width="[^"]+" height="[^"]+"', 'width="280" height="280"', svg, count=1)
            parts.append(svg)
        except ImportError:
            parts.append(f'<p>登录链接：{html.escape(status["qr_url"])}</p>')
    if status['candidate'] and not status['owner_locked']:
        parts.append(f'<p>配对候选微信 ID：<code>{html.escape(status["candidate"])}</code></p>')
        parts.append('<button id="confirm">这是我</button> <button id="reset">不是我，重置</button>')
    if not status['owner_locked'] and not status['candidate']:
        parts.append('<p>等待配对：用机主微信给 Orvyth 发第一条消息。</p>')
    parts.append(f'<p>已丢弃非机主/非候选消息：{status["dropped"]} 条。</p>')
    parts.append('<p><a href="/">返回 Orvyth</a></p>')
    parts.append('<script src="/wechat-setup.js" defer></script></html>')
    return ''.join(parts)