# AWS Yearbook 2026

A full check-up of an AWS account, shown as a school yearbook. Winner, re:Invent 2026 Attendee Hackathon.

## What it is

The app reads your AWS account and gives it a report card. You get:

- A verdict: "Graduated with honors", "Graduated, with homework" or "Summer school".
- A principal's speech about your account.
- A scorecard: inventory, 30-day spend with the top services, security flags, idle resources and the age of your oldest resource.
- Class awards, each with a medal badge, a cartoon portrait and a quote in the resource's own voice: Class Senior (oldest), Newest Freshman, Biggest Spender, Most Frugal, Hardest Worker, Class Napper, All-Nighter (longest-running server), Heavyweight (largest bucket), Biggest Library (most objects), Best Athlete (busiest server) and Class Troublemaker (most findings).
- Three lists: **Needs a look**, **Unused or stale** and **Active and useful**. Each item has a fact with a number and a tip on what to do.
- One Print button that saves the whole yearbook as a PDF.

The jokes are the hook. The cost and security findings underneath are the value.

## How it works

1. A read-only collector gathers EC2, security group, S3, Lambda and cost data (`collect.py`). The five readers run in parallel, and each service's metrics arrive in one batched CloudWatch call.
2. Code decides every fact, winner and group (`build_report` in `app.py`). Claude never picks them.
3. One Claude call on Amazon Bedrock, through the Converse API, adds the fun. The newest Opus that runs everywhere by default; Sonnet and Haiku are one environment variable away. The call forces a tool named `publish_yearbook`, so the answer is structured JSON that fits a schema.
4. Claude writes the speech, the quotes and the tips, and draws each SVG portrait.
5. The server merges the model output into the report by `key` and `id`. Unknown keys and ids are ignored. A missing quote, tip or portrait falls back to empty text or an initials placeholder.

The page is a single `index.html` with plain CSS and JS. The server is Python `http.server` and `boto3`.

## Safety

- Account IDs (12 digits) are masked before the model sees anything, and again in the response.
- Model text is rendered with `textContent` only.
- SVG portraits are shown only through an `img` element with a data URL. Scripts in model output cannot run.
- The collector is read-only. It makes only `Describe*`, `List*` and `Get*` calls.
- Nothing is stored. Each run starts fresh and the result lives only in the browser.
- The server binds to `127.0.0.1` unless you set `HOST`. Inside Docker it must bind all interfaces, so publish the port to loopback (`127.0.0.1:8000:8000`) to keep the report off your network.

## Run it on your account

You need Docker and about 5 minutes. No code, no clone-and-edit: clone, build, run.

### Step 1: Check Docker

```
docker --version
```

If that fails, install [Docker Desktop](https://www.docker.com/products/docker-desktop/) first.

### Step 2: Find your AWS profile

The app reads credentials from your `~/.aws` folder, the same way the AWS CLI does. List the profiles you already have:

```
aws configure list-profiles
```

Pick the profile of the account you want the yearbook for.

Never set up the AWS CLI on this machine? Install it, then create a profile either way:

- Access keys: `aws configure`
- Single sign-on (SSO) at work: `aws configure sso`

Using SSO? Sign in before you start, or the app will find no session:

```
aws sso login --profile <your-profile>
```

### Step 3: Give the app permission

Attach the policy in [Minimum IAM permissions](#minimum-iam-permissions) below to your own IAM user or role. The quick way in the console:

1. IAM → Policies → **Create policy** → JSON tab → paste the policy → name it `yearbook-readonly`.
2. IAM → Users (or Roles) → your identity → **Add permissions** → attach `yearbook-readonly`.

Then turn on model access, once per account: **Bedrock console → region us-east-1 → Model access → enable Anthropic Claude Opus 4.6** (the default) and **Anthropic Claude Sonnet 4.6** (the cheap option). Anthropic may ask a short use case form the first time. The newest Opus line (5.6) is gated to eligible accounts; if yours has it, `TEXT_MODEL_ID=opus-5-6` uses it. If a model refuses to run even with access enabled, your account is probably not eligible yet: run with `TEXT_MODEL_ID=sonnet` and try again later.

Skip either part and the app tells you exactly which one failed.

### Step 4: Build and run

macOS, Linux, or Git Bash on Windows:

```
docker build -t yearbook .
docker run --rm -p 127.0.0.1:8000:8000 -v ~/.aws:/home/app/.aws:ro -e AWS_PROFILE=<your-profile> yearbook
```

Windows PowerShell (the `~` shortcut does not expand there):

```
docker run --rm -p 127.0.0.1:8000:8000 -v "$env:USERPROFILE\.aws:/home/app/.aws:ro" -e AWS_PROFILE=<your-profile> yearbook
```

The credentials folder is mounted into the home of the container's non-root user (`app`), read-only. The app reads only the account behind `<your-profile>`. The port stays on your machine (`127.0.0.1`). The container is removed when it exits (`--rm`).

### Step 5: Read your yearbook

Open http://localhost:8000 and click **Generate My AWS 2026 Yearbook**. It takes about 30 seconds. Start with the **Needs a look** list.

When you are done, stop the server with Ctrl+C and remove the image if you want:

```
docker rmi yearbook
```

### Settings

All optional.

| Variable | Default | What it does |
|---|---|---|
| `TEXT_MODEL_ID` | `opus` | The model that writes the fun. Accepts a friendly name (`opus`, `opus-5-6`, `sonnet`, `haiku`) or any Bedrock model / inference-profile id, such as `us.anthropic.claude-sonnet-4-6`. `opus` is the newest Opus that runs on every account; `opus-5-6` is the newest Opus release, gated to eligible accounts |
| `TEXT_MAX_TOKENS` | `32000` | Output budget for the model call. Thinking models need headroom; raise it if a busy account ever truncates |
| `YEARBOOK_REGION` | `us-east-1` | The AWS region the collector reads. Cost Explorer and the Bedrock call stay in `us-east-1` |

The yearbook is signed with the model that wrote it, so you always know who to thank.

Errors come back as one plain sentence on the page. The table below covers the common ones.

### If something goes wrong

| Message on the page | Fix |
|---|---|
| No usable AWS credentials | Run `aws sso login --profile <your-profile>` on the host, then try again. The mount is read-only, so the container cannot refresh an expired SSO token itself. Also check `AWS_PROFILE` for typos |
| A read call was denied | The policy from Step 3 is not attached, or is missing an action |
| Model access is not enabled | Do the Bedrock part of Step 3, in us-east-1 |
| That model id was not found | Check `TEXT_MODEL_ID` |
| Your AWS session expired | Sign in again (`aws sso login`) |
| AWS throttled a call | Wait a minute and click again |
| Could not reach AWS | Check your internet connection or proxy |

## Minimum IAM permissions

Attach this as a policy. It is read-only, except for the one Bedrock invoke.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "YearbookRead",
      "Effect": "Allow",
      "Action": [
        "ec2:DescribeInstances",
        "ec2:DescribeSecurityGroups",
        "cloudwatch:GetMetricData",
        "s3:ListAllMyBuckets",
        "s3:GetBucketPublicAccessBlock",
        "lambda:ListFunctions",
        "ce:GetCostAndUsage"
      ],
      "Resource": "*"
    },
    {
      "Sid": "YearbookBedrock",
      "Effect": "Allow",
      "Action": "bedrock:InvokeModel",
      "Resource": [
        "arn:aws:bedrock:*::foundation-model/anthropic.claude-opus-4-6-v1",
        "arn:aws:bedrock:*:*:inference-profile/us.anthropic.claude-opus-4-6-v1",
        "arn:aws:bedrock:*::foundation-model/anthropic.claude-sonnet-4-6",
        "arn:aws:bedrock:*:*:inference-profile/us.anthropic.claude-sonnet-4-6"
      ]
    }
  ]
}
```

What each action is used for:

| Action | Used for |
|---|---|
| `ec2:DescribeInstances` | Running instances and their age |
| `ec2:DescribeSecurityGroups` | Rules open to the internet |
| `cloudwatch:GetMetricData` | EC2 CPU, Lambda invocations, S3 size and object count, batched into one call per service |
| `s3:ListAllMyBuckets` | Bucket names and age |
| `s3:GetBucketPublicAccessBlock` | Public access block status |
| `lambda:ListFunctions` | Functions, runtimes and last update |
| `ce:GetCostAndUsage` | 30-day cost per service |
| `bedrock:InvokeModel` | The Converse call. Allow it on the model and on its `us.` inference profile, for Opus 4.6 and Sonnet 4.6 |

If you set `TEXT_MODEL_ID` to another model, update the ARNs in the Bedrock statement to match.

## Tests

With Docker:

```
docker run --rm yearbook python -m unittest
```

Or straight on your machine:

```
pip install -r requirements.txt
python -m unittest
```

The same tests run on every push through GitHub Actions.

## Cost

Cost Explorer charges $0.01 per API call, and each run makes one call. Bedrock usage for one Claude call is extra. Opus writes better jokes but costs more per token; a run is still cents, not dollars. Set `TEXT_MODEL_ID=sonnet` for the cheapest good yearbook. Nothing else in your account is charged.

## Known limits

- One region per run: `YEARBOOK_REGION`, default `us-east-1`. Resources in other regions are not read.
- Only the first page of each API is read, and each list is capped, so large accounts are sampled. The EC2 cap keeps the 8 oldest instances on the page.
- S3 size and object count come from CloudWatch in the yearbook region. Buckets in other regions show as unknown.
- Cost Explorer and the Bedrock call always use `us-east-1`.

## Credits

- Service icons: AWS Architecture Icons, used as provided by AWS.
- IBM Plex Mono: self-hosted, SIL Open Font License.
- Card tilt effect: ported from the Motion Brew TiltCard component (MIT License, Copyright (c) 2026 Md Eftakher).

## License

MIT. See [LICENSE](LICENSE).
