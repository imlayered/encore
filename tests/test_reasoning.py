import unittest
from pydantic import ValidationError
from backend.agent import thinking_options
from backend.app import Send,NewTask,ScheduleIn,_sched_fields

class ReasoningTest(unittest.TestCase):
    def test_legacy_boolean_defaults(self):
        self.assertEqual(thinking_options(False),{'enable_thinking':False,'reasoning_effort':'off'})
        self.assertEqual(thinking_options(True),{'enable_thinking':True,'reasoning_effort':'high'})
    def test_each_level_avoids_conflicting_template_settings(self):
        for level in ('off','low','high','xhigh'):
            options=thinking_options(True,level)
            self.assertEqual(options['enable_thinking'],level!='off')
            self.assertEqual(options['reasoning_effort'],level)
            self.assertEqual(Send(reasoning_level=level).reasoning_level,level)
        with self.assertRaises(ValidationError):Send(reasoning_level='medium')
    def test_schedules_persist_level(self):
        schedule=ScheduleIn(name='Test',prompt='Test',kind='daily',spec={'time':'09:00'},reasoning_level='xhigh')
        self.assertEqual(_sched_fields(schedule)['options']['reasoning_level'],'xhigh')

if __name__=='__main__':unittest.main()
