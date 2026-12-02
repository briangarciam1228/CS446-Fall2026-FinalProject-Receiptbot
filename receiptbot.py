#!/usr/bin/env python3
"""ReceiptBot -- CS446 low-cost AWS receipt bookkeeping and restocking project.

PROJECT REQUIREMENTS
--------------------
* Upload photographed receipts (JPEG/PNG) to private Amazon S3.
* Automatically process uploaded photos using S3 events -> AWS Lambda.
* Use Amazon Textract AnalyzeExpense to extract vendor, date, total and items.
* Categorize spending and store purchase records in on-demand DynamoDB.
* Generate a monthly expense report as CSV with category summaries.
* Predict when repeatedly purchased grocery items may need restocking.
* Optionally email weekly reminders using EventBridge + Amazon SNS.
* Use no RDS, EC2, NAT gateway, SageMaker endpoint or customer-managed VPC.
* Provide explicit, guarded teardown to avoid ongoing resource charges.

IMPORTANT LIMITATIONS
---------------------
* Restocking is an estimate based on purchase intervals, NOT live inventory.
* Classification is keyword-based and OCR may be wrong. Review flagged records.
* A weekly email reminder requires an explicit opt-in and email confirmation.
* AWS services are NOT free by default; verify your existing Lab 3 budget alert.
* The supplied program creates NO AWS resources unless you run "deploy".
* This demo is single-account, single-organization, and CLI-only (no web UI).
* Use test receipts with no patient/client identifiers or other sensitive data.

QUICK START (PowerShell, macOS terminal, or AWS CloudShell)
-----------------------------------------------------------
1. Install Python 3.12+ and run:           python -m pip install boto3
2. Configure AWS CLI credentials:         aws configure
3. Test without AWS, charges or images:  python receiptbot.py demo
4. Confirm your Lab 3 budget alert:      python receiptbot.py budget-check
5. Deploy (AWS charges may occur):       python receiptbot.py deploy --budget-confirmed
6. Upload your own receipt photo:        python receiptbot.py upload "grocery.jpg"
7. Check the processing result:          python receiptbot.py list
8. Create monthly CSV report:            python receiptbot.py report --month 2026-11
9. Show estimated restocking needs:      python receiptbot.py reminders
10. Optional weekly email reminders:      python receiptbot.py enable-reminders --email me@example.com
11. Correct OCR if necessary:            python receiptbot.py correct RECEIPT_ID --total 23.45
12. After your demo, delete everything:  python receiptbot.py teardown --yes-delete-everything

OPTIONS
-------
Use --region us-east-1 and --name receiptbot-garcia (these are defaults).
Put global options BEFORE the command, for example:
    python receiptbot.py --region us-east-1 list

Local use requires boto3 + AWS credentials; AWS Lambda includes boto3 itself.
The Lambda deployment ZIP contains THIS SAME file, with no third-party packages.
Every major step and non-obvious operation is explained in inline comments.
"""

# Standard-library imports are available both on your computer and in Lambda.
import argparse                 # Creates the command-line interface and help text.
import csv                      # Writes monthly reports in spreadsheet-friendly CSV format.
import io                       # Creates the Lambda ZIP file in memory (without a build step).
import json                     # Produces IAM policies and handles Lambda JSON payloads.
import logging                  # Shows useful Lambda errors in CloudWatch Logs.
import os                       # Reads environment variables set by AWS Lambda.
import re                       # Validates dates, resource names, and extracted amounts.
import statistics               # Computes typical days between previous purchases.
import sys                      # Provides error codes when a command fails.
import time                     # Waits for AWS resources to become ready.
import uuid                     # Creates unique receipt IDs so uploads never overwrite data.
import zipfile                  # Packages this Python file for Lambda deployment.
from collections import Counter, defaultdict  # Groups spending and purchased items.
from datetime import date, datetime, timedelta, timezone  # Handles purchase and reminder dates.
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP  # Avoids inaccurate money arithmetic.
from pathlib import Path        # Opens local receipt photographs safely.
from urllib.parse import unquote_plus  # Decodes S3 event object keys correctly.

# Keep boto3 optional so the local offline demo works before installation.
try:
    import boto3  # AWS SDK: S3, Textract, Lambda, DynamoDB, IAM and other APIs.
    from botocore.exceptions import ClientError  # Lets us handle known AWS errors.
except ImportError:
    boto3 = None  # The "demo" subcommand does not require any cloud packages.
    ClientError = Exception  # AWS commands show installation instructions first.

# Define constants once, preventing magic values scattered through the program.
DEFAULT_REGION = "us-east-1"  # Region used in the CS446 labs; change via --region.
DEFAULT_NAME = "receiptbot-garcia"  # Prefix isolates project resources from other apps.
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # Textract synchronous requests allow up to 10 MB.
ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png"}  # This project focuses on photos.
MONEY_CENT = Decimal("0.01")  # Use two decimal places for all USD amounts.
TAG_KEY = "ReceiptBotProject"  # Identifies resources owned by THIS application.
LOG = logging.getLogger("receiptbot")  # Shared logger works locally and in Lambda.
LOG.setLevel(logging.INFO)  # Keep debugging costs lower by avoiding verbose OCR dumps.

# Category order matters only when items match more than one keyword group.
CATEGORY_KEYWORDS = {
    "Groceries": {"milk", "bread", "egg", "rice", "vegetable", "fruit", "banana", "apple",
                  "meat", "chicken", "beef", "pasta", "cereal", "yogurt", "cheese", "lettuce",
                  "potato", "onion", "water", "juice", "grocery", "produce", "tomato", "flour"},
    "Cleaning": {"bleach", "soap", "detergent", "cleaner", "tissue", "paper towel", "trash bag",
                 "disinfectant", "sanitizer", "dishwashing", "laundry", "toilet paper"},
    "Office": {"notebook", "paper", "printer", "ink", "pen", "pencil", "staple", "folder"},
    "Medical": {"bandage", "first aid", "glove", "thermometer", "medicine", "vitamin"},
    "Transportation": {"gasoline", "diesel", "fuel", "parking", "toll"},
}
# These are FALLBACK hints when the OCR line items do not reveal a clear category.
GROCERY_STORES = {"costco", "walmart", "target", "aldi", "vons", "ralphs", "trader joe",
                  "whole foods", "food 4 less", "smart & final", "sprouts", "grocery"}


def require_aws():
    """Explain the missing dependency instead of failing with an obscure import error."""
    if boto3 is None:  # Offline demonstrations should work without installing boto3.
        raise RuntimeError("Install the AWS SDK first: python -m pip install boto3")


def utc_now():
    """Return an ISO timestamp in UTC, which is consistent across AWS regions."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def money(value):
    """Convert dollars to Decimal and round correctly to the nearest cent."""
    return Decimal(str(value)).quantize(MONEY_CENT, rounding=ROUND_HALF_UP)


def extract_money(text):
    """Extract an amount from common US receipt formats like '$1,234.56'."""
    if text is None:  # Some OCR records have no price field at all.
        return None
    raw = str(text).strip().replace(",", "")  # Remove the thousands separator.
    # Look for a signed integer or a normal decimal dollar amount.
    found = re.search(r"-?\d+(?:\.\d{1,2})?", raw)
    if not found:  # Do not quietly convert an unreadable amount to zero.
        return None
    try:
        return money(found.group(0))  # Decimal avoids floating-point currency errors.
    except InvalidOperation:
        return None  # Unexpected OCR output should be reviewed manually.


def parse_date(text):
    """Interpret a US receipt purchase date; return None for ambiguous/unknown formats."""
    if not text:  # A completely missing date needs manual review.
        return None
    raw = re.sub(r"\s+", " ", str(text).strip())  # Tidy OCR line breaks and spaces.
    # Some Textract receipts include a time after the purchase date; ignore that time.
    raw = re.sub(r"\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp][Mm])?$", "", raw)
    # Support the most common dates a grocery receipt or Textract may contain.
    patterns = ("%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%m-%d-%y",
                "%Y-%m-%d", "%b %d, %Y", "%B %d, %Y", "%b %d %Y",
                "%B %d %Y", "%m.%d.%Y")
    for pattern in patterns:  # Test each format instead of guessing DD/MM ordering.
        try:
            return datetime.strptime(raw, pattern).date().isoformat()
        except ValueError:
            continue  # Try the next known format.
    return None  # Flag for correction instead of silently guessing.


def normalize_item(text):
    """Give similar grocery-item names a shared key for purchase-history tracking."""
    value = re.sub(r"[^a-z0-9% ]", " ", str(text).lower())  # Standardize punctuation.
    # Remove some common package-size suffixes so 'MILK 1 GAL' can match 'MILK'.
    value = re.sub(r"\b\d+(?:\s*\.\s*\d+)?\s*(?:oz|lb|lbs|gal|gallon|ml|liter|litre|ct|pk)\b", " ", value)
    return re.sub(r"\s+", " ", value).strip()  # Normalize repeated spaces.


def category_for(vendor, items):
    """Assign a transparent, explainable category instead of using a paid AI model."""
    votes = Counter()  # Count which category keywords appear in purchased items.
    for item in items:  # A receipt can contain several different products.
        name = normalize_item(item.get("name", ""))  # Compare normalized OCR text.
        for category, words in CATEGORY_KEYWORDS.items():
            if any(word in name for word in words):
                votes[category] += 1  # A matching purchased product adds one vote.
    if votes:  # Prioritize real purchased items over the name of a mixed-use store.
        return votes.most_common(1)[0][0]
    store = str(vendor).lower()  # Use grocery-store hints only when item OCR is unclear.
    if any(name in store for name in GROCERY_STORES):
        return "Groceries"
    return "Other"  # Unknown is preferable to inventing a classification.


def best_fields(summary_fields):
    """Choose Textract's highest-confidence value for each normalized field type."""
    answer = {}  # Maps fields such as TOTAL to their best OCR interpretation.
    for field in summary_fields:
        kind = field.get("Type", {}).get("Text", "").upper()  # Example: VENDOR_NAME.
        value = field.get("ValueDetection", {}).get("Text", "")  # OCR's actual text.
        confidence = float(field.get("ValueDetection", {}).get("Confidence", 0))
        if kind and value and (kind not in answer or confidence > answer[kind][1]):
            answer[kind] = (value, confidence)  # Store text and confidence together.
    return answer


def parse_textract(response, today=None):
    """Convert AnalyzeExpense JSON to safe, normalized, DynamoDB-ready data."""
    today = today or date.today()  # The upload date is a FALLBACK, not a verified date.
    expenses = response.get("ExpenseDocuments", [])  # Receipts may contain expense groups.
    if not expenses:
        raise ValueError("Textract did not identify an expense document in this photo")
    all_fields = []  # Gather summary fields across returned expense documents.
    items = []  # Gather purchased items from LINE_ITEM_GROUPS.
    for document in expenses:
        all_fields.extend(document.get("SummaryFields", []))
        for group in document.get("LineItemGroups", []):
            for line in group.get("LineItems", []):
                fields = best_fields(line.get("LineItemExpenseFields", []))
                description = fields.get("ITEM", ("", 0))[0].strip()  # Textract ITEM field.
                if not description:
                    continue  # Blank OCR product lines should not count as groceries.
                raw_qty = fields.get("QUANTITY", ("1", 0))[0]
                try:
                    qty = Decimal(re.search(r"\d+(?:\.\d+)?", raw_qty).group(0))
                except (AttributeError, InvalidOperation):
                    qty = Decimal("1")  # Many stores omit quantities for individual items.
                if qty <= 0:
                    qty = Decimal("1")  # Avoid negative or zero quantities from OCR noise.
                unit_or_line_price = extract_money(fields.get("PRICE", (None, 0))[0])
                items.append({"name": description[:180], "quantity": qty,
                              "price": unit_or_line_price if unit_or_line_price is not None else Decimal("0")})
    fields = best_fields(all_fields)  # Read normalized vendor/date/total fields.
    vendor, vendor_conf = fields.get("VENDOR_NAME", ("Unknown vendor", 0))
    date_text, date_conf = fields.get("INVOICE_RECEIPT_DATE", ("", 0))
    total_text, total_conf = fields.get("TOTAL", fields.get("AMOUNT_DUE", ("", 0)))
    purchase_date = parse_date(date_text)  # None if OCR couldn't recognize a date.
    total = extract_money(total_text)  # None if OCR couldn't read the receipt total.
    # Never treat upload date as an actual confirmed purchase date without flagging it.
    used_date_fallback = purchase_date is None
    if used_date_fallback:
        purchase_date = today.isoformat()
    # Confidence < 80 or missing mandatory fields tells the user to review the OCR.
    review = (vendor_conf < 80 or date_conf < 80 or total_conf < 80 or
              used_date_fallback or total is None or not items)
    return {
        "vendor": vendor[:180],  # Cap free-form OCR text to control DB record size.
        "purchase_date": purchase_date,  # ISO dates are easy to sort and report.
        "month": purchase_date[:7],  # DynamoDB GSI supports efficient month queries.
        "total": total if total is not None else Decimal("0"),
        "items": items[:100],  # Limit demo costs and document size on huge receipts.
        "category": category_for(vendor, items),
        "review_required": bool(review),
        "date_was_estimated": bool(used_date_fallback),
        "ocr_confidence": {"vendor": Decimal(str(round(vendor_conf, 1))),
                           "date": Decimal(str(round(date_conf, 1))),
                           "total": Decimal(str(round(total_conf, 1)))},
    }


def month_report(records, month):
    """Calculate accurate totals and totals by spending category for one month."""
    ready = [item for item in records if item.get("status") == "READY" and item.get("month") == month]
    ready.sort(key=lambda item: (item.get("purchase_date", ""), item.get("receipt_id", "")))
    by_category = defaultdict(lambda: Decimal("0"))  # Start each category at $0.00.
    for item in ready:
        by_category[item.get("category", "Other")] += money(item.get("total", "0"))
    return ready, dict(by_category), sum(by_category.values(), Decimal("0"))


def restock_predictions(records, as_of=None, minimum_purchases=2):
    """Estimate recurring purchases using the median spacing between past purchases.

    Two purchases are required by default; no inventory level is inferred.
    Items that show up twice on one day count as ONE visit, not two intervals.
    """
    as_of = as_of or date.today()  # Allow a fixed date for reproducible tests.
    history = defaultdict(lambda: {"dates": set(), "names": Counter()})
    for receipt in records:
        if receipt.get("status") != "READY":  # Skip incomplete and failed OCR records.
            continue
        purchase = parse_date(receipt.get("purchase_date"))
        if not purchase or purchase > as_of.isoformat():
            continue  # Ignore impossible future dates and unknown dates.
        if receipt.get("date_was_estimated"):
            continue  # Estimated upload dates must not influence purchase intervals.
        for item in receipt.get("items", []):
            key = normalize_item(item.get("name", ""))  # Aggregate repeated products.
            if not key or len(key) < 3:
                continue  # OCR snippets like 'x' do not make useful reminders.
            history[key]["dates"].add(date.fromisoformat(purchase))
            history[key]["names"][item["name"]] += 1
    predictions = []  # Collect reminder predictions for products with enough evidence.
    for key, group in history.items():
        days = sorted(group["dates"])  # Sort visits in chronological order.
        if len(days) < minimum_purchases:
            continue  # One occurrence cannot establish a repeat-purchase interval.
        intervals = [(b - a).days for a, b in zip(days, days[1:])]
        interval = max(1, round(statistics.median(intervals)))  # Robust against outliers.
        expected = days[-1] + timedelta(days=interval)  # Predict the next visit.
        predictions.append({
            "item": group["names"].most_common(1)[0][0],  # Human-readable product.
            "purchases": len(days),  # Number of separate observed purchase dates.
            "interval_days": interval,  # Typical days between purchases.
            "last_purchased": days[-1].isoformat(),
            "expected_next": expected.isoformat(),
            "days_remaining": (expected - as_of).days,
            "due": expected <= as_of,  # Due means 'consider buying', not 'out of stock'.
        })
    return sorted(predictions, key=lambda p: (p["days_remaining"], p["item"]))


def print_reminders(predictions, include_upcoming=False):
    """Show overdue restocking suggestions clearly on the terminal."""
    visible = [p for p in predictions if p["due"] or include_upcoming]
    if not visible:
        print("No items are due based on the current purchase history.")
        print("Tip: purchase the same item on at least two different days to learn a cycle.")
        return
    print("ITEM                          VISITS  INTERVAL  EXPECTED NEXT  STATUS")
    for result in visible:
        status = (f"DUE {abs(result['days_remaining'])}d" if result["due"]
                  else f"in {result['days_remaining']}d")
        print(f"{result['item'][:29]:29} {result['purchases']:>6} "
              f"{result['interval_days']:>6}d  {result['expected_next']:>13}  {status}")
    print("Reminder estimates are based on purchase patterns, not actual stock counts.")


def demo():
    """Run all receipt parsing, reporting, and restocking math with fake local OCR data."""
    today = date.today()  # The synthetic history updates itself as the calendar moves.
    samples = []  # Build three visits containing repeating milk/bread purchases.
    for index, days_ago in enumerate((28, 21, 14), start=1):
        bought = today - timedelta(days=days_ago)
        fake_textract = {
            "ExpenseDocuments": [{
                "SummaryFields": [
                    {"Type": {"Text": "VENDOR_NAME"}, "ValueDetection": {"Text": "Sample Grocery Store", "Confidence": 98}},
                    {"Type": {"Text": "INVOICE_RECEIPT_DATE"}, "ValueDetection": {"Text": bought.strftime("%m/%d/%Y"), "Confidence": 99}},
                    {"Type": {"Text": "TOTAL"}, "ValueDetection": {"Text": "$12.50", "Confidence": 99}},
                ],
                "LineItemGroups": [{"LineItems": [
                    {"LineItemExpenseFields": [{"Type": {"Text": "ITEM"}, "ValueDetection": {"Text": "Milk 1 Gal", "Confidence": 97}},
                                                {"Type": {"Text": "PRICE"}, "ValueDetection": {"Text": "$4.50", "Confidence": 96}}]},
                    {"LineItemExpenseFields": [{"Type": {"Text": "ITEM"}, "ValueDetection": {"Text": "Bread", "Confidence": 96}},
                                                {"Type": {"Text": "PRICE"}, "ValueDetection": {"Text": "$8.00", "Confidence": 96}}]},
                ]}],
            }]
        }
        parsed = parse_textract(fake_textract, today=today)  # Exercise real parsing logic.
        parsed.update({"receipt_id": f"DEMO-{index}", "status": "READY"})
        samples.append(parsed)
    last_month = samples[-1]["month"]  # Report the month of the latest fake receipt.
    rows, categories, total = month_report(samples, last_month)
    print("OFFLINE DEMO -- no AWS API calls, uploaded files or cloud charges\n")
    print(f"Latest sample receipt: {samples[-1]['vendor']} | "
          f"{samples[-1]['purchase_date']} | ${samples[-1]['total']} | "
          f"{samples[-1]['category']}")
    print(f"Monthly report for {last_month}: {len(rows)} receipt(s), ${total:.2f}")
    for category, amount in sorted(categories.items()):
        print(f"  {category}: ${amount:.2f}")
    print("\nRestocking predictions from all three synthetic receipts:")
    print_reminders(restock_predictions(samples, as_of=today), include_upcoming=True)
    print("\nPASS: parsing, categorization, month grouping, and repeat-purchase reminders")


def names(session, prefix):
    """Produce predictable, isolated project resource names for ONE AWS account."""
    account = session.client("sts").get_caller_identity()["Account"]  # Needed for unique S3 names.
    region = session.region_name or DEFAULT_REGION  # Bucket and Lambda share a region.
    return {
        "account": account, "region": region, "prefix": prefix,
        "bucket": f"{prefix}-{account}-{region}-receipts",  # Global namespace safe-ish.
        "table": f"{prefix}-expenses", "function": f"{prefix}-processor",
        "role": f"{prefix}-lambda-role", "rule": f"{prefix}-weekly-reminders",
        "topic": f"{prefix}-restock-email", "log": f"/aws/lambda/{prefix}-processor",
    }


def client(session, service):
    """Create an AWS service client in the same region as the resources."""
    return session.client(service)


def is_error(error, *codes):
    """Read the service's actual error code rather than matching error-message text."""
    return isinstance(error, ClientError) and error.response.get("Error", {}).get("Code") in codes


def owned_tags(prefix):
    """Attach ownership tags so teardown cannot erase similarly named unrelated data."""
    return [{"Key": TAG_KEY, "Value": prefix}, {"Key": "Project", "Value": "ReceiptBot"}]


def ensure_owner(tags, prefix, kind):
    """Refuse deletion or modification if an existing resource is not ours."""
    if not any(tag.get("Key") == TAG_KEY and tag.get("Value") == prefix for tag in tags):
        raise RuntimeError(f"SAFETY STOP: {kind} lacks {TAG_KEY}={prefix}; refusing change")


def exists_aws(call, missing_codes):
    """Treat 'not found' as absence; never hide IAM access-denied errors."""
    try:
        return call()
    except ClientError as error:
        if is_error(error, *missing_codes):
            return None
        raise  # Insufficient permissions must not be mistaken for missing resources.


def verify_budget(session, n, strict=False):
    """Inspect the student's existing Lab 3 budget; never create a duplicate budget."""
    try:
        # AWS Budgets is a billing/account-level service rather than a project resource.
        budgets = session.client("budgets", region_name="us-east-1")
        page = budgets.describe_budgets(AccountId=n["account"])
        found = page.get("Budgets", [])
        token = page.get("NextToken")  # Include additional pages if the account has many budgets.
        while token:
            page = budgets.describe_budgets(AccountId=n["account"], NextToken=token)
            found.extend(page.get("Budgets", []))
            token = page.get("NextToken")
        count_alerts = 0
        for budget in found:
            title = budget["BudgetName"]
            amount = budget.get("BudgetLimit", {}).get("Amount", "?")
            unit = budget.get("BudgetLimit", {}).get("Unit", "USD")
            try:
                alerts = budgets.describe_notifications_for_budget(
                    AccountId=n["account"], BudgetName=title).get("Notifications", [])
            except ClientError:
                alerts = []  # Viewing notifications may need extra billing permissions.
            count_alerts += len(alerts)
            print(f"Budget: {title} | {amount} {unit} | {len(alerts)} visible alert(s)")
        if not found or not count_alerts:
            print("WARNING: No configured budget alert was verified. Check the Billing console.")
            if strict:
                return False
        else:
            print("Budget check found existing alert(s). Confirm your email subscription is active.")
        return True
    except ClientError as error:
        print(f"Could not read AWS Budgets ({error.response['Error']['Code']}).")
        print("Verify your Lab 3 budget alert manually in AWS Billing > Budgets.")
        return not strict  # Students may have CLI access but not billing-read permissions.


def existing_stack(session, n):
    """Check for collisions before any resource is created by a fresh deployment."""
    s3 = client(session, "s3")
    ddb = client(session, "dynamodb")
    lam = client(session, "lambda")
    iam = client(session, "iam")
    existing = []
    if exists_aws(lambda: s3.head_bucket(Bucket=n["bucket"]), ("404", "NoSuchBucket", "NotFound")):
        existing.append(n["bucket"])
    if exists_aws(lambda: ddb.describe_table(TableName=n["table"]), ("ResourceNotFoundException",)):
        existing.append(n["table"])
    if exists_aws(lambda: lam.get_function(FunctionName=n["function"]), ("ResourceNotFoundException",)):
        existing.append(n["function"])
    if exists_aws(lambda: iam.get_role(RoleName=n["role"]), ("NoSuchEntity",)):
        existing.append(n["role"])
    return existing


def lambda_zip():
    """Zip this program's source so AWS executes lambda_handler from receiptbot.py."""
    source = Path(__file__).read_bytes()  # Package the actual file the user is running.
    stream = io.BytesIO()  # Use RAM instead of a temporary folder or container.
    with zipfile.ZipFile(stream, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("receiptbot.py", source)  # Handler = receiptbot.lambda_handler.
    return stream.getvalue()  # AWS Lambda expects ZIP bytes from create_function.


def deploy(session, n):
    """Create only low-idle-cost serverless AWS services; no VPC or NAT gateway."""
    collisions = existing_stack(session, n)  # Don't overwrite an earlier deployment.
    if collisions:
        raise RuntimeError("A resource already exists: " + ", ".join(collisions) +
                           ". Inspect it with status; do not deploy over it.")
    s3 = client(session, "s3")
    ddb = client(session, "dynamodb")
    iam = client(session, "iam")
    lam = client(session, "lambda")
    logs = client(session, "logs")
    region = n["region"]
    prefix = n["prefix"]
    tags = owned_tags(prefix)

    # STEP 1: Private S3 bucket; an object PUT will later trigger Lambda.
    bucket_args = {"Bucket": n["bucket"]}
    if region != "us-east-1":  # AWS treats the default US East region specially.
        bucket_args["CreateBucketConfiguration"] = {"LocationConstraint": region}
    s3.create_bucket(**bucket_args)
    s3.put_bucket_tagging(Bucket=n["bucket"], Tagging={"TagSet": tags})
    s3.put_public_access_block(Bucket=n["bucket"], PublicAccessBlockConfiguration={
        "BlockPublicAcls": True, "IgnorePublicAcls": True,
        "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
    # SSE-S3 uses AWS-managed S3 encryption without customer KMS key minimums.
    s3.put_bucket_encryption(Bucket=n["bucket"], ServerSideEncryptionConfiguration={
        "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]})
    print(f"Created private S3 bucket: {n['bucket']}")

    # STEP 2: A pay-per-request DynamoDB table and an index for monthly reports.
    table_response = ddb.create_table(
        TableName=n["table"], BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": "receipt_id", "AttributeType": "S"},
                              {"AttributeName": "month", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "receipt_id", "KeyType": "HASH"}],
        GlobalSecondaryIndexes=[{"IndexName": "MonthIndex",
                                 "KeySchema": [{"AttributeName": "month", "KeyType": "HASH"},
                                               {"AttributeName": "receipt_id", "KeyType": "RANGE"}],
                                 "Projection": {"ProjectionType": "ALL"}}],
        Tags=tags)
    ddb.get_waiter("table_exists").wait(TableName=n["table"])
    table_arn = table_response["TableDescription"]["TableArn"]
    print(f"Created on-demand DynamoDB table: {n['table']}")

    # STEP 3: IAM execution role: Lambda may only access THIS bucket and table.
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow",
               "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}]}
    role = iam.create_role(RoleName=n["role"], AssumeRolePolicyDocument=json.dumps(trust),
                           Description="ReceiptBot Lambda least-privilege demo role", Tags=tags)
    iam.attach_role_policy(RoleName=n["role"],
                           PolicyArn="arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole")
    topic_arn = f"arn:aws:sns:{region}:{n['account']}:{n['topic']}"
    policy = {"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": ["s3:GetObject"],
         "Resource": f"arn:aws:s3:::{n['bucket']}/receipts/*"},
        {"Effect": "Allow", "Action": ["dynamodb:GetItem", "dynamodb:PutItem",
                                       "dynamodb:UpdateItem", "dynamodb:DeleteItem",
                                       "dynamodb:Query", "dynamodb:Scan"],
         "Resource": [table_arn, table_arn + "/index/MonthIndex"]},
        {"Effect": "Allow", "Action": "textract:AnalyzeExpense", "Resource": "*"},
        {"Effect": "Allow", "Action": "sns:Publish", "Resource": topic_arn},
    ]}
    iam.put_role_policy(RoleName=n["role"], PolicyName=prefix + "-lambda-access",
                        PolicyDocument=json.dumps(policy))
    print("Created restricted IAM role for the Lambda function.")

    # STEP 4: Keep only seven days of logs to limit continuing storage charges.
    try:
        logs.create_log_group(logGroupName=n["log"])
    except ClientError as error:
        if not is_error(error, "ResourceAlreadyExistsException"):
            raise
    logs.put_retention_policy(logGroupName=n["log"], retentionInDays=7)

    # STEP 5: ZIP is uploaded as a single Python Lambda; no internet-facing gateway.
    # IAM propagation can take several seconds after creating a new role.
    for attempt in range(8):
        try:
            created = lam.create_function(
                FunctionName=n["function"], Runtime="python3.12", Role=role["Role"]["Arn"],
                Handler="receiptbot.lambda_handler", Code={"ZipFile": lambda_zip()},
                Description="S3 receipt OCR, categorization, and optional reminders",
                Timeout=90, MemorySize=256, Publish=True,
                Environment={"Variables": {"RECEIPTBOT_BUCKET": n["bucket"],
                                            "RECEIPTBOT_TABLE": n["table"]}},
                Tags={tag["Key"]: tag["Value"] for tag in tags})
            break  # A successfully created function ends the retry loop.
        except ClientError as error:
            message = error.response["Error"].get("Message", "")
            if attempt < 7 and is_error(error, "InvalidParameterValueException") and "role" in message.lower():
                time.sleep(3)  # Retry only the known 'role is not yet ready' case.
                continue
            raise
    lam.get_waiter("function_active_v2").wait(FunctionName=n["function"])
    function_arn = created["FunctionArn"]
    print(f"Created Lambda: {n['function']}")

    # STEP 6: Explicit permission makes ONLY this S3 bucket an allowed invoker.
    lam.add_permission(FunctionName=n["function"], StatementId=prefix + "-s3",
                       Action="lambda:InvokeFunction", Principal="s3.amazonaws.com",
                       SourceArn=f"arn:aws:s3:::{n['bucket']}", SourceAccount=n["account"])
    # Prefix-only filter allows .jpg, .jpeg and .png with one notification rule.
    s3.put_bucket_notification_configuration(Bucket=n["bucket"], NotificationConfiguration={
        "LambdaFunctionConfigurations": [{"Id": prefix + "-receipt-upload",
                                          "LambdaFunctionArn": function_arn,
                                          "Events": ["s3:ObjectCreated:*"],
                                          "Filter": {"Key": {"FilterRules": [
                                              {"Name": "prefix", "Value": "receipts/"}]}}}]})
    print("Connected S3 receipt uploads to Lambda -> Textract -> DynamoDB.")
    print("Automatic emails are OFF until enable-reminders is explicitly requested.")
    print("Deployment finished. Upload a JPEG/PNG receipt using the 'upload' command.")


def check_stack_ownership(session, n):
    """Validate existing project tags before any destructive teardown action."""
    s3 = client(session, "s3")
    ddb = client(session, "dynamodb")
    lam = client(session, "lambda")
    iam = client(session, "iam")
    info = {}
    info["bucket"] = exists_aws(lambda: s3.head_bucket(Bucket=n["bucket"]),
                                 ("404", "NoSuchBucket", "NotFound"))
    if info["bucket"]:
        bucket_tags = exists_aws(lambda: s3.get_bucket_tagging(Bucket=n["bucket"]),
                                 ("NoSuchTagSet",))
        ensure_owner((bucket_tags or {}).get("TagSet", []), n["prefix"], n["bucket"])
    info["table"] = exists_aws(lambda: ddb.describe_table(TableName=n["table"]),
                                ("ResourceNotFoundException",))
    if info["table"]:
        arn = info["table"]["Table"]["TableArn"]
        ensure_owner(ddb.list_tags_of_resource(ResourceArn=arn).get("Tags", []),
                     n["prefix"], n["table"])
    info["function"] = exists_aws(lambda: lam.get_function(FunctionName=n["function"]),
                                   ("ResourceNotFoundException",))
    if info["function"]:
        arn = info["function"]["Configuration"]["FunctionArn"]
        raw_tags = lam.list_tags(Resource=arn).get("Tags", {})
        ensure_owner([{"Key": k, "Value": v} for k, v in raw_tags.items()],
                     n["prefix"], n["function"])
    info["role"] = exists_aws(lambda: iam.get_role(RoleName=n["role"]), ("NoSuchEntity",))
    if info["role"]:
        ensure_owner(iam.list_role_tags(RoleName=n["role"]).get("Tags", []),
                     n["prefix"], n["role"])
    return info


def session_table(session, n):
    """Return the AWS DynamoDB Table resource for reads and writes."""
    return session.resource("dynamodb").Table(n["table"])


def lambda_table():
    """Construct the table handle within AWS Lambda from environment variables."""
    require_aws()  # Lambda's Python runtime includes boto3.
    return boto3.resource("dynamodb").Table(os.environ["RECEIPTBOT_TABLE"])


def process_object(bucket, key, table, s3_client, textract_client, force_retry=False):
    """Process one S3 image and update the table, avoiding duplicate Textract bills."""
    if not key.startswith("receipts/") or Path(key).suffix.lower() not in ALLOWED_EXTENSIONS:
        return {"skipped": "not a JPEG/PNG in receipts/"}  # No charge for unrelated files.
    if force_retry:
        # The operator may retry a failed OCR record; completed records remain protected.
        table.delete_item(Key={"receipt_id": key},
                          ConditionExpression="#s = :failed",
                          ExpressionAttributeNames={"#s": "status"},
                          ExpressionAttributeValues={":failed": "ERROR"})
    created = utc_now()  # A claimed record prevents repeat events from repeating OCR.
    claim = {"receipt_id": key, "month": "UNPROCESSED", "status": "PROCESSING",
             "image_key": key, "created_at": created}
    try:
        table.put_item(Item=claim, ConditionExpression="attribute_not_exists(receipt_id)")
    except ClientError as error:
        if is_error(error, "ConditionalCheckFailedException"):
            return {"skipped": "already seen", "receipt_id": key}  # S3 events are at-least-once.
        raise
    try:
        head = s3_client.head_object(Bucket=bucket, Key=key)  # Check file size before OCR.
        if head["ContentLength"] > MAX_IMAGE_BYTES:
            raise ValueError("Receipt exceeds Textract synchronous 10 MB size limit")
        result = textract_client.analyze_expense(Document={"S3Object": {"Bucket": bucket, "Name": key}})
        parsed = parse_textract(result)  # Convert the OCR response to structured records.
        # Use DynamoDB's SET operation rather than overwriting the original receipt ID.
        parsed["updated_at"] = utc_now()
        assignments = []
        attr_names = {}
        attr_values = {}
        for index, (field, value) in enumerate(parsed.items()):
            placeholder = f"#f{index}"  # Attribute name aliases avoid reserved-word collisions.
            binding = f":v{index}"  # Parameter binding prevents expression injection.
            attr_names[placeholder] = field
            attr_values[binding] = value
            assignments.append(f"{placeholder} = {binding}")
        attr_names["#status"] = "status"
        attr_values[":ready"] = "READY"
        assignments.append("#status = :ready")
        table.update_item(Key={"receipt_id": key}, UpdateExpression="SET " + ", ".join(assignments),
                          ExpressionAttributeNames=attr_names, ExpressionAttributeValues=attr_values)
        return {"receipt_id": key, "status": "READY", "review_required": parsed["review_required"]}
    except Exception as error:
        LOG.exception("Receipt processing failed for %s", key)  # Diagnose failures in CloudWatch.
        # Save an error state so the user can fix and retry instead of silently losing the file.
        table.update_item(Key={"receipt_id": key},
                          UpdateExpression="SET #s = :s, error_type = :e, updated_at = :t",
                          ExpressionAttributeNames={"#s": "status"},
                          ExpressionAttributeValues={":s": "ERROR", ":e": type(error).__name__,
                                                     ":t": utc_now()})
        return {"receipt_id": key, "status": "ERROR", "error_type": type(error).__name__}


def all_receipts(table):
    """Fetch every page of saved receipts for small-demo restock history analysis."""
    found = []
    response = table.scan()  # An intentionally small demo dataset keeps scans affordable.
    found.extend(response.get("Items", []))
    while "LastEvaluatedKey" in response:
        response = table.scan(ExclusiveStartKey=response["LastEvaluatedKey"])
        found.extend(response.get("Items", []))
    return found


def monthly_receipts(table, month):
    """Query the month index; avoid scanning the whole table for each report."""
    from boto3.dynamodb.conditions import Key  # Import inside AWS-only code path.
    found = []
    response = table.query(IndexName="MonthIndex", KeyConditionExpression=Key("month").eq(month))
    found.extend(response.get("Items", []))
    while "LastEvaluatedKey" in response:
        response = table.query(IndexName="MonthIndex", KeyConditionExpression=Key("month").eq(month),
                               ExclusiveStartKey=response["LastEvaluatedKey"])
        found.extend(response.get("Items", []))
    return found


def lambda_handler(event, context):
    """AWS Lambda entry point; runs automatically for S3 uploads and weekly schedules."""
    table = lambda_table()  # These credentials come from the restricted Lambda role.
    if event.get("source") == "aws.events" or event.get("action") == "send-reminders":
        predictions = restock_predictions(all_receipts(table))
        due = [item for item in predictions if item["due"]]
        topic = os.environ.get("RECEIPTBOT_SNS_TOPIC")  # Empty until student enables email.
        if topic and due:
            text = "ReceiptBot weekly grocery restocking estimates:\n\n"
            text += "\n".join(f"- {p['item']}: typical {p['interval_days']} days, "
                               f"last purchased {p['last_purchased']}" for p in due[:40])
            text += "\n\nCheck actual inventory before purchasing anything."
            boto3.client("sns").publish(TopicArn=topic, Subject="ReceiptBot restocking reminders",
                                        Message=text)  # SNS sends only to confirmed subscriptions.
        return {"reminders_due": len(due), "email_enabled": bool(topic)}
    bucket = os.environ["RECEIPTBOT_BUCKET"]
    s3_client = boto3.client("s3")
    textract = boto3.client("textract")
    if event.get("action") == "retry":  # Explicit manual retry for previously failed OCR.
        return process_object(bucket, event["key"], table, s3_client, textract, force_retry=True)
    output = []
    for record in event.get("Records", []):  # One S3 message may contain multiple uploads.
        if record.get("eventSource") != "aws:s3":
            continue  # Ignore unrelated event types.
        obj = record.get("s3", {})
        if obj.get("bucket", {}).get("name") != bucket:
            continue  # Never process files from someone else's bucket.
        key = unquote_plus(obj.get("object", {}).get("key", ""))
        output.append(process_object(bucket, key, table, s3_client, textract))
    return {"processed": output}


def cmd_upload(session, n, path_str):
    """Upload a photo; S3 invokes the receipt processor without another command."""
    photo = Path(path_str).expanduser().resolve()
    if not photo.is_file():
        raise ValueError(f"Receipt image not found: {photo}")
    if photo.suffix.lower() not in ALLOWED_EXTENSIONS:
        raise ValueError("Upload a .jpg, .jpeg, or .png photo (not PDF for this demo)")
    if not 0 < photo.stat().st_size <= MAX_IMAGE_BYTES:
        raise ValueError("Photo must be nonempty and 10 MB or smaller")
    key = f"receipts/{date.today():%Y/%m}/{uuid.uuid4().hex}{photo.suffix.lower()}"
    content_type = "image/png" if photo.suffix.lower() == ".png" else "image/jpeg"
    client(session, "s3").upload_file(str(photo), n["bucket"], key,
                                      ExtraArgs={"ContentType": content_type,
                                                 "ServerSideEncryption": "AES256"})
    print(f"Uploaded: s3://{n['bucket']}/{key}")
    print("S3 now triggers Lambda/Textract automatically. Check with: python receiptbot.py list")
    print(f"Receipt ID for show/correct/retry: {key}")


def cmd_list(session, n):
    """List processing states and flag records that need OCR review."""
    receipts = all_receipts(session_table(session, n))
    if not receipts:
        print("No receipts uploaded yet.")
        return
    for r in sorted(receipts, key=lambda x: x.get("created_at", ""), reverse=True):
        indicator = " REVIEW OCR" if r.get("review_required") else ""
        print(f"{r.get('status', '?'):10} {r.get('purchase_date', '----'):10} "
              f"${r.get('total', 0):>8}  {r.get('vendor', '')[:24]:24}{indicator}")
        print(f"  ID: {r['receipt_id']}")
        if r.get("status") == "ERROR":
            print(f"  OCR error: {r.get('error_type', 'unknown')} (use retry after fixing input)")


def cmd_show(session, n, receipt_id):
    """Display detailed saved OCR fields, including items and confidence values."""
    r = session_table(session, n).get_item(Key={"receipt_id": receipt_id}).get("Item")
    if not r:
        raise ValueError("Receipt ID not found; run the list command to see IDs")
    # Decimal isn't JSON serializable; stringify values for useful terminal display.
    print(json.dumps(r, indent=2, sort_keys=True, default=str))


def validate_month(month):
    """Reject invalid month strings before they reach DynamoDB or CSV names."""
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        raise ValueError("Month must look like YYYY-MM, for example 2026-11")
    if datetime.strptime(month, "%Y-%m").strftime("%Y-%m") != month:
        raise ValueError("Month is out of range")
    return month


def safe_csv_text(value):
    """Protect spreadsheet users from cells that resemble CSV formulas."""
    text = str(value)
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


def cmd_report(session, n, month, output):
    """Download a complete month-by-month report in easy-to-grade CSV format."""
    month = validate_month(month)
    rows, by_category, total = month_report(monthly_receipts(session_table(session, n), month), month)
    dest = Path(output or f"receiptbot-report-{month}.csv").expanduser()
    with dest.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["Purchase Date", "Receipt ID", "Vendor", "Category", "Total USD",
                         "Items", "Needs OCR Review", "S3 Image URI"])
        for r in rows:
            writer.writerow([r.get("purchase_date"), r["receipt_id"], safe_csv_text(r.get("vendor", "")),
                             r.get("category", "Other"), f"{money(r.get('total', 0)):.2f}",
                             safe_csv_text("; ".join(item["name"] for item in r.get("items", []))),
                             "YES" if r.get("review_required") else "NO",
                             f"s3://{n['bucket']}/{r['image_key']}"])
        # Add a clearly labeled section for summary totals at the bottom of the CSV.
        writer.writerow([])
        writer.writerow(["CATEGORY SUMMARY", "TOTAL USD"])
        for category, amount in sorted(by_category.items()):
            writer.writerow([category, f"{amount:.2f}"])
        writer.writerow(["GRAND TOTAL", f"{total:.2f}"])
    print(f"Saved monthly report: {dest.resolve()}")
    print(f"{month}: {len(rows)} receipt(s), grand total ${total:.2f}")
    for category, amount in sorted(by_category.items()):
        print(f"  {category}: ${amount:.2f}")
    if any(r.get("review_required") for r in rows):
        print("WARNING: One or more OCR results need review before accounting use.")


def cmd_reminders(session, n, as_of, include_upcoming):
    """Compute restocking suggestions from all finished historical purchases."""
    when = date.fromisoformat(as_of) if as_of else date.today()
    suggestions = restock_predictions(all_receipts(session_table(session, n)), as_of=when)
    print(f"Restocking suggestions as of {when.isoformat()}:")
    print_reminders(suggestions, include_upcoming=include_upcoming)


def cmd_correct(session, n, args):
    """Let a human fix an OCR error instead of trusting automated bookkeeping blindly."""
    table = session_table(session, n)
    old = table.get_item(Key={"receipt_id": args.receipt_id}).get("Item")
    if not old or old.get("status") != "READY":
        raise ValueError("Only a READY receipt can be corrected; list or retry failed ones")
    changes = {}  # Collect only the fields the user explicitly wants to replace.
    if args.vendor is not None:
        changes["vendor"] = args.vendor.strip()[:180]
    if args.date is not None:
        changed_date = parse_date(args.date)
        if not changed_date:
            raise ValueError("Date must be a recognized US date or YYYY-MM-DD")
        changes["purchase_date"] = changed_date
        changes["month"] = changed_date[:7]
        changes["date_was_estimated"] = False
    if args.total is not None:
        value = extract_money(args.total)
        if value is None or value < 0:
            raise ValueError("Total must be a nonnegative dollar amount")
        changes["total"] = value
    if args.category is not None:
        changes["category"] = args.category
    if args.items_json is not None:
        raw_items = json.loads(Path(args.items_json).read_text(encoding="utf-8"))
        if not isinstance(raw_items, list) or len(raw_items) > 100:
            raise ValueError("Items file must contain a JSON array of 0 to 100 objects")
        clean = []
        for item in raw_items:
            if not isinstance(item, dict) or not str(item.get("name", "")).strip():
                raise ValueError("Every item needs a nonempty name")
            qty = Decimal(str(item.get("quantity", 1)))
            price = money(item.get("price", 0))
            if qty <= 0 or price < 0:
                raise ValueError("Item quantities must be positive; prices must be nonnegative")
            clean.append({"name": str(item["name"])[:180], "quantity": qty, "price": price})
        changes["items"] = clean
    if not changes:
        raise ValueError("Provide a field to change (such as --total or --date)")
    # A human-reviewed record stops being flagged only when key fields exist.
    merged = dict(old, **changes)
    changes["review_required"] = not bool(merged.get("vendor") and merged.get("purchase_date")
                                         and merged.get("items") and merged.get("total") is not None)
    changes["reviewed_at"] = utc_now()
    pieces, aliases, values = [], {}, {}
    for index, (field, value) in enumerate(changes.items()):
        key, bind = f"#n{index}", f":v{index}"
        aliases[key] = field
        values[bind] = value
        pieces.append(f"{key} = {bind}")
    table.update_item(Key={"receipt_id": args.receipt_id},
                      UpdateExpression="SET " + ", ".join(pieces),
                      ExpressionAttributeNames=aliases, ExpressionAttributeValues=values,
                      ConditionExpression="attribute_exists(receipt_id)")
    print("Saved corrected receipt. Run report again to see updated totals.")


def cmd_retry(session, n, receipt_id):
    """Re-run Textract only for a failed receipt, not an already processed one."""
    record = session_table(session, n).get_item(Key={"receipt_id": receipt_id}).get("Item")
    if not record or record.get("status") != "ERROR":
        raise ValueError("Retry requires an ERROR receipt; READY receipts cannot be retried")
    response = client(session, "lambda").invoke(
        FunctionName=n["function"], InvocationType="RequestResponse",
        Payload=json.dumps({"action": "retry", "key": receipt_id}).encode("utf-8"))
    message = json.loads(response["Payload"].read().decode("utf-8"))
    if response.get("FunctionError"):
        raise RuntimeError(f"Lambda retry failed; check CloudWatch Logs: {message}")
    print(json.dumps(message, indent=2))


def get_lambda_env(lam, function_name):
    """Get ALL Lambda variables because AWS replaces the entire map during an update."""
    data = lam.get_function_configuration(FunctionName=function_name)
    return dict(data.get("Environment", {}).get("Variables", {}))


def update_reminder_env(lam, name, arn=None):
    """Preserve existing Lambda configuration while switching reminder email on/off."""
    variables = get_lambda_env(lam, name)
    if arn:
        variables["RECEIPTBOT_SNS_TOPIC"] = arn
    else:
        variables.pop("RECEIPTBOT_SNS_TOPIC", None)
    lam.update_function_configuration(FunctionName=name, Environment={"Variables": variables})
    lam.get_waiter("function_updated_v2").wait(FunctionName=name)


def enable_reminders(session, n, email):
    """Opt into a weekly low-cost EventBridge -> Lambda -> SNS email reminder."""
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ValueError("Enter a valid email address for SNS confirmation")
    check_stack_ownership(session, n)  # Never attach automation to an unrelated Lambda.
    lam = client(session, "lambda")
    sns = client(session, "sns")
    events = client(session, "events")
    # A preexisting topic/rule must belong to this stack; don't reuse strangers' data.
    topic_arn = f"arn:aws:sns:{n['region']}:{n['account']}:{n['topic']}"
    try:
        ensure_owner(sns.list_tags_for_resource(ResourceArn=topic_arn).get("Tags", []),
                     n["prefix"], n["topic"])
    except ClientError as error:
        if not is_error(error, "NotFound", "ResourceNotFound", "ResourceNotFoundException", "NotFoundException"):
            raise
    old_rule = exists_aws(lambda: events.describe_rule(Name=n["rule"]),
                          ("ResourceNotFoundException",))
    if old_rule:
        ensure_owner(events.list_tags_for_resource(ResourceARN=old_rule["Arn"]).get("Tags", []),
                     n["prefix"], n["rule"])
    new_topic = sns.create_topic(Name=n["topic"], Tags=owned_tags(n["prefix"]))["TopicArn"]
    # SNS sends a confirmation email; no messages are delivered until confirmed.
    sns.subscribe(TopicArn=new_topic, Protocol="email", Endpoint=email,
                  ReturnSubscriptionArn=True)
    rule_arn = events.put_rule(
        Name=n["rule"], Description="ReceiptBot weekly inventory estimate email",
        ScheduleExpression="cron(0 16 ? * MON *)", State="ENABLED",
        Tags=owned_tags(n["prefix"]))["RuleArn"]  # Mondays at 16:00 UTC (DST shifts local time).
    function_arn = lam.get_function(FunctionName=n["function"])["Configuration"]["FunctionArn"]
    try:
        lam.add_permission(FunctionName=n["function"], StatementId=n["prefix"] + "-schedule",
                           Action="lambda:InvokeFunction", Principal="events.amazonaws.com",
                           SourceArn=rule_arn)
    except ClientError as error:
        if not is_error(error, "ResourceConflictException"):
            raise  # A repeat enable may already have added this same permission.
    target_result = events.put_targets(Rule=n["rule"], Targets=[{"Id": "ReceiptBotLambda",
                                                                  "Arn": function_arn}])
    if target_result.get("FailedEntryCount", 0):
        raise RuntimeError(f"EventBridge did not accept target: {target_result}")
    update_reminder_env(lam, n["function"], new_topic)
    print(f"Weekly reminders enabled for {email}; confirm the AWS SNS subscription email.")
    print("Monday 16:00 UTC; reports are estimates, not automatic inventory tracking.")


def disable_reminders(session, n):
    """Delete optional reminders and avoid leaving an active weekly AWS schedule."""
    check_stack_ownership(session, n)  # Confirm these named resources belong to ReceiptBot.
    lam = client(session, "lambda")
    events = client(session, "events")
    sns = client(session, "sns")
    rule = exists_aws(lambda: events.describe_rule(Name=n["rule"]),
                      ("ResourceNotFoundException",))
    if rule:
        ensure_owner(events.list_tags_for_resource(ResourceARN=rule["Arn"]).get("Tags", []),
                     n["prefix"], n["rule"])
        events.remove_targets(Rule=n["rule"], Ids=["ReceiptBotLambda"])
        events.delete_rule(Name=n["rule"])
    # Removing this Lambda permission is safe even if the rule no longer exists.
    if exists_aws(lambda: lam.get_function(FunctionName=n["function"]),
                  ("ResourceNotFoundException",)):
        try:
            lam.remove_permission(FunctionName=n["function"],
                                  StatementId=n["prefix"] + "-schedule")
        except ClientError as error:
            if not is_error(error, "ResourceNotFoundException"):
                raise
        update_reminder_env(lam, n["function"], None)
    topic_arn = f"arn:aws:sns:{n['region']}:{n['account']}:{n['topic']}"
    try:
        tag_list = sns.list_tags_for_resource(ResourceArn=topic_arn).get("Tags", [])
        ensure_owner(tag_list, n["prefix"], n["topic"])
        sns.delete_topic(TopicArn=topic_arn)
    except ClientError as error:
        if not is_error(error, "NotFound", "ResourceNotFound", "ResourceNotFoundException", "NotFoundException"):
            raise
    print("Weekly reminder schedule and email topic are disabled/deleted.")


def cmd_status(session, n):
    """Show exactly which pieces of this ReceiptBot stack exist in the account."""
    info = check_stack_ownership(session, n)
    for kind in ("bucket", "table", "function", "role"):
        print(f"{kind:10} {n[kind]:48} {'EXISTS' if info[kind] else 'absent'}")
    rule = exists_aws(lambda: client(session, "events").describe_rule(Name=n["rule"]),
                      ("ResourceNotFoundException",))
    print(f"weekly email rule: {'ENABLED' if rule and rule.get('State') == 'ENABLED' else 'not active'}")
    print("Lab 3 budget and any unrelated AWS resources remain outside this stack.")


def teardown(session, n):
    """Delete only tagged ReceiptBot resources, including user data, after explicit consent."""
    info = check_stack_ownership(session, n)  # Verify ownership BEFORE deleting anything.
    print("WARNING: TEARDOWN PERMANENTLY ERASES RECEIPT IMAGES AND SAVED EXPENSE RECORDS.")
    print("Only this named ReceiptBot stack is targeted; AWS Budgets is left untouched.")
    # Remove EventBridge/SNS first so no more weekly Lambda executions get scheduled.
    disable_reminders(session, n)
    lam = client(session, "lambda")
    logs = client(session, "logs")
    ddb = client(session, "dynamodb")
    s3 = client(session, "s3")
    iam = client(session, "iam")
    if info["bucket"]:
        # Stop new upload-triggered Lambda events before deleting the function.
        s3.put_bucket_notification_configuration(Bucket=n["bucket"], NotificationConfiguration={})
    if info["function"]:
        lam.delete_function(FunctionName=n["function"])
        print("Deleted Lambda function.")
    # Lambda's automatic log group can keep storage costs after function deletion.
    try:
        logs.delete_log_group(logGroupName=n["log"])
        print("Deleted CloudWatch log group.")
    except ClientError as error:
        if not is_error(error, "ResourceNotFoundException"):
            raise
    if info["table"]:
        ddb.delete_table(TableName=n["table"])
        ddb.get_waiter("table_not_exists").wait(TableName=n["table"])
        print("Deleted DynamoDB table and all purchase records.")
    if info["bucket"]:
        # Keep listing from the beginning while deleting; never skip keys due to page mutation.
        while True:
            page = s3.list_objects_v2(Bucket=n["bucket"], MaxKeys=1000)
            objects = [{"Key": o["Key"]} for o in page.get("Contents", [])]
            if not objects:
                break  # No objects remain, so S3 permits bucket deletion.
            result = s3.delete_objects(Bucket=n["bucket"],
                                       Delete={"Objects": objects, "Quiet": True})
            if result.get("Errors"):
                raise RuntimeError(f"Some S3 objects could not be deleted: {result['Errors']}")
        s3.delete_bucket(Bucket=n["bucket"])
        print("Deleted S3 bucket and receipt photos.")
    if info["role"]:
        # A partially failed deployment may not have attached both policies yet.
        try:
            iam.delete_role_policy(RoleName=n["role"], PolicyName=n["prefix"] + "-lambda-access")
        except ClientError as error:
            if not is_error(error, "NoSuchEntity"):
                raise
        try:
            iam.detach_role_policy(RoleName=n["role"],
                                   PolicyArn="arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole")
        except ClientError as error:
            if not is_error(error, "NoSuchEntity"):
                raise
        iam.delete_role(RoleName=n["role"])
        print("Deleted project IAM role and policies.")
    print("Teardown complete. Check AWS Billing for usage that has not appeared yet.")


def cli():
    """Define every student-facing command and all its documented options."""
    parser = argparse.ArgumentParser(
        description="ReceiptBot: CS446 low-cost AWS receipt bookkeeping and restocking",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Use demo first; deploy requires AWS credentials and can incur charges.")
    parser.add_argument("--region", default=os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", DEFAULT_REGION)),
                        help="AWS region; default us-east-1")
    parser.add_argument("--name", default=DEFAULT_NAME,
                        help="Project stack prefix (letters/digits/hyphens; default receiptbot-garcia)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="Offline sample without AWS or costs")
    commands.add_parser("budget-check", help="Check existing AWS Budgets and alerts")
    deploy_cmd = commands.add_parser("deploy", help="Create S3, DynamoDB, Lambda and IAM resources")
    deploy_cmd.add_argument("--budget-confirmed", action="store_true",
                            help="I verified my existing Lab 3 budget alert in AWS Billing")
    upload_cmd = commands.add_parser("upload", help="Upload a JPEG/PNG receipt photo")
    upload_cmd.add_argument("image", help="Path to photo, including extension")
    commands.add_parser("list", help="List uploaded receipts and processing/review flags")
    show_cmd = commands.add_parser("show", help="Inspect full OCR and item-level fields")
    show_cmd.add_argument("receipt_id", help="Full S3 receipt ID printed by list/upload")
    report_cmd = commands.add_parser("report", help="Create monthly itemized CSV report")
    report_cmd.add_argument("--month", default=date.today().strftime("%Y-%m"),
                            help="Receipt purchase month, for example 2026-11")
    report_cmd.add_argument("--output", help="CSV output path; default receiptbot-report-YYYY-MM.csv")
    reminders_cmd = commands.add_parser("reminders", help="Show recurring-item restocking estimates")
    reminders_cmd.add_argument("--as-of", help="Optional YYYY-MM-DD date for reports/testing")
    reminders_cmd.add_argument("--include-upcoming", action="store_true",
                               help="Show all tracked repeat items, including those not due yet")
    correct_cmd = commands.add_parser("correct", help="Correct an OCR record after reviewing a photo")
    correct_cmd.add_argument("receipt_id", help="Full receipt ID from the list command")
    correct_cmd.add_argument("--vendor", help="Corrected vendor name")
    correct_cmd.add_argument("--date", help="Corrected purchase date (YYYY-MM-DD or MM/DD/YYYY)")
    correct_cmd.add_argument("--total", help="Corrected overall receipt total")
    correct_cmd.add_argument("--category", choices=[*CATEGORY_KEYWORDS, "Other"],
                             help="Corrected expense category")
    correct_cmd.add_argument("--items-json", help="JSON file of line items (name, quantity, price)")
    retry_cmd = commands.add_parser("retry", help="Reprocess a receipt with status ERROR")
    retry_cmd.add_argument("receipt_id", help="Full receipt ID from the list command")
    enable_cmd = commands.add_parser("enable-reminders", help="Opt into weekly SNS email reminders")
    enable_cmd.add_argument("--email", required=True, help="Email address to confirm with SNS")
    commands.add_parser("disable-reminders", help="Delete weekly schedule and SNS email topic")
    commands.add_parser("status", help="Show AWS resources owned by this stack")
    remove_cmd = commands.add_parser("teardown", help="DELETE this demo stack and all its data")
    remove_cmd.add_argument("--yes-delete-everything", action="store_true",
                            help="Confirm permanent deletion of this project's S3 and DynamoDB data")
    return parser.parse_args()


def main():
    """Dispatch command-line actions with explicit cost and deletion guardrails."""
    args = cli()  # Parse and validate the input fields.
    if args.command == "demo":
        demo()  # Offline test intentionally does not create a boto3 session.
        return
    if not re.fullmatch(r"[a-z][a-z0-9-]{2,19}", args.name):
        raise ValueError("--name must be 3-20 lowercase characters, digits or hyphens, starting with a letter")
    if args.name.endswith("-"):
        raise ValueError("--name cannot end in a hyphen")
    if args.command == "deploy" and not args.budget_confirmed:
        raise ValueError("Before deploying, check your Lab 3 AWS budget alert, then add --budget-confirmed")
    if args.command == "teardown" and not args.yes_delete_everything:
        raise ValueError("Refusing deletion. Add --yes-delete-everything only when finished with the demo")
    require_aws()  # Only cloud operations require boto3 to be installed locally.
    session = boto3.Session(region_name=args.region)  # Reads your configured AWS CLI credentials.
    n = names(session, args.name)  # All resources are named within the same AWS account.
    if args.command == "budget-check":
        verify_budget(session, n)
    elif args.command == "deploy":
        deploy(session, n)
    elif args.command == "upload":
        cmd_upload(session, n, args.image)
    elif args.command == "list":
        cmd_list(session, n)
    elif args.command == "show":
        cmd_show(session, n, args.receipt_id)
    elif args.command == "report":
        cmd_report(session, n, args.month, args.output)
    elif args.command == "reminders":
        cmd_reminders(session, n, args.as_of, args.include_upcoming)
    elif args.command == "correct":
        cmd_correct(session, n, args)
    elif args.command == "retry":
        cmd_retry(session, n, args.receipt_id)
    elif args.command == "enable-reminders":
        enable_reminders(session, n, args.email)
    elif args.command == "disable-reminders":
        disable_reminders(session, n)
    elif args.command == "status":
        cmd_status(session, n)
    elif args.command == "teardown":
        teardown(session, n)


# Lambda imports this module without launching the CLI. Local CLI runs main below.
if __name__ == "__main__":
    try:
        main()  # All user commands enter here.
    except (ValueError, RuntimeError, ClientError, OSError, InvalidOperation) as failure:
        print(f"ERROR: {failure}", file=sys.stderr)  # Clear failure without an entire traceback.
        sys.exit(1)  # A nonzero exit code tells PowerShell/terminal the command failed.
