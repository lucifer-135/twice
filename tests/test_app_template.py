"""The AWS template of the blanket app, and the script that switches it off."""

import re
from pathlib import Path

import pytest

from twice.loader import load_handler

ROOT = Path(__file__).parent.parent
APP = ROOT / "app"
CODE = {
    "ApiFunction": APP / "api" / "handler.py",
    "WorkerFunction": APP / "worker" / "claims.py",
}


@pytest.fixture(scope="module")
def template(load_template):
    return load_template(APP / "template.yaml")


@pytest.fixture
def resources(template):
    return {
        name: item.get("Properties", {}) for name, item in template["Resources"].items()
    }


def allowed_actions(function):
    """Return {table or queue: actions} from the policies of a function."""
    return {
        statement["Resource"]["GetAtt"].removesuffix(".Arn"): set(statement["Action"])
        for policy in function["Policies"]
        for statement in policy["Statement"]
    }


def test_template_has_the_routes_of_the_code(resources, restore_process):
    routes = load_handler(CODE["ApiFunction"], "ROUTES", True, project_root=APP)

    events = resources["ApiFunction"]["Events"].values()
    assert {
        f"{event['Properties']['Method']} {event['Properties']['Path']}"
        for event in events
    } == routes.keys()


@pytest.mark.parametrize("name", CODE)
def test_functions_get_the_variables_they_read(resources, name):
    used = set(re.findall(r'os\.environ\["(\w+)"\]', CODE[name].read_text("utf-8")))

    function = resources[name]
    assert set(function["Environment"]["Variables"]) == used
    assert (APP / function["CodeUri"] / function["Handler"]).with_suffix(".py") == (
        CODE[name]
    )


def test_api_cannot_change_a_count(resources):
    """Only the message handler may, because only it is safe to repeat."""
    allowed = allowed_actions(resources["ApiFunction"])

    assert allowed == {
        "StockTable": {"dynamodb:PutItem", "dynamodb:Query"},
        "RequestsTable": {"dynamodb:Query"},
        "ClaimQueue": {"sqs:SendMessage"},
    }


def test_message_comes_back_only_after_the_handler_has_ended(template, resources):
    """AWS recommends six times the timeout of the function."""
    timeout = template["Globals"]["Function"]["Timeout"]

    assert resources["ClaimQueue"]["VisibilityTimeout"] >= 6 * timeout


def test_lost_message_raises_an_alarm(resources):
    redrive = resources["ClaimQueue"]["RedrivePolicy"]
    alarm = resources["LostClaimsAlarm"]

    assert redrive["deadLetterTargetArn"] == {"GetAtt": "LostClaimsQueue.Arn"}
    assert alarm["Dimensions"] == [
        {"Name": "QueueName", "Value": {"GetAtt": "LostClaimsQueue.QueueName"}}
    ]


def test_api_has_a_limit(resources):
    """Without one, a single visitor could use up the whole account."""
    limits = resources["Api"]["DefaultRouteSettings"]

    assert limits == {"ThrottlingRateLimit": 20, "ThrottlingBurstLimit": 40}


def test_tables_forget_old_drives(resources):
    for table in ("StockTable", "RequestsTable"):
        assert resources[table]["TimeToLiveSpecification"] == {
            "AttributeName": "expires_at",
            "Enabled": True,
        }


@pytest.fixture
def app_off(template, run_with_fake_aws):
    return run_with_fake_aws(ROOT / "scripts" / "app_off.ps1", template["Outputs"])


@pytest.mark.parametrize(
    ("arguments", "option"),
    [
        ([], "--disable-execute-api-endpoint"),
        (["-On"], "--no-disable-execute-api-endpoint"),
    ],
)
def test_app_off_closes_and_opens_the_api(app_off, arguments, option):
    result, [_, update] = app_off(*arguments)

    assert update[:2] == ["apigatewayv2", "update-api"]
    assert update[update.index("--api-id") + 1] == "the-ApiId"
    assert option in update
    assert result.returncode == 0


@pytest.mark.parametrize("service", ["cloudformation", "apigatewayv2"])
def test_app_off_does_not_claim_success_when_aws_fails(app_off, service):
    result, _ = app_off(fails_at=service)

    assert "off" not in result.stdout
    assert result.returncode == 1
