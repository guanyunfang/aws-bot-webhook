"""Create a fresh deployment. Uses AWS CLI credentials; does not modify existing stacks."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import time
import zipfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, default=ROOT/'config.local.json')
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    name = config['name']
    if not re.fullmatch(r'[a-z][a-z0-9-]{2,39}', name):
        raise ValueError('name must be 3-40 lowercase letters, digits or hyphens')
    identities = config['identities']
    if not identities or len(identities) > 10:
        raise ValueError('Configure between 1 and 10 identities')
    if not set(config.get('ai_sources', [])).issubset(identities):
        raise ValueError('Every AI source must have an identity')
    model = config['model_id']
    if not re.fullmatch(r'[A-Za-z0-9.:-]+', model) or model.startswith(('us.', 'eu.', 'global.', 'arn:')):
        raise ValueError('This starter expects an in-region foundation model ID, not an inference profile')
    region = config['region']
    directory = ROOT/'.deploy'
    if directory.exists():
        raise RuntimeError('.deploy already exists. Inspect its state before deploying again.')
    directory.mkdir(mode=0o700)
    state = {'name': name, 'region': region, 'aiRoute': 'local'}
    tags = {'auto-delete': 'no', 'Application': 'bot-callback'}
    tag_list = [{'Key': k, 'Value': v} for k, v in tags.items()]

    def save():
        temp = directory/'resources.tmp'
        temp.write_text(json.dumps(state, indent=2))
        os.replace(temp, directory/'resources.json')

    def aws(*parts):
        cmd = ['aws', *parts, '--region', region, '--output', 'json']
        if config.get('profile'):
            cmd += ['--profile', config['profile']]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError(result.stderr)
        return json.loads(result.stdout) if result.stdout.strip() else {}

    def ready(function):
        for _ in range(60):
            c = aws('lambda', 'get-function-configuration', '--function-name', function)
            if c.get('State') == 'Active' and c.get('LastUpdateStatus', 'Successful') == 'Successful':
                return c
            if c.get('State') == 'Failed' or c.get('LastUpdateStatus') == 'Failed':
                raise RuntimeError(f'{function} failed to stabilize')
            time.sleep(2)
        raise RuntimeError(f'{function} still pending; inspect AWS before retrying')

    identity = aws('sts', 'get-caller-identity')
    account = identity['Account']
    partition = identity['Arn'].split(':')[1]
    ses_identity = config.get('ses_identity', config['mail_from'])
    sender = aws('sesv2', 'get-email-identity', '--email-identity', ses_identity)
    if not sender.get('VerifiedForSendingStatus'):
        raise RuntimeError('Verify the SES sender identity before deploying')
    tokens = {label: secrets.token_urlsafe(32) for label in identities}
    fd = os.open(directory/'tokens.json', os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(tokens, f)
    state['account'] = account
    save()

    for label in ('inbox', 'local', 'cloud'):
        attributes = {'FifoQueue': 'true', 'SqsManagedSseEnabled': 'true',
                      'MessageRetentionPeriod': '1209600', 'ReceiveMessageWaitTimeSeconds': '20'}
        dlq_name = name+'-'+label+'-dlq.fifo'
        dlq = aws('sqs', 'create-queue', '--queue-name', dlq_name,
                  '--attributes', json.dumps(attributes), '--tags', json.dumps(tags))['QueueUrl']
        dlq_arn = aws('sqs', 'get-queue-attributes', '--queue-url', dlq,
                      '--attribute-names', 'QueueArn')['Attributes']['QueueArn']
        attributes.update(VisibilityTimeout='900', RedrivePolicy=json.dumps(
            {'deadLetterTargetArn': dlq_arn, 'maxReceiveCount': '5'}))
        queue = aws('sqs', 'create-queue', '--queue-name', name+'-'+label+'.fifo',
                    '--attributes', json.dumps(attributes), '--tags', json.dumps(tags))['QueueUrl']
        arn = aws('sqs', 'get-queue-attributes', '--queue-url', queue,
                  '--attribute-names', 'QueueArn')['Attributes']['QueueArn']
        state[label] = {'url': queue, 'arn': arn, 'dlqUrl': dlq, 'dlqArn': dlq_arn}
        save()
        aws('cloudwatch', 'put-metric-alarm', '--alarm-name', name+'-'+label+'-deadletters',
            '--namespace', 'AWS/SQS', '--metric-name', 'ApproximateNumberOfMessagesVisible',
            '--dimensions', json.dumps([{'Name': 'QueueName', 'Value': dlq_name}]),
            '--statistic', 'Maximum', '--period', '60', '--evaluation-periods', '1',
            '--threshold', '0', '--comparison-operator', 'GreaterThanThreshold',
            '--treat-missing-data', 'notBreaching', '--tags', json.dumps(tag_list))

    table = name+'-state'
    aws('dynamodb', 'create-table', '--table-name', table,
        '--attribute-definitions', 'AttributeName=pk,AttributeType=S',
        '--key-schema', 'AttributeName=pk,KeyType=HASH', '--billing-mode', 'PAY_PER_REQUEST',
        '--deletion-protection-enabled', '--tags', json.dumps(tag_list))
    state['table'] = table
    save()
    aws('dynamodb', 'wait', 'table-exists', '--table-name', table)
    aws('dynamodb', 'update-time-to-live', '--table-name', table,
        '--time-to-live-specification', 'Enabled=true,AttributeName=expiresAt')

    aws('dynamodb', 'update-continuous-backups', '--table-name', table,
        '--point-in-time-recovery-specification', 'PointInTimeRecoveryEnabled=true')

    def create_function(source, env, permissions, timeout):
        function = name+'-'+source
        log = '/aws/lambda/'+function
        aws('logs', 'create-log-group', '--log-group-name', log, '--tags', json.dumps(tags))
        aws('logs', 'put-retention-policy', '--log-group-name', log, '--retention-in-days', '7')
        trust = {'Version': '2012-10-17', 'Statement': [{'Effect': 'Allow',
            'Principal': {'Service': 'lambda.amazonaws.com'}, 'Action': 'sts:AssumeRole'}]}
        role = aws('iam', 'create-role', '--role-name', function,
                   '--assume-role-policy-document', json.dumps(trust), '--tags', json.dumps(tag_list))['Role']['Arn']
        state[source+'Function'] = function
        state[source+'Role'] = role
        save()
        permissions.append({'Effect': 'Allow', 'Action': ['logs:CreateLogStream', 'logs:PutLogEvents'],
            'Resource': f'arn:{partition}:logs:{region}:{account}:log-group:{log}:*'})
        aws('iam', 'put-role-policy', '--role-name', function, '--policy-name', 'ApplicationAccess',
            '--policy-document', json.dumps({'Version': '2012-10-17', 'Statement': permissions}))
        archive = directory/(source+'.zip')
        with zipfile.ZipFile(archive, 'w') as z:
            z.write(ROOT/'src'/(source+'.py'), source+'.py')
        for attempt in range(12):
            try:
                result = aws('lambda', 'create-function', '--function-name', function,
                    '--runtime', 'python3.13', '--role', role, '--handler', source+'.handler',
                    '--timeout', str(timeout), '--memory-size', '256', '--zip-file', 'fileb://'+str(archive),
                    '--environment', json.dumps({'Variables': env}), '--tags', json.dumps(tags))
                break
            except RuntimeError as exc:
                if 'cannot be assumed' not in str(exc) or attempt == 11:
                    raise
                time.sleep(5)
        ready(function)
        return result['FunctionArn']

    def receive(label):
        return {'Effect': 'Allow', 'Action': ['sqs:ReceiveMessage', 'sqs:DeleteMessage', 'sqs:GetQueueAttributes'],
                'Resource': state[label]['arn']}

    ddb = {'Effect': 'Allow', 'Action': ['dynamodb:GetItem', 'dynamodb:PutItem', 'dynamodb:UpdateItem'],
           'Resource': f'arn:{partition}:dynamodb:{region}:{account}:table/{table}'}
    create_function('worker', {'STATE_TABLE': table, 'MAIL_FROM': config['mail_from'],
        'MAIL_TO': config['mail_to'], 'AI_ROUTE': 'local', 'AI_SOURCES': json.dumps(config.get('ai_sources', [])),
        'LOCAL_QUEUE_URL': state['local']['url'], 'CLOUD_QUEUE_URL': state['cloud']['url']},
        [receive('inbox'), ddb, {'Effect': 'Allow', 'Action': 'sqs:SendMessage',
         'Resource': [state['local']['arn'], state['cloud']['arn']]},
         {'Effect': 'Allow', 'Action': 'ses:SendEmail',
          'Resource': f'arn:{partition}:ses:{region}:{account}:identity/{ses_identity}',
          'Condition': {'StringEquals': {'ses:FromAddress': config['mail_from']},
                        'ForAllValues:StringEquals': {'ses:Recipients': [config['mail_to']]},
                        'Null': {'ses:Recipients': 'false'}}}], 120)
    create_function('cloud_ai', {'STATE_TABLE': table, 'MODEL_ID': model},
        [receive('cloud'), ddb, {'Effect': 'Allow', 'Action': 'bedrock:InvokeModel',
        'Resource': f'arn:{partition}:bedrock:{region}::foundation-model/{model}'}], 120)
    for label, source, enabled in [('inbox', 'worker', True), ('cloud', 'cloud_ai', False)]:
        mapping = aws('lambda', 'create-event-source-mapping', '--function-name', state[source+'Function'],
            '--event-source-arn', state[label]['arn'], '--batch-size', '1',
            '--function-response-types', 'ReportBatchItemFailures', '--enabled' if enabled else '--no-enabled')
        state[label+'Mapping'] = mapping['UUID']
        save()
    hashes = {hashlib.sha256(token.encode()).hexdigest(): label for label, token in tokens.items()}
    receiver_arn = create_function('receiver', {'CUSTOMER_TOKENS': json.dumps(hashes),
        'IDENTITIES': json.dumps(identities), 'INBOX_URL': state['inbox']['url']},
        [{'Effect': 'Allow', 'Action': 'sqs:SendMessage', 'Resource': state['inbox']['arn']}], 10)
    api = aws('apigatewayv2', 'create-api', '--name', name, '--protocol-type', 'HTTP', '--tags', json.dumps(tags))
    state['apiId'] = api['ApiId']
    state['callbackUrl'] = api['ApiEndpoint']+'/callback'
    save()
    integration = aws('apigatewayv2', 'create-integration', '--api-id', api['ApiId'],
        '--integration-type', 'AWS_PROXY', '--integration-uri', receiver_arn, '--payload-format-version', '2.0')
    aws('apigatewayv2', 'create-route', '--api-id', api['ApiId'], '--route-key', 'POST /callback',
        '--target', 'integrations/'+integration['IntegrationId'])
    aws('lambda', 'add-permission', '--function-name', state['receiverFunction'],
        '--statement-id', 'CallbackApi', '--action', 'lambda:InvokeFunction',
        '--principal', 'apigateway.amazonaws.com', '--source-account', account,
        '--source-arn', f"arn:{partition}:execute-api:{region}:{account}:{api['ApiId']}/*/POST/callback")
    aws('apigatewayv2', 'create-stage', '--api-id', api['ApiId'], '--stage-name', '$default', '--auto-deploy',
        '--default-route-settings', json.dumps({'ThrottlingRateLimit': 2, 'ThrottlingBurstLimit': 5}))
    print('Created deployment. URL and resource IDs: .deploy/resources.json')
    print('Private tokens: .deploy/tokens.json (do not commit or share publicly)')


if __name__ == '__main__':
    main()
