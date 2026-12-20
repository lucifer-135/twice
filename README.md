# Twice

Forty blankets are on the shelf and the app says zero. Twice finds the bug behind that.

Twice tests Python AWS Lambda handlers triggered by Amazon SQS. It runs your handler on your own computer, stops it at each AWS call, delivers the message again, and reports every effect that happened twice or never. It is for whoever writes the code behind a winter drive or a New Year sale: test it before the busy night, not during it.

[Blanket app](https://main.d2whadk1hkgsof.amplifyapp.com/index.html) | [Live report](https://main.d2whadk1hkgsof.amplifyapp.com/report/index.html) | [Try it yourself](#try-it)

![Report page: the first delivery takes 40 blankets and crashes, the second delivery takes 40 again, and the stock ends at 0 instead of 40](docs/images/report-done-twice.png)

## How to judge this in 90 seconds

1. [Use it with a friend.](https://main.d2whadk1hkgsof.amplifyapp.com/index.html) Open the blanket app, send the link of your drive to a second phone, and both claim the last bundle. One of you gets it.
2. [Find the bad moment.](https://main.d2whadk1hkgsof.amplifyapp.com/report/index.html#tw02_marker_before_dispatch-crash_after-warm-k2-v1) Pick where the handler crashes. One of the three moments loses the request.
3. [See the proof.](https://main.d2whadk1hkgsof.amplifyapp.com/report/index.html#tw01_blanket_dispatch-crash_after-warm-k1-v1) This bug was repeated on AWS: the message came twice, and the stock ended at 0 instead of 40.
4. [Run it yourself.](#try-it) Three commands, and no AWS account.

The app is an example with made-up data. [Its own report](https://main.d2whadk1hkgsof.amplifyapp.com/app-report/index.html) shows what Twice tried on its message handler.

## The bug

SQS delivers a message at least once. When a Lambda function dies after its work and before SQS hears about it, the same message comes back. This handler passes every ordinary test:

```python
def handler(event, context):
    for record in event["Records"]:
        request = json.loads(record["body"])
        dynamodb.update_item(...)  # takes 40 blankets out of the depot
```

Twice stops it right after `update_item`, delivers the message again, and reports "40 blankets taken out twice", with the line of code and the moment of the crash. The winter drive in the examples is invented.

The obvious fix is to write "done" first. Twice then shows the opposite bug: after a crash between the two writes, the request says done and no blankets ever leave.

![Report page: the handler crashes between its two writes, the second delivery does nothing, and the stock stays at 80 instead of 40](docs/images/report-never-done.png)

On the page you can tear the first slip at another place and see what that crash does. Both writes in one DynamoDB transaction solve it: [tw01_blanket_dispatch_fixed.py](bench/handlers/tw01_blanket_dispatch_fixed.py) has no finding in its 18 schedules.

## The blanket app

Volunteers use it on their phones to claim blankets for a shelter. Here two browser windows of the size of a phone claimed the last bundle on the live page at the same moment. One got it, and the other was told that it is taken.

<img src="docs/images/two-phones.png" width="560" alt="Two phone-sized windows after claiming the same last bundle: one shows Already taken, the other shows Yours, and both count 0 blankets">

## Where AWS fits

| Part | AWS services |
|---|---|
| Blanket app | Amplify Hosting serves the page. API Gateway and Lambda take a claim and put it on an SQS queue. A second Lambda function works on the queue and changes the count in DynamoDB. |
| `twice confirm` | CloudFormation, through the AWS SAM CLI, builds a small stack with SQS, Lambda and DynamoDB. Twice reads the deliveries from CloudWatch Logs and then deletes the stack. |
| `twice scan` | None. It runs on your computer with a simulated AWS. |

## Try it

You need [uv](https://docs.astral.sh/uv/) and no AWS account. [moto](https://github.com/getmoto/moto) stands in for AWS.

```shell
uv sync
uv run twice scan --config bench/twice.toml
uv run twice report --open
```

The scan ends with exit code 1, because these handlers have bugs on purpose. On the page, pick the moment of the crash and see what happens to the number. The scan also writes a regression test for each bug to `twice-report/regression/`. It fails until the handler is fixed.

To see an application with a handler that passes, run `uv run python app/local_server.py` and open http://127.0.0.1:8787. Open the link of your drive in a second window and claim the last bundle in both. [app/README.md](app/README.md) explains it.

## Test your own handler

Put a `twice.toml` next to your code:

```toml
[handler.dispatch]
entry = "app.py:handler"          # file and function
setup = "setup_aws.py:create"     # creates your tables and queues in moto
messages = "messages.json"        # one or more real message bodies

[handler.dispatch.phrases]
"dynamodb:Stock" = "{delta} blankets taken out"

[contracts]
"dynamodb:AuditLog" = "may-duplicate"
```

Then run `uv run twice scan`. Every effect has to happen exactly once unless `[contracts]` says otherwise. Two more settings are useful:

- `batch_size` is the number of messages for each invocation.
- `conflict_message` names a second message. Twice then runs the two at the same time, in the different orders of their AWS calls.

`twice confirm FINDING` repeats a finding on real AWS, in a stack that it deletes afterwards. It can cost money. On 20 December 2026 it confirmed three findings of the benchmark in `ap-southeast-2`: TW01 in `tw01_blanket_dispatch`, and TW02 and TW03 in `tw02_marker_before_dispatch`. For TW01 the function died, SQS delivered the message a second time, and 80 blankets left the depot instead of 40, as in the run on the computer. For TW03 it sends two copies of one request, because SQS cannot be made to deliver one message twice at the same moment.

![Panel of the report: the stock ended at 0 on AWS and in the simulation, and at 40 when nothing goes wrong](docs/images/confirmed-on-aws.png)

### More commands

- `twice config --template template.yaml --function Worker` compares the settings of the queue and the function in a SAM template with the handler. For example, it finds a Powertools record that expires while SQS can still deliver the message again. It runs nothing and deploys nothing.
- `twice fix FINDING` changes a copy of the handler, runs every schedule on the copy and prints the number of findings before and after. Your own files stay as they are. It has templates for TW03 and TW07b only.
- `twice scan --sarif twice.sarif` also writes the findings for GitHub code scanning. [.github/workflows/twice.yml](.github/workflows/twice.yml) is an example.

### Use the tests you have

```python
@pytest.mark.twice(handler="dispatch")
@mock_aws
def test_dispatch():
    create_tables()
    handler(EVENT, None)
    assert blankets_left() == 40
```

`pytest --twice` runs this test once for every schedule of the handler. The call to `handler` then runs the whole schedule, with its crash and its second delivery. If only the assertion fails and Twice sees no broken effect, you get a warning and not a failure. The test has to pass as many records as `messages` holds. It cannot see changes that it made to the handler's module, because every schedule imports the module again.

## How it works

1. Twice runs the handler once without a fault and records every AWS call.
2. From these calls it plans one schedule for each fault: a crash, a timeout or an AWS error at each call, a plain second delivery, and two deliveries at once.
3. Each schedule starts with a fresh simulated AWS and a virtual clock, so no run waits or affects the next one.
4. A model of SQS decides when the message comes back, and when it goes to the dead-letter queue.
5. Twice compares the effects and the final tables with the clean run, names the kind of bug, and groups the schedules that share a cause.

## Hard problems and trade-offs

**Where to crash.** Stopping whole invocations finds only 4 of the 12 bugs in the benchmark. Most bugs sit between two AWS calls. Twice wraps the method of botocore through which all calls go, and stops the handler before or after any of them. That method is private, so a new version of botocore can break Twice. Calls that do not use botocore are not stopped.

**Two deliveries at once.** Two real threads with waits show a race sometimes. Twice gives the turn to one delivery at a time and changes it only at an AWS call, so each order can be repeated exactly. That is enough for two Lambda environments, which share nothing but AWS. A race between threads inside one handler stays invisible.

**What counts as wrong.** Asking for rules would mean that you have to know the bug first. Twice takes your handler's own clean run as the reference and ignores values that change on every run, such as times and random IDs. The price: a mistake that the clean run already makes is not reported.

**Proof on AWS.** Equal numbers alone could come from an unrelated failure. `twice confirm` accepts a finding only when the deliveries in the logs, the dead-letter queue and the effects all match the run on your computer. For two deliveries at once, the log also has to show that they overlapped. It refuses handlers that it cannot pack, and some kinds of findings, because it cannot cause them on AWS.

**Too many orders.** Two deliveries with 7 calls each have 3,432 orders. Twice tries the ones with the fewest changes of turn first and stops at 500 for each handler. A random sample could miss the simple case. When orders are left out, the coverage line says how many.

**A cancel before its claim.** A standard queue does not keep order, so the blanket app can see a cancel first. It stores a "cancelled" record, and the claim that arrives later does nothing. A FIFO queue would keep the order, but a message can still be sent twice by a phone that lost its connection, so the record is needed anyway.

## The bugs it names

| ID | What went wrong |
|---|---|
| [TW01](docs/hazards/TW01.md) | Nothing stops a second run from doing it again |
| [TW02](docs/hazards/TW02.md) | Marked as done before the work was done |
| [TW03](docs/hazards/TW03.md) | Two runs read the same old value |
| [TW04](docs/hazards/TW04.md) | What it remembers is lost with the process |
| [TW05](docs/hazards/TW05.md) | The message ID stands for the request |
| [TW06](docs/hazards/TW06.md) | Sent before it was marked as sent |
| [TW07a](docs/hazards/TW07a.md) | The whole batch runs again |
| [TW07b](docs/hazards/TW07b.md) | A failed message is reported as done |
| [TW08](docs/hazards/TW08.md) | The lock of a dead run is never released |
| [TW09](docs/hazards/TW09.md) | The record of the first run expired too early |
| [TW10](docs/hazards/TW10.md) | Two messages used the same old value |
| [TW11](docs/hazards/TW11.md) | The second run wrote another result |

Each page has a handler with the bug and the fix.

## Benchmark

`bench/` has 12 handlers with a known bug and 6 correct ones.

| Method | Bugs found | False alarms |
|---|---|---|
| Twice | 12 of 12 | 0 of 6 |
| Crashes of whole invocations | 4 of 12 | 0 of 6 |
| A second delivery | 3 of 12 | 0 of 6 |

First measured on 17 December 2026, and again with the same result on 20 December, with `uv run twice bench`. This is a result for this benchmark only. The same person built Twice and the benchmark, so it shows that known bugs are covered, and not how Twice does on other code.

Two cases come from real bugs in Powertools for AWS Lambda, [#1038](https://github.com/aws-powertools/powertools-lambda-python/issues/1038) and [#4759](https://github.com/aws-powertools/powertools-lambda-python/issues/4759). Both have been fixed, and the benchmark runs them with the old versions 1.26.6 and 2.41.0. Twice was told where to look for #4759: the timeout fault was added after reading that issue. The handler of #1038 also fails on version 3.42.1, because the fix works only when a handler calls `register_lambda_context`.

These two cases need their own environments. Without them the benchmark counts both as missed. On Windows:

```powershell
uv venv envs/pt1266 --python 3.11
uv pip install --python envs/pt1266/Scripts/python.exe "aws-lambda-powertools==1.26.6" boto3 moto pytest time-machine -e .
uv venv envs/pt241 --python 3.12
uv pip install --python envs/pt241/Scripts/python.exe "aws-lambda-powertools==2.41.0" boto3 moto pytest time-machine -e .
```

## What "0 findings" means

It means that no schedule Twice ran broke an effect. It does not prove that the handler is right. After each scan, `coverage.json` lists how many schedules ran and what was left out, such as two faults in one run.

## Limits

- Python handlers with an SQS trigger only.
- Only AWS calls through botocore are recorded. Twice does not judge plain HTTP calls, and says so.
- Some handlers are reported as not judged: those that make AWS calls from their own threads in a race or after they returned, that pass their own `ClientRequestToken`, or that use DynamoDB in a fixed Region other than that of the run. For the last case, set `AWS_DEFAULT_REGION` to the Region of the handler.
- `twice.toml` has to lie in a folder above the handler. Code outside that folder counts as an installed library.
- A handler that does not end within 60 seconds, or within its own timeout if that is longer, stops the scan without a report. A retry loop behind a bare `except:` does this.
- Twice tries one fault in each run.
- Twice does not find two claims that overwrite each other when nothing leaves the handler, because the table then ends as it does after one order of the two messages.
- moto is not AWS. A finding is a strong hint until it is repeated on AWS.
- Twice is a tester and not a verifier.

## Related work

- [Flux](https://www.usenix.org/conference/osdi23/presentation/ding) verifies whether serverless applications are safe to repeat, and repairs what is not. Twice runs a Python handler through the deliveries of SQS and shows the moment that breaks it.
- [Rainmaker](https://www.usenix.org/conference/nsdi23/presentation/chen-yinfang) injects cloud errors while the existing tests of an application run. Twice also models how SQS delivers again.
- Filibuster (SoCC '21) injects failures between microservices. Twice does it between the AWS calls of one function.
- ACIDRain (SIGMOD '17) and Clotho (OOPSLA '19) look for transactions of SQL applications that disturb each other. TW10 uses the same idea for Lambda handlers on DynamoDB.
- "Safe by Accident" ([arXiv 2611.10585](https://arxiv.org/abs/2611.10585)) crashes AI-written code on a local SQLite database, and LIMBO ([arXiv 2609.29095](https://arxiv.org/abs/2609.29095)) tests the tool calls of AI agents. Twice tests handlers with a queue.
- AWS Fault Injection Service, the LocalStack Chaos API and `failure-lambda` cause errors. They leave it to you to notice a wrong result.
- Amazon DevOps Guru and [serverless-rules](https://github.com/awslabs/serverless-rules) check settings. They do not run the handler.
- The state machines of [Hypothesis](https://hypothesis.readthedocs.io/) try random steps that you describe. Twice takes the steps from a run.

## Status

| Part | State |
|---|---|
| Crashes, timeouts, errors, second delivery, batches | Done |
| Two deliveries at once, two different messages at once | Done |
| Report page, regression tests, benchmark | Done |
| Blanket app | Runs locally and on AWS |
| `twice confirm`, with the log lines it saw | Three findings confirmed on AWS (TW01, TW02, TW03), the rest tested against a simulated AWS |
| Repeats by the sender with a new message ID | Done |
| Checks of SAM templates | Done, six rules |
| Reuse of your own tests | Done |
| `twice fix` | TW03 and TW07b only |
| SARIF for GitHub code scanning | The scan runs on GitHub; no upload yet, which needs a public repository |

## Security

If Twice finds a bug in AWS code, please do not open a public issue here with a reproducer. Report it to aws-security@amazon.com first.

## About

[docs/AI_USAGE.md](docs/AI_USAGE.md) says which AI tools wrote this project, and [THIRD_PARTY.md](THIRD_PARTY.md) lists the software it uses. The licence is [Apache-2.0](LICENSE).

Twice is not affiliated with or endorsed by Amazon Web Services. AWS, Amazon SQS, AWS Lambda and Amazon DynamoDB are trademarks of Amazon.com, Inc. or its affiliates.
