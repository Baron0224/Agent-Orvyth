"""WeChat channel rules locked with fixtures; no real Tencent traffic."""
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from browser_store import Store
from vendor.weixin_bot import api, auth
from vendor.weixin_bot.types import MessageItemType, MessageType
import wechat_channel as wc


def make_raw(user_id, text, message_id, token='synthetic-context-token'):
    return {'message_id': message_id, 'from_user_id': user_id, 'to_user_id': 'bot',
            'client_id': 'synthetic-client', 'create_time_ms': int(time.time() * 1000),
            'message_type': MessageType.USER, 'message_state': 0, 'context_token': token,
            'item_list': [{'type': MessageItemType.TEXT, 'text_item': {'text': text}}]}


def fake_credentials():
    return auth.Credentials(token='synthetic-bot-token', base_url='https://example.invalid',
                            account_id='synthetic-account', user_id='synthetic-bot-user')


class FakeServer:
    def __init__(self, store, owner):
        self.store = store
        self.server_owner = owner
        self.stop_notifications = threading.Event()
        self.model = 'deepseek'
        self.cloud_verified = False
        self.generation_lock = threading.Lock()
        self.ensure_cloud_key = lambda: True


class ChannelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / 'test.sqlite3')
        self.owner = 'synthetic-owner'
        with self.store.connect() as db:
            db.execute("CREATE TABLE server_notifications (id INTEGER PRIMARY KEY, owner TEXT, content TEXT, triggered REAL, read INTEGER DEFAULT 0, kind TEXT DEFAULT 'other')")
            db.execute('CREATE TABLE server_plain_messages (id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL, chat TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL)')
            db.execute('INSERT INTO owners(id,profile) VALUES (?,?)',
                       (self.owner, json.dumps({'name': '测试', 'avatar': '', 'pet_name': '小白', 'pet_motion': True})))
        self.server = FakeServer(self.store, self.owner)
        env = patch.dict(os.environ, {wc.DATA_DIR_ENV: str(self.root / 'wechat'),
                                      wc.OWNER_ENV: '', wc.TTL_ENV: '86400', wc.ENABLE_ENV: '1'})
        env.start()
        self.addCleanup(env.stop)
        self.channel = wc.WechatChannel(self.server)
        self.channel.credentials = fake_credentials()
        self.send = AsyncMock()
        patcher = patch.object(api, 'send_message', self.send)
        patcher.start()
        self.addCleanup(patcher.stop)
        reply = patch.object(wc, 'tool_reply', Mock(return_value='好的，收到。'))
        self.tool_reply = reply.start()
        self.addCleanup(reply.stop)
        profile = patch.object(wc, 'profile_text', lambda: '')
        profile.start()
        self.addCleanup(profile.stop)

    def lock_owner(self, user_id='wx_owner'):
        self.channel.candidate = user_id
        self.assertTrue(self.channel.confirm_owner())
        self.channel.state = 'connected'

    def sent_texts(self):
        return [call.args[2]['item_list'][0]['text_item']['text'] for call in self.send.call_args_list]

    def notifications(self):
        with self.store.connect() as db:
            return [row[0] for row in db.execute('SELECT content FROM server_notifications ORDER BY id')]

    # ---- whitelist ----

    def test_non_owner_message_is_dropped_before_pipeline(self):
        self.lock_owner()
        self.channel.handle(make_raw('wx_stranger', '你好', 1))
        self.assertEqual(self.channel.dropped, 1)
        self.tool_reply.assert_not_called()
        self.send.assert_not_called()
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM messages').fetchone()[0], 0)

    def test_owner_message_reaches_pipeline_and_wechat_chat(self):
        self.lock_owner()
        self.channel.handle(make_raw('wx_owner', '今天怎么样', 2))
        self.tool_reply.assert_called_once()
        self.assertEqual(self.sent_texts(), ['好的，收到。'])
        with self.store.connect() as db:
            chat = db.execute('SELECT id,title,manual_title FROM chats WHERE owner=?', (self.owner,)).fetchone()
            self.assertEqual(chat['title'], '微信')
            self.assertEqual(chat['manual_title'], 1)
            rows = db.execute('SELECT role,content FROM messages WHERE chat=? ORDER BY id', (chat['id'],)).fetchall()
            self.assertEqual([(r['role'], r['content']) for r in rows],
                             [('user', '今天怎么样'), ('assistant', '好的，收到。')])
            self.assertEqual(db.execute('SELECT count(*) FROM server_plain_messages').fetchone()[0], 2)

    # ---- pairing ----

    def test_pairing_fixed_reply_rate_limit_and_candidate_protection(self):
        self.channel.handle(make_raw('wx_first', '在吗', 1))
        self.assertEqual(self.channel.candidate, 'wx_first')
        self.assertEqual(self.sent_texts(), [wc.PAIR_REPLY])
        self.tool_reply.assert_not_called()
        self.channel.handle(make_raw('wx_first', '再说一句', 2))
        self.assertEqual(self.send.call_count, 1)
        self.channel.handle(make_raw('wx_second', '我是别人', 3))
        self.assertEqual(self.channel.candidate, 'wx_first')
        self.assertEqual(self.channel.dropped, 1)
        self.assertEqual(self.send.call_count, 1)
        self.channel.candidate_replied_at = time.time() - wc.PAIR_INTERVAL - 1
        self.channel.handle(make_raw('wx_first', '十分钟后', 4))
        self.assertEqual(self.send.call_count, 2)

    def test_confirm_locks_and_reset_cannot_clear_locked_owner(self):
        self.channel.handle(make_raw('wx_first', '在吗', 1))
        self.assertTrue(self.channel.confirm_owner())
        self.assertEqual(self.channel.owner_wx_id, 'wx_first')
        self.assertEqual(self.channel.state, 'connected')
        data = json.loads(self.channel.owner_path.read_text(encoding='utf-8'))
        self.assertEqual(data['owner_id'], 'wx_first')
        self.assertFalse(self.channel.reset_candidate())
        self.assertFalse(self.channel.confirm_owner())
        self.assertEqual(self.channel.owner_wx_id, 'wx_first')
        self.channel.handle(make_raw('wx_second', '锁定后的陌生人', 5))
        self.tool_reply.assert_not_called()
        self.assertEqual(self.channel.dropped, 1)

    def test_reset_clears_unlocked_candidate(self):
        self.channel.handle(make_raw('wx_first', '在吗', 1))
        self.assertTrue(self.channel.reset_candidate())
        self.assertIsNone(self.channel.candidate)
        self.channel.handle(make_raw('wx_other', '在吗', 2))
        self.assertEqual(self.channel.candidate, 'wx_other')

    # ---- dedup ----

    def test_duplicate_message_id_processed_once(self):
        self.lock_owner()
        raw = make_raw('wx_owner', '重复投递', 7)
        self.channel.handle(raw)
        self.channel.handle(dict(raw))
        self.tool_reply.assert_called_once()
        self.assertEqual(self.send.call_count, 1)

    # ---- failure paths ----

    def test_model_failure_replies_fixed_text_without_retry(self):
        self.lock_owner()
        self.tool_reply.side_effect = RuntimeError('SYNTHETIC_MODEL_ERROR')
        with self.assertLogs('orvyth.wechat', level='WARNING') as logs:
            self.channel.handle(make_raw('wx_owner', '模型坏了吗', 8))
        self.assertNotIn('SYNTHETIC_MODEL_ERROR', '\n'.join(logs.output))
        self.assertEqual(self.sent_texts(), [wc.MODEL_FAILURE_REPLY])
        self.assertEqual(self.tool_reply.call_count, 1)

    def test_session_expired_keeps_owner_and_notifies(self):
        self.lock_owner()
        auth._save_credentials_sync(self.channel.credentials, self.channel.credentials_path)
        error = api.ApiError('session expired', status=200, code=-14)
        def explode(*args):
            self.server.stop_notifications.set()
            raise error
        with patch.object(api, 'get_updates', AsyncMock(side_effect=explode)), \
                patch.object(self.server.stop_notifications, 'wait', lambda seconds: None):
            self.channel._run()
        self.assertEqual(self.channel.state, 'awaiting_rescan')
        self.assertEqual(self.channel.owner_wx_id, 'wx_owner')
        self.assertTrue(self.channel.owner_path.exists())
        self.assertFalse(self.channel.credentials_path.exists())
        self.assertIn(wc.EXPIRED_NOTICE, self.notifications())

    def test_crash_loop_restarts_then_awaiting_rescan_with_notification(self):
        self.lock_owner()
        calls = []
        def explode(*args):
            calls.append(1)
            if len(calls) >= wc.CRASH_THRESHOLD:
                self.server.stop_notifications.set()
            raise OSError('SYNTHETIC_CRASH')
        with patch.object(api, 'get_updates', AsyncMock(side_effect=explode)), \
                patch.object(self.server.stop_notifications, 'wait', lambda seconds: None):
            thread = threading.Thread(target=self.channel._run, daemon=True)
            thread.start()
            thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(calls), wc.CRASH_THRESHOLD)
        self.assertEqual(self.channel.state, 'awaiting_rescan')
        self.assertIn(wc.CRASH_NOTICE, self.notifications())
        self.assertEqual(self.channel.owner_wx_id, 'wx_owner')

    def test_non_text_uses_sdk_degraded_text(self):
        self.lock_owner()
        raw = make_raw('wx_owner', '', 9)
        raw['item_list'] = [{'type': MessageItemType.VOICE, 'voice_item': {'text': '语音转写内容'}}]
        self.channel.handle(raw)
        with self.store.connect() as db:
            row = db.execute("SELECT content FROM messages WHERE role='user'").fetchone()
        self.assertEqual(row['content'], '语音转写内容')

    # ---- warm push ----

    def test_try_push_requires_connected_state_and_fresh_token(self):
        self.lock_owner()
        self.channel.tokens['wx_owner'] = ('synthetic-context-token', time.time())
        self.assertTrue(self.channel.try_push('标题', '正文'))
        self.assertEqual(self.sent_texts(), ['标题\n正文'])
        self.send.reset_mock()
        self.channel.tokens['wx_owner'] = ('synthetic-context-token', time.time() - 90000)
        self.assertFalse(self.channel.try_push('标题', '正文'))
        self.send.assert_not_called()
        self.channel.state = 'pairing'
        self.channel.tokens['wx_owner'] = ('synthetic-context-token', time.time())
        self.assertFalse(self.channel.try_push('标题', '正文'))
        self.send.assert_not_called()

    def test_try_push_failure_returns_false_and_expired_transitions(self):
        self.lock_owner()
        self.channel.tokens['wx_owner'] = ('synthetic-context-token', time.time())
        self.send.side_effect = OSError('SYNTHETIC_SEND_ERROR')
        with self.assertLogs('orvyth.wechat', level='WARNING') as logs:
            self.assertFalse(self.channel.try_push('标题', '正文'))
        self.assertNotIn('SYNTHETIC_SEND_ERROR', '\n'.join(logs.output))
        self.assertEqual(self.send.call_count, 1)
        self.send.side_effect = api.ApiError('session expired', status=200, code=-14)
        self.assertFalse(self.channel.try_push('标题', '正文'))
        self.assertEqual(self.channel.state, 'awaiting_rescan')
        self.assertIn(wc.EXPIRED_NOTICE, self.notifications())
        self.assertEqual(self.channel.owner_wx_id, 'wx_owner')

    def test_try_push_partial_chunk_failure_falls_back(self):
        self.lock_owner()
        self.channel.tokens['wx_owner'] = ('synthetic-context-token', time.time())
        self.send.side_effect = [None, OSError('SYNTHETIC')]
        self.assertFalse(self.channel.try_push('标题', 'x' * 3000))
        self.assertEqual(self.send.call_count, 2)

    # ---- env gate ----

    def test_env_off_means_no_channel(self):
        self.server.stop_notifications.set()
        with patch.dict(os.environ, {wc.ENABLE_ENV: '0'}):
            self.assertIsNone(wc.start(self.server))
        with patch.dict(os.environ, {wc.ENABLE_ENV: ''}):
            self.assertIsNone(wc.start(self.server))
        channel = wc.start(self.server)
        self.assertIsNotNone(channel)
        self.assertTrue(channel.thread.daemon)
        channel.thread.join(timeout=5)
        self.assertFalse(channel.thread.is_alive())

    # ---- chunking ----

    def test_split_text_boundaries_cap_and_truncation_note(self):
        self.assertEqual(wc.split_text('短消息'), ['短消息'])
        text = 'a' * 1500 + '\n\n' + 'b' * 1500
        chunks = wc.split_text(text)
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0], 'a' * 1500)
        self.assertTrue(all(len(chunk) <= wc.CHUNK_LIMIT for chunk in chunks))
        long = 'x' * 20000
        chunks = wc.split_text(long)
        self.assertEqual(len(chunks), wc.CHUNK_CAP)
        self.assertTrue(chunks[-1].endswith(wc.TRUNCATION_NOTE))
        self.assertTrue(all(len(chunk) <= wc.CHUNK_LIMIT for chunk in chunks))
        spaced = ('word ' * 600).strip()
        chunks = wc.split_text(spaced)
        self.assertTrue(all(len(chunk) <= wc.CHUNK_LIMIT for chunk in chunks))
        self.assertFalse(any(chunk.endswith(' ') for chunk in chunks[:-1]))

    # ---- setup page ----

    def test_status_and_setup_page_fallback_without_qrcode(self):
        self.channel.state = 'pairing'
        self.channel.handle(make_raw('wx_first', '在吗', 1))
        status = self.channel.status()
        self.assertEqual(status['label'], '配对中')
        self.assertEqual(status['candidate'], 'wx_first')
        page = wc.setup_html(self.channel)
        self.assertIn('wx_first', page)
        self.assertIn('这是我', page)
        self.assertIn('不是我，重置', page)
        self.assertIn('<script src="/wechat-setup.js" defer></script>', page)
        self.assertNotIn('<script>', page)
        self.channel.state = 'awaiting_scan'
        self.channel.qr_url = 'https://example.invalid/qr?x=1&y=2'
        page = wc.setup_html(self.channel)
        if '登录链接' in page:
            self.assertIn('https://example.invalid/qr?x=1&amp;y=2', page)
        else:
            self.assertIn('<svg', page)


if __name__ == '__main__':
    unittest.main()