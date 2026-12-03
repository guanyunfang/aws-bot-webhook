import ast
from pathlib import Path
import unittest


class EmailIdentityTests(unittest.TestCase):
    def setUp(self):
        source = (Path(__file__).resolve().parents[1]/'src/worker.py').read_text()
        function = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == 'identity_summary')
        namespace = {}
        exec(compile(ast.Module(body=[function], type_ignores=[]), 'worker.py', 'exec'), namespace)
        self.format = namespace['identity_summary']

    def test_legacy_envelope_uses_server_customer(self):
        text = self.format({'customer': 'demo', 'agent': 'Demo', 'owner': None,
                            'payload': {'sender': 'admin', 'owner': 'fake@example.com'}})
        self.assertIn('demo', text)
        self.assertIn('未绑定', text)
        self.assertNotIn('admin', text)
        self.assertNotIn('fake@example.com', text)

    def test_owner_is_not_delegated_user(self):
        text = self.format({'sender': 'bot-id', 'customer': 'legacy', 'agent': 'Demo',
                            'owner': 'owner@example.com', 'onBehalfOf': None})
        self.assertIn('bot-id', text)
        self.assertIn('owner@example.com', text)
        self.assertIn('无已验证用户委托', text)
