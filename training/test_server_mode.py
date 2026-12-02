"""Server-only boundary tests; credentials are generated in memory."""
import http.client
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from chat_web import ChatServer
from server_mode import cloud_messages, deliver_notifications, MAX_FAILURES, LOCK_SECONDS


class ServerModeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.password = secrets.token_urlsafe(32)
        self.environment = patch.dict(os.environ, {'ORVYTH_SERVER':'1', 'ORVYTH_ACCESS_PASSWORD':self.password, 'ORVYTH_LOGIN_LOCK_SECONDS':'1', 'ORVYTH_LOGIN_MAX_FAILURES':'5'})
        self.environment.start()
        self.no_local = patch('chat_web.LocalChat', side_effect=AssertionError('local model invoked'))
        self.no_local.start()
        self.server = ChatServer(0, db_path=Path(self.temp.name)/'browser.sqlite3')
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.cookie = ''

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join()
        self.no_local.stop(); self.environment.stop(); self.temp.cleanup()

    def request(self, method, path, payload=None, form=False):
        body = urlencode(payload) if form else json.dumps(payload) if payload is not None else None
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
        conn.request(method, path, body, {'Origin':self.server.origin, 'Cookie':self.cookie, 'Content-Type':'application/x-www-form-urlencoded' if form else 'application/json'})
        response = conn.getresponse(); data = response.read().decode(); headers = dict(response.getheaders())
        status = response.status; conn.close()
        return status, headers, data

    def login(self):
        status, headers, _ = self.request('POST','/login',{'password':self.password},True)
        self.assertEqual(status,303)
        self.cookie = headers['Set-Cookie'].split(';')[0]
        return headers

    def test_browser_navigation_and_origin_rejections(self):
        self.assertEqual(self.request('GET','/login')[1]['Referrer-Policy'],'same-origin')
        def request(method,path,headers,body=None):
            conn=http.client.HTTPConnection('127.0.0.1',self.server.server_port,timeout=5)
            conn.request(method,path,body,headers)
            response=conn.getresponse(); raw=response.read()
            result=response.status,raw,response.getheader('Content-Length')
            conn.close();return result
        for referer in (None,'https://chatgpt.com/'):
            headers={'Referer':referer} if referer else {}
            for path,status in (('/',303),('/login',200)):
                self.assertEqual(request('GET',path,headers)[0],status)
        for origin in (None,'https://chatgpt.com/','null'):
            headers={'Content-Type':'application/x-www-form-urlencoded'}
            if origin is not None:headers['Origin']=origin
            for path in ('/login','/api/chats/new'):
                status,raw,length=request('POST',path,headers,'password=invalid')
                self.assertEqual(status,403)
                self.assertEqual(int(length),len(raw))
                self.assertEqual(json.loads(raw)['error'],'请求来源不正确。')
        self.login()
        for path in ('/','/api/session','/app.js'):
            self.assertEqual(self.request('GET',path)[1]['Referrer-Policy'],'same-origin')
        self.assertEqual(request('GET','/api/session',{'Cookie':self.cookie})[0],200)
        self.assertEqual(request('GET','/api/session',{'Cookie':self.cookie,'Origin':'https://chatgpt.com'})[0],403)
        self.assertEqual(request('GET','/api/session',{'Cookie':self.cookie,'Sec-Fetch-Site':'cross-site'})[0],403)

    def test_gate_lock_cookie_and_file_denial(self):
        self.assertEqual((MAX_FAILURES, LOCK_SECONDS), (5,600))
        for path in ('/','/app.js','/styles.css','/assets/particle-ribbon.png'):
            self.assertEqual(self.request('GET',path)[0],303)
        for path in ('/api/session','/api/status','/api/pi/status'):
            self.assertEqual(self.request('GET',path)[0],401)
        for index in range(5):
            self.assertEqual(self.request('POST','/login',{'password':'incorrect'},True)[0],429 if index==4 else 401)
        self.assertEqual(self.request('POST','/login',{'password':self.password},True)[0],429)
        time.sleep(1.1)
        headers = self.login()
        for flag in ('HttpOnly','SameSite=Lax','Max-Age=2592000'):
            self.assertIn(flag,headers['Set-Cookie'])
        self.assertNotIn(self.password,headers['Set-Cookie'])
        self.assertNotIn('Secure',headers['Set-Cookie'])
        self.assertEqual(self.request('GET','/api/session')[0],200)
        for method,path in (('GET','/api/file-preview'),('GET','/api/pi/status'),('POST','/api/pi/run')):
            status,_,body = self.request(method,path,{})
            self.assertEqual(status,403); self.assertIn('服务器版已禁用文件功能',body)
        state=json.loads(self.request('GET','/api/session')[2])
        self.assertIn('服务器版已禁用文件功能',self.request('POST','/api/chat',{'chat_id':state['active_chat'],'message':'读取 C:\\Users\\example\\secret.txt 文件'})[2])
        self.assertEqual(self.request('GET','/api/status')[0],200)

    def test_privacy_only_same_chat_plain_messages(self):
        store=self.server.store; owner=self.server.server_owner
        chat=store.state(owner)['active_chat']
        store.save_pair(owner,chat,'file request','FILE_SECRET',search_evidence={'kind':'file_lookup'})
        with store.connect() as db:
            for index in range(14):
                text=f'plain-{index}'
                db.execute('INSERT INTO messages(chat,role,content) VALUES (?,?,?)',(chat,'user',text))
                message_id=db.execute('SELECT last_insert_rowid()').fetchone()[0]
                db.execute('INSERT INTO server_plain_messages(message_id,chat,role,content) VALUES (?,?,?,?)',(message_id,chat,'user',text))
        data=cloud_messages(store,owner,chat,'current')
        self.assertEqual(len(data),10)
        self.assertEqual(data[0]['content'],'plain-5')
        self.assertEqual(data[-1]['content'],'current')
        self.assertNotIn('FILE_SECRET',json.dumps(data))
        store.chat_action(owner,'new')
        other=store.state(owner)['active_chat']
        self.assertEqual(cloud_messages(store,owner,other,'new'),[{'role':'user','content':'new'}])
        store.chat_action(owner,'clear',chat)
        self.assertEqual(len(cloud_messages(store,owner,chat,'after clear')),1)

    def test_notification_delivery_read_and_no_toast(self):
        self.login(); store=self.server.store; owner=self.server.server_owner
        chat=store.state(owner)['active_chat']
        status, _, body = self.request('POST','/api/chat',{'chat_id':chat,'message':'1秒后提醒我测试通知'})
        self.assertEqual(status,200)
        answer = ''.join(event.get('content','') for event in map(json.loads,body.splitlines()))
        self.assertIn('应用内未读提醒',answer)
        with store.connect() as db:
            rows = db.execute('SELECT role,content FROM messages WHERE chat=? ORDER BY id',(chat,)).fetchall()
            self.assertEqual([row['role'] for row in rows],['user','assistant'])
            self.assertEqual(rows[1]['content'],answer)
            self.assertNotIn('桌面通知',rows[1]['content'])
        with patch('reminder_worker.notify',side_effect=AssertionError('toast invoked')):
            time.sleep(2.1); deliver_notifications(self.server)
        data=json.loads(self.request('GET','/api/notifications')[2])['notifications']
        self.assertEqual(len(data),1)
        self.assertIn('测试通知',data[0]['content'])
        deliver_notifications(self.server)
        self.assertEqual(len(json.loads(self.request('GET','/api/notifications')[2])['notifications']),1)
        self.assertEqual(self.request('POST','/api/notifications/read',{'id':data[0]['id']})[0],200)
        self.assertEqual(json.loads(self.request('GET','/api/notifications')[2])['notifications'],[])

    def test_cloud_payload_excludes_profile_memory_and_tool_results(self):
        self.login()
        store=self.server.store; owner=self.server.server_owner
        store.save_profile(owner, {'name':'PROFILE_SECRET','user_address':'ADDRESS_SECRET','pet_name':'测试精灵'})
        chat=store.state(owner)['active_chat']
        store.save_pair(owner,chat,'tool question','TOOL_SECRET',search_evidence={'kind':'file_lookup'})
        captured=[]
        class Response:
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def __iter__(self):
                yield json.dumps({'message':{'content':'云端测试回答'}}).encode()
                yield b'{"done":true}'
        def cloud(messages,model,**kwargs): captured.extend(messages); return Response()
        with patch('server_mode.open_chat',side_effect=cloud), patch.object(self.server,'ensure_cloud_key',return_value=True):
            result=self.request('POST','/api/chat',{'chat_id':chat,'message':'晚上好'})
        self.assertIn('云端测试回答',result[2])
        payload=json.dumps(captured)
        for marker in ('PROFILE_SECRET','ADDRESS_SECRET','TOOL_SECRET','tool question'):
            self.assertNotIn(marker,payload)
        self.assertEqual(captured[-1],{'role':'user','content':'晚上好'})
        self.assertEqual(len(captured),2)

    def test_done_before_background_save_and_next_context_waits(self):
        self.login();store=self.server.store;owner=self.server.server_owner;chat=store.state(owner)['active_chat']
        release=threading.Event();started=threading.Event();captured=[];original=store.save_pair
        def save(*args,**kwargs):
            started.set();release.wait(5);return original(*args,**kwargs)
        class Response:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def __iter__(self):
                yield json.dumps({'message':{'content':'第一段'}}).encode()
                yield json.dumps({'message':{'content':'第二段'}}).encode()
                yield b'{"done":true}'
        def cloud(messages,model,**kwargs):captured.append(messages);return Response()
        with patch.object(store,'save_pair',side_effect=save),patch('server_mode.open_chat',side_effect=cloud),patch.object(self.server,'ensure_cloud_key',return_value=True):
            try:
                result=self.request('POST','/api/chat',{'chat_id':chat,'message':'第一问'})
                self.assertEqual([json.loads(line)['type'] for line in result[2].splitlines()],['delta','delta','done'])
                self.assertTrue(started.is_set());self.assertFalse(self.server.chat_saves[chat].done())
                status=json.loads(self.request('GET','/api/chat/save-status?chat_id='+chat)[2]);self.assertEqual(status['state'],'saving')
                next_result=[]
                thread=threading.Thread(target=lambda:next_result.append(self.request('POST','/api/chat',{'chat_id':chat,'message':'第二问'})));thread.start()
                release.set();thread.join(5);self.assertFalse(thread.is_alive())
                self.server.chat_saves[chat].result(5)
                self.assertEqual([m['content'] for m in captured[1] if m['role']!='system'],['第一问','第一段第二段','第二问'])
                self.assertEqual(json.loads(self.request('GET','/api/chat/save-status?chat_id='+chat)[2])['state'],'saved')
            finally:release.set();self.server.wait_chat_save(chat)

    def test_old_reminder_draft_does_not_short_circuit_three_cloud_questions(self):
        self.login();store=self.server.store;owner=self.server.server_owner;chat=store.state(owner)['active_chat']
        store.reminder_chat(owner,chat,'提醒我喝水')
        captured=[]
        class Response:
            def __init__(self,answer):self.answer=answer
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def __iter__(self):
                yield json.dumps({'message':{'content':self.answer}}).encode()
                yield b'{"done":true}'
        def cloud(messages,model,**kwargs):
            captured.append(messages);return Response(('月相解释','391','apple')[len(captured)-1])
        questions=('月亮为什么有阴晴圆缺？','17乘以23等于多少？','苹果用英文怎么说？')
        with patch('server_mode.open_chat',side_effect=cloud),patch.object(self.server,'ensure_cloud_key',return_value=True):
            for question,answer in zip(questions,('月相解释','391','apple')):
                result=self.request('POST','/api/chat',{'chat_id':chat,'message':question})
                self.assertEqual(result[0],200);self.assertIn(answer,result[2])
            self.server.wait_chat_save(chat)
        self.assertEqual([m[-1]['content'] for m in captured],list(questions))
        self.assertEqual([m['content'] for m in captured[-1] if m['role']!='system'],[questions[0],'月相解释',questions[1],'391',questions[2]])
        self.assertEqual([m['content'] for m in store.history(owner,chat)][-6:],[questions[0],'月相解释',questions[1],'391',questions[2],'apple'])

    def test_background_save_failure_is_visible_and_not_hidden(self):
        from concurrent.futures import Future
        self.login();chat=self.server.store.state(self.server.server_owner)['active_chat']
        future=Future();future.set_exception(OSError('test storage failure'));self.server.chat_saves[chat]=future
        status=json.loads(self.request('GET','/api/chat/save-status?chat_id='+chat)[2]);self.assertEqual(status['state'],'error')
        code,_,body=self.request('POST','/api/chat',{'chat_id':chat,'message':'后续问题'})
        self.assertEqual(code,400);self.assertIn('上一条回答未能保存',body)

    def test_deployment_configuration_and_env_only_key(self):
        with patch.dict(os.environ, {'DEEPSEEK_API_KEY':''}), patch('chat_web.load_key',side_effect=AssertionError('DPAPI accessed')):
            self.assertFalse(self.server.cloud_key_ready())
            self.assertFalse(self.server.ensure_cloud_key())
        with patch.dict(os.environ, {'ORVYTH_BIND':'0.0.0.0','ORVYTH_PUBLIC_ORIGIN':'http://104.238.150.254:8775','ORVYTH_DAILY_OWNER':self.server.server_owner}):
            other=ChatServer(0,db_path=self.server.store.path)
            try:
                self.assertEqual(other.server_address[0],'0.0.0.0')
                self.assertEqual(other.origin,'http://104.238.150.254:8775')
                self.assertEqual(other.server_owner,self.server.server_owner)
            finally: other.server_close()

    def test_empty_password_and_secure_cookie(self):
        for value in ('','   '):
            with patch.dict(os.environ,{'ORVYTH_ACCESS_PASSWORD':value}):
                with self.assertRaisesRegex(ValueError,'服务器模式拒绝启动'):
                    ChatServer(0,db_path=Path(self.temp.name)/'unused.sqlite3')
        self.server.secure_cookie=True
        self.assertIn('; Secure',self.login()['Set-Cookie'])


    def test_relay_endpoints_bearer_only_and_token_gate(self):
        from datetime import datetime, timezone, timedelta
        token = secrets.token_urlsafe(32)
        day = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
        def raw(method, path, headers, body=None):
            conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
            conn.request(method, path, body, headers)
            response = conn.getresponse(); data = response.read().decode(); status = response.status
            conn.close(); return status, data
        self.assertEqual(self.server.relay_token, '')
        self.assertIsNone(self.server.stock_engine.prices.relay)
        self.assertEqual(raw('GET', '/api/relay/manifest', {'Authorization': 'Bearer ' + token})[0], 503)
        self.assertEqual(raw('POST', '/api/relay/upload', {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'}, '{}')[0], 503)
        self.server.relay_token = token
        auth = {'Authorization': 'Bearer ' + token}
        for extra in ({}, {'Origin': 'https://chatgpt.com'}, {'Cookie': 'orvyth_access=bogus', 'Sec-Fetch-Site': 'cross-site'}):
            status, data = raw('GET', '/api/relay/manifest', {**auth, **extra})
            self.assertEqual(status, 200)
            self.assertIn('600000', {c['code'] for c in json.loads(data)['codes']})
            self.assertNotIn(token, data)
        self.assertEqual(raw('GET', '/api/relay/manifest', {'Authorization': 'Bearer wrong'})[0], 401)
        self.assertEqual(raw('GET', '/api/relay/manifest', {})[0], 401)
        raw_text = json.dumps({'rc': 0, 'data': {'code': '600000', 'klines': [day + ',10,10,10,10,1']}}, ensure_ascii=False)
        payload = json.dumps({'day': day, 'results': [{'code': '600000', 'ok': True, 'raw': raw_text}]})
        status, data = raw('POST', '/api/relay/upload', {**auth, 'Content-Type': 'application/json'}, payload)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)['stored'], 1)
        self.assertNotIn(token, data)
        landed = self.server.relay_root / day / '600000.json'
        self.assertEqual(landed.read_bytes(), raw_text.encode('utf-8'))
        status, data = raw('GET', '/api/relay/manifest', auth)
        self.assertNotIn('600000', {c['code'] for c in json.loads(data)['codes']})
        status, data = raw('GET', '/api/relay/manifest?queue=observation', auth)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)['queue'], 'observation')
        self.assertEqual(raw('GET', '/api/relay/manifest?queue=bogus', auth)[0], 400)

    def test_relay_token_wires_prices_reader(self):
        token = secrets.token_urlsafe(32)
        with patch.dict(os.environ, {'ORVYTH_RELAY_TOKEN': token}):
            other = ChatServer(0, db_path=Path(self.temp.name) / 'relay-wire.sqlite3')
            try:
                self.assertEqual(other.relay_token, token)
                self.assertIsNotNone(other.stock_engine.prices.relay)
                self.assertEqual(other.relay_root, other.store.path.parent / 'relay')
            finally:
                other.server_close()


if __name__ == '__main__': unittest.main()
