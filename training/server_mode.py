"""Explicit opt-in server runtime. No local model or file-tool execution paths."""
from concurrent.futures import Future
from datetime import datetime
import hashlib
import hmac
from http.cookies import SimpleCookie, CookieError
from http.server import ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import secrets
import threading
import time
from urllib.parse import parse_qs, urlsplit

from browser_store import Store
from chat_web import Handler, ENGINES, configured_desktop_owner, default_database_path
from chat_local import CONVERSATION_STYLE
from deepseek_cloud import open_chat
from reminder_delivery import claim
from self_context import profile_text, refusal_category, log_refusal, RULES, tool_reply

DISABLED = '服务器版已禁用文件功能'
MAX_FAILURES = 5
LOCK_SECONDS = 600
SESSION_SECONDS = 30 * 24 * 60 * 60
COOKIE = 'orvyth_access'
PRIVACY = '服务器模式将同一会话最近至多10条纯文本、固定家底说明发送给DeepSeek；模型可按需查询白名单股票摘要和自身计数，查询结果仅交回本轮DeepSeek，不另存工具正文或写长期记忆。不发送账户档案、配置、密钥或其他文件。文件功能已禁用；提醒保存在应用内通知中。'


def initialize(server, port, db_path):
    password = os.environ.get('ORVYTH_ACCESS_PASSWORD', '')
    if not password.strip():
        raise ValueError('服务器模式拒绝启动：请设置非空的 ORVYTH_ACCESS_PASSWORD 访问口令。')
    server.password_digest = hashlib.sha256(password.encode()).digest()
    server.max_failures = int(os.environ.get('ORVYTH_LOGIN_MAX_FAILURES', MAX_FAILURES))
    server.lock_seconds = int(os.environ.get('ORVYTH_LOGIN_LOCK_SECONDS', LOCK_SECONDS))
    if server.max_failures < 1 or server.lock_seconds < 1:
        raise ValueError('登录失败次数和锁定秒数必须为正整数。')
    server.secure_cookie = os.environ.get('ORVYTH_COOKIE_SECURE') == '1'
    server.trust_proxy = os.environ.get('ORVYTH_TRUST_PROXY') == '1'
    server.sessions, server.failures = {}, {}
    server.auth_lock = threading.Lock()
    server.store = Store(db_path or default_database_path(), cloud_history=True)
    with server.store.connect() as db:
        db.execute('CREATE TABLE IF NOT EXISTS server_notifications (id INTEGER PRIMARY KEY, owner TEXT NOT NULL, content TEXT NOT NULL, triggered REAL NOT NULL, read INTEGER NOT NULL DEFAULT 0)')
        if 'kind' not in {row[1] for row in db.execute('PRAGMA table_info(server_notifications)')}:
            db.execute("ALTER TABLE server_notifications ADD COLUMN kind TEXT NOT NULL DEFAULT 'other'")
        db.execute('CREATE TABLE IF NOT EXISTS server_plain_messages (id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL, chat TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL)')
        owners = [row[0] for row in db.execute('SELECT id FROM owners')]
    explicit_owner = os.environ.get('ORVYTH_DAILY_OWNER', '').strip()
    owner = explicit_owner or configured_desktop_owner()
    if explicit_owner and explicit_owner not in owners:
        raise ValueError('ORVYTH_DAILY_OWNER 指定的日常账户不存在。')
    if owner not in owners:
        if len(owners) > 1:
            raise ValueError('服务器模式无法确定日常账户：数据库有多个账户，但日常账户配置不匹配。')
        owner = owners[0] if owners else server.store.owner(create=True)[1]
    server.server_owner = owner
    from stock_module import Stocks
    real_stocks = os.environ.get('ORVYTH_STOCK_REAL') == '1'
    if real_stocks:
        server.stocks = Stocks(server.store, owner, root='/opt/stock-watcher/logs')
    else:
        server.stocks = Stocks(server.store, owner)
    from stock_strategy import Engine, Ledger, PRODUCTION
    from stock_prices import Prices
    import stock_relay
    # Explicit real-mode opt in. Default tests use their isolated database directory.
    ledger = Ledger(PRODUCTION if real_stocks else server.store.path.parent / 'stock-fixture.jsonl', fixture=not real_stocks)
    server.relay_token = os.environ.get('ORVYTH_RELAY_TOKEN', '').strip()
    server.relay_root = server.store.path.parent / 'relay'
    relay_reader = (lambda code, day: stock_relay.read_response(code, day, root=server.relay_root)) if server.relay_token else None
    server.stock_engine = Engine(ledger, Prices(ledger.append, relay=relay_reader), server.stocks.ingest_events)
    server.xianyu_enabled = os.environ.get('ORVYTH_XIANYU_INTAKE', '').strip() == '1'
    server.xianyu_token = os.environ.get('ORVYTH_XIANYU_TOKEN', '').strip() if server.xianyu_enabled else ''
    server.xianyu_ledger = server.store.path.parent / 'xianyu-alerts.jsonl'
    # Prevent the legacy page-polling reminder path from claiming occurrences.
    server.store.native_reminder_owner = owner
    server.model, server.tool_model = ENGINES['deepseek'], ''
    server.provider, server.cloud_verified = 'deepseek', False
    server.cookie_name, server.privacy, server.desktop = COOKIE, PRIVACY, None
    def state(owner):
        data = server.store.state(owner)
        for message in data['messages']:
            message.pop('file_results', None)
        for task in data['tasks']:
            task['remind_due'] = False
        return {**data, 'server_mode': True, 'privacy': PRIVACY}
    server.state = state
    server.generation_lock = threading.Lock()
    server.cloud_key_ready = lambda: bool(os.environ.get('DEEPSEEK_API_KEY', '').strip())
    server.ensure_cloud_key = server.cloud_key_ready
    server.chat_locks, server.locks_guard = {}, threading.Lock()
    server.chat_saves = {}
    def wait_chat_save(chat):
        previous=server.chat_saves.get(chat)
        if previous is not None:
            try:previous.result()
            except Exception as error:raise ValueError('上一条回答未能保存，请刷新检查聊天记录。') from error
    server.wait_chat_save=wait_chat_save
    server.runtime_status = lambda owner=None: {
        'ready': server.cloud_key_ready(), 'configured': server.cloud_key_ready(),
        'verified': server.cloud_verified, 'provider': 'deepseek', 'engine': 'deepseek',
        'model': server.model, 'available_models': [], 'message': PRIVACY}
    server.stop_notifications = threading.Event()
    bind = os.environ.get('ORVYTH_BIND', '127.0.0.1').strip()
    origin = os.environ.get('ORVYTH_PUBLIC_ORIGIN', '').strip()
    if origin:
        parsed = urlsplit(origin)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc or parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise ValueError('ORVYTH_PUBLIC_ORIGIN 必须是无路径的 http/https 来源地址。')
    ThreadingHTTPServer.__init__(server, (bind, port), ServerHandler)
    server.origin = origin or f'http://127.0.0.1:{server.server_port}'
    from server_push import start as start_push
    server.push_thread = start_push(server)
    server.notification_thread = threading.Thread(target=notification_loop, args=(server,), daemon=True)
    server.notification_thread.start()
    server.stock_thread = None
    if real_stocks:
        from stock_runtime import start
        server.stock_thread = start(server)
    server.wechat_channel = None
    if os.environ.get('ORVYTH_WECHAT_CHANNEL', '').strip() == '1':
        from wechat_channel import start as start_wechat
        server.wechat_channel = start_wechat(server)
    close = server.server_close
    def server_close():
        server.stop_notifications.set()
        server.notification_thread.join(timeout=5)
        if server.stock_thread: server.stock_thread.join(timeout=5)
        if server.push_thread: server.push_thread.join(timeout=12)
        if server.wechat_channel: server.wechat_channel.thread.join(timeout=5)
        close()
    server.server_close = server_close


def deliver_notifications(server, now=None):
    now = now or datetime.now().astimezone()
    with server.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        tasks = db.execute('SELECT id FROM tasks WHERE owner=? AND remind_time IS NOT NULL', (server.server_owner,)).fetchall()
        for task in tasks:
            result = claim(db, server.server_owner, task['id'], now)
            if result:
                db.execute("INSERT INTO server_notifications(owner,content,triggered,kind) VALUES (?,?,?,'reminder')",
                           (server.server_owner, result[0], now.timestamp()))


def notification_loop(server):
    while not server.stop_notifications.is_set():
        try:
            deliver_notifications(server)
        except Exception:
            # Never log task contents or credentials. Retry uncommitted occurrences.
            import logging
            logging.getLogger(__name__).error('应用内提醒写入失败，将重试。')
        server.stop_notifications.wait(1)


def cloud_messages(store, owner, chat, question):
    with store.connect() as db:
        store.require_chat(db, owner, chat)
        rows = db.execute('SELECT p.role,p.content FROM server_plain_messages p JOIN messages m ON m.id=p.message_id AND m.chat=p.chat AND m.content=p.content WHERE p.chat=? ORDER BY p.id DESC LIMIT 9', (chat,)).fetchall()
    return [{'role': row['role'], 'content': row['content']} for row in reversed(rows)] + [{'role': 'user', 'content': question}]


class ServerHandler(Handler):
    def reject_request(self, message):
        # Drain a bounded request body before closing, avoiding resets on clients
        # that already sent their login/API payload. Never log the body.
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if 0 < length <= 230000 and not self.headers.get('Transfer-Encoding'):
                self.rfile.read(length)
        except ValueError:
            pass
        self.close_connection = True
        self.json_response(403, {'error': message})
        return False

    def valid_host(self):
        if self.headers.get('Host') != urlsplit(self.server.origin).netloc:
            return self.reject_request('请使用配置的 Orvyth 公网地址访问。')
        return True

    def relay_authorized(self):
        token = getattr(self.server, 'relay_token', '')
        if not token:
            self.json_response(503, {'error': '中转令牌未配置。'})
            return False
        header = self.headers.get('Authorization', '')
        presented = header[7:].strip() if header.startswith('Bearer ') else ''
        if not hmac.compare_digest(presented.encode('utf-8'), token.encode('utf-8')):
            self.json_response(401, {'error': '中转令牌不正确。'})
            return False
        return True

    def xianyu_authorized(self):
        token = getattr(self.server, 'xianyu_token', '')
        if not token:
            self.json_response(503, {'error': '闲鱼上行令牌未配置。'})
            return False
        header = self.headers.get('Authorization', '')
        presented = header[7:].strip() if header.startswith('Bearer ') else ''
        if not hmac.compare_digest(presented.encode('utf-8'), token.encode('utf-8')):
            self.json_response(401, {'error': '闲鱼上行令牌不正确。'})
            return False
        return True

    def parse_request(self):
        if not super().parse_request():
            return False
        route = urlsplit(self.path).path
        if not self.valid_host():
            return False
        # PC relay endpoints authenticate with a Bearer token only; they are
        # explicitly exempt from Cookie and Origin checks (ruling ①).
        if route in ('/api/relay/manifest', '/api/relay/upload'):
            return True
        if route == '/api/xianyu/alerts' and getattr(self.server, 'xianyu_enabled', False):
            return True
        # Navigation GETs deliberately ignore Origin and Referer. Read-only API
        # fetches may omit Origin; writes and login POST must supply it.
        api = route.startswith('/api/')
        login_post = route == '/login' and self.command == 'POST'
        if api or login_post:
            origin = self.headers.get('Origin')
            write = self.command not in ('GET', 'HEAD', 'OPTIONS')
            if ((origin is not None and origin != self.server.origin)
                    or (write and origin is None)
                    or (origin is None and self.headers.get('Sec-Fetch-Site') == 'cross-site')):
                return self.reject_request('请求来源不正确。')
        if route == '/login' and self.command in ('GET', 'POST'):
            return True
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get('Cookie', ''))
        except CookieError:
            pass
        token = cookie.get(COOKIE)
        with self.server.auth_lock:
            now = time.time()
            self.server.sessions = {key: expiry for key, expiry in self.server.sessions.items() if expiry > now}
            authorized = token and token.value in self.server.sessions
        if authorized:
            return True
        if route.startswith('/api/'):
            self.json_response(401, {'error': '请先登录。'})
        else:
            self.send_response(303); self.send_header('Location', '/login'); self.send_header('Content-Length', '0'); self.end_headers()
        self.close_connection = True
        return False

    def owner(self, create=False):
        return None, self.server.server_owner

    def body_response(self, body, kind='text/html; charset=utf-8', status=200):
        body = body.encode('utf8') if isinstance(body, str) else body
        self.headers_for(status, kind)
        self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        route = urlsplit(self.path).path
        if route == '/login':
            self.body_response('<!doctype html><html lang="zh"><meta charset="utf-8"><title>Orvyth 登录</title><h1>Orvyth 登录</h1><form method="post" action="/login"><label>访问口令 <input type="password" name="password" autocomplete="current-password" required></label><button>登录</button></form></html>')
            return
        if route == '/api/chat/save-status':
            chat=parse_qs(urlsplit(self.path).query).get('chat_id',[''])[0]
            with self.server.store.connect() as db:
                try:self.server.store.require_chat(db,self.server.server_owner,chat)
                except ValueError:self.json_response(404,{'error':'聊天不存在。'});return
            future=self.server.chat_saves.get(chat)
            state='saved' if future is None or future.done() and future.exception() is None else 'error' if future.done() else 'saving'
            self.json_response(200,{'state':state,'message':'回答未能保存，请刷新检查聊天记录。' if state=='error' else ''});return
        if route in ('/stocks','/stocks.js','/stocks.css'):
            name={'/stocks':'stocks.html','/stocks.js':'stocks.js','/stocks.css':'stocks.css'}[route]
            kind={'/stocks':'text/html','/stocks.js':'text/javascript','/stocks.css':'text/css'}[route]
            body=Path(__file__).with_name('browser').joinpath(name).read_text(encoding='utf8')
            if route=='/stocks':
                from stock_view import section
                from stock_trends import section as trend_section, snapshot as trend_snapshot
                body=body.replace('<section><h2>问股票数据',section(self.server.stock_engine.snapshot())+trend_section(trend_snapshot(self.server.stock_engine.ledger))+'<section><h2>问股票数据')
                if os.environ.get('ORVYTH_STOCK_REAL')=='1':
                    body=body.replace('样本事件 → 应用内通知','真实事件 → 应用内通知').replace('处理样本事件','检查真实事件').replace('本阶段不轮询服务器盯股目录；重复处理同一事件不会重复通知。','服务器后台轮询真实盯股目录；重复处理同一事件不会重复通知。')
            self.body_response(body,kind+'; charset=utf-8');return
        if route == '/api/relay/manifest':
            if not self.relay_authorized(): return
            try:
                import stock_relay
                queue = parse_qs(urlsplit(self.path).query).get('queue', ['essential'])[0]
                self.json_response(200, stock_relay.manifest(self.server, root=self.server.relay_root, queue=queue))
            except ValueError as error:
                self.json_response(400, {'error': str(error)})
            except OSError as error:
                self.json_response(503, {'error': str(error)})
            return
        if route.startswith('/api/stocks'):
            try:
                if route=='/api/stocks':self.json_response(200,self.server.stocks.snapshot())
                elif route=='/api/stocks/file':
                    name=parse_qs(urlsplit(self.path).query).get('name',[''])[0]
                    self.json_response(200,{'text':self.server.stocks.data.read(name)})
                else:self.json_response(404,{'error':'接口不存在。'})
            except (ValueError,OSError):self.json_response(403,{'error':'拒绝读取：白名单之外、链接或文件不可用。'})
            return
        if route.startswith(('/api/pi', '/api/file')):
            self.json_response(403, {'error': DISABLED}); return
        if route == '/api/notifications':
            with self.server.store.connect() as db:
                rows = db.execute('SELECT id,content,triggered,read FROM server_notifications WHERE owner=? AND read=0 ORDER BY id DESC', (self.server.server_owner,)).fetchall()
            self.json_response(200, {'notifications': [dict(row) for row in rows]}); return
        if route == '/server-notifications.js':
            self.body_response(Path(__file__).with_name('browser').joinpath('server-notifications.js').read_bytes(), 'text/javascript; charset=utf-8'); return
        if route == '/wechat-setup.js':
            self.body_response(Path(__file__).with_name('browser').joinpath('wechat-setup.js').read_bytes(), 'text/javascript; charset=utf-8'); return
        if route == '/wechat-setup':
            channel = getattr(self.server, 'wechat_channel', None)
            if channel is None:
                self.body_response('<!doctype html><html lang="zh"><meta charset="utf-8"><title>微信通道</title><p>微信通道未启用。</p></html>', status=404); return
            from wechat_channel import setup_html
            self.body_response(setup_html(channel)); return
        if route == '/api/wechat/status':
            channel = getattr(self.server, 'wechat_channel', None)
            if channel is None: self.json_response(404, {'error': '微信通道未启用。'}); return
            self.json_response(200, channel.status()); return
        if route == '/':
            body = Path(__file__).with_name('browser').joinpath('index.html').read_text(encoding='utf8')
            body = body.replace('<button id="new-chat"', '<a id="stock-entry" class="new-chat" href="/stocks">盯股窗口</a>\n    <button id="new-chat"', 1)
            self.body_response(body.replace('</body>', '<script src="/server-notifications.js" defer></script></body>')); return
        super().do_GET()

    def do_POST(self):
        if self.path == '/api/xianyu/alerts' and getattr(self.server, 'xianyu_enabled', False):
            if not self.xianyu_authorized(): return
            try:
                import xianyu_intake
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= xianyu_intake.MAX_BODY_BYTES or self.headers.get('Transfer-Encoding'):
                    raise ValueError('请求大小不正确。')
                payload = json.loads(self.rfile.read(length))
                self.json_response(200, xianyu_intake.record_alert(self.server.store, self.server.server_owner, payload, self.server.xianyu_ledger))
            except (ValueError, OSError) as error:
                self.json_response(400, {'error': str(error)})
            return
        if self.path == '/api/relay/upload':
            if not self.relay_authorized(): return
            try:
                import stock_relay
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= stock_relay.MAX_UPLOAD_BYTES or self.headers.get('Transfer-Encoding'):
                    raise ValueError('请求大小不正确。')
                payload = json.loads(self.rfile.read(length))
                self.json_response(200, stock_relay.store_upload(payload, root=self.server.relay_root))
            except (ValueError, OSError) as error:
                self.json_response(400, {'error': str(error)})
            return
        if self.path.startswith('/api/stocks/'):
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=4096 or self.headers.get('Transfer-Encoding'):raise ValueError('请求大小不正确。')
                payload=json.loads(self.rfile.read(length))
                if not isinstance(payload,dict):raise ValueError('请求格式不正确。')
                if self.path=='/api/stocks/ask':result={'answer':self.server.stocks.ask(payload.get('question'))}
                elif self.path=='/api/stocks/brief':result={'text':self.server.stocks.brief(payload.get('kind'))}
                elif self.path=='/api/stocks/ingest':result={'added':self.server.stocks.ingest()}
                elif self.path=='/api/stocks/recommend':
                    row=self.server.stock_engine.recommend(payload.get('source'),payload.get('code'),payload.get('date'))
                    result={'recorded':row['hash']}
                else:self.json_response(404,{'error':'接口不存在。'});return
                self.json_response(200,result)
            except (ValueError,OSError) as error:self.json_response(400,{'error':str(error)})
            except RuntimeError:self.json_response(503,{'error':'股票问答云端暂不可用，未生成推测答案。'})
            return
        if self.path == '/login':
            self.login(); return
        if self.path.startswith(('/api/pi', '/api/file')):
            self.json_response(403, {'error': DISABLED}); return
        if self.path == '/api/tasks/fire':
            self.json_response(403, {'error': '服务器提醒由后台自动写入通知。'}); return
        if self.path == '/api/notifications/read':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 1024: raise ValueError()
                item = json.loads(self.rfile.read(length))['id']
                if not isinstance(item, int): raise ValueError()
            except (ValueError, KeyError, TypeError):
                self.json_response(400, {'error': '通知编号不正确。'}); return
            with self.server.store.connect() as db:
                db.execute('UPDATE server_notifications SET read=1 WHERE id=? AND owner=?', (item, self.server.server_owner))
            self.json_response(200, {'ok': True}); return
        if self.path in ('/api/wechat/confirm', '/api/wechat/reset'):
            channel = getattr(self.server, 'wechat_channel', None)
            if channel is None: self.json_response(404, {'error': '微信通道未启用。'}); return
            ok = channel.confirm_owner() if self.path == '/api/wechat/confirm' else channel.reset_candidate()
            self.json_response(200, {'ok': ok}); return
        super().do_POST()

    def login(self):
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 4096 or self.headers.get('Transfer-Encoding'): raise ValueError()
            value = parse_qs(self.rfile.read(length).decode('utf8')).get('password', [''])[0]
        except (ValueError, UnicodeError):
            self.json_response(400, {'error': '登录请求格式不正确。'}); return
        ip = self.client_address[0]
        if self.server.trust_proxy:
            ip = self.headers.get('X-Forwarded-For', ip).split(',')[0].strip()
        now = time.time()
        with self.server.auth_lock:
            count, until = self.server.failures.get(ip, (0, 0))
            if until and now >= until: count, until = 0, 0
            if until > now:
                self.json_response(429, {'error': f'登录已锁定，请在 {math.ceil(until-now)} 秒后重试。'}); return
            if not hmac.compare_digest(hashlib.sha256(value.encode()).digest(), self.server.password_digest):
                count += 1
                until = now + self.server.lock_seconds if count >= self.server.max_failures else 0
                self.server.failures[ip] = count, until
                self.json_response(429 if until else 401, {'error': f'登录已锁定，请在 {self.server.lock_seconds} 秒后重试。' if until else '口令不正确。'}); return
            self.server.failures.pop(ip, None)
            token = secrets.token_urlsafe(32)
            self.server.sessions[token] = now + SESSION_SECONDS
        self.send_response(303)
        self.send_header('Location', '/')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Set-Cookie', f'{COOKIE}={token}; HttpOnly; SameSite=Lax; Path=/; Max-Age={SESSION_SECONDS}' + ('; Secure' if self.server.secure_cookie else ''))
        self.send_header('Content-Length', '0'); self.end_headers()

    def stream_reply(self, owner, chat, payload):
        question = Store.text(payload.get('message'), 2000, '消息')
        with self.server.store.connect() as db:
            self.server.store.require_chat(db, owner, chat)
        # Recognize file intent without resolving paths or reading any file.
        import re
        file_intent = re.search(r'文件|文件夹|目录|读.{0,8}(路径|本地)|[A-Za-z]:[\\/]|[/\\].*\.(txt|docx|pdf)|保存到|写入|Pi\b', question, re.I)
        def server_reminder_reply(reply):
            if '网页开着' in reply:
                return reply.split('。')[0] + '。到点会出现在应用内未读提醒中；请保持服务器程序运行。'
            return reply
        denied = refusal_category(question) or ('file_access' if file_intent else None)
        if denied:
            log_refusal(denied)
        reminder = None if denied else self.server.store.reminder_chat(owner, chat, question, reply_transform=server_reminder_reply)
        self.headers_for(200, 'application/x-ndjson; charset=utf-8'); self.end_headers()
        def emit(event):
            self.wfile.write((json.dumps(event, ensure_ascii=False)+'\n').encode('utf8')); self.wfile.flush()
        try:
            if denied or reminder is not None:
                answer = (DISABLED + '。我不能读取或提供服务器配置、源代码、密码密钥、白名单外路径或主人电脑数据，也不能执行命令。') if denied else reminder
                if denied:
                    self.server.store.save_pair(owner, chat, question, answer)
                emit({'type': 'delta', 'content': answer})
            else:
                if not self.server.ensure_cloud_key(): raise RuntimeError('未配置DeepSeek密钥。')
                messages = cloud_messages(self.server.store, owner, chat, question)
                text = []
                # Fixed identity instructions only; never interpolate any account field.
                prompt = CONVERSATION_STYLE + '\n服务器版已禁用文件功能。没有文件工具或搜索结果，不得声称执行过工具。'
                prompt += '\n' + RULES
                profile = profile_text()
                if profile:
                    prompt += '\n' + profile
                answer = tool_reply(self.server, owner, [{'role': 'system', 'content': prompt}] + messages, open_chat, emit)
                if not answer.strip(): raise RuntimeError('DeepSeek没有返回正文。')
                future=Future()
                self.server.chat_saves[chat]=future
                def persist():
                    try:
                        self.server.store.save_pair(owner,chat,question,answer)
                        with self.server.store.connect() as db:
                            rows=db.execute('SELECT id,role,content FROM messages WHERE chat=? ORDER BY id DESC LIMIT 2',(chat,)).fetchall()
                            db.executemany('INSERT INTO server_plain_messages(message_id,chat,role,content) VALUES (?,?,?,?)',[(row['id'],chat,row['role'],row['content']) for row in reversed(rows)])
                        future.set_result(None)
                    except Exception as error:future.set_exception(error)
                threading.Thread(target=persist,name='orvyth-chat-save',daemon=False).start()
                self.server.cloud_verified = True
            emit({'type': 'done', 'chat_id': chat})
        except (RuntimeError, OSError, ValueError) as error:
            emit({'type': 'error', 'message': str(error)})
