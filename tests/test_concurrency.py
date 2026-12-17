from twice.scan import HandlerScan, Scan, ScheduleFailure


def scan_one_delivery_at_a_time(cfg):
    """Return the findings of every schedule without two deliveries at once."""
    scan = Scan()
    handler_scan = HandlerScan(cfg, {}, scan)
    for schedule in handler_scan.list_schedules():
        if schedule.kind == "concurrent":
            continue
        try:
            handler_scan.run(schedule)
        except ScheduleFailure:
            # findings() returns what it found.
            pass
    assert scan.unmodeled_handlers == {}
    return scan.findings()


def test_tw03_sequential_schedules_are_clean(bench_config):
    """The handler passes every test that delivers one message after the other."""
    cfg = bench_config("tw03_blanket_return_race")

    assert scan_one_delivery_at_a_time(cfg) == []


def test_tw04_cold_duplicates_warm_does_not(bench_config):
    findings = scan_one_delivery_at_a_time(bench_config("tw04_warm_cache_dedup"))

    by_schedule = {finding.schedule_id: finding for finding in findings}
    cold = by_schedule["tw04_warm_cache_dedup-duplicate-cold"]
    assert (cold.verdict, cold.tw_id) == ("DUPLICATED", "TW04")
    assert "tw04_warm_cache_dedup-duplicate-warm" not in by_schedule
