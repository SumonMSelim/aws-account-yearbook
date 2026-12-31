# AWS Yearbook 2026

**Your AWS account, as a school yearbook.** See what 2026 cost you, what is open to the internet, what sits idle and what does all the work. Winner, re:Invent 2026 Attendee Hackathon.

[Quick start](#quick-start) · [What you get](#what-you-get) · [IAM permissions](#iam-permissions) · [Safety](#safety) · [Settings and help](docs/reference.md)

## Quick start

You need Docker and an AWS CLI profile.

```sh
git clone https://github.com/SumonMSelim/aws-account-yearbook.git
cd aws-account-yearbook
docker build -t yearbook .
docker run --rm -p 127.0.0.1:8000:8000 -v ~/.aws:/home/app/.aws:ro -e AWS_PROFILE=<your-profile> yearbook
```

Open http://localhost:8000 and click **Generate My AWS 2026 Yearbook**. It takes about a minute and costs a few cents on a small account.

- **Using SSO?** Run `aws sso login --profile <your-profile>` first.
- **On Windows PowerShell?** Use `-v "$env:USERPROFILE\.aws:/home/app/.aws:ro"`.
- **Never used Claude on Bedrock?** Submit Anthropic's short use case form in the Bedrock console once. Without it you still get every number, award and list, but no quotes, tips or portraits.

## What you get

| | |
| --- | --- |
| **Your 2026 in money** | Cost by month and by service, before credits, and what credits covered |
| **A verdict** | Graduated with honors, Graduated with homework, Summer school, or Incomplete if something could not be read |
| **Class awards** | Up to 14, such as Biggest Spender, Hardest Worker, Class Napper and Class Troublemaker |
| **Three lists** | Needs a look, Unused or stale, Active and useful. Each item has a number and a tip |

It reads EC2, security groups, S3 and Lambda in every enabled region, and costs for every service. You can print it or save it as a PDF.

## How it works

```text
read your account  ->  code picks the facts  ->  Claude adds the fun  ->  yearbook
```

Code decides every number, winner and list. One call to Claude on Amazon Bedrock then writes the quotes and tips and draws the portraits. It cannot change a fact.

## IAM permissions

The full policy is in [iam-policy.json](iam-policy.json). It is read-only, plus one Bedrock call. Create it, then attach it to your user or role:

```sh
aws iam create-policy --policy-name yearbook-readonly --policy-document file://iam-policy.json
```

[What each action is for](docs/reference.md#permissions)

## Safety

- It only reads. It never changes your account.
- It runs on your machine, with your credentials. The app stores nothing.
- Account IDs are hidden before anything goes to Bedrock, which runs in your own account.
- Tips are written by AI. Check before you delete anything.

## Development

```sh
docker run --rm yearbook python -m unittest
```

`collect.py` reads AWS, `app.py` picks the facts and serves the page, `index.html` is the page.

## License

[MIT](LICENSE). Not affiliated with or endorsed by Amazon Web Services. [Credits](docs/reference.md#credits)
