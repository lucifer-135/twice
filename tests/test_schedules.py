import json
from collections import Counter
from pathlib import Path

from twice.config import HandlerConfig
from twice.faults import FaultKind
from twice.schedules import MessageSpec, enumerate_schedules, from_json, to_json

CALL_FAULTS = {
    "crash_before",
    "crash_after",
    "error",
    "error_after_apply",
    "timeout_after",
}
# Later kinds, such as concurrent deliveries, are counted in their own tests.
SINGLE_FAULT_KINDS = CALL_FAULTS | {"duplicate", "crash_at_end"}


def handler_config(batch_size=1):
    return HandlerConfig(
        name="orders",
        entry_file=Path("app.py"),
        entry_function="handler",
        setup_file=Path("setup_aws.py"),
        setup_function="create_resources",
        bodies=["{}"] * batch_size,
        batch_size=batch_size,
    )


def schedules_of(*kinds, batch_size=1, clean_call_count=2):
    schedules = enumerate_schedules(handler_config(batch_size), clean_call_count)
    return [schedule for schedule in schedules if schedule.kind in kinds]


def test_single_fault_count():
    schedules = schedules_of(*SINGLE_FAULT_KINDS, clean_call_count=2)

    assert len(schedules) == 24
    assert Counter(schedule.env for schedule in schedules) == {"warm": 12, "cold": 12}


def test_batch_faults_span_whole_batch():
    schedules = schedules_of(*SINGLE_FAULT_KINDS, batch_size=2, clean_call_count=6)
    crashes = [
        schedule
        for schedule in schedules
        if schedule.kind == "crash_after" and schedule.env == "warm"
    ]

    assert len(schedules) == 64
    assert all(schedule.steps[0].batch == ["m1", "m2"] for schedule in schedules)
    assert [schedule.steps[1].call for schedule in crashes] == [1, 2, 3, 4, 5, 6]


def test_zero_call_handler_has_four_schedules():
    schedules = enumerate_schedules(handler_config(), clean_call_count=0)

    assert sorted((schedule.kind, schedule.env) for schedule in schedules) == [
        ("crash_at_end", "cold"),
        ("crash_at_end", "warm"),
        ("duplicate", "cold"),
        ("duplicate", "warm"),
    ]


def test_fault_schedule_has_one_delivery():
    for schedule in schedules_of(*CALL_FAULTS, "crash_at_end"):
        deliver, fault = schedule.steps

        assert (deliver.op, fault.op) == ("deliver", "fault")
        assert deliver.invocation == fault.invocation == "i1"
        assert fault.kind == schedule.kind


def test_crash_at_end_belongs_to_no_call():
    assert [schedule.steps[1].call for schedule in schedules_of("crash_at_end")] == [
        None,
        None,
    ]


def test_duplicate_waits_for_visibility_timeout():
    for schedule in schedules_of("duplicate"):
        first, second = schedule.steps

        assert (first.op, first.invocation, first.after) == ("deliver", "i1", None)
        assert (second.op, second.invocation) == ("deliver", "i2")
        assert second.after == "visibility_timeout"
        assert second.batch == first.batch
        # A duplicate is a second copy of the first delivery, not a retry.
        assert second.receive_count == 1


def test_each_message_has_its_own_body_and_id():
    [schedule, *_] = schedules_of("duplicate", batch_size=2)

    assert schedule.messages == [
        MessageSpec(ref="m1", body_index=0, message_id="m1-a"),
        MessageSpec(ref="m2", body_index=1, message_id="m2-a"),
    ]


def test_ids_unique_and_stable():
    ids = [schedule.id for schedule in enumerate_schedules(handler_config(), 3)]

    assert len(set(ids)) == len(ids)
    assert ids == [schedule.id for schedule in enumerate_schedules(handler_config(), 3)]
    assert "orders-duplicate-warm" in ids
    assert "orders-crash_at_end-cold" in ids
    assert "orders-crash_after-warm-k1" in ids


def test_round_trip_json():
    [schedule, *_] = schedules_of("crash_after")

    restored = from_json(to_json(schedule))

    assert restored == schedule
    assert isinstance(restored.steps[1].kind, FaultKind)


def test_json_uses_the_documented_names():
    [schedule, *_] = schedules_of("crash_after")

    document = json.loads(to_json(schedule))

    assert document["env"] == "warm"
    assert document["messages"] == [{"ref": "m1", "body_index": 0, "message_id": "m1-a"}]
    assert document["steps"][1]["op"] == "fault"
    assert document["steps"][1]["kind"] == "crash_after"
    assert document["steps"][1]["call"] == 1
    assert document["interleaving"] is None
