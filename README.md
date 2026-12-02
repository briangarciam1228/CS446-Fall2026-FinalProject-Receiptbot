# ReceiptBot — CS446 Final Project
Brian Garcia | Fall 2026

ReceiptBot is a command-line, event-driven receipt bookkeeping and grocery restocking application. Private Amazon S3 stores receipt photos and triggers AWS Lambda. Lambda calls Amazon Textract AnalyzeExpense and saves normalized records in on-demand DynamoDB. The MonthIndex supports monthly reports; median purchase intervals provide estimated restocking reminders. RDS was replaced with DynamoDB following instructor feedback; no NAT gateway, EC2 or persistent inference endpoint is required.

## Repository layout

- `receiptbot.py`: application, deployment, OCR corrections, reports, reminders and teardown (corrected SNS missing-resource handling).
- `benchmark_receiptbot.py`: five-image benchmark, one versus four concurrent client workers, three paired runs.
- `requirements.txt`: local Python dependencies.
- `benchmark_raw.csv`, `benchmark_summary.csv`, `batch_seconds.png`, `p50.png`, `p95.png`: actual December 2, 2026 benchmark data and plots in the repository root.
- `receiptbot-report-YYYY-MM.csv`: five actual expense exports in the repository root; review for sensitive information before sharing.
- `test_receipts/`: add five non-sensitive JPEG/PNG receipt images locally. Images are intentionally ignored by Git; do not publish private receipts.

## Setup and functional demo

Install Python 3.12+, AWS CLI and dependencies. Configure AWS credentials locally (never commit credentials). In the repository directory run:

```powershell
python -m pip install -r requirements.txt
python receiptbot.py demo
aws sts get-caller-identity
python receiptbot.py budget-check
```

The demo is synthetic and costs nothing. Confirm your existing Lab 3 budget and email alerts before deploying. A budget is not a hard spending cap. The following commands create resources and may incur charges:

```powershell
python receiptbot.py deploy --budget-confirmed
python receiptbot.py status
python receiptbot.py upload "test_receipts/receipt01.jpg"
python receiptbot.py list
python receiptbot.py report --month 2026-12
python receiptbot.py reminders --include-upcoming
```

Replace the example filename/month as needed. Use `python receiptbot.py show RECEIPT_ID` to inspect OCR and `python receiptbot.py correct RECEIPT_ID --date YYYY-MM-DD` (or `--vendor`, `--total`, `--category`) after checking the original image. READY means processing completed, not that OCR is accurate. Optional SNS weekly email requires explicit opt-in and subscription confirmation.

## Experiment (already completed; do not rerun just to view results)

Hypothesis: four concurrent upload-and-wait workers reduce median batch completion time for five receipts by at least 30% versus one worker, with every receipt reaching READY across three runs per arm.

Independent variable: client worker count (1 or 4). Dependent variables: batch completion time, p50/p95 per-receipt latency, completion rate. Controlled settings: same five images, region us-east-1, Lambda 256 MB and Python 3.12, same application and one-second polling interval. The run order is 1/4, 4/1, 1/4, with a ten-second pause after each batch. Unique keys avoid duplicate-event suppression across attempts. Per-receipt timing starts just before S3 PUT and ends when a terminal status is observed via consistent DynamoDB reads; batch timing includes the worker pool. Timeout is 180 seconds per task (SDK calls may extend elapsed time). Percentiles use READY receipts; p95 uses nearest rank and equals the maximum with five observations. This measures end-to-end client latency, not isolated Lambda execution time.

To reproduce only if necessary, add exactly five valid nonempty JPEG/PNG images (at most 10 MiB each) to `test_receipts/`, confirm the budget and use a separate stack:

```powershell
python receiptbot.py --name receiptbot-bench deploy --budget-confirmed
python benchmark_receiptbot.py test_receipts --name receiptbot-bench --confirm-cost
```

This attempts 30 uploads/OCR operations. Check AWS prices and quotas first. New benchmark outputs are written to the current directory and may overwrite the submitted results. Back up the original CSVs and plots before running another experiment. Do not benchmark in the bookkeeping stack because repeated images inflate expenses.

## Actual results — December 2, 2026

| Metric (median of three run-level values) | 1 worker | 4 workers |
|---|---:|---:|
| Batch time (s) | 20.3665 | 8.4725 |
| p50 (s) | 4.0176 | 5.0199 |
| p95 (s) | 4.7588 | 6.4009 |
| READY attempts (total) | 15/15 | 15/15 |

The hypothesis was supported: median batch time fell by 58.40% (2.40x speedup), with all 30 attempts READY. Individual p50 and p95 increased; overlapping work improves batch completion without improving individual latency. Three paired runs and five images limit generalization; cold starts, network conditions, service contention and polling may affect results. The functional test produced five monthly reports totaling $595.84 and two initial OCR review flags. The restocking test predicted a 2,262-day potato interval from sparse historical dates; this is not a useful inventory forecast. The application estimates purchase patterns, not stock counts.

## Cleanup and cost control

Save evidence before deletion. The optional SNS topic may not exist; the corrected Python file recognizes the AWS `ResourceNotFound` error in both reminder handlers while retaining ownership checks. Both the original and benchmark stack teardowns were verified on December 2, 2026. Their S3 buckets, DynamoDB tables, Lambda functions and IAM roles were absent; weekly reminder rules were inactive. The existing $5 Lab 3 budget and three visible alerts remained intact. No redeployment is needed to view the results.

```powershell
python receiptbot.py --name receiptbot-bench teardown --yes-delete-everything
python receiptbot.py teardown --yes-delete-everything
python receiptbot.py --name receiptbot-bench status
python receiptbot.py status
python receiptbot.py budget-check
```

The commands above are for a future demo, not a request to recreate resources. If the original stack is still present after a future demo, use `python receiptbot.py teardown --yes-delete-everything`. Teardown permanently deletes project data. Verify both stacks and inspect CloudWatch, SNS and EventBridge for leftovers. Existing AWS Budgets remain untouched. Actual billing may lag; review AWS Billing. At an illustrative $0.01 per OCR page, 35 demonstration and benchmark attempts would cost $0.35 for OCR alone, excluding retries and other charges.

## Submission and privacy

Public project repository: [https://github.com/briangarciam1228/CS446-Fall2026-FinalProject-Receiptbot](https://github.com/briangarciam1228/CS446-Fall2026-FinalProject-Receiptbot). Review the expense exports and image filenames before making them public; keep any sensitive records private. The monthly CSV S3 account identifiers were redacted in this archive; original local exports are unchanged. Do not commit AWS credentials, private receipts or the obsolete backup script. The final project report includes the public repository link and verified teardown results. Actual AWS charges have not been verified. Git ignore rules do not remove already committed files or prevent manual web uploads.
