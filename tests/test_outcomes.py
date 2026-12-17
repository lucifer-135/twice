from twice.outcomes import numbers_from

STOCK = {'{"depot_id": "d-1"}': {"depot_id": "d-1", "blankets": 0, "open": True}}


def test_numbers_hold_counts_and_totals_of_exactly_once_resources():
    numbers = numbers_from(
        tables={
            "Stock": STOCK,
            "Log": {'{"id": "x1"}': {"id": "x1", "size": 3}},
            "IdempotencyTable": {'{"id": "k"}': {"id": "k", "expiration": 1}},
        },
        outbound_counts={"sns:drive-events": 2, "sns:metrics": 5},
        exactly_once={
            "dynamodb:Stock",
            "dynamodb:Log",
            "sns:drive-events",
            "sns:van-events",
        },
        masked=set(),
        multiset_tables={"dynamodb:Log"},
    )

    assert numbers == {
        "Stock d-1 blankets": 0,
        "Log items": 1,
        "drive-events notifications": 2,
        "van-events notifications": 0,
    }


def test_numbers_leave_out_masked_attributes():
    numbers = numbers_from(
        tables={"Stock": STOCK},
        outbound_counts={},
        exactly_once={"dynamodb:Stock"},
        masked={'dynamodb:Stock|{"depot_id": "d-1"}|blankets'},
        multiset_tables=set(),
    )

    assert numbers == {}
