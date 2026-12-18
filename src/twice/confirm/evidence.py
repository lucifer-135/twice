"""Keep what AWS showed during a confirm run, before the stack and its log are deleted.

The proof file holds numbers. This adds the lines of the function's log that show
each delivery, and the item before and after, so a reader can check the numbers.
"""

import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from urllib.parse import quote

from botocore.client import BaseClient
from botocore.exceptions import BotoCoreError, ClientError

from twice.redact import redact_strings

QUERY = (
    'fields @timestamp, messageId, receiveCount | filter twice = "invoke" '
    "| sort @timestamp asc"
)
QUERY_TIME_LIMIT_SECONDS = 90
POLL_SECONDS = 2


class EvidenceError(Exception):
    """The log query did not give a result."""


@dataclass(frozen=True)
class Evidence:
    """`note` says why a part is missing; the numbers of the proof stand without it."""

    finding_id: str
    log_lines: list[dict]
    receive_counts: list[int]
    item_before: dict
    item_after: dict
    console_links: list[str]
    note: str = ""


def collect_evidence(
    finding_id: str,
    message_ids: set[str],
    logs: BaseClient,
    log_group: str,
    started_at: int,
    items: tuple[dict, dict],
    links: list[str],
    expected: int = 0,
) -> Evidence:
    """Query the log of the last attempt and pick the item that changed.

    `items` holds the table before and after the run, each as item key to item.
    `expected` is the number of deliveries that the run has already seen in the log.
    """
    note = ""
    try:
        lines = query_invocations(
            logs, log_group, started_at, int(time.time()) + 60, expected
        )
    except (EvidenceError, ClientError, BotoCoreError) as error:
        # The numbers are proven by now, so this must not throw the proof away.
        lines, note = [], str(error)
    lines = [line for line in lines if line.get("messageId") in message_ids]
    before, after = changed_item(*items)
    return Evidence(
        finding_id=finding_id,
        log_lines=lines,
        receive_counts=[int(line["receiveCount"]) for line in lines],
        item_before=before,
        item_after=after,
        console_links=links,
        note=note,
    )


def query_invocations(
    logs: BaseClient,
    log_group: str,
    start: int,
    end: int,
    expected: int = 0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[dict]:
    """Run the Logs Insights query and wait for its result, for 90 s at most.

    Logs Insights can lag behind the log, so the query runs again while it returns
    fewer than `expected` lines. When the time is up, what there is has to do.
    """
    deadline = clock() + QUERY_TIME_LIMIT_SECONDS
    lines = None
    query_id = None
    while clock() < deadline:
        if query_id is None:
            query_id = logs.start_query(
                logGroupName=log_group, startTime=start, endTime=end, queryString=QUERY
            )["queryId"]
        response = logs.get_query_results(queryId=query_id)
        status = response["status"]
        if status in ("Failed", "Cancelled", "Timeout"):
            raise EvidenceError(f"the log query ended with the status {status}")
        if status == "Complete":
            lines = [
                {cell["field"]: cell["value"] for cell in row if cell["field"] != "@ptr"}
                for row in response["results"]
            ]
            if len(lines) >= expected:
                return lines
            query_id = None
        sleep(POLL_SECONDS)
    if lines is None:
        raise EvidenceError(
            f"the log query did not complete within {QUERY_TIME_LIMIT_SECONDS} s"
        )
    return lines


def changed_item(before: dict, after: dict) -> tuple[dict, dict]:
    """Return the first item, by key, that the run changed, or two empty items."""
    for key in sorted(before.keys() | after.keys()):
        if before.get(key) != after.get(key):
            return before.get(key, {}), after.get(key, {})
    return {}, {}


def console_links(region: str, log_group: str, table_name: str | None) -> list[str]:
    console = f"https://{region}.console.aws.amazon.com"
    links = [
        f"{console}/cloudwatch/home?region={region}#logsV2:log-groups/log-group/"
        f"{quote(log_group, safe='')}"
    ]
    if table_name:
        links.append(
            f"{console}/dynamodbv2/home?region={region}#item-explorer?table={table_name}"
        )
    return links


def redact(evidence: Evidence) -> Evidence:
    return Evidence(**redact_strings(asdict(evidence)))
