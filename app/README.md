# Blanket app

This is the example application of Twice. It belongs to an invented winter drive: three depots hold bundles of 40 blankets, and volunteers claim them for a shelter from their phones. All data is made up.

The hard part is the last bundle. Amazon SQS can deliver a claim twice, and two volunteers can claim the same bundle at the same moment. Neither may change the count of a depot by mistake.

## How it works

1. The page in `web/` sends a claim with an ID that the browser made.
2. `api/handler.py` checks the claim and puts it on a queue. It cannot change the count of a depot: the code does not do it, and the role in `template.yaml` does not allow it.
3. `worker/claims.py` takes the message from the queue. One DynamoDB transaction stores the request and takes the blankets. Both happen or neither does, and a second delivery of the message changes nothing.
4. The page asks for the state of the drive until it has the answer.

Each visitor gets a drive of their own, which lasts 24 hours. Whoever has the link can use it, so two phones with the same link see the same depots. The app has no login and no free text, and it stores no names. A drive takes 200 claims, because each look at it reads all of them.

The count check below each depot adds up the claims that stand and compares the result with the shelf. The page shows a difference and does not hide it.

## Run it on your computer

```powershell
uv run python app/local_server.py
```

Then open http://127.0.0.1:8787. The page, the API and the message handler are the ones for AWS. The AWS services are simulated by moto, so you need no AWS account.

## Test it

```powershell
uv run pytest tests/test_app_worker.py tests/test_app_api.py tests/test_app_template.py
uv run twice scan --config app/twice.toml --out twice-app-report
```

The second command lets Twice repeat, stop and interleave the message handler. The first scan of `worker/claims.py`, on 18 December 2026, ran 78 schedules and found nothing. To see whether that result means anything, we removed one condition from a copy of the handler, twice with a different condition. Twice reported both copies. A clean scan covers only the schedules that ran; `twice-app-report/coverage.json` lists what was left out.

## Deploy it

This creates resources in your AWS account, and they can cost money.

```powershell
sam build --template-file app/template.yaml --build-dir .aws-sam/app
sam deploy --template-file .aws-sam/app/template.yaml --stack-name twice-app --region ap-southeast-2 --capabilities CAPABILITY_IAM --resolve-s3
```

The page goes online in one of two ways. Both need the output `ApiDomainName` of `twice-app`.

The live site uses Amplify Hosting, because AWS did not let our new account create CloudFront distributions. The script uploads the page and both reports, so run `twice scan` for the benchmark and for the app first:

```powershell
aws cloudformation deploy --template-file site/amplify.yaml --stack-name twice-pages --region ap-southeast-2 --parameter-overrides ApiDomainName=<ApiDomainName>
uv run twice report --intro site/judge-card.html
uv run python scripts/publish_amplify.py
```

The other way is a private S3 bucket behind CloudFront. Its template has never finished a deployment on AWS:

```powershell
sam deploy --template-file site/template.yaml --stack-name twice-site --region ap-southeast-2 --capabilities CAPABILITY_IAM --parameter-overrides ApiDomainName=<ApiDomainName>
scripts/publish_site.ps1 -Dir app/web
```

## Switch it off

`scripts/app_off.ps1` closes the API, and `scripts/app_off.ps1 -On` opens it again. Nothing is deleted, and the page tells visitors that it is switched off.

## When a claim is lost

A message that fails five times moves to a second queue, and the alarm of the stack goes off. Until then the page shows "Not confirmed", so nobody drives to a depot for blankets that are not theirs. Find the cause in the log of the function first. Then send the messages back, with the output `LostClaimsQueueArn` of the stack:

```powershell
aws sqs start-message-move-task --region ap-southeast-2 --source-arn <LostClaimsQueueArn>
```
