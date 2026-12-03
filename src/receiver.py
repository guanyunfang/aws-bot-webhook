import base64
import hashlib
import hmac
import json
import os
from datetime import datetime, timezone
import boto3

sqs = boto3.client('sqs')

def handler(event, context):
    def respond(code, body):
        return {'statusCode': code, 'headers': {'content-type': 'application/json'}, 'body': json.dumps(body)}
    headers = {k.lower(): v for k, v in (event.get('headers') or {}).items()}
    auth = headers.get('authorization', '')
    token = auth[7:] if auth.startswith('Bearer ') else ''
    digest = hashlib.sha256(token.encode()).hexdigest()
    customer = None
    for expected, label in json.loads(os.environ.get('CUSTOMER_TOKENS', '{}')).items():
        if token and hmac.compare_digest(digest, expected): customer = label
    if customer is None and token and hmac.compare_digest(digest, os.environ.get('TOKEN_SHA256', '')):
        customer = 'existing-customer'
    if customer is None: return respond(401, {'error': 'Unauthorized'})
    try:
        raw = event.get('body') or ''
        if event.get('isBase64Encoded'): raw = base64.b64decode(raw, validate=True).decode('utf-8')
        if len(raw.encode()) > 32768: return respond(413, {'error': 'Maximum payload size is 32 KiB'})
        payload = json.loads(raw)
        if not isinstance(payload, dict): raise ValueError()
        for field in ('messageId', 'message', 'type', 'to'):
            if field in payload and not isinstance(payload[field], str): raise ValueError()
        if len(payload.get('messageId', '')) > 200: raise ValueError()
    except (ValueError, UnicodeError): return respond(400, {'error': 'Invalid JSON object or fields'})
    identity = json.loads(os.environ['IDENTITIES']).get(customer, {'agent': customer, 'owner': None})
    # User delegation requires separate verified credentials; a bot key proves only bot identity.
    if payload.get('onBehalfOf') is not None:
        return respond(403, {'error': 'User delegation is not configured', 'code': 'UNVERIFIED_DELEGATION'})
    # Keep caller claims separate from the trusted identity envelope.
    claims = {field: payload.pop(field) for field in ('sender', 'agent', 'owner', 'onBehalfOf') if field in payload}
    trusted = {'identityVersion': 1, 'sender': customer,
               'onBehalfOf': None, 'owner': identity.get('owner')}
    receipt = context.aws_request_id
    message_id = payload.get('messageId') or receipt
    key = hashlib.sha256((customer + ':' + message_id).encode()).hexdigest()
    envelope = {'event': 'callback_received', 'receiptId': receipt, 'messageId': message_id,
                'dedupKey': key, 'receivedAt': datetime.now(timezone.utc).isoformat(),
                'customer': customer, 'agent': identity['agent'], 'owner': identity.get('owner'),
                'payload': payload, 'callerClaims': claims, **trusted}
    # A success response is only issued after SQS has accepted the message.
    result = sqs.send_message(QueueUrl=os.environ['INBOX_URL'], MessageBody=json.dumps(envelope, ensure_ascii=False),
                             MessageGroupId=(customer if 1 <= len(customer) <= 128 and all(33 <= ord(c) <= 126 for c in customer) else hashlib.sha256(customer.encode()).hexdigest()), MessageDeduplicationId=key)
    print(json.dumps(envelope, ensure_ascii=False), flush=True)
    return respond(200, {'success': True, 'receiptId': receipt, 'messageId': message_id,
                         'queueMessageId': result['MessageId'], 'agent': identity['agent'], **trusted})
