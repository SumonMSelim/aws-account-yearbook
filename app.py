"""Yearbook server: GET / (and /privacy, /terms) serve the pages, POST /yearbook returns the yearbook.

Code decides every fact and every group (build_report). Claude only adds the fun.
"""
import calendar
import glob
import json
import os
import re
import shutil
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import (BotoCoreError, ClientError, EndpointConnectionError,
                                 NoCredentialsError, PartialCredentialsError,
                                 ProfileNotFound, TokenRetrievalError)

import collect

# Where the Claude call runs. The model aliases below are US profiles, so change both together.
BEDROCK_REGION = os.environ.get("BEDROCK_REGION", "").strip() or "us-east-1"
# TEXT_MODEL_ID takes a friendly name (opus, sonnet, haiku, ...) or any Bedrock model
# or inference-profile id. Anything else is passed through as-is. Default: latest Opus.
# The newest Opus line (5.6) is gated to eligible accounts, so the default is the
# newest one that runs everywhere; opus-5-6 is one alias away for accounts that have it.
MODEL_ALIASES = {
    "opus": "us.anthropic.claude-opus-4-6-v1",
    "opus-5-6": "us.anthropic.claude-opus-5-6",
    "sonnet": "us.anthropic.claude-sonnet-4-6",
    "haiku": "us.anthropic.claude-haiku-4-5-20251001-v1:0",
}
_requested = os.environ.get("TEXT_MODEL_ID", "").strip()
MODEL_ID = MODEL_ALIASES.get(_requested.lower(), _requested) or MODEL_ALIASES["opus"]
# Adaptive thinking (always on for Opus 5.6) shares this budget with the portraits:
# leave real headroom so the forced tool call is not cut off.
MAX_TOKENS = int(os.environ.get("TEXT_MAX_TOKENS", "32000"))
# Drawing the SVG portraits can take a while, but the call must not hang forever.
BOTO_CONFIG = Config(connect_timeout=10, read_timeout=240,
                     retries={"mode": "standard", "total_max_attempts": 3})

SYSTEM = (
    "You add the fun to a high school yearbook for an AWS account. "
    "You get a report with superlatives and groups. The facts and groups are final. "
    "Never add, remove or change them. Never invent resources. "
    "Write a short principal's speech: 2 sentences about this account and its verdict. "
    "The speech must match the given verdict exactly. Never say a different outcome. "
    "For each superlative, copy its key exactly and write a one line quote in the resource's own voice, "
    "plus a cartoon portrait of it as a small SVG with no text in it. "
    "For each group item, copy its id exactly and write one fun but concrete line on what to do. "
    "State only facts from the report. Never say something is safe to delete or remove: "
    "say what to check first, such as which stack or team owns it. "
    "Use plain words. Use US English, short sentences, no em dashes. "
    "Hide account IDs."
)

STR = {"type": "string"}
TOOL = {"toolSpec": {
    "name": "publish_yearbook",
    "description": "Publish the fun parts of the yearbook.",
    "inputSchema": {"json": {
        "type": "object",
        "properties": {
            "speech": {"type": "string", "description": "the principal's speech, 2 short sentences"},
            "superlatives": {"type": "array", "items": {
                "type": "object",
                "properties": {
                    "key": STR,
                    "quote": {"type": "string", "description": "one line in the resource's own voice"},
                    "portrait_svg": {"type": "string", "description": (
                        'a complete <svg viewBox="0 0 120 120"> yearbook portrait of this '
                        "resource as a cartoon character, under 1500 characters")},
                },
                "required": ["key", "quote", "portrait_svg"],
            }},
            "tips": {"type": "array", "items": {
                "type": "object",
                "properties": {"id": STR, "tip": {"type": "string", "description": (
                    "one fun but concrete line on what to do")}},
                "required": ["id", "tip"],
            }},
        },
        "required": ["speech", "superlatives", "tips"],
    }},
}}


class ModelOutputError(Exception):
    """The model answer is unusable, for example cut off by the token limit."""


def mask(text):
    return re.sub(r"(?<!\d)\d{12}(?!\d)", "************", text)


def clean(x):
    """Mask account IDs and replace em/en dashes in every string of a nested value."""
    if isinstance(x, str):
        return re.sub(r" [\u2014\u2013] |[\u2014\u2013]", ", ", mask(x))
    if isinstance(x, list):
        return [clean(i) for i in x]
    if isinstance(x, dict):
        return {k: clean(v) for k, v in x.items()}
    return x


def n(count, word):
    return f"{count:,} {word}{'' if count == 1 else 's'}"


def size(b):
    return f"{b / 1e9:,.2f} GB" if b >= 1e9 else f"{b / 1e6:.1f} MB"


def money(usd):
    return f"${usd:,.2f}"


# Newest deprecated version per language, from the Lambda runtimes page, December 2026.
DEPRECATED_UP_TO = {"python": (3, 10), "nodejs": (20, 0), "ruby": (3, 2), "dotnet": (9, 0), "dotnetcore": (3, 1)}
DEPRECATED = {"nodejs", "java8", "go1.x", "provided", "provided.al2"}


def is_deprecated(runtime):
    if runtime in DEPRECATED:
        return True
    m = re.match(r"([a-z]+)(\d+)(?:\.(\d+))?", runtime or "")
    return bool(m) and m[1] in DEPRECATED_UP_TO and (int(m[2]), int(m[3] or 0)) <= DEPRECATED_UP_TO[m[1]]


# Functions the AWS CDK adds to a stack. They run only on deploy, so 0 runs is normal,
# and deleting one by hand breaks the next deploy.
CDK_HELPER = re.compile(r"-(CustomS3AutoDeleteObjects|CustomCDKBucketDeployment|CustomVpcRestrictDefaultSG"
                        r"|CustomCrossRegionExport|LogRetentionaae0aa3c|AWS679f53fac002430cb0da5b7982bd2287)")
CENT = 0.005  # anything smaller prints as $0.00
MAX_ITEMS = 12  # per list, on the page and in the prompt; the counts always cover everything
SOURCES = {"ec2_instances": "EC2 instances", "open_security_groups": "security groups",
           "s3_buckets": "S3 buckets", "lambda_functions": "Lambda functions", "services_by_cost": "costs"}


def build_report(summary):
    def lst(key):  # a failed source is "unavailable", not a list
        v = summary.get(key)
        return v if isinstance(v, list) else []

    ec2, sgs, s3, fns, costs = (lst(k) for k in (
        "ec2_instances", "open_security_groups", "s3_buckets", "lambda_functions", "services_by_cost"))
    unread = [label for key, label in SOURCES.items() if summary.get(key) == "unavailable"]
    unread += summary.get("incomplete", [])
    unknown = sum(b["public_access_fully_blocked"] == "unavailable" for b in s3)
    if unknown:
        unread.append(f"public access settings of {n(unknown, 'bucket')}")
    # (name, type, age_days, verb, region)
    aged = ([(i["id"], "EC2 instance", i["age_days"], "launched", i.get("region", "")) for i in ec2]
            + [(b["name"], "S3 bucket", b["age_days"], "created", b.get("region", "")) for b in s3]
            + [(f["name"], "Lambda function", f["age_days"], "last updated", f.get("region", "")) for f in fns])

    sup = []

    def add(key, title, name, rtype, fact, region=""):
        sup.append({"key": key, "title": title, "resource": name, "resource_type": rtype,
                    "region": region, "fact": fact})

    if aged:
        for key, title, pick in (("senior", "Class Senior", max), ("freshman", "Newest Freshman", min)):
            name, rtype, age, verb, region = pick(aged, key=lambda r: r[2])
            add(key, title, name, rtype, f"{verb.capitalize()} {n(age, 'day')} ago.", region)

    paid = [c for c in costs if c["cost_usd"] >= CENT and c["service"] != "Tax"]
    if paid:
        c = max(paid, key=lambda r: r["cost_usd"])
        add("big_spender", "Biggest Spender", c["service"], "AWS service", f"{money(c['cost_usd'])} in {collect.YEAR}.")
    if len(paid) > 1:
        c = min(paid, key=lambda r: r["cost_usd"])
        add("frugal", "Most Frugal", c["service"], "AWS service", f"{money(c['cost_usd'])} in {collect.YEAR}.")
    done = summary.get("complete_months", 12)
    month = calendar.month_name[1:]
    joined = [(next(i for i, v in enumerate(c["months"]) if v >= CENT), c)
              for c in paid if max(c["months"]) >= CENT]
    if joined:
        first, c = max(joined, key=lambda j: j[0])
        if first > min(j[0] for j in joined):  # everything starting together is a new account, not a new service
            add("transfer_student", "Transfer Student", c["service"], "AWS service",
                f"Its first bill of {collect.YEAR} came in {month[first]}.")
    jumps = [(c["months"][i] - c["months"][i - 1], i, c) for c in paid for i in range(1, 12)
             if c["months"][i - 1] >= CENT]
    if jumps:
        up, i, c = max(jumps, key=lambda j: j[0])
        if up >= 0.01:
            add("growth_spurt", "Growth Spurt", c["service"], "AWS service",
                f"Went from {money(c['months'][i - 1])} in {month[i - 1]} to {money(c['months'][i])} in {month[i]}.")
    if done > 1:  # full months only: a month still running always looks cheaper
        last = done - 1
        drops = [(max(c["months"][:last]) - c["months"][last], c) for c in paid]
        down, c = max(drops, key=lambda d: d[0], default=(0, None))
        if down >= 0.01:
            peak = c["months"].index(max(c["months"][:last]))
            add("most_improved", "Most Improved", c["service"], "AWS service",
                f"Fell from {money(c['months'][peak])} in {month[peak]} to {money(c['months'][last])} in {month[last]}.")

    if fns:
        worker = max(fns, key=lambda r: r["invocations_14d"])
        napper = min(fns, key=lambda r: r["invocations_14d"])
        if worker["invocations_14d"]:
            add("hardest_worker", "Hardest Worker", worker["name"], "Lambda function",
                f"{n(worker['invocations_14d'], 'run')} in the last 14 days.", worker.get("region", ""))
        if napper is not worker or not worker["invocations_14d"]:
            add("napper", "Class Napper", napper["name"], "Lambda function",
                f"{n(napper['invocations_14d'], 'run')} in the last 14 days.", napper.get("region", ""))
    if ec2:
        i = max(ec2, key=lambda r: r["age_days"])
        add("all_nighter", "All-Nighter", i["id"], "EC2 instance", f"Running for {n(i['age_days'], 'day')}.",
            i.get("region", ""))
    sized = [b for b in s3 if b["size_bytes"] is not None]
    if sized:
        b = max(sized, key=lambda r: r["size_bytes"])
        add("heavyweight", "Heavyweight", b["name"], "S3 bucket",
            f"Holds {size(b['size_bytes'])} in S3 Standard.", b.get("region", ""))
    shelved = [b for b in s3 if b["objects"]]
    if shelved:
        b = max(shelved, key=lambda r: r["objects"])
        add("biggest_library", "Biggest Library", b["name"], "S3 bucket",
            f"Shelves {n(b['objects'], 'object')}.", b.get("region", ""))
    fit = [i for i in ec2 if i["avg_cpu_14d"] is not None]
    if fit:
        i = max(fit, key=lambda r: r["avg_cpu_14d"])
        add("best_athlete", "Best Athlete", i["id"], "EC2 instance",
            f"Averaged {i['avg_cpu_14d']}% CPU over 14 days.", i.get("region", ""))

    groups = {"needs_a_look": {}, "unused": {}, "active": {}}
    security = 0
    findings = {}

    def put(group, r, name, rtype, reason):
        region = r.get("region", "")
        # The same function name can exist in two regions, so the region is part of the id.
        id = f"{group}:{name}" + (f"@{region}" if region else "")
        item = groups[group].setdefault(id, {
            "id": id, "resource": name, "resource_type": rtype, "region": region, "reason": ""})
        item["reason"] = f"{item['reason']} {reason}".strip()
        if group == "needs_a_look":
            findings[id] = findings.get(id, 0) + 1

    for g in sgs:
        port = str(g["port"])
        where = "all ports" if port in ("all", "-1") else port if port == "ICMP" else (
            f"ports {port}" if "-" in port else f"port {port}")
        put("needs_a_look", g, f"{g['group']} ({g['id']})", "Security group", f"Open to the internet on {where}.")
        security += 1
    for b in s3:
        if b["public_access_fully_blocked"] is False:
            put("needs_a_look", b, b["name"], "S3 bucket", "Public access block is not fully on.")
            security += 1
        if b["objects"] is not None:
            empty = b["objects"] == 0
            put("unused" if empty else "active", b, b["name"], "S3 bucket",
                "The bucket is empty." if empty else f"Holds {n(b['objects'], 'object')}.")
    for f in fns:
        if is_deprecated(f["runtime"]):
            put("needs_a_look", f, f["name"], "Lambda function", f"Runs on {f['runtime']}, which is deprecated.")
        if f["age_days"] > 365:
            put("needs_a_look", f, f["name"], "Lambda function", f"Not updated in {n(f['age_days'], 'day')}.")
        runs = f["invocations_14d"]
        helper = runs == 0 and CDK_HELPER.search(f["name"])
        put("unused" if runs == 0 and not helper else "active", f, f["name"], "Lambda function",
            f"{n(runs, 'run')} in the last 14 days." + (" A CDK helper, it only runs on deploy." if helper else ""))
    for i in ec2:
        if i["age_days"] > 365:
            put("needs_a_look", i, i["id"], "EC2 instance", f"Launched {n(i['age_days'], 'day')} ago.")
        if i["avg_cpu_14d"] is not None:
            put("unused" if i["avg_cpu_14d"] < 5 else "active", i, i["id"], "EC2 instance",
                f"Average CPU was {i['avg_cpu_14d']}% over 14 days.")
    # An old bucket is not a finding: we know when it was created, not when it was last used.

    if findings:  # after the loops: the counts only exist once the groups are built
        id = max(findings, key=findings.get)
        item = groups["needs_a_look"][id]
        add("troublemaker", "Class Troublemaker", item["resource"], item["resource_type"],
            f"{n(findings[id], 'finding')} on its record.", item["region"])

    if security:
        verdict = "Summer school"
    elif any(u != SOURCES["services_by_cost"] for u in unread):
        verdict = "Incomplete"  # no diploma for resources nobody could read
    elif groups["needs_a_look"] or groups["unused"]:
        verdict = "Graduated, with homework"
    else:
        verdict = "Graduated with honors"
    known_sizes = [b["size_bytes"] for b in s3 if b["size_bytes"] is not None]
    total_cost = sum(c["cost_usd"] for c in costs)
    by_month = [round(sum(c["months"][i] for c in costs), 2) for i in range(min(12, done + 1))]
    top = max(range(len(by_month)), key=by_month.__getitem__)
    return {
        "verdict": verdict,
        "unread": unread,
        "stats": {
            "year": collect.YEAR,
            "counts": {k: (len(summary[k]) if isinstance(summary.get(k), list) else None)
                       for k in SOURCES if k != "services_by_cost"},
            # An unavailable source is "n/a" on the page, never a fake 0. Costs are before credits.
            "spend_year_usd": round(total_cost, 2) if isinstance(summary.get("services_by_cost"), list) else None,
            "credits_usd": summary.get("credits_usd", 0),
            "months": [{"month": month[i][:3], "usd": v} for i, v in enumerate(by_month)] if costs else [],
            "top_month": {"month": month[top], "usd": by_month[top]} if by_month[top] > 0 else None,
            "new_buckets": sum(b.get("created", "").startswith(str(collect.YEAR)) for b in s3),
            "oldest_age_days": max((r[2] for r in aged), default=None),
            "security_flags": security,
            "needs_a_look_count": len(groups["needs_a_look"]),
            "idle_count": len(groups["unused"]),
            "active_count": len(groups["active"]),
            "s3_total_bytes": sum(known_sizes) if known_sizes else None,
            # Top 3 only; the page draws its spend bars from these.
            "top_services": [{"service": c["service"], "cost_usd": round(c["cost_usd"], 2)}
                             for c in costs[:3] if c["cost_usd"] >= CENT]},
        "superlatives": sup,
        "groups": {g: list(items.values())[:MAX_ITEMS] for g, items in groups.items()},
    }


def text(d, key):
    v = d.get(key) if isinstance(d, dict) else None
    return v if isinstance(v, str) else ""


def clean_svg(svg):
    """Model SVGs vary: strip code fences, keep only the <svg> element, add xmlns
    if it is missing, and XML-validate. Anything unparseable becomes empty and the
    page falls back to initials."""
    s = svg if isinstance(svg, str) else ""
    start, end = s.find("<svg"), s.rfind("</svg>")
    if start == -1 or end == -1:
        return ""
    s = s[start:end + len("</svg>")]
    if "xmlns=" not in s.split(">")[0]:
        s = s.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"', 1)
    try:
        ET.fromstring(s)
    except ET.ParseError:
        return ""
    return s


def by(items, key):
    return {e[key]: e for e in (items if isinstance(items, list) else [])
            if isinstance(e, dict) and isinstance(e.get(key), str)}


def ask_claude(report, client):
    resp = client.converse(
        modelId=MODEL_ID,
        system=[{"text": SYSTEM}],
        messages=[{"role": "user", "content": [{"text": f"Verdict: {report['verdict']}\nReport:\n" + json.dumps(report)}]}],
        toolConfig={"tools": [TOOL], "toolChoice": {"tool": {"name": "publish_yearbook"}}},
        inferenceConfig={"maxTokens": MAX_TOKENS},
    )
    if resp.get("stopReason") == "max_tokens":
        raise ModelOutputError(
            "The model ran out of room before it finished. Try again, or set TEXT_MODEL_ID "
            "to a model with a bigger output window.")
    for block in resp["output"]["message"]["content"]:
        if "toolUse" in block:
            inp = block["toolUse"].get("input")
            if isinstance(inp, dict):  # a cut off tool call can arrive without usable input
                return inp
    return {}


def make_yearbook(summary, client):
    report = clean(build_report(summary))
    notice = ""
    try:
        fun = ask_claude(report, client)
    except (ClientError, BotoCoreError, ModelOutputError) as e:
        # The facts are already collected. Print them without the fun.
        fun, notice = {}, "Facts-only edition, Claude could not help. " + friendly_error(e)
    # Merge by key and id. Unknown keys and ids from the model are never looked up.
    quotes, tips = by(fun.get("superlatives"), "key"), by(fun.get("tips"), "id")
    return clean({
        "verdict": report["verdict"],
        "unread": report["unread"],
        "notice": notice,
        "model": None if notice else MODEL_ID,
        "speech": text(fun, "speech"),
        "stats": report["stats"],
        "superlatives": [
            {**s, "quote": text(quotes.get(s["key"]), "quote"),
             "portrait_svg": clean_svg(text(quotes.get(s["key"]), "portrait_svg"))}
            for s in report["superlatives"]],
        "groups": {g: [{**i, "tip": text(tips.get(i["id"]), "tip")} for i in items]
                   for g, items in report["groups"].items()},
    })


# Fixed route to file map. No path is ever joined from user input.
PAGES = {"/": "index.html", "/privacy": "privacy.html", "/terms": "terms.html"}
ICONS = {f"/icons/{n}.svg": f"icons/{n}.svg" for n in (
    "ec2", "s3", "lambda", "cloudwatch", "cost-explorer", "bedrock", "vpc")}
FONTS = {f"/fonts/{f}": f"fonts/{f}" for f in ("ibm-plex-mono-400.woff2", "ibm-plex-mono-500.woff2")}

HINTS = {
    "AccessDeniedException": "AWS denied a call. Check the IAM permissions in the README, "
                             "including the Bedrock statement.",
    "AccessDenied": "A read call was denied. Check the IAM permissions in the README.",
    "UnauthorizedOperation": "A read call was denied. Check the IAM permissions in the README.",
    "OptInRequired": "This account cannot use that model or region yet. Check the Bedrock console.",
    "ResourceNotFoundException": "Bedrock could not serve that model. Submit Anthropic's use case form "
                                 "in the Bedrock console, or check TEXT_MODEL_ID.",
    "UnrecognizedClientException": "AWS rejected the credentials. Check AWS_PROFILE.",
    "ExpiredToken": "Your AWS session expired. Sign in again.",
    "ExpiredTokenException": "Your AWS session expired. Sign in again.",
    "TokenRetrievalError": "AWS credentials could not be loaded or refreshed. "
                           "Sign in again (with SSO: aws sso login), then try again.",
    "ThrottlingException": "AWS throttled a call. Wait a minute and try again.",
    "Throttling": "AWS throttled a call. Wait a minute and try again.",
    "ValidationException": "Bedrock rejected the request. Check TEXT_MODEL_ID and BEDROCK_REGION.",
}


def friendly_error(e):
    """One sentence a person can act on, instead of a bare exception class."""
    if isinstance(e, ModelOutputError):
        return str(e)
    if isinstance(e, (NoCredentialsError, ProfileNotFound, PartialCredentialsError, TokenRetrievalError)):
        return "No usable AWS credentials. Set AWS_PROFILE or sign in again (SSO: aws sso login)."
    if isinstance(e, EndpointConnectionError):
        return "Could not reach AWS. Check your internet connection and proxy."
    if isinstance(e, ClientError):
        code = e.response.get("Error", {}).get("Code", "")
        return HINTS.get(code, f"{type(e).__name__}: {code}")
    return type(e).__name__


def same_site(host, origin):
    """Only our own page on this machine may start a run: it costs money and returns account detail.

    The Host check stops DNS rebinding, the Origin check stops other sites posting here.
    """
    if urlsplit(f"//{host or ''}").hostname not in ("localhost", "127.0.0.1", "::1"):
        return False
    return origin is None or urlsplit(origin).netloc == host


def copy_aws_files(src, dst):
    """Copy the AWS login files, but keep a login that boto3 renewed here after the last copy."""
    for pattern in ("config", "credentials", "sso/cache/*.json", "login/cache/*.json"):
        for name in glob.glob(pattern, root_dir=src):
            old, new = os.path.join(src, name), os.path.join(dst, name)
            if not os.path.exists(new) or os.path.getmtime(old) > os.path.getmtime(new):
                os.makedirs(os.path.dirname(new), exist_ok=True)
                shutil.copy2(old, new)


class Handler(BaseHTTPRequestHandler):
    def send(self, code, body, ctype="application/json", headers=()):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, ctype, cache):
        try:
            with open(path, "rb") as f:
                self.send(200, f.read(), ctype, ([("Cache-Control", cache)] if cache else ()))
        except FileNotFoundError:
            self.send(404, b'{"error": "file not found"}')

    def do_GET(self):
        for table, ctype, cache in ((ICONS, "image/svg+xml", "max-age=86400"),
                                    (FONTS, "font/woff2", "max-age=604800")):
            if self.path in table:
                return self.send_file(table[self.path], ctype, cache)
        if self.path in PAGES:
            return self.send_file(PAGES[self.path], "text/html; charset=utf-8", None)
        return self.send(404, b'{"error": "not found"}')

    def do_POST(self):
        if self.path != "/yearbook":
            return self.send(404, b'{"error": "not found"}')
        if not same_site(self.headers.get("Host"), self.headers.get("Origin")):
            return self.send(403, b'{"error": "Open the yearbook at http://localhost and try again."}')
        try:
            if os.environ.get("AWS_FILES"):  # set in Docker, where ~/.aws is read-only
                copy_aws_files(os.environ["AWS_FILES"], os.path.expanduser("~/.aws"))
            session = boto3.Session()
            client = session.client("bedrock-runtime", region_name=BEDROCK_REGION, config=BOTO_CONFIG)
            result = make_yearbook(collect.summarize(session), client)
            self.send(200, json.dumps(result).encode())
        except Exception as e:
            self.send(500, json.dumps({"error": friendly_error(e)}).encode())


# Loopback by default: the report holds account detail nobody else should reach.
# Docker overrides this with HOST=0.0.0.0 so a -p mapping can forward to it.
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))

if __name__ == "__main__":
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
