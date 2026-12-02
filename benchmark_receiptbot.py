"""Run ONLY after deploying ReceiptBot and confirming the AWS budget. 30 OCR calls.
Uses existing S3 event pipeline; no infrastructure changes. Test data remains until teardown.
"""
import argparse, csv, hashlib, math, time, uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import receiptbot as rb


def summarize(rows):
    import statistics
    out=[]
    for run in range(1,4):
        for arm in (1,4):
            group=[r for r in rows if r['run']==run and r['workers']==arm]
            vals=sorted(r['seconds'] for r in group if r['status']=='READY')
            out.append(dict(run=run,workers=arm,attempts=len(group),ready=len(vals),
                p50=statistics.median(vals) if vals else '',
                p95=vals[math.ceil(.95*len(vals))-1] if vals else '',
                batch_seconds=group[0]['batch_seconds'] if group else ''))
    return out


def write_csv(path, rows):
    with open(path,'w',newline='',encoding='utf-8') as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)


def plots(summary):
    import matplotlib.pyplot as plt
    for metric,label in [('batch_seconds','Batch completion time (s)'),('p50','Median receipt latency (s)'),('p95','95th percentile receipt latency (s)')]:
        fig,ax=plt.subplots(figsize=(6,3.6))
        for arm in (1,4):
            group=[r for r in summary if r['workers']==arm and r[metric]!='']
            ax.plot([r['run'] for r in group],[r[metric] for r in group],marker='o',label=f'{arm} worker(s)')
        ax.set(xticks=[1,2,3],xlabel='Paired run',ylabel=label); ax.legend(); fig.tight_layout(); fig.savefig(f'{metric}.png',dpi=160); plt.close(fig)


def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('folder',type=Path); p.add_argument('--confirm-cost',action='store_true'); p.add_argument('--region',default=rb.DEFAULT_REGION); p.add_argument('--name',default=rb.DEFAULT_NAME); a=p.parse_args()
    if not a.confirm_cost: p.error('Check Lab 3 budget; then pass --confirm-cost')
    files=sorted(x for x in a.folder.iterdir() if x.suffix.lower() in rb.ALLOWED_EXTENSIONS and x.is_file())
    if len(files)!=5 or any(not 0<x.stat().st_size<=rb.MAX_IMAGE_BYTES for x in files): p.error('Supply exactly 5 valid single-page JPEG/PNG files <=10 MiB')
    rb.require_aws(); session=rb.boto3.Session(region_name=a.region); n=rb.names(session,a.name); rb.check_stack_ownership(session,n)
    s3=session.client('s3'); ddb=session.client('dynamodb'); rows=[]; experiment=uuid.uuid4().hex
    print('Experiment:',experiment, 'region:',a.region)
    def one(path,run,arm):
        key=f'receipts/benchmark-{experiment}/{run}-{arm}-{uuid.uuid4().hex}{path.suffix.lower()}'
        data=path.read_bytes(); start=time.perf_counter(); status='TIMEOUT'; error=''
        try:
            s3.put_object(Bucket=n['bucket'],Key=key,Body=data,ServerSideEncryption='AES256',ContentType='image/png' if path.suffix.lower()=='.png' else 'image/jpeg')
            while time.perf_counter()-start<180:
                item=ddb.get_item(TableName=n['table'],Key={'receipt_id':{'S':key}},ConsistentRead=True).get('Item',{})
                status=item.get('status',{}).get('S','TIMEOUT')
                if status in ('READY','ERROR'): break
                time.sleep(1)
            else: status='TIMEOUT'
        except Exception as e: status='CLIENT_ERROR'; error=type(e).__name__
        return dict(run=run,workers=arm,file=path.name,sha256=hashlib.sha256(data).hexdigest(),receipt_id=key,status=status,error=error,seconds=round(time.perf_counter()-start,4))
    for run in range(1,4):
        for arm in ((1,4) if run%2 else (4,1)):
            start=time.perf_counter()
            with ThreadPoolExecutor(max_workers=arm) as pool: group=list(pool.map(lambda f:one(f,run,arm),files))
            elapsed=round(time.perf_counter()-start,4)
            for r in group:r['batch_seconds']=elapsed
            rows.extend(group); write_csv('benchmark_raw.csv',rows); print(run,arm,elapsed,[r['status'] for r in group],flush=True)
            time.sleep(10)
    summary=summarize(rows); write_csv('benchmark_summary.csv',summary); plots(summary)
    print('Saved CSVs and three plots. Benchmark receipts are duplicates; exclude from business reports by using separate demo stack.')

if __name__=='__main__': main()

