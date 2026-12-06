import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from backend import app as mod
from backend.auth import current_user

class AboutTest(unittest.TestCase):
    def tearDown(self):mod.app.dependency_overrides.clear()
    def test_requires_login(self):
        self.assertEqual(TestClient(mod.app).get('/api/about').status_code,401)
    def test_unloaded_model_is_not_contacted_or_loaded(self):
        mod.app.dependency_overrides[current_user]=lambda:{'id':1}
        with patch.object(mod.model_manager,'snapshot',return_value={'state':'unloaded','desired_loaded':False,'temporary':False}),patch.object(mod.sysstats,'snapshot',return_value={'ram_total':32,'gpu':None}),patch.object(mod.httpx,'AsyncClient') as client:
            response=TestClient(mod.app).get('/api/about')
            self.assertEqual(response.status_code,200)
            client.assert_not_called()
            data=response.json();self.assertEqual(data['model']['state'],'unloaded')
            self.assertEqual(data['system']['ram_total'],32)
            self.assertIn('python',data['server'])
            self.assertNotIn('model_path',response.text)

if __name__=='__main__':unittest.main()
