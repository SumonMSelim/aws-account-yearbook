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


class StubSession:
    def __init__(self, clients):
        self.clients = clients

    def client(self, name, **kwargs):
        return self.clients[name]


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


def make_session(ce=None, cw=None, lam=None, ec2=None):
    ec2 = ec2 or Stub(
        describe_instances={"Reservations": [{"Instances": [
            {"InstanceId": "i-1", "InstanceType": "t3.micro", "LaunchTime": T}]}]},
        describe_security_groups={"SecurityGroups": [
            {"GroupName": "web", "GroupId": "sg-1", "IpPermissions": [
                {"FromPort": 22, "IpRanges": [{"CidrIp": "0.0.0.0/0"}], "Ipv6Ranges": []},
                {"FromPort": 443, "IpRanges": [{"CidrIp": "10.0.0.0/8"}], "Ipv6Ranges": []}]},
            {"GroupName": "v6", "GroupId": "sg-2", "IpPermissions": [
                {"FromPort": 80, "IpRanges": [], "Ipv6Ranges": [{"CidrIpv6": "::/0"}]}]}]})
    cw = cw or gmd_stub(VALUES)
    s3 = Stub(
        list_buckets={"Buckets": [{"Name": "open", "CreationDate": T}, {"Name": "closed", "CreationDate": T}]},
        get_public_access_block=lambda Bucket: (
            {"PublicAccessBlockConfiguration": {k: True for k in (
                "BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")}}
            if Bucket == "closed" else
            (_ for _ in ()).throw(ClientError(
                {"Error": {"Code": "NoSuchPublicAccessBlockConfiguration", "Message": ""}}, "Get"))))
    lam = lam or Stub(list_functions={"Functions": [
        {"FunctionName": "fn", "Runtime": "python3.12", "LastModified": "2025-01-01T00:00:00.000+0000"}]})
    ce = ce or Stub(get_cost_and_usage={"ResultsByTime": [{"Groups": [
        {"Keys": ["EC2"], "Metrics": {"UnblendedCost": {"Amount": "10.5"}}},
        {"Keys": ["S3"], "Metrics": {"UnblendedCost": {"Amount": "1.25"}}}]}]})
    return StubSession({"ec2": ec2, "cloudwatch": cw, "s3": s3, "lambda": lam, "ce": ce})


class CollectTest(unittest.TestCase):
    def test_all_sources(self):
        s = collect.summarize(make_session())
        self.assertEqual(s["ec2_instances"][0]["avg_cpu_14d"], 3.0)
        self.assertEqual([g["port"] for g in s["open_security_groups"]], [22, 80])
        self.assertEqual({b["name"]: b["public_access_fully_blocked"] for b in s["s3_buckets"]},
                         {"open": False, "closed": True})
        self.assertEqual(s["lambda_functions"][0]["invocations_14d"], 12)
        self.assertEqual(s["services_by_cost"][0], {"service": "EC2", "cost_usd_30d": 10.5})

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

    def test_ec2_cap_keeps_oldest_and_one_metric_call(self):
        # 10 instances, one day older each. Only the 8 oldest may reach CloudWatch.
        instances = [{"InstanceId": f"i-{n}", "InstanceType": "t3.micro",
                      "LaunchTime": T - timedelta(days=n)} for n in range(10)]
        ec2 = Stub(describe_instances={"Reservations": [{"Instances": instances}]},
                   describe_security_groups={"SecurityGroups": []})
        calls = []
        s = collect.summarize(make_session(ec2=ec2, cw=gmd_stub({}, calls)))
        out = s["ec2_instances"]
        self.assertEqual([i["id"] for i in out], [f"i-{n}" for n in range(9, 1, -1)])
        cpu_calls = [c for c in calls if c and c[0].startswith("cpu")]
        self.assertEqual(cpu_calls, [[f"cpu{n}" for n in range(8)]])
        self.assertTrue(all(i["avg_cpu_14d"] is None for i in out))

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
        groups = [{"Keys": [f"svc{i}"], "Metrics": {"UnblendedCost": {"Amount": str(i + 1)}}} for i in range(8)]
        groups.append({"Keys": ["free"], "Metrics": {"UnblendedCost": {"Amount": "0"}}})
        ce = Stub(get_cost_and_usage={"ResultsByTime": [{"Groups": groups}]})
        costs = collect.summarize(make_session(ce=ce))["services_by_cost"]
        self.assertEqual(len(costs), 8)
        self.assertEqual(costs[0]["service"], "svc7")

    def test_denied_source_is_unavailable(self):
        s = collect.summarize(make_session(ce=Stub(get_cost_and_usage=denied)))
        self.assertEqual(s["services_by_cost"], "unavailable")
        self.assertEqual(len(s["ec2_instances"]), 1)


if __name__ == "__main__":
    unittest.main()
