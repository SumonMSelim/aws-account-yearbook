"""Yearbook server: GET / (and /privacy, /terms) serve the pages, POST /yearbook returns the yearbook.

Code decides every fact and every group (build_report). Claude only adds the fun.
"""
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import boto3

import collect

REGION = "us-east-1"
MODEL_ID = os.environ.get("TEXT_MODEL_ID", "us.anthropic.claude-sonnet-4-6")

SYSTEM = (
    "You add the fun to a high school yearbook for an AWS account. "
    "You get a report with superlatives and groups. The facts and groups are final. "
    "Never add, remove or change them. Never invent resources. "
    "Write a short principal's speech: 2 sentences about this account and its verdict. "
    "The speech must match the given verdict exactly. Never say a different outcome. "
    "For each superlative, copy its key exactly and write a one line quote in the resource's own voice, "
    "plus a cartoon portrait of it as a small SVG. "
    "For each group item, copy its id exactly and write one fun but concrete line on what to do. "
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


def mask(text):
    return re.sub(r"(?<!\d)\d{12}(?!\d)", "************", text)


def clean(x):
    """Mask account IDs and replace em/en dashes in every string of a nested value."""
    if isinstance(x, str):
        return re.sub(r" [\u2014\u2013] |\u2014", ", ", mask(x))
    if isinstance(x, list):
        return [clean(i) for i in x]
    if isinstance(x, dict):
        return {k: clean(v) for k, v in x.items()}
    return x


def n(count, word):
    return f"{count} {word}{'' if count == 1 else 's'}"


def size(b):
    return f"{b / 1e9:.2f} GB" if b >= 1e9 else f"{b / 1e6:.1f} MB"


def is_deprecated(runtime):
    m = re.match(r"(python|nodejs)(\d+)(?:\.(\d+))?", runtime or "")
    if not m:
        return False
    lang, major, minor = m[1], int(m[2]), int(m[3] or 0)
    return (major, minor) <= (3, 9) if lang == "python" else major <= 18


def build_report(summary):
    def lst(key):  # a failed source is "unavailable", not a list
        v = summary.get(key)
        return v if isinstance(v, list) else []

    ec2, sgs, s3, fns, costs = (lst(k) for k in (
        "ec2_instances", "open_security_groups", "s3_buckets", "lambda_functions", "services_by_cost"))
    # (name, type, age_days, verb)
    aged = ([(i["id"], "EC2 instance", i["age_days"], "launched") for i in ec2]
            + [(b["name"], "S3 bucket", b["age_days"], "created") for b in s3]
            + [(f["name"], "Lambda function", f["age_days"], "last updated") for f in fns])

    sup = []

    def add(key, title, name, rtype, fact):
        sup.append({"key": key, "title": title, "resource": name, "resource_type": rtype, "fact": fact})

    if aged:
        for key, title, pick in (("senior", "Class Senior", max), ("freshman", "Newest Freshman", min)):
            name, rtype, age, verb = pick(aged, key=lambda r: r[2])
            add(key, title, name, rtype, f"{verb.capitalize()} {n(age, 'day')} ago.")
    if costs:
        for key, title, pick in (("big_spender", "Biggest Spender", max), ("frugal", "Most Frugal", min)):
            c = pick(costs, key=lambda r: r["cost_usd_30d"])
            add(key, title, c["service"], "AWS service", f"${c['cost_usd_30d']:.2f} in the last 30 days.")
    if fns:
        for key, title, pick in (("hardest_worker", "Hardest Worker", max), ("napper", "Class Napper", min)):
            f = pick(fns, key=lambda r: r["invocations_14d"])
            add(key, title, f["name"], "Lambda function", f"{n(f['invocations_14d'], 'run')} in the last 14 days.")
    if ec2:
        i = max(ec2, key=lambda r: r["age_days"])
        add("all_nighter", "All-Nighter", i["id"], "EC2 instance", f"Running for {n(i['age_days'], 'day')}.")
    sized = [b for b in s3 if b["size_bytes"] is not None]
    if sized:
        b = max(sized, key=lambda r: r["size_bytes"])
        add("heavyweight", "Heavyweight", b["name"], "S3 bucket", f"Holds {size(b['size_bytes'])}.")

    groups = {"needs_a_look": {}, "unused": {}, "active": {}}
    security = False

    def put(group, name, rtype, reason):
        item = groups[group].setdefault(f"{group}:{name}", {
            "id": f"{group}:{name}", "resource": name, "resource_type": rtype, "reason": ""})
        item["reason"] = f"{item['reason']} {reason}".strip()

    for g in sgs:
        port = "all ports" if g["port"] in ("all", -1) else f"port {g['port']}"
        put("needs_a_look", f"{g['group']} ({g['id']})", "Security group", f"Open to the internet on {port}.")
        security = True
    for b in s3:
        if b["public_access_fully_blocked"] is False:
            put("needs_a_look", b["name"], "S3 bucket", "Public access block is not fully on.")
            security = True
        if b["objects"] is not None:
            empty = b["objects"] == 0
            put("unused" if empty else "active", b["name"], "S3 bucket",
                "The bucket is empty." if empty else f"Holds {n(b['objects'], 'object')}.")
    for f in fns:
        if is_deprecated(f["runtime"]):
            put("needs_a_look", f["name"], "Lambda function", f"Runs on {f['runtime']}, which is deprecated.")
        runs = f["invocations_14d"]
        put("unused" if runs == 0 else "active", f["name"], "Lambda function",
            f"{n(runs, 'run')} in the last 14 days.")
    for i in ec2:
        if i["avg_cpu_14d"] is not None:
            put("unused" if i["avg_cpu_14d"] < 5 else "active", i["id"], "EC2 instance",
                f"Average CPU was {i['avg_cpu_14d']}% over 14 days.")
    for name, rtype, age, _ in aged:
        if age > 365:
            put("needs_a_look", name, rtype, f"Not updated in {n(age, 'day')}.")

    if security:
        verdict = "Summer school"
    elif groups["needs_a_look"] or groups["unused"]:
        verdict = "Graduated, with homework"
    else:
        verdict = "Graduated with honors"
    counts = {"ec2_instances": ec2, "open_security_groups": sgs, "s3_buckets": s3, "lambda_functions": fns}
    return {
        "verdict": verdict,
        "stats": {
            "counts": {k: (len(summary[k]) if isinstance(summary.get(k), list) else None) for k in counts},
            "ec2_running": len(ec2),
            "spend_30d_usd": round(sum(c["cost_usd_30d"] for c in costs), 2),
            "oldest_age_days": max((r[2] for r in aged), default=None)},
        "superlatives": sup,
        "groups": {g: list(items.values()) for g, items in groups.items()},
    }


def text(d, key):
    v = d.get(key) if isinstance(d, dict) else None
    return v if isinstance(v, str) else ""


def by(items, key):
    return {e[key]: e for e in (items if isinstance(items, list) else [])
            if isinstance(e, dict) and isinstance(e.get(key), str)}


def make_yearbook(summary, client):
    report = clean(build_report(summary))
    resp = client.converse(
        modelId=MODEL_ID,
        system=[{"text": SYSTEM}],
        messages=[{"role": "user", "content": [{"text": f"Verdict: {report['verdict']}\nReport:\n" + json.dumps(report)}]}],
        toolConfig={"tools": [TOOL], "toolChoice": {"tool": {"name": "publish_yearbook"}}},
        inferenceConfig={"maxTokens": 12000},
    )
    fun = {}
    for block in resp["output"]["message"]["content"]:
        if "toolUse" in block:
            fun = block["toolUse"]["input"]
    # Merge by key and id. Unknown keys and ids from the model are never looked up.
    quotes, tips = by(fun.get("superlatives"), "key"), by(fun.get("tips"), "id")
    return clean({
        "verdict": report["verdict"],
        "speech": text(fun, "speech"),
        "stats": report["stats"],
        "superlatives": [
            {**s, "quote": text(quotes.get(s["key"]), "quote"),
             "portrait_svg": text(quotes.get(s["key"]), "portrait_svg")}
            for s in report["superlatives"]],
        "groups": {g: [{**i, "tip": text(tips.get(i["id"]), "tip")} for i in items]
                   for g, items in report["groups"].items()},
    })


# Fixed route to file map. No path is ever joined from user input.
PAGES = {"/": "index.html", "/privacy": "privacy.html", "/terms": "terms.html"}
ICONS = {f"/icons/{n}.svg": f"icons/{n}.svg" for n in (
    "ec2", "s3", "lambda", "cloudwatch", "cost-explorer", "bedrock", "vpc")}


class Handler(BaseHTTPRequestHandler):
    def send(self, code, body, ctype="application/json", headers=()):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        icon = ICONS.get(self.path)
        page = icon or PAGES.get(self.path)
        if page is None:
            return self.send(404, b'{"error": "not found"}')
        try:
            with open(page, "rb") as f:
                if icon:
                    self.send(200, f.read(), "image/svg+xml", [("Cache-Control", "max-age=3600")])
                else:
                    self.send(200, f.read(), "text/html; charset=utf-8")
        except FileNotFoundError:
            self.send(404, b'{"error": "page not found"}')

    def do_POST(self):
        if self.path != "/yearbook":
            return self.send(404, b'{"error": "not found"}')
        try:
            session = boto3.Session()
            client = session.client("bedrock-runtime", region_name=REGION)
            result = make_yearbook(collect.summarize(session), client)
            self.send(200, json.dumps(result).encode())
        except Exception as e:
            self.send(500, json.dumps({"error": type(e).__name__}).encode())


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
