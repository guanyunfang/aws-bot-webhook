"""Read local AI tasks; acknowledge only after the local agent completes a reply."""
import argparse
import json
import os
from pathlib import Path
import subprocess

def aws(*args):
    p=subprocess.run(['aws',*args,'--output','json'],capture_output=True,text=True)
    if p.returncode: raise RuntimeError(p.stderr)
    return json.loads(p.stdout) if p.stdout.strip() else {}

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['receive','ack','release','extend'])
    parser.add_argument('--lease-file',type=Path,required=True)
    args=parser.parse_args()
    resources=json.loads((Path(__file__).resolve().parents[1]/'.deploy/resources.json').read_text())
    queue=resources['local']['url']
    if args.action=='receive':
        # Keep leases durable. Never overwrite an unacknowledged task.
        if args.lease_file.exists(): raise RuntimeError('Lease file exists; finish or release the task first')
        data=aws('sqs','receive-message','--queue-url',queue,'--max-number-of-messages','1','--wait-time-seconds','20','--visibility-timeout','900')
        messages=data.get('Messages',[])
        if not messages: print('No pending local tasks'); return
        fd=os.open(args.lease_file,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as f: json.dump(messages[0],f)
        print(json.dumps(json.loads(messages[0]['Body']),ensure_ascii=False,indent=2))
    else:
        message=json.loads(args.lease_file.read_text())
        if args.action=='ack':
            aws('sqs','delete-message','--queue-url',queue,'--receipt-handle',message['ReceiptHandle'])
            args.lease_file.unlink();print('Task acknowledged')
        else:
            aws('sqs','change-message-visibility','--queue-url',queue,'--receipt-handle',message['ReceiptHandle'],'--visibility-timeout','900' if args.action=='extend' else '0')
            if args.action=='release':args.lease_file.unlink()
            print('Visibility updated')

if __name__=='__main__':
    main()
