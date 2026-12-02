"""Read-only AWS account summary. Only Describe*, List* and Get* calls."""
import json
from datetime import datetime, timedelta, timezone

import boto3
from botocore.exceptions import ClientError

REGION = "us-east-1"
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


def daily(cw, namespace, metric, dim, value, stat, start, end):
    resp = cw.get_metric_statistics(
        Namespace=namespace, MetricName=metric,
        Dimensions=[{"Name": dim, "Value": value}],
        StartTime=start, EndTime=end, Period=DAY, Statistics=[stat])
    return [p[stat] for p in resp["Datapoints"]]


def s3_metric(cw, bucket, metric, storage_type, now):
    """Latest daily value over the last 3 days, or None when CloudWatch has nothing."""
    # shortcut: reads us-east-1 only, buckets in other regions show null. Upgrade with a client per region.
    resp = cw.get_metric_statistics(
        Namespace="AWS/S3", MetricName=metric,
        Dimensions=[{"Name": "BucketName", "Value": bucket}, {"Name": "StorageType", "Value": storage_type}],
        StartTime=now - timedelta(days=3), EndTime=now, Period=DAY, Statistics=["Average"])
    points = resp["Datapoints"]
    return int(max(points, key=lambda p: p["Timestamp"])["Average"]) if points else None


def ec2_instances(session, start, now):
    ec2, cw = session.client("ec2", region_name=REGION), session.client("cloudwatch", region_name=REGION)
    resp = ec2.describe_instances(Filters=[{"Name": "instance-state-name", "Values": ["running"]}])
    out = []
    for r in resp["Reservations"]:
        for i in r["Instances"]:
            cpu = daily(cw, "AWS/EC2", "CPUUtilization", "InstanceId", i["InstanceId"], "Average", start, now)
            out.append({
                "id": i["InstanceId"], "type": i["InstanceType"],
                "launched": i["LaunchTime"].isoformat(),
                "age_days": (now - i["LaunchTime"]).days,
                "avg_cpu_14d": round(sum(cpu) / len(cpu), 1) if cpu else None})
    return out[:MAX_EC2]


def open_security_groups(session):
    ec2 = session.client("ec2", region_name=REGION)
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


def s3_buckets(session, now):
    s3, cw = session.client("s3", region_name=REGION), session.client("cloudwatch", region_name=REGION)

    def metric(name, *args):
        v = safe(s3_metric, cw, name, *args, now)
        return None if v == "unavailable" else v  # unknown, not 0

    return [{"name": b["Name"], "created": b["CreationDate"].isoformat(),
             "age_days": (now - b["CreationDate"]).days,
             "public_access_fully_blocked": safe(block_is_full, s3, b["Name"]),
             "objects": metric(b["Name"], "NumberOfObjects", "AllStorageTypes"),
             "size_bytes": metric(b["Name"], "BucketSizeBytes", "StandardStorage")}
            for b in s3.list_buckets()["Buckets"][:MAX_S3]]


def lambdas(session, start, now):
    lam, cw = session.client("lambda", region_name=REGION), session.client("cloudwatch", region_name=REGION)
    out = []
    for f in lam.list_functions()["Functions"][:MAX_LAMBDA]:
        inv = daily(cw, "AWS/Lambda", "Invocations", "FunctionName", f["FunctionName"], "Sum", start, now)
        modified = datetime.strptime(f["LastModified"], "%Y-%m-%dT%H:%M:%S.%f%z")
        out.append({"name": f["FunctionName"], "runtime": f.get("Runtime"),
                    "last_modified": f["LastModified"], "age_days": (now - modified).days,
                    "invocations_14d": int(sum(inv))})
    return out


def service_costs(session, now):
    ce = session.client("ce", region_name=REGION)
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
    return {
        "ec2_instances": safe(ec2_instances, session, start, now),
        "open_security_groups": safe(open_security_groups, session),
        "s3_buckets": safe(s3_buckets, session, now),
        "lambda_functions": safe(lambdas, session, start, now),
        "services_by_cost": safe(service_costs, session, now),
    }


if __name__ == "__main__":
    print(json.dumps(summarize(boto3.Session()), indent=2, default=str))
