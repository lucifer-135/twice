"""Join what Twice knows about a handler with the settings it is deployed with.

Some hazards depend on the template, not on the code: a batch size, a visibility
timeout, a redrive policy. Each rule says whether its hazard can happen in this
deployment, and why. The rules read the template and the handler; they run nothing.
"""

import ast
from dataclasses import dataclass

from twice.cfn_yaml import CfnTag
from twice.powertools import PowertoolsSettings

LAMBDA_SQS = "https://docs.aws.amazon.com/lambda/latest/dg/with-sqs.html"
LAMBDA_SQS_ERRORS = (
    "https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-errorhandling.html"
)
POWERTOOLS_IDEMPOTENCY = (
    "https://docs.powertools.aws.dev/lambda/python/latest/utilities/idempotency/"
)
# Defaults of CloudFormation and SAM when a property is left out.
DEFAULT_FUNCTION_TIMEOUT = 3
DEFAULT_VISIBILITY_TIMEOUT = 30
DEFAULT_BATCH_SIZE = 10
DEFAULT_RETENTION_SECONDS = 345_600
FUNCTION_TYPES = ("AWS::Serverless::Function", "AWS::Lambda::Function")
RECOMMENDATION = "recommendation, also flagged by Amazon DevOps Guru"


class ConfigRuleError(Exception):
    """The template does not hold what the rules need."""


@dataclass(frozen=True)
class ConfigFinding:
    """`tw_id` is None for a recommendation that no hazard of Twice stands behind."""

    rule: str
    tw_id: str | None
    reachable: bool
    because: str
    doc_url: str


@dataclass(frozen=True)
class SqsTrigger:
    function_timeout: int
    batch_size: int
    batching_window: int
    reports_failures: bool
    visibility_timeout: int
    max_receive_count: int | None


def check_rules(
    template: dict,
    function_id: str,
    settings: PowertoolsSettings,
    handler_source: str,
) -> list[ConfigFinding]:
    trigger = read_sqs_trigger(template, function_id)
    if trigger is None:
        return []
    findings = []
    for rule in (_r1, _r2, _r3, _r4, _r5, _r6):
        finding = rule(trigger, settings, handler_source)
        if finding:
            findings.append(finding)
    return findings


def read_sqs_trigger(template: dict, function_id: str) -> SqsTrigger | None:
    """Read the SQS trigger of a function, or None when it has none."""
    resources = template.get("Resources", {})
    function = resources.get(function_id)
    if not function or function.get("Type") not in FUNCTION_TYPES:
        raise ConfigRuleError(f"the template has no function {function_id}")
    properties = function.get("Properties", {})
    globals_ = template.get("Globals", {}).get("Function", {})
    timeout = properties.get("Timeout", globals_.get("Timeout", DEFAULT_FUNCTION_TIMEOUT))
    event = _sqs_event(resources, function_id, properties)
    if event is None:
        return None
    queue = resources.get(_logical_id(event.get("Queue") or event.get("EventSourceArn")))
    queue_properties = (queue or {}).get("Properties", {})
    redrive = queue_properties.get("RedrivePolicy") or {}
    return SqsTrigger(
        function_timeout=_number(timeout),
        batch_size=_number(event.get("BatchSize", DEFAULT_BATCH_SIZE)),
        batching_window=_number(event.get("MaximumBatchingWindowInSeconds", 0)),
        reports_failures="ReportBatchItemFailures"
        in (event.get("FunctionResponseTypes") or []),
        visibility_timeout=_number(
            queue_properties.get("VisibilityTimeout", DEFAULT_VISIBILITY_TIMEOUT)
        ),
        max_receive_count=_number(redrive["maxReceiveCount"])
        if "maxReceiveCount" in redrive
        else None,
    )


def _sqs_event(resources: dict, function_id: str, properties: dict) -> dict | None:
    for event in (properties.get("Events") or {}).values():
        if event.get("Type") == "SQS":
            return event.get("Properties", {})
    for resource in resources.values():
        if resource.get("Type") != "AWS::Lambda::EventSourceMapping":
            continue
        mapping = resource.get("Properties", {})
        if _logical_id(mapping.get("FunctionName")) == function_id:
            return mapping
    return None


def _logical_id(value: object) -> str | None:
    if isinstance(value, CfnTag) and value.name == "Ref":
        return value.value
    if isinstance(value, CfnTag) and value.name == "GetAtt":
        return value.value[0]
    return None


def _number(value: object) -> int:
    if isinstance(value, CfnTag):
        raise ConfigRuleError(f"!{value.name} values cannot be read without deploying")
    return int(value)


def _r1(trigger: SqsTrigger, settings, source: str) -> ConfigFinding | None:
    if not trigger.reports_failures and trigger.batch_size > 1:
        return ConfigFinding(
            "R1",
            "TW07a",
            True,
            f"ReportBatchItemFailures is off with a batch size of "
            f"{trigger.batch_size}, so one failed message sends the whole batch back",
            LAMBDA_SQS_ERRORS,
        )
    if trigger.reports_failures and swallows_errors(source):
        return ConfigFinding(
            "R1",
            "TW07b",
            True,
            "the handler catches an error without raising it again or adding the "
            "message to batchItemFailures, so SQS deletes a message that failed",
            LAMBDA_SQS_ERRORS,
        )
    return None


def _r2(trigger: SqsTrigger, settings, source) -> ConfigFinding | None:
    expiry = settings.expires_after_seconds
    if not settings.uses_idempotency or expiry is None:
        return None
    if trigger.max_receive_count is None:
        window, how = DEFAULT_RETENTION_SECONDS, "the queue has no redrive policy"
        reachable = True
    else:
        window = trigger.max_receive_count * trigger.visibility_timeout
        how = (
            f"maxReceiveCount {trigger.max_receive_count} x visibility timeout "
            f"{trigger.visibility_timeout} s = {window} s"
        )
        reachable = trigger.max_receive_count > 1
    if expiry >= window:
        return None
    return ConfigFinding(
        "R2",
        "TW09",
        reachable,
        f"the idempotency record expires after {expiry} s, but SQS can still "
        f"deliver the message again for up to {window} s ({how})",
        POWERTOOLS_IDEMPOTENCY,
    )


def _r3(trigger, settings: PowertoolsSettings, source) -> ConfigFinding | None:
    if not settings.uses_idempotency or settings.registers_context:
        return None
    return ConfigFinding(
        "R3",
        "TW08",
        True,
        "register_lambda_context is never called, so a record left by a timed-out "
        "invocation blocks every redelivery until it expires",
        POWERTOOLS_IDEMPOTENCY,
    )


def _r4(trigger, settings: PowertoolsSettings, source) -> ConfigFinding | None:
    path = settings.event_key_jmespath or ""
    if "messageId" not in path:
        return None
    return ConfigFinding(
        "R4",
        "TW05",
        True,
        f'the idempotency key "{path}" is the SQS messageId, which a producer '
        "retry changes",
        POWERTOOLS_IDEMPOTENCY,
    )


def _r5(trigger: SqsTrigger, settings, source) -> ConfigFinding | None:
    needed = 6 * trigger.function_timeout + trigger.batching_window
    if trigger.visibility_timeout >= needed:
        return None
    return ConfigFinding(
        "R5",
        None,
        True,
        f"{RECOMMENDATION}: the visibility timeout of {trigger.visibility_timeout} s "
        f"is below 6 x the function timeout {trigger.function_timeout} s plus the "
        f"batching window {trigger.batching_window} s = {needed} s",
        LAMBDA_SQS,
    )


def _r6(trigger, settings: PowertoolsSettings, source) -> ConfigFinding | None:
    if not settings.uses_idempotency or settings.event_key_jmespath:
        return None
    return ConfigFinding(
        "R6",
        "TW01",
        True,
        "IdempotencyConfig has no event_key_jmespath, so Powertools hashes the "
        "whole record, whose receive count changes on every delivery",
        POWERTOOLS_IDEMPOTENCY,
    )


def swallows_errors(source: str) -> bool:
    """Say whether a broad except block neither raises again nor reports the message.

    A message counts as reported when the block appends to the list that the handler
    returns under "batchItemFailures".
    """
    tree = ast.parse(source)
    failure_lists = _returned_failure_lists(tree)
    for handler in (n for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler)):
        if not _is_broad(handler):
            continue
        body = [node for statement in handler.body for node in ast.walk(statement)]
        if any(isinstance(node, ast.Raise) for node in body):
            continue
        if any(_appends_to(node, failure_lists) for node in body):
            continue
        return True
    return False


def _returned_failure_lists(tree: ast.AST) -> set[str]:
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Dict):
            for key, value in zip(node.value.keys, node.value.values, strict=True):
                if (
                    isinstance(key, ast.Constant)
                    and key.value == "batchItemFailures"
                    and isinstance(value, ast.Name)
                ):
                    names.add(value.id)
    return names


def _is_broad(handler: ast.ExceptHandler) -> bool:
    caught = handler.type
    return caught is None or (
        isinstance(caught, ast.Name) and caught.id in ("Exception", "BaseException")
    )


def _appends_to(node: ast.AST, names: set[str]) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "append"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in names
    )
