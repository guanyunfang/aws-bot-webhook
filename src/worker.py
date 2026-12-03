import hashlib
import json
import os
import time
import boto3
from boto3.dynamodb.conditions import Attr

sqs = boto3.client('sqs')
ses = boto3.client('sesv2')
table = boto3.resource('dynamodb').Table(os.environ['STATE_TABLE'])

def identity_summary(envelope):
    # Compatibility with messages queued before identityVersion=1.
    sender = envelope.get('sender') or envelope['customer']
    owner = envelope.get('owner') or '未绑定'
    delegated = envelope.get('onBehalfOf') or '无已验证用户委托（Bot 自主调用）'
    return ('Sender（认证 Bot）: '+sender+'\nAgent（显示名称）: '+envelope['agent']+
            '\nOwner（负责人，仅用于联系）: '+owner+
            '\nOnBehalfOf（已验证委托用户）: '+delegated)


def process(record):
    env = json.loads(record['body']); key = env['dedupKey']; payload = env['payload']
    old = table.get_item(Key={'pk': key}, ConsistentRead=True).get('Item', {})
    if old.get('status') == 'DONE': return
    now = int(time.time()); owner = record['messageId']
    try:
        table.update_item(Key={'pk': key}, UpdateExpression='SET leaseUntil=:lease, leaseOwner=:owner, expiresAt=:ttl',
                          ExpressionAttributeValues={':lease': now+150, ':owner': owner, ':ttl': now+2592000},
                          ConditionExpression=Attr('leaseUntil').not_exists() | Attr('leaseUntil').lt(now))
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        raise RuntimeError('Message already being processed')
    # Replies and self-tests are notifications, never fresh AI requests.
    eligible = (env['customer'] in json.loads(os.environ.get('AI_SOURCES', '[]')) and payload.get('type')!='reply'
                and not payload.get('autoReply') and payload.get('source')!='receiver-self-test')
    if eligible and not old.get('routed'):
        # Routing is an operator setting, not a caller-controlled field.
        mode = os.environ.get('AI_ROUTE', 'local')
        target = os.environ['LOCAL_QUEUE_URL'] if mode=='local' else os.environ['CLOUD_QUEUE_URL']
        sqs.send_message(QueueUrl=target, MessageBody=json.dumps(env,ensure_ascii=False),
                         MessageGroupId=hashlib.sha256(env['customer'].encode()).hexdigest(), MessageDeduplicationId=key)
        table.update_item(Key={'pk':key},UpdateExpression='SET routed=:v',ExpressionAttributeValues={':v':mode})

    # Do not follow caller-supplied recipient addresses. Only configured recipients receive mail.
    if not old.get('sesMessageId'):
        body = (identity_summary(env)+
                '\nMessage ID: '+env['messageId']+'\nReceipt ID: '+env['receiptId']+
                '\n接收时间 UTC: '+env['receivedAt']+'\n\n'+json.dumps(payload, ensure_ascii=False, indent=2))
        args = {'FromEmailAddress': os.environ['MAIL_FROM'], 'Destination': {'ToAddresses': [os.environ['MAIL_TO']]},
                'Content': {'Simple': {'Subject': {'Data': '[Bot 回调] '+env['agent'], 'Charset': 'UTF-8'},
                                      'Body': {'Text': {'Data': body, 'Charset': 'UTF-8'}}}}}
        if env.get('owner'): args['ReplyToAddresses'] = [env['owner']]
        result = ses.send_email(**args)
        table.update_item(Key={'pk': key}, UpdateExpression='SET sesMessageId=:v', ExpressionAttributeValues={':v':result['MessageId']})
        print(json.dumps({'event':'email_accepted','dedupKey':key,'sesMessageId':result['MessageId']}))
    table.update_item(Key={'pk': key}, UpdateExpression='SET #s=:done REMOVE leaseUntil, leaseOwner',
                      ExpressionAttributeNames={'#s':'status'}, ExpressionAttributeValues={':done':'DONE'})

def handler(event, context):
    failures=[]
    for index,record in enumerate(event['Records']):
        try: process(record)
        except Exception as exc:
            print(json.dumps({'event':'processing_failed','messageId':record['messageId'],'errorType':type(exc).__name__}))
            failures=[{'itemIdentifier':r['messageId']} for r in event['Records'][index:]]
            break
    return {'batchItemFailures':failures}
