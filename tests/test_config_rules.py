from pathlib import Path

import pytest

from twice.cfn_yaml import CfnTag, load_template
from twice.cli import main
from twice.config_rules import ConfigRuleError, check_rules, swallows_errors
from twice.powertools import PowertoolsSettings

EXAMPLE = Path(__file__).parent.parent / "examples" / "tw09"

NO_POWERTOOLS = PowertoolsSettings(
    uses_idempotency=False,
    expires_after_seconds=None,
    event_key_jmespath=None,
    registers_context=False,
)


def powertools(**values):
    defaults = {
        "uses_idempotency": True,
        "expires_after_seconds": 3600,
        "event_key_jmespath": "powertools_json(body).request_id",
        "registers_context": True,
    }
    return PowertoolsSettings(**(defaults | values))


def template(
    timeout=10,
    visibility=60,
    max_receive=5,
    batch_size=1,
    rbif=False,
    window=None,
):
    event = {"Queue": CfnTag("GetAtt", ["Requests", "Arn"]), "BatchSize": batch_size}
    if rbif:
        event["FunctionResponseTypes"] = ["ReportBatchItemFailures"]
    if window is not None:
        event["MaximumBatchingWindowInSeconds"] = window
    queue = {"VisibilityTimeout": visibility}
    if max_receive is not None:
        queue["RedrivePolicy"] = {
            "deadLetterTargetArn": CfnTag("GetAtt", ["Lost", "Arn"]),
            "maxReceiveCount": max_receive,
        }
    return {
        "Resources": {
            "Worker": {
                "Type": "AWS::Serverless::Function",
                "Properties": {
                    "Timeout": timeout,
                    "Events": {"Work": {"Type": "SQS", "Properties": event}},
                },
            },
            "Requests": {"Type": "AWS::SQS::Queue", "Properties": queue},
            "Lost": {"Type": "AWS::SQS::Queue"},
        }
    }


def rules(found):
    return {(finding.rule, finding.tw_id) for finding in found}


def test_loader_accepts_cfn_tags(tmp_path):
    path = tmp_path / "template.yaml"
    path.write_text(
        "Resources:\n"
        "  Q:\n"
        "    Type: AWS::SQS::Queue\n"
        "    Properties:\n"
        "      QueueName: !Sub '${AWS::StackName}-q'\n"
        "      Arn: !GetAtt Other.Arn\n"
        "      Pick: !Select [0, !GetAZs '']\n"
        "      Both: !If [IsProd, !Ref A, !Ref B]\n",
        encoding="utf-8",
    )

    loaded = load_template(path)["Resources"]["Q"]["Properties"]

    assert loaded["QueueName"] == CfnTag("Sub", "${AWS::StackName}-q")
    assert loaded["Arn"] == CfnTag("GetAtt", ["Other", "Arn"])
    assert loaded["Pick"] == CfnTag("Select", [0, CfnTag("GetAZs", "")])
    assert loaded["Both"].value[1] == CfnTag("Ref", "A")


def test_loader_still_refuses_python_objects(tmp_path):
    path = tmp_path / "template.yaml"
    path.write_text("x: !!python/object/apply:os.system ['echo']\n", encoding="utf-8")

    with pytest.raises(Exception, match="python/object"):
        load_template(path)


def test_r1_rbif_off_with_batch_2():
    found = check_rules(template(batch_size=2), "Worker", NO_POWERTOOLS, "")

    assert ("R1", "TW07a") in rules(found)


def test_r1_not_flagged_for_batch_1():
    found = check_rules(template(batch_size=1), "Worker", NO_POWERTOOLS, "")

    assert not any(finding.rule == "R1" for finding in found)


SWALLOWS = """
def handler(event, context):
    failures = []
    for record in event["Records"]:
        try:
            work(record)
        except Exception:
            print("failed")
    return {"batchItemFailures": failures}
"""

REPORTS = SWALLOWS.replace(
    'print("failed")',
    'failures.append({"itemIdentifier": record["messageId"]})',
)


def test_r1_swallowed_error_with_rbif():
    found = check_rules(template(batch_size=2, rbif=True), "Worker", NO_POWERTOOLS, SWALLOWS)

    assert ("R1", "TW07b") in rules(found)


def test_r1_reported_error_is_fine():
    assert not swallows_errors(REPORTS)
    assert not swallows_errors(SWALLOWS.replace('print("failed")', "raise"))
    assert not swallows_errors(SWALLOWS.replace("except Exception", "except KeyError"))


def test_r2_tw09_demo_values():
    found = check_rules(
        template(visibility=60, max_receive=5),
        "Worker",
        powertools(expires_after_seconds=30),
        "",
    )

    [r2] = [finding for finding in found if finding.rule == "R2"]
    assert r2.tw_id == "TW09"
    assert r2.reachable is True
    assert "300 s" in r2.because


def test_r2_long_expiry_not_flagged():
    found = check_rules(
        template(visibility=60, max_receive=5),
        "Worker",
        powertools(expires_after_seconds=3600),
        "",
    )

    assert not any(finding.rule == "R2" for finding in found)


def test_r2_without_redrive_uses_the_retention_period():
    found = check_rules(
        template(max_receive=None), "Worker", powertools(expires_after_seconds=3600), ""
    )

    [r2] = [finding for finding in found if finding.rule == "R2"]
    assert "no redrive policy" in r2.because


def test_r3_missing_register_context():
    found = check_rules(template(), "Worker", powertools(registers_context=False), "")

    assert ("R3", "TW08") in rules(found)


def test_r4_messageid_key_path():
    settings = powertools(event_key_jmespath="messageId")

    found = check_rules(template(), "Worker", settings, "")

    assert ("R4", "TW05") in rules(found)


def test_r5_visibility_recommendation():
    found = check_rules(
        template(timeout=10, visibility=50, window=0), "Worker", NO_POWERTOOLS, ""
    )

    [r5] = [finding for finding in found if finding.rule == "R5"]
    assert r5.tw_id is None
    assert "recommendation, also flagged by Amazon DevOps Guru" in r5.because
    assert "60 s" in r5.because


def test_r5_counts_the_batching_window():
    found = check_rules(
        template(timeout=10, visibility=60, window=5), "Worker", NO_POWERTOOLS, ""
    )

    assert ("R5", None) in rules(found)


def test_r6_default_key_on_sqs():
    found = check_rules(template(), "Worker", powertools(event_key_jmespath=None), "")

    [r6] = [finding for finding in found if finding.rule == "R6"]
    assert r6.tw_id == "TW01"


def test_correct_setup_has_no_findings():
    assert check_rules(template(), "Worker", powertools(), REPORTS) == []


def test_unknown_function_is_an_error():
    with pytest.raises(ConfigRuleError, match="Nope"):
        check_rules(template(), "Nope", NO_POWERTOOLS, "")


def test_function_without_sqs_trigger_has_no_findings():
    plain = template()
    plain["Resources"]["Worker"]["Properties"]["Events"] = {}

    assert check_rules(plain, "Worker", powertools(event_key_jmespath=None), "") == []


def test_cli_reads_the_demo_template(capsys):
    code = main(
        [
            "config",
            "--template",
            str(EXAMPLE / "template.yaml"),
            "--function",
            "Worker",
        ]
    )

    out = capsys.readouterr().out
    assert code == 1
    assert "R2  TW09" in out
    assert "reachable in this deployment: yes" in out
    assert "5 x visibility timeout 60 s = 300 s" in out
    assert "R5" not in out
