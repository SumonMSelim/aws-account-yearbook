"""Read-only AWS account summary. Only Describe*, List* and Get* calls."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

# Empty means every region enabled in the account.
ONLY_REGION = os.environ.get("YEARBOOK_REGION", "").strip()
HOME = "us-east-1"  # Cost Explorer and the S3 bucket list are served from here
YEAR = 2026  # this edition always covers the same calendar year, also when run in January
DAY = 86400
MAX_QUERIES = 500  # GetMetricData limit per call
WEB_PORTS = (80, 443)  # open to everyone is normal for a public website
BLOCKS = ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")
BOTO_CONFIG = Config(connect_timeout=5, read_timeout=30,
                     retries={"mode": "standard", "total_max_attempts": 3})


def safe(fn, *args):
    """One failing or denied source must not stop the rest."""
    try:
        return fn(*args)
    except Exception:
        return "unavailable"


def pages(client, op, key, **kwargs):
    return [x for page in client.get_paginator(op).paginate(**kwargs) for x in page.get(key, [])]


def metric_values(cw, queries, start, end):
    """Batched GetMetricData, instead of one call per resource.

    queries is a list of (id, namespace, metric, dimensions, stat).
    Returns {id: [(timestamp, value), ...]}.
    """
    out = {}
    for at in range(0, len(queries), MAX_QUERIES):
        for r in pages(cw, "get_metric_data", "MetricDataResults", MetricDataQueries=[
                {"Id": qid, "MetricStat": {
                    "Metric": {"Namespace": ns, "MetricName": metric, "Dimensions": dims},
                    "Period": DAY, "Stat": stat}, "ReturnData": True}
                for qid, ns, metric, dims, stat in queries[at:at + MAX_QUERIES]],
                StartTime=start, EndTime=end):
            out.setdefault(r["Id"], []).extend(zip(r["Timestamps"], r["Values"]))
    return out


def ec2_instances(ec2, cw, start, now):
    found = [i for r in pages(ec2, "describe_instances", "Reservations", Filters=[
        {"Name": "instance-state-name", "Values": ["running"]}]) for i in r["Instances"]]
    points = metric_values(cw, [
        (f"cpu{n}", "AWS/EC2", "CPUUtilization", [{"Name": "InstanceId", "Value": i["InstanceId"]}], "Average")
        for n, i in enumerate(found)], start, now)
    out = []
    for n, i in enumerate(found):
        cpu = [v for _, v in points.get(f"cpu{n}", [])]
        out.append({
            "id": i["InstanceId"], "type": i["InstanceType"],
            "launched": i["LaunchTime"].isoformat(),
            "age_days": (now - i["LaunchTime"]).days,
            "avg_cpu_14d": round(sum(cpu) / len(cpu), 1) if cpu else None})
    return out


def port_label(perm):
    if perm.get("IpProtocol") in ("icmp", "icmpv6"):  # FromPort is a message type here, not a port
        return "ICMP"
    first, last = perm.get("FromPort", -1), perm.get("ToPort", perm.get("FromPort", -1))
    if first == -1 or (first, last) == (0, 65535):
        return "all"
    return first if first == last else f"{first}-{last}"


def open_security_groups(ec2):
    out = []
    for sg in pages(ec2, "describe_security_groups", "SecurityGroups"):
        for perm in sg["IpPermissions"]:
            v4 = [r["CidrIp"] for r in perm.get("IpRanges", [])]
            v6 = [r["CidrIpv6"] for r in perm.get("Ipv6Ranges", [])]
            if ("0.0.0.0/0" in v4 or "::/0" in v6) and port_label(perm) not in WEB_PORTS:
                out.append({"group": sg["GroupName"], "id": sg["GroupId"], "port": port_label(perm)})
    return out


def public_blocks(client, **target):
    """The set of public access blocks that are on, for one bucket or the whole account."""
    try:
        cfg = client.get_public_access_block(**target)["PublicAccessBlockConfiguration"]
    except ClientError as e:
        if e.response["Error"]["Code"] == "NoSuchPublicAccessBlockConfiguration":
            return set()
        raise
    return {k for k in BLOCKS if cfg.get(k)}


def block_is_full(s3, name, account_blocks):
    """AWS applies the stricter of the account and bucket settings, so either one counts."""
    known = account_blocks if isinstance(account_blocks, set) else set()
    if len(known) == len(BLOCKS):
        return True
    if len(known | public_blocks(s3, Bucket=name)) == len(BLOCKS):
        return True
    # An unreadable account setting could still cover the gap: unknown, not False.
    return False if isinstance(account_blocks, set) else "unavailable"


def s3_metric_queries(buckets):
    qs = []
    for n, name in buckets:
        qs.append((f"objects{n}", "AWS/S3", "NumberOfObjects",
                   [{"Name": "BucketName", "Value": name},
                    {"Name": "StorageType", "Value": "AllStorageTypes"}], "Average"))
        # shortcut: S3 Standard only, add the other storage types if colder data matters.
        qs.append((f"size{n}", "AWS/S3", "BucketSizeBytes",
                   [{"Name": "BucketName", "Value": name},
                    {"Name": "StorageType", "Value": "StandardStorage"}], "Average"))
    return qs


def s3_buckets(s3, s3control, account, cws, now):
    """cws maps region -> CloudWatch client. A bucket's metrics live in its own region."""
    # S3 only returns BucketRegion when the request sets a page size.
    rows = pages(s3, "list_buckets", "Buckets", PaginationConfig={"PageSize": 1000})
    if ONLY_REGION:
        rows = [r for r in rows if r.get("BucketRegion", ONLY_REGION) == ONLY_REGION]
    account_blocks = safe(lambda: public_blocks(s3control, AccountId=account))
    points = {}
    for region, cw in cws.items():
        here = [(n, r["Name"]) for n, r in enumerate(rows) if r.get("BucketRegion") == region]
        got = safe(metric_values, cw, s3_metric_queries(here), now - timedelta(days=3), now)
        points.update(got if isinstance(got, dict) else {})  # no CloudWatch means unknown, not 0
    with ThreadPoolExecutor(max_workers=10) as ex:
        blocked = list(ex.map(lambda r: safe(block_is_full, s3, r["Name"], account_blocks), rows))

    def latest(qid):
        pts = points.get(qid) or []
        return int(max(pts, key=lambda p: p[0])[1]) if pts else None  # unknown, not 0

    return [{"name": r["Name"], "region": r.get("BucketRegion", ""),
             "created": r["CreationDate"].isoformat(),
             "age_days": (now - r["CreationDate"]).days,
             "public_access_fully_blocked": blocked[n],
             "objects": latest(f"objects{n}"),
             "size_bytes": latest(f"size{n}")}
            for n, r in enumerate(rows)]


def lambdas(lam, cw, start, now):
    kept = []
    for f in pages(lam, "list_functions", "Functions"):
        try:
            modified = datetime.strptime(f["LastModified"], "%Y-%m-%dT%H:%M:%S.%f%z")
        except (KeyError, ValueError):
            continue  # one odd function must not lose the rest
        kept.append((f, modified))
    points = metric_values(cw, [
        (f"inv{n}", "AWS/Lambda", "Invocations", [{"Name": "FunctionName", "Value": f["FunctionName"]}], "Sum")
        for n, (f, _) in enumerate(kept)], start, now)
    out = []
    for n, (f, modified) in enumerate(kept):
        inv = [v for _, v in points.get(f"inv{n}", [])]
        out.append({"name": f["FunctionName"], "runtime": f.get("Runtime"),
                    "last_modified": f["LastModified"], "age_days": (now - modified).days,
                    "invocations_14d": int(sum(inv))})
    return out


def service_costs(ce, now):
    """Cost of each service per month of YEAR before credits, highest total first, and the credits.

    Credits are kept apart: netted in, they make an expensive account look free.
    """
    query = {
        "TimePeriod": {"Start": f"{YEAR}-01-01",
                       "End": min(now.strftime("%Y-%m-%d"), f"{YEAR + 1}-01-01")},
        "Granularity": "MONTHLY", "Metrics": ["UnblendedCost"],
        "GroupBy": [{"Type": "DIMENSION", "Key": "SERVICE"}, {"Type": "DIMENSION", "Key": "RECORD_TYPE"}]}
    months, credits = {}, 0.0
    while True:  # boto3 has no paginator for this call
        resp = ce.get_cost_and_usage(**query)
        for period in resp["ResultsByTime"]:
            month = int(period["TimePeriod"]["Start"][5:7]) - 1
            for g in period["Groups"]:
                service, kind = g["Keys"]
                amount = float(g["Metrics"]["UnblendedCost"]["Amount"])
                if kind == "Credit":
                    credits -= amount
                else:
                    months.setdefault(service, [0.0] * 12)[month] += amount
        if not resp.get("NextPageToken"):
            break
        query["NextPageToken"] = resp["NextPageToken"]
    # Not rounded here: rounding every service first makes the yearly total drift by cents.
    rows = sorted(({"service": s, "cost_usd": sum(m), "months": m} for s, m in months.items() if any(m)),
                  key=lambda r: -r["cost_usd"])
    return {"services": rows, "credits_usd": round(credits, 2)}


def enabled_regions(ec2):
    return sorted(r["RegionName"] for r in ec2.describe_regions()["Regions"])


def summarize(session):
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=14)

    def client(name, region):
        return session.client(name, region_name=region, config=BOTO_CONFIG)

    # Not wrapped in safe(): with no working credentials there is no yearbook to print.
    account = client("sts", ONLY_REGION or HOME).get_caller_identity()["Account"]
    incomplete = []
    regions = [ONLY_REGION] if ONLY_REGION else safe(enabled_regions, client("ec2", HOME))
    if regions == "unavailable":
        regions = [HOME]
        incomplete.append(f"every region except {HOME}")

    # Creating clients is not thread safe, so make them all before the pool starts.
    ec2s, cws, lams = ({r: client(name, r) for r in regions} for name in ("ec2", "cloudwatch", "lambda"))
    regional = {
        "ec2_instances": ("EC2 instances", lambda r: ec2_instances(ec2s[r], cws[r], start, now)),
        "open_security_groups": ("security groups", lambda r: open_security_groups(ec2s[r])),
        "lambda_functions": ("Lambda functions", lambda r: lambdas(lams[r], cws[r], start, now)),
    }
    s3, s3control, ce = client("s3", ONLY_REGION or HOME), client("s3control", ONLY_REGION or HOME), client("ce", HOME)
    with ThreadPoolExecutor(max_workers=20) as ex:
        buckets = ex.submit(safe, s3_buckets, s3, s3control, account, cws, now)
        costs = ex.submit(safe, service_costs, ce, now)
        waiting = {key: {r: ex.submit(safe, fn, r) for r in regions} for key, (_, fn) in regional.items()}
        summary = {"s3_buckets": buckets.result(), "services_by_cost": costs.result()}
        if isinstance(costs.result(), dict):
            summary["services_by_cost"] = costs.result()["services"]
            summary["credits_usd"] = costs.result()["credits_usd"]
        for key, by_region in waiting.items():
            got = {r: f.result() for r, f in by_region.items()}
            read = {r: rows for r, rows in got.items() if rows != "unavailable"}
            summary[key] = [{**row, "region": r} for r, rows in read.items() for row in rows] if read else "unavailable"
            missed = len(got) - len(read)
            if read and missed:
                incomplete.append(f"{regional[key][0]} in {missed} region{'' if missed == 1 else 's'}")
    summary["incomplete"] = incomplete
    summary["complete_months"] = 12 if now.year > YEAR else now.month - 1
    return summary


if __name__ == "__main__":
    print(json.dumps(summarize(boto3.Session()), indent=2, default=str))
