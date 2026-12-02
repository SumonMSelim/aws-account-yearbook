import json
import unittest

import app


class StubClient:
    def __init__(self, fun):
        self.fun = fun
        self.kwargs = None

    def converse(self, **kwargs):
        self.kwargs = kwargs
        block = {"toolUse": {"name": "publish_yearbook", "input": self.fun}}
        return {"output": {"message": {"content": [block]}}}


def ec2(id, age, cpu):
    return {"id": id, "age_days": age, "avg_cpu_14d": cpu}


def bucket(name, age, blocked=True, objects=1, size=None):
    return {"name": name, "age_days": age, "public_access_fully_blocked": blocked,
            "objects": objects, "size_bytes": size}


def fn(name, age=10, runs=5, runtime="python3.12"):
    return {"name": name, "age_days": age, "invocations_14d": runs, "runtime": runtime}


SUMMARY = {
    "ec2_instances": [ec2("i-old", 200, 2.0), ec2("i-busy", 20, 40.0)],
    "open_security_groups": [{"group": "web", "id": "sg-1", "port": 22}],
    "s3_buckets": [bucket("big", 400, size=5 * 10**9), bucket("small", 5, size=1000),
                   bucket("empty", 50, objects=0), bucket("open", 60, blocked=False)],
    "lambda_functions": [fn("busy", runs=900), fn("sleepy", runs=0), fn("legacy", runtime="python3.9", runs=3)],
    "services_by_cost": [{"service": "EC2", "cost_usd_30d": 30.0}, {"service": "S3", "cost_usd_30d": 0.5}],
}


def ids(report, group):
    return {i["resource"] for i in report["groups"][group]}


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.r = app.build_report(SUMMARY)
        self.sup = {s["key"]: s["resource"] for s in self.r["superlatives"]}

    def test_superlatives(self):
        self.assertEqual(self.sup, {
            "senior": "big", "freshman": "small", "big_spender": "EC2", "frugal": "S3",
            "hardest_worker": "busy", "napper": "sleepy", "all_nighter": "i-old", "heavyweight": "big"})

    def test_superlatives_skip_without_data(self):
        r = app.build_report({"s3_buckets": [bucket("b", 3)], "ec2_instances": "unavailable"})
        self.assertEqual([s["key"] for s in r["superlatives"]], ["senior", "freshman"])

    def test_stats(self):
        st = self.r["stats"]
        self.assertEqual(st["counts"]["s3_buckets"], 4)
        self.assertEqual((st["ec2_running"], st["spend_30d_usd"], st["oldest_age_days"]), (2, 30.5, 400))

    def test_needs_a_look(self):
        self.assertEqual(ids(self.r, "needs_a_look"), {"web (sg-1)", "open", "legacy", "big"})
        reasons = {i["resource"]: i["reason"] for i in self.r["groups"]["needs_a_look"]}
        self.assertIn("port 22", reasons["web (sg-1)"])
        self.assertIn("python3.9", reasons["legacy"])
        self.assertIn("400 days", reasons["big"])

    def test_unused_and_active(self):
        self.assertEqual(ids(self.r, "unused"), {"sleepy", "i-old", "empty"})
        self.assertEqual(ids(self.r, "active"), {"busy", "legacy", "i-busy", "big", "small", "open"})

    def test_runtime_rules(self):
        self.assertTrue(all(app.is_deprecated(r) for r in ("python3.9", "python3.7", "nodejs18.x", "nodejs16.x")))
        self.assertFalse(any(app.is_deprecated(r) for r in ("python3.10", "python3.12", "nodejs20.x", "java21", None)))

    def test_verdicts(self):
        self.assertEqual(self.r["verdict"], "Summer school")
        homework = app.build_report({"lambda_functions": [fn("sleepy", runs=0)]})
        self.assertEqual(homework["verdict"], "Graduated, with homework")
        honors = app.build_report({"lambda_functions": [fn("busy")]})
        self.assertEqual(honors["verdict"], "Graduated with honors")


class RouteTest(unittest.TestCase):
    def test_pages_map_only_three_paths(self):
        self.assertEqual(app.PAGES, {"/": "index.html", "/privacy": "privacy.html", "/terms": "terms.html"})

    def test_icons_map_only_seven_files(self):
        names = ("ec2", "s3", "lambda", "cloudwatch", "cost-explorer", "bedrock", "vpc")
        self.assertEqual(app.ICONS, {f"/icons/{n}.svg": f"icons/{n}.svg" for n in names})
        self.assertNotIn("/icons/../app.py", app.ICONS)
        self.assertNotIn("/icons/unknown.svg", app.ICONS)


class YearbookTest(unittest.TestCase):
    def test_merge_ignores_unknown_keys_and_ids(self):
        fun = {"speech": "Hello.",
               "superlatives": [{"key": "senior", "quote": "I am old.", "portrait_svg": "<svg/>"},
                                {"key": "ghost", "quote": "boo", "portrait_svg": "<svg/>"}],
               "tips": [{"id": "unused:sleepy", "tip": "Delete me."}, {"id": "unused:ghost", "tip": "x"}]}
        out = app.make_yearbook(SUMMARY, StubClient(fun))
        self.assertEqual(out["speech"], "Hello.")
        by_key = {s["key"]: s for s in out["superlatives"]}
        self.assertNotIn("ghost", by_key)
        self.assertEqual((by_key["senior"]["quote"], by_key["senior"]["portrait_svg"]), ("I am old.", "<svg/>"))
        self.assertEqual(by_key["napper"]["quote"], "")
        tips = {i["resource"]: i["tip"] for i in out["groups"]["unused"]}
        self.assertEqual(tips["sleepy"], "Delete me.")
        self.assertEqual(tips["i-old"], "")
        self.assertEqual(set(out), {"verdict", "speech", "stats", "superlatives", "groups"})

    def test_bad_model_output_falls_back(self):
        out = app.make_yearbook(SUMMARY, StubClient({"speech": 5, "superlatives": "x", "tips": [1, {"id": []}]}))
        self.assertEqual(out["speech"], "")
        self.assertEqual(out["superlatives"][0]["quote"], "")

    def test_verdict_sent_to_model(self):
        client = StubClient({"speech": "", "superlatives": [], "tips": []})
        app.make_yearbook({"lambda_functions": [fn("sleepy", runs=0)]}, client)
        sent = client.kwargs["messages"][0]["content"][0]["text"]
        self.assertIn("Verdict: Graduated, with homework", sent)
        self.assertIn("verdict", client.kwargs["system"][0]["text"])

    def test_dashes_removed_from_speech(self):
        fun = {"speech": "Good year \u2014 well done\u2014really \u2013 truly.", "superlatives": [], "tips": []}
        out = app.make_yearbook(SUMMARY, StubClient(fun))
        self.assertEqual(out["speech"], "Good year, well done, really, truly.")

    def test_account_ids_masked_before_model_and_in_response(self):
        summary = {"s3_buckets": [bucket("logs-123456789012", 3)]}
        client = StubClient({"speech": "Account 123456789012 did well.", "superlatives": [], "tips": []})
        out = app.make_yearbook(summary, client)
        self.assertNotIn("123456789012", json.dumps(client.kwargs["messages"]))
        self.assertNotIn("123456789012", json.dumps(out))
        self.assertIn("************", json.dumps(out))
        self.assertEqual(client.kwargs["toolConfig"]["toolChoice"], {"tool": {"name": "publish_yearbook"}})


if __name__ == "__main__":
    unittest.main()
