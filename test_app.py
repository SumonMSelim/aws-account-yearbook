import json
import os
import tempfile
import unittest

from botocore.exceptions import (ClientError, EndpointConnectionError,
                                 NoCredentialsError, TokenRetrievalError)

import app


class StubClient:
    def __init__(self, fun):
        self.fun = fun
        self.kwargs = None

    def converse(self, **kwargs):
        self.kwargs = kwargs
        block = {"toolUse": {"name": "publish_yearbook", "input": self.fun}}
        return {"output": {"message": {"content": [block]}}}


class TruncatedClient:
    def converse(self, **kwargs):
        return {"stopReason": "max_tokens", "output": {"message": {"content": []}}}


class NullToolInputClient:
    def converse(self, **kwargs):
        return {"output": {"message": {"content": [
            {"toolUse": {"name": "publish_yearbook", "input": None}}]}}}


def ec2(id, age, cpu):
    return {"id": id, "age_days": age, "avg_cpu_14d": cpu}


def bucket(name, age, blocked=True, objects=1, size=None):
    return {"name": name, "age_days": age, "public_access_fully_blocked": blocked,
            "objects": objects, "size_bytes": size}


def fn(name, age=10, runs=5, runtime="python3.12"):
    return {"name": name, "age_days": age, "invocations_14d": runs, "runtime": runtime}


def cost(service, *months):
    months = [*months, *[0] * (12 - len(months))]
    return {"service": service, "cost_usd": round(sum(months), 2), "months": months}


SUMMARY = {
    "ec2_instances": [ec2("i-old", 200, 2.0), ec2("i-busy", 20, 40.0)],
    "open_security_groups": [{"group": "web", "id": "sg-1", "port": 22}],
    "s3_buckets": [bucket("big", 400, size=5 * 10**9), bucket("small", 5, size=1000),
                   bucket("empty", 50, objects=0), bucket("open", 60, blocked=False)],
    "lambda_functions": [fn("busy", runs=900), fn("sleepy", runs=0), fn("legacy", runtime="python3.9", runs=3)],
    "services_by_cost": [cost("EC2", 10, 20), cost("S3", 0.5)],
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
            "growth_spurt": "EC2", "most_improved": "EC2",
            "hardest_worker": "busy", "napper": "sleepy", "all_nighter": "i-old", "heavyweight": "big",
            "biggest_library": "big", "best_athlete": "i-busy", "troublemaker": "web (sg-1)"})

    def test_troublemaker_counts_findings(self):
        reasons = {s["key"]: s["fact"] for s in self.r["superlatives"]}
        self.assertEqual(reasons["troublemaker"], "1 finding on its record.")
        crowded = app.build_report({
            "s3_buckets": [bucket("single", 400, blocked=False)],
            "lambda_functions": [fn("double", age=400, runtime="python3.8")]})
        trouble = [s for s in crowded["superlatives"] if s["key"] == "troublemaker"][0]
        self.assertEqual((trouble["resource"], trouble["fact"]), ("double", "2 findings on its record."))

    def test_superlatives_skip_without_data(self):
        r = app.build_report({"s3_buckets": [bucket("b", 3)], "ec2_instances": "unavailable"})
        self.assertEqual([s["key"] for s in r["superlatives"]], ["senior", "freshman", "biggest_library"])

    def test_stats(self):
        st = self.r["stats"]
        self.assertEqual(st["counts"]["s3_buckets"], 4)
        self.assertEqual((st["spend_year_usd"], st["oldest_age_days"]), (30.5, 400))
        self.assertEqual(st["security_flags"], 2)  # one open sg rule + one unblocked bucket
        self.assertEqual((st["needs_a_look_count"], st["idle_count"]), (3, 3))
        self.assertEqual(st["s3_total_bytes"], 5 * 10**9 + 1000)
        tops = st["top_services"]
        self.assertEqual([t["service"] for t in tops], ["EC2", "S3"])
        self.assertEqual(st["top_month"], {"month": "February", "usd": 20})
        self.assertEqual(st["months"][:3], [{"month": "Jan", "usd": 10.5}, {"month": "Feb", "usd": 20},
                                            {"month": "Mar", "usd": 0}])

    def test_unavailable_sources_are_null_not_zero(self):
        st = app.build_report({
            "ec2_instances": "unavailable", "lambda_functions": "unavailable",
            "services_by_cost": "unavailable"})["stats"]
        self.assertIsNone(st["counts"]["ec2_instances"])
        self.assertIsNone(st["counts"]["lambda_functions"])
        self.assertIsNone(st["spend_year_usd"])
        self.assertIsNone(st["oldest_age_days"])
        self.assertIsNone(st["s3_total_bytes"])
        self.assertEqual(st["top_services"], [])
        self.assertEqual((st["security_flags"], st["needs_a_look_count"], st["idle_count"]), (0, 0, 0))

    def test_needs_a_look(self):
        self.assertEqual(ids(self.r, "needs_a_look"), {"web (sg-1)", "open", "legacy"})
        reasons = {i["resource"]: i["reason"] for i in self.r["groups"]["needs_a_look"]}
        self.assertIn("port 22", reasons["web (sg-1)"])
        self.assertIn("python3.9", reasons["legacy"])

    def test_unused_and_active(self):
        self.assertEqual(ids(self.r, "unused"), {"sleepy", "i-old", "empty"})
        self.assertEqual(ids(self.r, "active"), {"busy", "legacy", "i-busy", "big", "small", "open"})

    def test_runtime_rules(self):
        self.assertTrue(all(app.is_deprecated(r) for r in ("python3.9", "python3.7", "nodejs18.x", "nodejs16.x",
                                                       "python3.10", "nodejs20.x", "ruby3.2", "dotnet6", "dotnetcore3.1",
                                                       "java8", "go1.x", "provided.al2")))
        self.assertFalse(any(app.is_deprecated(r) for r in ("python3.11", "python3.12", "nodejs22.x", "java21", "java8.al2",
                                                        "ruby3.3", "dotnet10", "provided.al2023", None)))

    def test_verdicts(self):
        self.assertEqual(self.r["verdict"], "Summer school")
        homework = app.build_report({"lambda_functions": [fn("sleepy", runs=0)]})
        self.assertEqual(homework["verdict"], "Graduated, with homework")
        honors = app.build_report({"lambda_functions": [fn("busy")]})
        self.assertEqual(honors["verdict"], "Graduated with honors")


    def test_unread_sources_never_graduate(self):
        for summary in ({"ec2_instances": "unavailable"}, {"incomplete": ["Lambda functions in 1 region"]},
                        {"s3_buckets": [bucket("b", 3, blocked="unavailable")]}):
            r = app.build_report(summary)
            self.assertEqual(r["verdict"], "Incomplete", summary)
            self.assertEqual(len(r["unread"]), 1)
        # Costs do not change the grade, but the page still says they are missing.
        r = app.build_report({"services_by_cost": "unavailable"})
        self.assertEqual((r["verdict"], r["unread"]), ("Graduated with honors", ["costs"]))

    def test_old_bucket_is_not_a_finding(self):
        r = app.build_report({"s3_buckets": [bucket("busy", 900)]})
        self.assertEqual(r["groups"]["needs_a_look"], [])

    def awards(self, done, *costs):
        r = app.build_report({"services_by_cost": list(costs), "complete_months": done})
        return {s["key"]: (s["resource"], s["fact"]) for s in r["superlatives"]}

    def test_year_awards(self):
        got = self.awards(11, cost("EC2", *[10] * 12), cost("Bedrock", 0, 0, 1.2, 14, 14, 14, 14, 14, 14, 14, 14, 14),
                          cost("RDS", 30, 30, 0), cost("Tax", 90))
        self.assertEqual(got["transfer_student"], ("Bedrock", "Its first bill of 2026 came in March."))
        self.assertEqual(got["growth_spurt"], ("Bedrock", "Went from $1.20 in March to $14.00 in April."))
        self.assertEqual(got["most_improved"], ("RDS", "Fell from $30.00 in January to $0.00 in November."))
        self.assertEqual(got["big_spender"][0], "Bedrock")  # tax is on the bill but wins nothing

    def test_running_month_is_not_a_drop(self):
        self.assertNotIn("most_improved", self.awards(2, cost("EC2", 10, 10, 1)))

    def test_one_service_does_not_win_both_ends(self):
        self.assertEqual(set(self.awards(11, cost("Bedrock", *[1] * 12))), {"big_spender"})
        self.assertEqual(self.awards(0), {})

    def test_credits_that_cover_the_bill_show_zero_spend(self):
        self.assertEqual(app.build_report({"services_by_cost": []})["stats"]["spend_year_usd"], 0)

    def test_idle_only_function_is_no_hard_worker(self):
        keys = {s["key"] for s in app.build_report({"lambda_functions": [fn("a", runs=0)]})["superlatives"]}
        self.assertIn("napper", keys)
        self.assertNotIn("hardest_worker", keys)

    def test_cdk_deploy_helpers_are_not_idle(self):
        r = app.build_report({"lambda_functions": [
            fn("AppStack-CustomS3AutoDeleteObjectsCustomRes-Mf2", runs=0),
            fn("AppStack-CustomCDKBucketDeployment8693BB649-y8a", runs=0), fn("api")]})
        self.assertEqual((r["verdict"], r["groups"]["unused"]), ("Graduated with honors", []))
        self.assertIn("only runs on deploy", r["groups"]["active"][0]["reason"])
        r = app.build_report({"lambda_functions": [fn("AppStack-CustomerApi", runs=0)]})
        self.assertEqual(ids(r, "unused"), {"AppStack-CustomerApi"})

    def test_same_name_in_two_regions_stays_two_items(self):
        fns = [{**fn("api", runs=0), "region": r} for r in ("us-east-1", "eu-west-1")]
        r = app.build_report({"lambda_functions": fns})
        self.assertEqual([i["region"] for i in r["groups"]["unused"]], ["us-east-1", "eu-west-1"])

    def test_long_lists_are_capped_but_counted(self):
        r = app.build_report({"lambda_functions": [fn(f"f{i}", runs=0) for i in range(40)]})
        self.assertEqual((len(r["groups"]["unused"]), r["stats"]["idle_count"]), (app.MAX_ITEMS, 40))


class RouteTest(unittest.TestCase):
    def test_only_our_own_page_can_start_a_run(self):
        for host, origin in (("localhost:8000", "http://localhost:8000"), ("127.0.0.1:8000", None),
                             ("[::1]:8000", "http://[::1]:8000")):
            self.assertTrue(app.same_site(host, origin), host)
        for host, origin in (("localhost:8000", "https://evil.example"), ("evil.example:8000", "http://evil.example:8000"),
                             ("localhost:8000", "null"), (None, None)):
            self.assertFalse(app.same_site(host, origin), (host, origin))

    def test_pages_map_only_three_paths(self):
        self.assertEqual(app.PAGES, {"/": "index.html", "/privacy": "privacy.html", "/terms": "terms.html"})

    def test_icons_map_only_seven_files(self):
        names = ("ec2", "s3", "lambda", "cloudwatch", "cost-explorer", "bedrock", "vpc")
        self.assertEqual(app.ICONS, {f"/icons/{n}.svg": f"icons/{n}.svg" for n in names})
        self.assertNotIn("/icons/../app.py", app.ICONS)
        self.assertNotIn("/icons/unknown.svg", app.ICONS)

    def test_fonts_map_only_the_self_hosted_files(self):
        self.assertEqual(app.FONTS, {
            "/fonts/ibm-plex-mono-400.woff2": "fonts/ibm-plex-mono-400.woff2",
            "/fonts/ibm-plex-mono-500.woff2": "fonts/ibm-plex-mono-500.woff2"})


class YearbookTest(unittest.TestCase):
    def test_merge_ignores_unknown_keys_and_ids(self):
        svg = '<svg xmlns="http://www.w3.org/2000/svg"><rect width="2" height="2"/></svg>'
        fun = {"speech": "Hello.",
               "superlatives": [{"key": "senior", "quote": "I am old.", "portrait_svg": svg},
                                {"key": "ghost", "quote": "boo", "portrait_svg": svg}],
               "tips": [{"id": "unused:sleepy", "tip": "Delete me."}, {"id": "unused:ghost", "tip": "x"}]}
        out = app.make_yearbook(SUMMARY, StubClient(fun))
        self.assertEqual(out["speech"], "Hello.")
        by_key = {s["key"]: s for s in out["superlatives"]}
        self.assertNotIn("ghost", by_key)
        self.assertEqual((by_key["senior"]["quote"], by_key["senior"]["portrait_svg"]), ("I am old.", svg))
        self.assertEqual(by_key["napper"]["quote"], "")
        tips = {i["resource"]: i["tip"] for i in out["groups"]["unused"]}
        self.assertEqual(tips["sleepy"], "Delete me.")
        self.assertEqual(tips["i-old"], "")
        self.assertEqual(set(out), {"verdict", "unread", "notice", "speech", "stats", "superlatives", "groups", "model"})
        self.assertEqual(out["model"], app.MODEL_ID)


class ModelConfigTest(unittest.TestCase):
    def tearDown(self):
        import os
        os.environ.pop("TEXT_MODEL_ID", None)
        import importlib
        importlib.reload(app)

    def test_default_is_latest_opus(self):
        self.assertEqual(app.MODEL_ID, "us.anthropic.claude-opus-4-6-v1")

    def test_alias_and_raw_ids_resolve(self):
        import os
        import importlib
        for requested, expected in (
            ("sonnet", "us.anthropic.claude-sonnet-4-6"),
            ("Opus", "us.anthropic.claude-opus-4-6-v1"),
            ("opus-5-6", "us.anthropic.claude-opus-5-6"),
            ("haiku", "us.anthropic.claude-haiku-4-5-20251001-v1:0"),
            ("anthropic.claude-opus-4-6", "anthropic.claude-opus-4-6"),
            ("global.anthropic.claude-opus-5-6", "global.anthropic.claude-opus-5-6"),
        ):
            os.environ["TEXT_MODEL_ID"] = requested
            importlib.reload(app)
            self.assertEqual(app.MODEL_ID, expected, requested)

    def test_bad_model_output_falls_back(self):
        out = app.make_yearbook(SUMMARY, StubClient({"speech": 5, "superlatives": "x", "tips": [1, {"id": []}]}))
        self.assertEqual(out["speech"], "")
        self.assertEqual(out["superlatives"][0]["quote"], "")

    def test_portrait_svg_variants_are_cleaned(self):
        good = '<svg viewBox="0 0 10 10" xmlns="http://www.w3.org/2000/svg"><rect x="0" y="0" width="2" height="2"/></svg>'
        fenced = "```svg\n" + good + "\n```"
        no_xmlns = '<svg viewBox="0 0 10 10"><circle cx="1" cy="1" r="1"/></svg>'
        broken = "<svg><rect></svg></rect>"
        fun = {"speech": "", "tips": [], "superlatives": [
            {"key": "senior", "quote": "q", "portrait_svg": fenced},
            {"key": "freshman", "quote": "q", "portrait_svg": no_xmlns},
            {"key": "big_spender", "quote": "q", "portrait_svg": broken},
            {"key": "frugal", "quote": "q", "portrait_svg": "no svg here"},
        ]}
        out = app.make_yearbook(SUMMARY, StubClient(fun))
        got = {s["key"]: s["portrait_svg"] for s in out["superlatives"]}
        self.assertEqual(got["senior"], good)  # fence stripped, svg kept whole
        self.assertEqual(got["freshman"], no_xmlns.replace("<svg ", '<svg xmlns="http://www.w3.org/2000/svg" '))
        self.assertEqual(got["big_spender"], "")  # invalid XML falls back to initials
        self.assertEqual(got["frugal"], "")

    def test_claude_failure_still_prints_the_facts(self):
        def denied(**kwargs):
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Converse")
        blocked = StubClient({})
        blocked.converse = denied
        for client, hint in ((blocked, "IAM"), (TruncatedClient(), "Try again")):
            out = app.make_yearbook(SUMMARY, client)
            self.assertIn(hint, out["notice"])
            self.assertIsNone(out["model"])
            self.assertEqual(out["verdict"], "Summer school")
            self.assertTrue(out["superlatives"])

    def test_tool_use_without_input_falls_back(self):
        out = app.make_yearbook(SUMMARY, NullToolInputClient())
        self.assertEqual(out["speech"], "")
        self.assertEqual(out["superlatives"][0]["quote"], "")

    def test_verdict_sent_to_model(self):
        client = StubClient({"speech": "", "superlatives": [], "tips": []})
        app.make_yearbook({"lambda_functions": [fn("sleepy", runs=0)]}, client)
        sent = client.kwargs["messages"][0]["content"][0]["text"]
        self.assertIn("Verdict: Graduated, with homework", sent)
        self.assertIn("verdict", client.kwargs["system"][0]["text"])

    def test_dashes_removed_from_speech(self):
        fun = {"speech": "Good year \u2014 well done\u2014really\u2013truly.", "superlatives": [], "tips": []}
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


class AwsFilesTest(unittest.TestCase):
    def test_copy_keeps_a_renewed_login_until_the_source_is_newer(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst:
            def write(root, name, text, mtime):
                path = os.path.join(root, name)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w") as f:
                    f.write(text)
                os.utime(path, (mtime, mtime))

            def copied(name):
                with open(os.path.join(dst, name)) as f:
                    return f.read()

            token = "sso/cache/a.json"
            write(src, "config", "profile", 100)
            write(src, token, "first", 100)
            write(src, "cli/history.db", "private", 100)
            app.copy_aws_files(src, dst)
            self.assertEqual((copied("config"), copied(token)), ("profile", "first"))
            self.assertFalse(os.path.exists(os.path.join(dst, "cli")))

            write(dst, token, "renewed here", 200)
            app.copy_aws_files(src, dst)
            self.assertEqual(copied(token), "renewed here")

            write(src, token, "new sign-in", 300)
            app.copy_aws_files(src, dst)
            self.assertEqual(copied(token), "new sign-in")

    def test_no_aws_folder_is_fine(self):
        with tempfile.TemporaryDirectory() as dst:
            app.copy_aws_files(os.path.join(dst, "missing"), dst)
            self.assertEqual(os.listdir(dst), [])


class ErrorTest(unittest.TestCase):
    def test_friendly_error_messages(self):
        denied = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Op")
        throttled = ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow"}}, "Op")
        self.assertIn("IAM", app.friendly_error(denied))
        self.assertIn("throttled", app.friendly_error(throttled))
        self.assertIn("credentials", app.friendly_error(NoCredentialsError()))
        self.assertIn("sso login",
                      app.friendly_error(TokenRetrievalError(provider="sso", error_msg="expired")))
        self.assertIn("reach AWS", app.friendly_error(EndpointConnectionError(endpoint_url="x")))
        self.assertIn("Try again", app.friendly_error(app.ModelOutputError("Model stopped. Try again.")))
        self.assertEqual(app.friendly_error(ValueError("x")), "ValueError")


if __name__ == "__main__":
    unittest.main()
