import tempfile
import sqlite3
from contextlib import closing
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch
from browser_store import Store
from reminders import capability_answer, process_reminder, read_time


def moment(day, hour, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=timezone.utc)


class ReminderTest(unittest.TestCase):
    def test_nickname_questions_and_topic_changes_do_not_repeat_draft(self):
        for question in ('你叫我啥', '你不是叫我宝贝吗'):
            self.assertIsNone(self.store.reminder_chat(self.owner, self.chat, question))
        self.store.reminder_chat(self.owner, self.chat, '提醒我喝水')
        self.assertIsNone(self.store.reminder_chat(self.owner, self.chat, '17乘以23等于多少？'))
        with self.store.connect() as db:
            self.assertIsNone(db.execute('SELECT data FROM reminder_drafts WHERE chat=?', (self.chat,)).fetchone())
        self.assertIsNone(self.store.reminder_chat(self.owner, self.chat, '你知道你有个盯股的脚本吗'))
        self.assertEqual(self.store.state(self.owner)['tasks'], [])

    def test_short_cancel_clears_existing_reminder_draft(self):
        self.store.reminder_chat(self.owner, self.chat, '提醒我喝水')
        self.assertIn('不设置', self.store.reminder_chat(self.owner, self.chat, '不用'))
        self.assertIsNone(self.store.reminder_chat(self.owner, self.chat, '苹果用英文怎么说'))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'test.sqlite3')
        _, self.owner = self.store.owner(create=True)
        self.chat = self.store.state(self.owner)['active_chat']
        self.now = patch('browser_store.local_now', return_value=moment(2, 12))
        self.now.start()
        self.addCleanup(self.now.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_daily_account_web_and_worker_can_only_claim_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from reminder_delivery import claim
        self.store.native_reminder_owner = self.owner
        self.store.reminder_chat(self.owner, self.chat, '2分钟后提醒我测试纸桥')
        barrier = Barrier(2)
        with patch('browser_store.local_now', return_value=moment(2, 12, 3)):
            task = self.store.state(self.owner)['tasks'][0]
            self.assertTrue(task['remind_due'])

            def web():
                barrier.wait(timeout=3)
                return self.store.task_action(self.owner, 'fire', {'id': task['id']})

            def worker():
                with self.store.connect() as db:
                    barrier.wait(timeout=3)
                    return bool(claim(db, self.owner, task['id'], moment(2, 12, 3), catch_up=True))

            with ThreadPoolExecutor(max_workers=2) as executor:
                web_result = executor.submit(web)
                worker_result = executor.submit(worker)
                self.assertEqual(sorted([web_result.result(), worker_result.result()]), [False, True])
            self.assertTrue(self.store.state(self.owner)['tasks'][0]['done'])

    def test_worker_groups_overdue_and_retries_after_notification_failure(self):
        from unittest.mock import Mock
        from reminder_worker import deliver
        for title in ('测试纸塔', '测试纸船'):
            self.store.reminder_chat(self.owner, self.chat, f'2分钟后提醒我{title}')
        now = moment(2, 12, 5)
        with patch('reminder_worker.notify', side_effect=OSError), self.assertRaises(OSError):
            deliver(self.store.path, self.owner, now, Mock())
        with patch('reminder_worker.notify') as notify:
            deliver(self.store.path, self.owner, now, Mock())
            deliver(self.store.path, self.owner, now, Mock())
        notify.assert_called_once()
        self.assertIn('已过期：测试纸塔', notify.call_args.args[1])
        self.assertIn('已过期：测试纸船', notify.call_args.args[1])

    def test_dialog_and_daily_due_time(self):
        self.assertIn('几点', self.store.reminder_chat(self.owner, self.chat, '我想打卡'))
        self.assertIn('几天', self.store.reminder_chat(self.owner, self.chat, '下午一点'))
        self.assertIn('右侧待办', self.store.reminder_chat(self.owner, self.chat, '每天'))
        task = self.store.state(self.owner)['tasks'][0]
        self.assertEqual((task['title'], task['remind_time'], task['done']), ('打卡', '13:00', 0))
        self.store.task_action(self.owner, 'toggle', {'id': task['id'], 'done': True})
        self.assertEqual(self.store.state(self.owner)['tasks'][0]['done'], 1)
        with patch('browser_store.local_now', return_value=moment(3, 12, 59)):
            self.assertTrue(self.store.state(self.owner)['tasks'][0]['waiting'])
        with patch('browser_store.local_now', return_value=moment(3, 13)):
            self.assertEqual(self.store.state(self.owner)['tasks'][0]['done'], 0)
        self.assertEqual(len(self.store.state(self.owner)['tasks']), 1)

    def test_finite_cancel_and_no_unrelated_interception(self):
        self.assertIsNone(self.store.reminder_chat(self.owner, self.chat, '如何设置打卡提醒？'))
        self.assertIn('右侧待办', self.store.reminder_chat(self.owner, self.chat, '每天13:00提醒我打卡连续3天'))
        task = self.store.state(self.owner)['tasks'][0]
        self.assertEqual(task['end_date'], '2026-11-04')
        with patch('browser_store.local_now', return_value=moment(5, 13)):
            self.assertTrue(self.store.state(self.owner)['tasks'][0]['expired'])
        self.store.reminder_chat(self.owner, self.chat, '提醒我喝水')
        self.assertIn('不设置', self.store.reminder_chat(self.owner, self.chat, '取消'))
        self.assertEqual(len(self.store.state(self.owner)['tasks']), 1)

    def test_draft_survives_reopen_and_is_isolated(self):
        self.store.reminder_chat(self.owner, self.chat, '提醒我打卡')
        self.store = Store(self.store.path)
        _, other = self.store.owner(create=True)
        other_chat = self.store.state(other)['active_chat']
        self.assertIsNone(self.store.reminder_chat(other, other_chat, '13:00'))
        self.assertIn('几天', self.store.reminder_chat(self.owner, self.chat, '13:00'))
        self.store.reminder_chat(self.owner, self.chat, '一天')
        self.assertEqual(self.store.state(other)['tasks'], [])
        self.assertEqual(self.store.state(self.owner)['tasks'][0]['end_date'], '2026-11-02')

    def test_existing_tasks_survive_migration(self):
        path = Path(self.tmp.name) / 'old.sqlite3'
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, owner TEXT NOT NULL, title TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL)")
            db.execute("INSERT INTO tasks VALUES ('t', 'owner', '原有任务', 1, 1)")
        Store(path)
        with closing(sqlite3.connect(path)) as db, db:
            self.assertEqual(db.execute("SELECT title,done,remind_time FROM tasks WHERE id='t'").fetchone(), ('原有任务', 1, None))

    def test_unsupported_interval_never_creates_task(self):
        self.assertIn('只能设置', self.store.reminder_chat(self.owner, self.chat, '每隔两天13:00提醒我打卡'))
        self.assertEqual(self.store.state(self.owner)['tasks'], [])

    def test_relative_reminder_appears_only_when_due_and_stays_completed(self):
        self.assertIn('只提醒一次', self.store.reminder_chat(self.owner, self.chat, '2分钟后提醒我喝水'))
        task = self.store.state(self.owner)['tasks'][0]
        self.assertEqual(task['title'], '喝水')
        self.assertTrue(task['waiting'])
        self.assertFalse(task['done'])
        with patch('browser_store.local_now', return_value=moment(2, 12) + timedelta(seconds=119)):
            self.assertTrue(self.store.state(self.owner)['tasks'][0]['waiting'])
            with self.assertRaises(ValueError):
                self.store.task_action(self.owner, 'toggle', {'id': task['id'], 'done': True})
        with patch('browser_store.local_now', return_value=moment(2, 12, 2)):
            self.assertFalse(self.store.state(self.owner)['tasks'][0]['waiting'])
            self.store.task_action(self.owner, 'toggle', {'id': task['id'], 'done': True})
        with patch('browser_store.local_now', return_value=moment(3, 13)):
            self.assertTrue(self.store.state(self.owner)['tasks'][0]['done'])
            self.assertFalse(self.store.state(self.owner)['tasks'][0]['expired'])

    def test_relative_followup_and_midnight(self):
        self.assertIn('几点', self.store.reminder_chat(self.owner, self.chat, '提醒我喝水'))
        with patch('browser_store.local_now', return_value=moment(2, 23, 59)):
            self.assertIn('只提醒一次', self.store.reminder_chat(self.owner, self.chat, '2分钟后'))
            self.assertEqual(self.store.state(self.owner)['tasks'][0]['start_date'], '2026-11-03')
        with patch('browser_store.local_now', return_value=moment(3, 0, 1)):
            self.assertFalse(self.store.state(self.owner)['tasks'][0]['waiting'])

    def test_relative_is_not_allowed_to_override_daily_intent(self):
        self.assertIn('几点', self.store.reminder_chat(self.owner, self.chat, '每天提醒我喝水'))
        self.assertIn('只能设置一次', self.store.reminder_chat(self.owner, self.chat, '2分钟后'))
        self.assertEqual(self.store.state(self.owner)['tasks'], [])

    def test_overdue_relative_is_marked_missed_and_archived(self):
        self.store.reminder_chat(self.owner, self.chat, '2分钟后提醒我喝水')
        with patch('browser_store.local_now', return_value=moment(3, 15)):
            task = self.store.state(self.owner)['tasks'][0]
            self.assertFalse(task['waiting'])
            self.assertTrue(task['done'])
            self.assertEqual(task['missed'], 1)
            self.assertEqual(task['fired_at'], task['due_at'])

    def test_daily_notification_only_due_after_scheduled_time(self):
        self.store.reminder_chat(self.owner, self.chat, '每天13:00提醒我打卡')
        self.assertFalse(self.store.state(self.owner)['tasks'][0]['remind_due'])
        with patch('browser_store.local_now', return_value=moment(2, 13)):
            task = self.store.state(self.owner)['tasks'][0]
            self.assertTrue(task['remind_due'])
            self.assertEqual(task['occurrence_date'], '2026-11-02')
            self.store.task_action(self.owner, 'toggle', {'id': task['id'], 'done': True})
            self.assertFalse(self.store.state(self.owner)['tasks'][0]['remind_due'])

    def test_record_phrase_builds_daily_item(self):
        reply = self.store.reminder_chat(self.owner, self.chat, '帮我记录每天晚上22:29熄灯')
        task = self.store.state(self.owner)['tasks'][0]
        self.assertEqual((task['title'], task['remind_time'], task['end_date']), ('熄灯', '22:29', None))
        self.assertTrue(task['daily'])
        self.assertIn('右侧待办', reply)
        self.assertIn('网页', reply)

    def test_capability_question_never_creates(self):
        self.assertIsNone(self.store.reminder_chat(self.owner, self.chat, '你会提醒我吗'))
        self.assertIsNone(self.store.reminder_chat(self.owner, self.chat, '你能提醒我吗？'))
        self.assertEqual(self.store.state(self.owner)['tasks'], [])
        self.assertIn('会', capability_answer('你会提醒我吗'))
        self.assertIn('网页', capability_answer('你能提醒我吗'))

    def test_fire_archives_one_shot_and_keeps_trigger_time(self):
        self.store.reminder_chat(self.owner, self.chat, '2分钟后提醒我喝水')
        task = self.store.state(self.owner)['tasks'][0]
        with patch('browser_store.local_now', return_value=moment(2, 12, 2)):
            self.store.task_action(self.owner, 'fire', {'id': task['id']})
            fired = self.store.state(self.owner)['tasks'][0]
            self.assertTrue(fired['done'])
            self.assertEqual(fired['missed'], 0)
            self.assertAlmostEqual(fired['fired_at'], task['due_at'], places=3)

    def test_fire_rolls_daily_to_next_day_without_completing(self):
        self.store.reminder_chat(self.owner, self.chat, '每天13:00提醒我打卡')
        task = self.store.state(self.owner)['tasks'][0]
        with patch('browser_store.local_now', return_value=moment(2, 13)):
            self.store.task_action(self.owner, 'fire', {'id': task['id']})
            fired = self.store.state(self.owner)['tasks'][0]
            self.assertFalse(fired['done'])
            self.assertTrue(fired['waiting'])
            self.assertFalse(fired['remind_due'])
            self.assertEqual(fired['last_fire_date'], '2026-11-02')
        with patch('browser_store.local_now', return_value=moment(3, 13)):
            next_day = self.store.state(self.owner)['tasks'][0]
            self.assertTrue(next_day['remind_due'])
            self.assertFalse(next_day['done'])

    def test_new_request_wins_over_pending_draft(self):
        draft = {'title': '做我要做的什么', 'time': None, 'days': None, 'start': None}
        reply, next_draft, task = process_reminder('5秒后提醒我喝水', draft, moment(2, 9))
        self.assertIsNone(next_draft)
        self.assertEqual(task['title'], '喝水')
        self.assertIn('喝水', reply)
        self.assertEqual(task['time'], moment(2, 9).strftime('%H:%M'))

    def test_pure_time_supplement_still_fills_the_draft(self):
        draft = {'title': '喝水', 'time': None, 'days': None, 'start': None}
        reply, next_draft, task = process_reminder('5秒后', draft, moment(2, 9))
        self.assertIsNone(next_draft)
        self.assertEqual(task['title'], '喝水')
        self.assertEqual(task['time'], (moment(2, 9) + timedelta(seconds=5)).strftime('%H:%M'))

    def test_server_archives_ten_seconds_after_due_without_frontend_fire(self):
        self.store.reminder_chat(self.owner, self.chat, '1分钟后提醒我喝水')
        task = self.store.state(self.owner)['tasks'][0]
        with patch('browser_store.local_now', return_value=moment(2, 12, 1)):
            early = self.store.state(self.owner)['tasks'][0]
            self.assertFalse(early['done'])
            self.assertTrue(early['remind_due'])
        with patch('browser_store.local_now', return_value=moment(2, 12, 2)):
            archived = self.store.state(self.owner)['tasks'][0]
            self.assertTrue(archived['done'])
            self.assertEqual(archived['missed'], 0)
            self.assertAlmostEqual(archived['fired_at'], task['due_at'], places=3)

    def test_time_parser(self):
        self.assertEqual(read_time('下午一点半'), '13:30')
        self.assertEqual(read_time('13:00'), '13:00')
        self.assertIsNone(read_time('25:00'))

if __name__ == '__main__':
    unittest.main()
