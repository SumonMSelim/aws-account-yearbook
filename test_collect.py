import unittest
from datetime import datetime, timedelta, timezone

from botocore.exceptions import ClientError

import collect

T = datetime(2026, 1, 1, tzinfo=timezone.utc)


def denied(*args, **kwargs):
    raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "Op")


class Stub:
    """Client stub: methods come from a dict of name -> function or value."""
    def __init__(self, **methods):
        for name, m in methods.items():
            setattr(self, name, m if callable(m) else (lambda *a, _m=m, **k: _m))

    def get_paginator(self, op):
        def paginate(PaginationConfig=None, **kwargs):
            got = getattr(self, op)(**kwargs)
            return got if isinstance(got, list) else [got]  # a list is several pages
        return Stub(paginate=paginate)


class StubSession:
    def __init__(self, clients):
        self.clients = clients

    def client(self, name, region_name=None, **kwargs):
        c = self.clients[name]
        return c[region_name] if isinstance(c, dict) else c


def gmd_stub(values, calls=None):
    """CloudWatch stub for get_metric_data: {query_id: [daily values, oldest first]}."""
    def get_metric_data(**kwargs):
        results = []
        for q in kwargs["MetricDataQueries"]:
            vals = values.get(q["Id"], [])
            results.append({"Id": q["Id"], "Values": vals,
                            "Timestamps": [T + timedelta(days=i) for i in range(len(vals))]})
        if calls is not None:
            calls.append([q["Id"] for q in kwargs["MetricDataQueries"]])
        return {"MetricDataResults": results}
    return Stub(get_metric_data=get_metric_data)


VALUES = {"cpu0": [2.0, 4.0], "inv0": [5, 7],
          "objects0": [2, 4], "size0": [2, 4], "objects1": [2, 4], "size1": [2, 4]}


def month_cost(start, groups):
    return {"TimePeriod": {"Start": start}, "Groups": [
        {"Keys": k if isinstance(k, tuple) else (k, "Usage"), "Metrics": {"UnblendedCost": {"Amount": str(v)}}} for k, v in groups.items()]}


def blocks(on):
    return {"PublicAccessBlockConfiguration": {k: on for k in collect.BLOCKS}}


def make_session(ce=None, cw=None, lam=None, ec2=None, s3control=None, s3=None, regions=("us-east-1",)):
    ec2 = ec2 or Stub(
        describe_instances={"Reservations": [{"Instances": [
            {"InstanceId": "i-1", "InstanceType": "t3.micro", "LaunchTime": T}]}]},
        describe_security_groups={"SecurityGroups": [
            {"GroupName": "web", "GroupId": "sg-1", "IpPermissions": [
                {"FromPort": 22, "IpRanges": [{"CidrIp": "0.0.0.0/0"}], "Ipv6Ranges": []},
                {"FromPort": 443, "IpRanges": [{"CidrIp": "10.0.0.0/8"}], "Ipv6Ranges": []}]},
            {"GroupName": "v6", "GroupId": "sg-2", "IpPermissions": [
                {"FromPort": 8080, "IpRanges": [], "Ipv6Ranges": [{"CidrIpv6": "::/0"}]},
                {"FromPort": 80, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]},
                {"FromPort": 443, "ToPort": 443, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}]}]})
    for e in ec2.values() if isinstance(ec2, dict) else [ec2]:
        if not hasattr(e, "describe_regions"):
            e.describe_regions = lambda: {"Regions": [{"RegionName": r} for r in regions]}
    cw = cw or gmd_stub(VALUES)
    s3 = s3 or Stub(
        list_buckets={"Buckets": [{"Name": "open", "CreationDate": T, "BucketRegion": "us-east-1"},
                                  {"Name": "closed", "CreationDate": T, "BucketRegion": "us-east-1"}]},
        get_public_access_block=lambda Bucket: (
            {"PublicAccessBlockConfiguration": {k: True for k in (
                "BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")}}
            if Bucket == "closed" else
            (_ for _ in ()).throw(ClientError(
                {"Error": {"Code": "NoSuchPublicAccessBlockConfiguration", "Message": ""}}, "Get"))))
    lam = lam or Stub(list_functions={"Functions": [
        {"FunctionName": "fn", "Runtime": "python3.12", "LastModified": "2025-01-01T00:00:00.000+0000"}]})
    ce = ce or Stub(get_cost_and_usage={"ResultsByTime": [
        month_cost("2026-01-01", {"EC2": 4, "S3": 1.25}), month_cost("2026-02-01", {"EC2": 6.5})]})
    s3control = s3control or Stub(get_public_access_block=blocks(False))
    return StubSession({"ec2": ec2, "cloudwatch": cw, "s3": s3, "lambda": lam, "ce": ce, "s3control": s3control,
                        "sts": Stub(get_caller_identity={"Account": "123456789012"})})


class CollectTest(unittest.TestCase):
    def test_all_sources(self):
        s = collect.summarize(make_session())
        self.assertEqual(s["ec2_instances"][0]["avg_cpu_14d"], 3.0)
        self.assertEqual([g["port"] for g in s["open_security_groups"]], [22, 8080])  # 80 and 443 are web ports
        self.assertEqual({b["name"]: b["public_access_fully_blocked"] for b in s["s3_buckets"]},
                         {"open": False, "closed": True})
        self.assertEqual(s["lambda_functions"][0]["invocations_14d"], 12)
        self.assertEqual(s["services_by_cost"][0], {"service": "EC2", "cost_usd": 10.5, "months": [4.0, 6.5] + [0.0] * 10})

    def test_age_days(self):
        s = collect.summarize(make_session())
        expected = (datetime.now(timezone.utc) - T).days
        self.assertEqual(s["ec2_instances"][0]["age_days"], expected)
        self.assertEqual(s["s3_buckets"][0]["age_days"], expected)
        lam_age = (datetime.now(timezone.utc) - datetime(2025, 1, 1, tzinfo=timezone.utc)).days
        self.assertEqual(s["lambda_functions"][0]["age_days"], lam_age)

    def test_s3_metrics_latest_datapoint(self):
        b = collect.summarize(make_session())["s3_buckets"][0]
        self.assertEqual((b["objects"], b["size_bytes"]), (4, 4))

    def test_s3_metrics_null_when_missing(self):
        s = collect.summarize(make_session(cw=gmd_stub({})))
        self.assertEqual([(b["objects"], b["size_bytes"]) for b in s["s3_buckets"]], [(None, None)] * 2)

    def test_s3_metrics_survive_cloudwatch_failure(self):
        s = collect.summarize(make_session(cw=Stub(get_metric_data=denied)))
        self.assertEqual(s["s3_buckets"][0]["name"], "open")
        self.assertEqual([(b["objects"], b["size_bytes"]) for b in s["s3_buckets"]], [(None, None)] * 2)

    def test_every_page_and_batch_is_read(self):
        # 600 instances over two pages need two GetMetricData calls of at most 500 queries.
        page = lambda a, b: {"Reservations": [{"Instances": [
            {"InstanceId": f"i-{n}", "InstanceType": "t3.micro", "LaunchTime": T} for n in range(a, b)]}]}
        ec2 = Stub(describe_instances=[page(0, 400), page(400, 600)], describe_security_groups={"SecurityGroups": []})
        calls = []
        s = collect.summarize(make_session(ec2=ec2, cw=gmd_stub({}, calls)))
        self.assertEqual(len(s["ec2_instances"]), 600)
        self.assertEqual([len(c) for c in calls if c[0].startswith("cpu")], [500, 100])
        self.assertTrue(all(i["avg_cpu_14d"] is None for i in s["ec2_instances"]))

    def test_all_enabled_regions_are_read(self):
        s = collect.summarize(make_session(regions=("us-east-1", "eu-west-1")))
        self.assertEqual([f["region"] for f in s["lambda_functions"]], ["eu-west-1", "us-east-1"])
        self.assertEqual(s["incomplete"], [])

    def test_one_denied_region_is_reported_and_the_rest_kept(self):
        good = make_session().clients["lambda"]
        s = collect.summarize(make_session(lam={"us-east-1": good, "eu-west-1": Stub(list_functions=denied)},
                                           regions=("us-east-1", "eu-west-1")))
        self.assertEqual(len(s["lambda_functions"]), 1)
        self.assertEqual(s["incomplete"], ["Lambda functions in 1 region"])

    def test_region_list_denied_falls_back_and_says_so(self):
        ec2 = Stub(describe_instances={"Reservations": []}, describe_security_groups={"SecurityGroups": []},
                   describe_regions=denied)
        s = collect.summarize(make_session(ec2=ec2))
        self.assertEqual(s["incomplete"], ["every region except us-east-1"])

    def test_bucket_metrics_come_from_the_bucket_region(self):
        s3 = Stub(list_buckets={"Buckets": [{"Name": "eu", "CreationDate": T, "BucketRegion": "eu-west-1"}]},
                  get_public_access_block=blocks(True))
        cw = {"us-east-1": gmd_stub({}), "eu-west-1": gmd_stub({"objects0": [9], "size0": [90]})}
        b = collect.summarize(make_session(s3=s3, cw=cw, regions=tuple(cw)))["s3_buckets"][0]
        self.assertEqual((b["region"], b["objects"], b["size_bytes"]), ("eu-west-1", 9, 90))

    def test_account_public_access_block_covers_buckets(self):
        def state(s3control):
            return {b["name"]: b["public_access_fully_blocked"]
                    for b in collect.summarize(make_session(s3control=s3control))["s3_buckets"]}
        self.assertEqual(state(Stub(get_public_access_block=blocks(True))), {"open": True, "closed": True})
        # Account setting unreadable: the open bucket might still be covered, so unknown.
        self.assertEqual(state(Stub(get_public_access_block=denied)), {"open": "unavailable", "closed": True})

    def test_port_labels(self):
        for perm, label in (({"FromPort": 22, "ToPort": 22}, 22), ({"FromPort": 0, "ToPort": 65535}, "all"),
                            ({"IpProtocol": "-1"}, "all"), ({"FromPort": 20, "ToPort": 25}, "20-25"),
                            ({"IpProtocol": "icmp", "FromPort": 8, "ToPort": -1}, "ICMP")):
            self.assertEqual(collect.port_label(perm), label)

    def test_no_credentials_stops_the_run(self):
        session = make_session()
        session.clients["sts"] = Stub(get_caller_identity=denied)
        with self.assertRaises(ClientError):
            collect.summarize(session)

    def test_costs_follow_pages_and_stay_inside_the_year(self):
        asked = []

        def get(**kwargs):
            asked.append(kwargs)
            if "NextPageToken" in kwargs:
                return {"ResultsByTime": [month_cost("2026-03-01", {"EC2": 2})]}
            return {"NextPageToken": "x", "ResultsByTime": [month_cost("2026-01-01", {"EC2": 1})]}
        for now, end in ((datetime(2026, 12, 31, tzinfo=timezone.utc), "2026-12-31"),
                         (datetime(2027, 1, 9, tzinfo=timezone.utc), "2027-01-01")):
            rows = collect.service_costs(Stub(get_cost_and_usage=get), now)["services"]
            self.assertEqual((rows[0]["cost_usd"], rows[0]["months"][:3]), (3, [1, 0, 2]))
            self.assertEqual(asked[-1]["TimePeriod"], {"Start": "2026-01-01", "End": end})

    def test_empty_sources_stay_empty_not_unavailable(self):
        # No instances at all: GetMetricData must not be called with an empty query list.
        empty_ec2 = Stub(describe_instances={"Reservations": []},
                         describe_security_groups={"SecurityGroups": []})
        calls = []
        s = collect.summarize(make_session(ec2=empty_ec2, cw=gmd_stub({}, calls),
                                           lam=Stub(list_functions={"Functions": []})))
        self.assertEqual(s["ec2_instances"], [])
        self.assertEqual(s["lambda_functions"], [])
        self.assertNotIn("unavailable", s.values())
        self.assertEqual([c for c in calls if c and c[0].startswith("cpu")], [])

    def test_one_bad_lambda_does_not_kill_the_rest(self):
        lam = Stub(list_functions={"Functions": [
            {"FunctionName": "good", "Runtime": "python3.12", "LastModified": "2025-01-01T00:00:00.000+0000"},
            {"FunctionName": "bad", "Runtime": "python3.12", "LastModified": "not-a-date"}]})
        s = collect.summarize(make_session(lam=lam))
        self.assertEqual([f["name"] for f in s["lambda_functions"]], ["good"])
        self.assertEqual(s["lambda_functions"][0]["invocations_14d"], 12)

    def test_all_cost_services_with_cost(self):
        groups = {**{f"svc{i}": i + 1 for i in range(8)}, "free": 0}
        ce = Stub(get_cost_and_usage={"ResultsByTime": [month_cost("2026-01-01", groups)]})
        costs = collect.summarize(make_session(ce=ce))["services_by_cost"]
        self.assertEqual(len(costs), 8)
        self.assertEqual(costs[0]["service"], "svc7")

    def test_credits_do_not_hide_the_cost(self):
        ce = Stub(get_cost_and_usage={"ResultsByTime": [month_cost("2026-01-01", {"RDS": 40, ("RDS", "Credit"): -39.5})]})
        s = collect.summarize(make_session(ce=ce))
        self.assertEqual((s["services_by_cost"][0]["cost_usd"], s["credits_usd"]), (40, 39.5))

    def test_denied_source_is_unavailable(self):
        s = collect.summarize(make_session(ce=Stub(get_cost_and_usage=denied)))
        self.assertEqual(s["services_by_cost"], "unavailable")
        self.assertEqual(len(s["ec2_instances"]), 1)


if __name__ == "__main__":
    unittest.main()
