# AWS Yearbook 2026

A full check-up of an AWS account, shown as a school yearbook.

## What it is

The app reads your AWS account and gives it a report card. You get:

- A verdict: "Graduated with honors", "Graduated, with homework" or "Summer school".
- A principal's speech about your account.
- Class awards, each with a cartoon portrait and a quote in the resource's own voice: Class Senior (oldest), Newest Freshman, Biggest Spender, Most Frugal, Hardest Worker, Class Napper, All-Nighter (longest-running server) and Heavyweight (largest bucket).
- Three lists: **Needs a look**, **Unused or stale** and **Active and useful**. Each item has a fact with a number and a tip on what to do.

The jokes are the hook. The cost and security findings underneath are the value.

## How it works

1. A read-only collector gathers EC2, security group, S3, Lambda and cost data (`collect.py`).
2. Code decides every fact, winner and group (`build_report` in `app.py`). Claude never picks them.
3. One Claude Sonnet 4.6 call on Amazon Bedrock, through the Converse API, adds the fun. The call forces a tool named `publish_yearbook`, so the answer is structured JSON that fits a schema.
4. Claude writes the speech, the quotes and the tips, and draws each SVG portrait.
5. The server merges the model output into the report by `key` and `id`. Unknown keys and ids are ignored. A missing quote, tip or portrait falls back to empty text or an initials placeholder.

The page is a single `index.html` with plain CSS and JS. The server is Python `http.server` and `boto3`.

## Safety

- Account IDs (12 digits) are masked before the model sees anything, and again in the response.
- Model text is rendered with `textContent` only.
- SVG portraits are shown only through an `img` element with a data URL. Scripts in model output cannot run.
- The collector is read-only. It makes only `Describe*`, `List*` and `Get*` calls.
- Nothing is stored. Each run starts fresh and the result lives only in the browser.

## Run it

You need Docker and an AWS profile with the permissions below.

```
docker build -t yearbook .
docker run --rm -p 8000:8000 -v ~/.aws:/root/.aws:ro -e AWS_PROFILE=<your-profile> yearbook
```

Open http://localhost:8000 and click "Generate My AWS 2026 Yearbook".

To use another model, set `TEXT_MODEL_ID`. The default is `us.anthropic.claude-sonnet-4-6`.

## Tests

```
docker run --rm yearbook python -m unittest
```

## Minimum IAM permissions

| Action | Used for |
|---|---|
| `ec2:DescribeInstances` | Running instances and their age |
| `ec2:DescribeSecurityGroups` | Rules open to the internet |
| `cloudwatch:GetMetricStatistics` | EC2 CPU, Lambda invocations, S3 size and object count |
| `s3:ListAllMyBuckets` | Bucket names and age |
| `s3:GetBucketPublicAccessBlock` | Public access block status |
| `lambda:ListFunctions` | Functions, runtimes and last update |
| `ce:GetCostAndUsage` | 30-day cost per service |
| `bedrock:InvokeModel` | The Converse call. Allow it on the model and on its `us.` inference profile |

For Bedrock, allow both resources: the foundation model `anthropic.claude-sonnet-4-6` and the inference profile `us.anthropic.claude-sonnet-4-6`. Model access must be enabled in `us-east-1`.

## Cost

Cost Explorer charges $0.01 per API call, and each run makes one call. Bedrock usage for one Claude Sonnet 4.6 call is extra.

## Known limits

- `us-east-1` only. Resources in other regions are not read.
- Only the first page of each API is read, and each list is capped, so large accounts are sampled.
- S3 size and object count come from CloudWatch in `us-east-1`. Buckets in other regions show as unknown.

## Credits

- Service icons: AWS Architecture Icons, used as provided by AWS.
- Card tilt effect: ported from the Motion Brew TiltCard component (MIT License, Copyright (c) 2026 Md Eftakher).

## License

MIT. See [LICENSE](LICENSE).
