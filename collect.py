"""Read-only AWS account summary. Only Describe*, List* and Get* calls."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import boto3
from botocore.exceptions import ClientError

REGION = os.environ.get("YEARBOOK_REGION", "us-east-1")
DAY = 86400
# Caps keep the prompt small. Cost Explorer returns every service with cost.
# shortcut: first page of each API only, upgrade with paginators for big accounts.
MAX_EC2, MAX_SG, MAX_S3, MAX_LAMBDA = 8, 5, 6, 6


def safe(fn, *args):
    """One failing or denied source must not stop the rest."""
    try:
        return fn(*args)
    except Exception:
        return "unavailable"


def metric_values(cw, queries, start, end):
    """One GetMetricData call for every query, instead of one call per resource.

    queries is a list of (id, namespace, metric, dimensions, stat).
    Returns {id: [(timestamp, value), ...]}.
    """
    if not queries:  # an empty source is healthy, and the API rejects an empty query list
        return {}
    resp = cw.get_metric_data(
        MetricDataQueries=[{"Id": qid, "MetricStat": {
            "Metric": {"Namespace": ns, "MetricName": metric, "Dimensions": dims},
            "Period": DAY, "Stat": stat}, "ReturnData": True}
            for qid, ns, metric, dims, stat in queries],
        StartTime=start, EndTime=end)
    return {r["Id"]: list(zip(r["Timestamps"], r["Values"])) for r in resp["MetricDataResults"]}


def ec2_instances(ec2, cw, start, now):
    resp = ec2.describe_instances(Filters=[{"Name": "instance-state-name", "Values": ["running"]}])
    found = [i for r in resp["Reservations"] for i in r["Instances"]]
    # Cap before the metric calls: the 8 oldest on this page, not an arbitrary 8.
    found.sort(key=lambda i: i["LaunchTime"])
    found = found[:MAX_EC2]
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


def open_security_groups(ec2):
    out = []
    for sg in ec2.describe_security_groups()["SecurityGroups"]:
        for perm in sg["IpPermissions"]:
            v4 = [r["CidrIp"] for r in perm.get("IpRanges", [])]
            v6 = [r["CidrIpv6"] for r in perm.get("Ipv6Ranges", [])]
            if "0.0.0.0/0" in v4 or "::/0" in v6:
                out.append({"group": sg["GroupName"], "id": sg["GroupId"],
                            "port": perm.get("FromPort", "all")})
    return out[:MAX_SG]


def block_is_full(s3, name):
    try:
        cfg = s3.get_public_access_block(Bucket=name)["PublicAccessBlockConfiguration"]
    except ClientError as e:
        if e.response["Error"]["Code"] == "NoSuchPublicAccessBlockConfiguration":
            return False
        raise
    return all(cfg.get(k) for k in (
        "BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets"))


def s3_metric_queries(buckets):
    qs = []
    for n, name in enumerate(buckets):
        qs.append((f"objects{n}", "AWS/S3", "NumberOfObjects",
                   [{"Name": "BucketName", "Value": name},
                    {"Name": "StorageType", "Value": "AllStorageTypes"}], "Average"))
        qs.append((f"size{n}", "AWS/S3", "BucketSizeBytes",
                   [{"Name": "BucketName", "Value": name},
                    {"Name": "StorageType", "Value": "StandardStorage"}], "Average"))
    return qs


def s3_buckets(s3, cw, now):
    # shortcut: CloudWatch metrics of YEARBOOK_REGION only, buckets elsewhere show null.
    rows = s3.list_buckets()["Buckets"][:MAX_S3]
    got = safe(metric_values, cw, s3_metric_queries([r["Name"] for r in rows]),
               now - timedelta(days=3), now)
    points = got if isinstance(got, dict) else {}  # no CloudWatch means unknown, not 0

    def latest(qid):
        pts = points.get(qid) or []
        return int(max(pts, key=lambda p: p[0])[1]) if pts else None  # unknown, not 0

    return [{"name": r["Name"], "created": r["CreationDate"].isoformat(),
             "age_days": (now - r["CreationDate"]).days,
             "public_access_fully_blocked": safe(block_is_full, s3, r["Name"]),
             "objects": latest(f"objects{n}"),
             "size_bytes": latest(f"size{n}")}
            for n, r in enumerate(rows)]


def lambdas(lam, cw, start, now):
    kept = []
    for f in lam.list_functions()["Functions"][:MAX_LAMBDA]:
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
    # Cost Explorer lives in us-east-1, whatever YEARBOOK_REGION says.
    resp = ce.get_cost_and_usage(
        TimePeriod={"Start": (now - timedelta(days=30)).strftime("%Y-%m-%d"),
                    "End": now.strftime("%Y-%m-%d")},
        Granularity="MONTHLY", Metrics=["UnblendedCost"],
        GroupBy=[{"Type": "DIMENSION", "Key": "SERVICE"}])
    totals = {}
    for period in resp["ResultsByTime"]:
        for g in period["Groups"]:
            amount = float(g["Metrics"]["UnblendedCost"]["Amount"])
            totals[g["Keys"][0]] = totals.get(g["Keys"][0], 0) + amount
    rows = [{"service": s, "cost_usd_30d": round(c, 2)} for s, c in totals.items()]
    return sorted((r for r in rows if r["cost_usd_30d"] > 0), key=lambda r: -r["cost_usd_30d"])


def summarize(session):
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=14)
    clients = {
        "ec2": session.client("ec2", region_name=REGION),
        "cloudwatch": session.client("cloudwatch", region_name=REGION),
        "s3": session.client("s3", region_name=REGION),
        "lambda": session.client("lambda", region_name=REGION),
        "ce": session.client("ce", region_name="us-east-1"),
    }
    jobs = {
        "ec2_instances": (ec2_instances, clients["ec2"], clients["cloudwatch"], start, now),
        "open_security_groups": (open_security_groups, clients["ec2"]),
        "s3_buckets": (s3_buckets, clients["s3"], clients["cloudwatch"], now),
        "lambda_functions": (lambdas, clients["lambda"], clients["cloudwatch"], start, now),
        "services_by_cost": (service_costs, clients["ce"], now),
    }
    # The five readers are independent. Run them together.
    with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
        waiting = {key: ex.submit(safe, fn, *args) for key, (fn, *args) in jobs.items()}
        return {key: f.result() for key, f in waiting.items()}


if __name__ == "__main__":
    print(json.dumps(summarize(boto3.Session()), indent=2, default=str))
