import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from backend import db, titles


class ChatTitlesTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(db, 'DB_PATH', Path(self.temp.name) / 'test.db')
        self.db_patch.start()
        db.init()
        db.init()  # migration must be re-runnable
        db.run('INSERT INTO users(id,username,pw_hash,created) VALUES(1,?,?,0)', 'test', 'unused')
        db.run('INSERT INTO chats(id,user_id,title,updated,messages) VALUES(?,1,?,?,?)',
               'chat', 'New conversation', 1000, [{'role': 'user', 'content': 'Help plan my garden'}])
        titles.active.clear()
        titles._retry_after.clear()

    def tearDown(self):
        self.db_patch.stop()
        self.temp.cleanup()

    def chat(self):
        return db.one('SELECT * FROM chats WHERE id=?', 'chat')

    def test_title_prefix_cleanup(self):
        for raw in ('Title: Garden Plan', 'title:&#x20;Garden Plan', '**Title:** Garden Plan', '"Title: Garden Plan"', 'Title: Title: Garden Plan'):
            self.assertEqual(titles.clean_title(raw), 'Garden Plan')
        self.assertEqual(titles.clean_title('A Book Title: Garden Plan'), 'A Book Title: Garden Plan')

    def test_existing_generated_titles_cleaned_without_changing_manual_titles(self):
        db.update('chats', 'chat', title='Title: Garden Plan')
        titles.clean_existing_titles()
        self.assertEqual(self.chat()['title'], 'Garden Plan')
        db.update('chats', 'chat', title='Title: My choice', title_manual=1)
        titles.clean_existing_titles()
        self.assertEqual(self.chat()['title'], 'Title: My choice')

    async def test_system_tasks_off_names_chats_without_a_model(self):
        db.run('INSERT INTO user_settings(user_id,data) VALUES(1,?)', {'system_tasks': False})
        db.run('INSERT INTO chats(id,user_id,title,updated,messages) VALUES(?,1,?,?,?)', 'long', 'New conversation', 1000,
               [{'role': 'user', 'content': [{'type': 'text', 'text': 'Please help me ' + 'plan my vegetable garden for spring ' * 3}]}])
        with patch.object(titles, 'generate_title', AsyncMock(return_value='Model Title')) as generate:
            await titles.tick(now=10_000)
            await titles.tick(now=99_999)        # idle retitling stays off too
        generate.assert_not_awaited()
        self.assertEqual(self.chat()['title'], 'Help plan my garden')
        self.assertTrue(db.one('SELECT title FROM chats WHERE id=?', 'long')['title'].endswith('…'))
        self.assertLessEqual(len(db.one('SELECT title FROM chats WHERE id=?', 'long')['title']), 61)

    async def test_initial_then_idle_once_per_message_version(self):
        with patch.object(titles, 'generate_title', AsyncMock(return_value='Planning a Garden')) as generate:
            titles.active.add('chat')
            await titles.tick(1001)
            generate.assert_not_awaited()
            titles.active.clear()
            await titles.tick(1001)
            self.assertEqual(self.chat()['title'], 'Planning a Garden')
            await titles.tick(1299)
            self.assertEqual(generate.await_count, 1)
            await titles.tick(1300)
            await titles.tick(1400)
            self.assertEqual(generate.await_count, 2)
            db.update('chats', 'chat', updated=1500)
            await titles.tick(1799)
            self.assertEqual(generate.await_count, 2)
            await titles.tick(1800)
            self.assertEqual(generate.await_count, 3)

    async def test_stale_generation_does_not_overwrite_new_message(self):
        async def generate(messages, user_id=None):
            db.update('chats', 'chat', updated=1001)
            return 'Stale Title'
        with patch.object(titles, 'generate_title', generate):
            await titles.update_title(self.chat(), 'initial')
        self.assertEqual(self.chat()['title'], 'New conversation')

    async def test_manual_rename_wins_during_generation(self):
        async def generate(messages, user_id=None):
            db.update('chats', 'chat', title='My title', title_manual=1)
            return 'Generated Title'
        with patch.object(titles, 'generate_title', generate):
            await titles.update_title(self.chat(), 'initial')
        self.assertEqual(self.chat()['title'], 'My title')
        with patch.object(titles, 'generate_title', AsyncMock()) as generate:
            await titles.tick(2000)
            generate.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
