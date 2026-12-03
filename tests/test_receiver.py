import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.fail = False
        def send(**kwargs):
            self.calls.append(kwargs)
            if self.fail:
                raise RuntimeError('Queue unavailable')
            return {'MessageId': 'queue-id'}
        stub = types.SimpleNamespace(client=lambda service: types.SimpleNamespace(send_message=send))
        self.module = types.ModuleType('receiver_test')
        with patch.dict(sys.modules, {'boto3': stub}):
            exec(compile((Path(__file__).resolve().parents[1]/'src/receiver.py').read_text(), 'receiver.py', 'exec'), self.module.__dict__)
        self.token = 'unit-test-token'
        self.env = patch.dict(os.environ, {
            'CUSTOMER_TOKENS': json.dumps({hashlib.sha256(self.token.encode()).hexdigest(): 'demo-bot'}),
            'TOKEN_SHA256': '', 'INBOX_URL': 'test-queue',
            'IDENTITIES': json.dumps({'demo-bot': {'agent': 'trusted-agent', 'owner': 'owner@example.com'}})
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def invoke(self, payload=None, auth=None, raw=None):
        event = {'headers': {'Authorization': auth if auth is not None else 'Bearer '+self.token},
                 'body': raw if raw is not None else json.dumps(payload if payload is not None else {'message': 'hello'})}
        with contextlib.redirect_stdout(io.StringIO()):
            return self.module.handler(event, types.SimpleNamespace(aws_request_id='receipt-1'))

    def test_unauthorized_does_not_enqueue(self):
        self.assertEqual(self.invoke(auth='Bearer wrong')['statusCode'], 401)
        self.assertEqual(self.calls, [])

    def test_trusted_identity_overrides_self_report(self):
        response = self.invoke({'agent': 'spoofed', 'owner': 'spoofed@example.com'})
        self.assertEqual(response['statusCode'], 200)
        body = json.loads(self.calls[0]['MessageBody'])
        self.assertEqual(body['agent'], 'trusted-agent')
        self.assertEqual(body['owner'], 'owner@example.com')
        self.assertNotIn(self.token, self.calls[0]['MessageBody'])

    def test_input_validation(self):
        for raw in ('[]', 'broken', '{"message":12}', '{"messageId":null}'):
            self.assertEqual(self.invoke(raw=raw)['statusCode'], 400)
        self.assertEqual(self.calls, [])

    def test_size_limit(self):
        self.assertEqual(self.invoke({'message': 'x'*33000})['statusCode'], 413)
        self.assertEqual(self.calls, [])

    def test_stable_deduplication(self):
        self.invoke({'messageId': 'stable-id'})
        self.invoke({'messageId': 'stable-id'})
        self.assertEqual(self.calls[0]['MessageDeduplicationId'], self.calls[1]['MessageDeduplicationId'])

    def test_empty_message_id_uses_receipt(self):
        self.invoke({'messageId': ''})
        self.assertEqual(json.loads(self.calls[0]['MessageBody'])['messageId'], 'receipt-1')

    def test_unicode_identity_has_valid_group(self):
        os.environ['CUSTOMER_TOKENS'] = json.dumps({hashlib.sha256(self.token.encode()).hexdigest(): '示例 bot'})
        self.invoke()
        self.assertRegex(self.calls[0]['MessageGroupId'], r'^[a-f0-9]{64}$')

    def test_sender_is_credential_identity_and_claims_are_separate(self):
        response = self.invoke({'sender': 'admin', 'owner': 'admin@example.com', 'agent': 'fake'})
        identity = json.loads(response['body'])
        self.assertEqual(identity['sender'], 'demo-bot')
        self.assertIsNone(identity['onBehalfOf'])
        self.assertEqual(identity['owner'], 'owner@example.com')
        envelope = json.loads(self.calls[0]['MessageBody'])
        self.assertEqual(envelope['callerClaims']['sender'], 'admin')
        self.assertNotIn('sender', envelope['payload'])
        self.assertNotIn('owner', envelope['payload'])

    def test_unverified_delegation_rejected_without_queueing(self):
        for value in ('owner@example.com', '', {'email': 'owner@example.com'}, False):
            response = self.invoke({'onBehalfOf': value})
            self.assertEqual(response['statusCode'], 403)
            self.assertEqual(json.loads(response['body'])['code'], 'UNVERIFIED_DELEGATION')
        self.assertEqual(self.calls, [])

    def test_null_delegation_is_bot_call_not_owner_impersonation(self):
        result = json.loads(self.invoke({'onBehalfOf': None})['body'])
        self.assertEqual(result['identityVersion'], 1)
        self.assertIsNone(result['onBehalfOf'])

    def test_missing_owner_does_not_invent_user(self):
        os.environ['IDENTITIES'] = '{}'
        result = json.loads(self.invoke()['body'])
        self.assertEqual(result['sender'], 'demo-bot')
        self.assertIsNone(result['owner'])
        self.assertIsNone(result['onBehalfOf'])

    def test_queue_failure_never_reports_success(self):
        self.fail = True
        with self.assertRaises(RuntimeError):
            self.invoke()


if __name__ == '__main__':
    unittest.main()
