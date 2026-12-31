# Reference

## Settings

All optional. Pass them with `-e NAME=value`.

| Variable | Default | What it does |
| --- | --- | --- |
| `YEARBOOK_REGION` | every enabled region | Read only this region |
| `TEXT_MODEL_ID` | `opus` | `opus` (4.6), `sonnet` (4.6, cheaper), `haiku` (4.5, cheapest), `opus-5-6` (needs an eligible account), or any Bedrock model or inference profile id |
| `BEDROCK_REGION` | `us-east-1` | Where the Claude call runs. The short model names are US profiles, so outside the US also set `TEXT_MODEL_ID`, such as `eu.anthropic.claude-sonnet-4-6` |
| `TEXT_MAX_TOKENS` | `32000` | Output budget for the Claude call. Raise it if a busy account gets cut off |

If you use a model that is not in [iam-policy.json](../iam-policy.json), add its ARNs to the Bedrock statement.

## If something goes wrong

| Message | Fix |
| --- | --- |
| No usable AWS credentials, or session expired | Run `aws sso login --profile <your-profile>` on your machine and check `AWS_PROFILE` for typos |
| Not read, so not graded | The policy misses an action, or your organization blocks some regions. Set `YEARBOOK_REGION` to a region you can use |
| Facts-only edition | Claude could not run. The next sentence says why |
| Bedrock could not serve that model | Submit Anthropic's use case form in the Bedrock console, or check `TEXT_MODEL_ID` |
| AWS throttled a call | Wait a minute and try again |
| Open the yearbook at http://localhost | Use `localhost` or `127.0.0.1`, not another host name |

## Permissions

| Action | Used for |
| --- | --- |
| `ec2:DescribeRegions` | The regions enabled in your account |
| `ec2:DescribeInstances` | Running servers and their age |
| `ec2:DescribeSecurityGroups` | Rules open to the internet, except web ports 80 and 443 |
| `cloudwatch:GetMetricData` | Server CPU, function runs, bucket size and object count |
| `s3:ListAllMyBuckets` | Bucket names and age |
| `s3:GetBucketPublicAccessBlock` | Public access block of each bucket |
| `s3:GetAccountPublicAccessBlock` | Public access block of the whole account |
| `lambda:ListFunctions` | Functions, runtimes and last update |
| `ce:GetCostAndUsage` | Cost per service and month, and credits |
| `bedrock:InvokeModel` | The one Claude call |

## Cost of a run

- Cost Explorer: $0.01 per call, usually one call.
- CloudWatch: $0.01 per 1,000 metrics. A bucket uses two, a server or a function uses one.
- Bedrock: one Claude call, a few cents.

## Limits

- Costs cover January 1 to December 31, 2026. Function runs and CPU cover the last 14 days.
- Other services, such as RDS and ECS, show up only in the costs.
- Each list shows up to 12 items. Counts and awards cover everything that was read.
- Bucket sizes count S3 Standard only.
- Bucket age is the time since it was created, not since it was last used.
- One account per run.

## Credits

- Service icons: AWS Architecture Icons, used as provided by AWS.
- IBM Plex Mono: self-hosted, SIL Open Font License.
- Card tilt effect: ported from the Motion Brew TiltCard component (MIT License, Copyright (c) 2026 Md Eftakher).
