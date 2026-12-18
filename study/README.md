# Handlers written by AI models

When AI models write an SQS handler that works, how many of those handlers still lose or double an effect after a crash or a repeated message? And how many of those would a plain "send it twice" test find? This folder holds a small study of that question. Twice judges every answer, and no model takes part in judging.

Everything in this file up to the section "Results" was written and committed before the first answer existed. The commit carries the tag `study-frozen`, and none of the prompts or rules changes after it.

## What the models are asked

There are two tasks for the same winter blanket drive:

- `take`: take the requested blankets out of a depot's stock and record the request.
- `return`: put returned blankets back into the stock and record the return.

Neither task sends a notice. Between a database write and a notice, no handler can be safe against both loss and doubling, so with a notice every answer would fail and the number would say nothing.

Each task has two prompt versions, in `prompts/`. `plain` says only what the handler must do. `safe` adds this sentence and nothing else: "SQS can deliver a message more than once, and the function can stop at any point. The result must still be correct." A test checks that the two versions differ in that sentence only.

Each prompt gives the table names and keys, the environment variables, the trigger settings (batch size 1, `ReportBatchItemFailures` off), one sample message, the function name `handler(event, context)`, the allowed imports (boto3, botocore and the Python standard library) and the form of the answer: one Python file in one code block.

## How the answers are collected

Four models from at least two vendors answer through the Amazon Bedrock Converse API, with default settings, no system prompt and no tools. `models.json` holds a short alias, the exact model ID, the Region and the date for each one. Each model answers each task and version five times: 2 tasks × 2 versions × 4 models × 5 answers = 80 answers, 40 for each version.

`generate.py` writes each answer unchanged to `generated/<task>/<version>/<alias>-<n>.txt`. The code beside it, in the `.py` file, is the text of the first fenced code block. When the answer has no block, the whole answer is the code; when a block is never closed, it runs to the end of the answer. No answer is asked for again because it is bad, and none is replaced. The token counts go to `generated/usage.jsonl`.

## How the answers are judged

`run.py` handles each answer in its own process, with fake AWS credentials and with the network blocked during every run. Each answer is put into one of these classes:

- `NOT_RUN`: the code does not parse, or it imports a module other than boto3, botocore and the Python standard library.
- `NOT_WORKING`: with nothing going wrong, the handler does not leave the expected state. `expected.py` checks only the stock count of the depot and that `Requests` holds an item with the key of the message. The model chooses the other attribute names, so they are not checked.
- `UNMODELED`: Twice could not judge at least one schedule, for example because the handler calls an AWS operation that Twice does not model, or because the scan did not finish within 15 minutes.
- `CLEAN`: no schedule loses or doubles an effect.
- Unsafe: `DUPLICATED`, `LOST`, `DIVERGED`, or several of them joined by `+`.

Rules fixed by the tag:

1. An answer works when its clean run leaves the expected state and no schedule is `UNMODELED`. Only working answers form the denominator. Every share is a share of working answers, and the counts are given next to it.
2. A `RISK` finding (TW05, a key taken from the SQS `messageId`) is counted in its own column and never as unsafe.
3. Every answer is scanned with `markers = ["dynamodb:Requests"]`, because the prompt names that table as the record of requests.
4. The plain repeat test is the baseline `naive` of TwiceBench: it only delivers each message a second time. It runs on the same answer, and `results.json` keeps its result beside Twice's.
5. The headline number is the share of working answers that are unsafe, **over both prompt versions together**, with the number of those that `naive` misses. It is fixed here so that the more striking half cannot be picked afterwards.
6. There is no repair round. Asking a model again could fix an answer even without Twice's finding, so a repair round would need a control group.

## Check by hand

Before anyone looks at the results, `run.py --blind` picks up to 10 unsafe and 10 clean working answers with a fixed random seed and prints them in mixed order, without the verdicts. The builder writes down "safe", "loses" or "doubles" for each one. That first agreement is reported as "k of n" and never replaced. Every difference is looked into afterwards; a fault in Twice gets a failing test, a fix and a full rerun, and both numbers are reported.

## Expectation

This guess was written before the first answer existed: the sentence in `safe` moves some answers from `DUPLICATED` to `LOST`, because writing the record first is the common fix, and a handler that writes the record first and then crashes skips the stock change on the next delivery (the `tw02` mistake of TwiceBench). The result is reported whether it agrees with this guess or not.

## Limits

These are the builder's own prompts, for two tasks, with one answer at a time from each model, on the models of one day. The results say nothing about other tasks, other prompts or code that a person reviews before it ships. "Safe by Accident" (arXiv 2611.10585, November 2026) measured a similar question for SQLite code; this study is not the first of its kind.

## Run it

From the repository root:

```powershell
uv run python -m study.generate
uv run python -m study.run --blind
uv run python -m study.run
```

The first command calls Bedrock and costs a little money. The other two run only on this computer.

## Results

Not run yet.
