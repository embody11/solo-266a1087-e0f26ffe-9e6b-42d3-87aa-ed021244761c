"""Paper-ticket reconciliation tests: issued ranges, booked/voided/outstanding
intervals, void registration, upload rejection and the first-commit-wins rule.
"""

import threading

import pytest

from warehouse import reconcile, service
from warehouse.errors import (
    BatchRejected,
    RangeOverlap,
    ValidationError,
    VoidRejected,
)


def csv_bytes(rows):
    text = "单号,清运月,街道,净重（千克）,修订号\n"
    text += "".join(",".join(str(part) for part in row) + "\n" for row in rows)
    return text.encode("utf-8")


def upload(db_path, ticket, collection="2026-10", street="城东", weight="10", rev=1):
    return service.upload_batch(
        db_path,
        "batch.csv",
        csv_bytes([(ticket, collection, street, weight, rev)]),
    )


def labels(view):
    return [
        (item["label"], item["start_serial"], item["end_serial"])
        for item in view["intervals"]
    ]


# --------------------------------------------------------------- ranges


def test_register_range_and_reject_overlap(db_path):
    first = reconcile.register_range(db_path, "WB-", "1", "100")
    assert first["start_ticket"] == "WB-000001"
    assert first["end_ticket"] == "WB-000100"
    assert first["ticket_count"] == 100

    # Any overlap of the same prefix is refused, including a nested range,
    # an exact duplicate and a one-number touch inside the range.
    for start, end in (("50", "60"), ("1", "100"), ("100", "200"), ("0", "1")):
        with pytest.raises(RangeOverlap):
            reconcile.register_range(db_path, "WB-", start, end)

    # Adjacent ranges do not overlap; another prefix never clashes.
    reconcile.register_range(db_path, "WB-", "101", "200")
    reconcile.register_range(db_path, "WD-", "1", "100")
    assert len(reconcile.list_ranges(db_path)) == 3


def test_register_range_validation(db_path):
    with pytest.raises(ValidationError):
        reconcile.register_range(db_path, "WB-", "20", "10")  # start > end
    with pytest.raises(ValidationError):
        reconcile.register_range(db_path, "WB-", "1", "1000000")  # > 6 digits
    with pytest.raises(ValidationError):
        reconcile.register_range(db_path, "WB-", "abc", "10")
    with pytest.raises(ValidationError):
        reconcile.register_range(db_path, "W" * 200, "1", "10")


def test_prefix_may_contain_digits(initialized):
    db_path = initialized
    item = reconcile.register_range(db_path, "WB2026-", "1", "5")
    assert item["start_ticket"] == "WB2026-000001"
    upload(db_path, "WB2026-000003")
    view = reconcile.reconcile_view(db_path, item["id"])
    assert labels(view) == [
        ("outstanding", 1, 2),
        ("booked", 3, 3),
        ("outstanding", 4, 5),
    ]


def test_empty_prefix_is_allowed(initialized):
    db_path = initialized
    item = reconcile.register_range(db_path, "", "0", "9")
    assert item["start_ticket"] == "000000"
    assert item["end_ticket"] == "000009"
    upload(db_path, "000005")
    assert labels(reconcile.reconcile_view(db_path, item["id"])) == [
        ("outstanding", 0, 4),
        ("booked", 5, 5),
        ("outstanding", 6, 9),
    ]


def test_non_canonical_numbers_are_not_counted_as_booked(initialized):
    """A seven-digit serial, a stray suffix or extra leading zeros must not
    alias a claimed number."""

    db_path = initialized
    item = reconcile.register_range(db_path, "WB-", "1", "5")
    upload(db_path, "WB-000003X")  # suffix after the serial
    upload(db_path, "WB-0000003")  # seven-digit serial
    upload(db_path, "WB-1")  # too few digits
    view = reconcile.reconcile_view(db_path, item["id"])
    assert view["summary"] == {"booked": 0, "voided": 0, "outstanding": 5}


def test_page_view_falls_back_and_uses_one_snapshot(initialized):
    db_path = initialized
    first = reconcile.register_range(db_path, "WB-", "1", "5")
    second = reconcile.register_range(db_path, "WD-", "1", "5")
    ranges, view = reconcile.page_view(db_path, None)
    assert {item["id"] for item in ranges} == {first["id"], second["id"]}
    assert view["id"] == ranges[0]["id"]

    # Bad ids fall back to the first range instead of raising.
    for bad in ("abc", "9999", ""):
        _, fallback = reconcile.page_view(db_path, bad)
        assert fallback["id"] == ranges[0]["id"]


# ---------------------------------------------------------- classification


def test_three_classes_are_contiguous_intervals(initialized):
    db_path = initialized
    view = reconcile.register_range(db_path, "WB-", "1", "10")

    upload(db_path, "WB-000003")
    upload(db_path, "WB-000004")
    reconcile.void_segment(db_path, "WB-", "7", "8", "票据污损")

    result = reconcile.reconcile_view(db_path, view["id"])
    assert labels(result) == [
        ("outstanding", 1, 2),
        ("booked", 3, 4),
        ("outstanding", 5, 6),
        ("voided", 7, 8),
        ("outstanding", 9, 10),
    ]
    assert result["summary"] == {"booked": 2, "voided": 2, "outstanding": 6}
    assert [item["label_text"] for item in result["intervals"]] == [
        "待追单",
        "已入账",
        "待追单",
        "已作废",
        "待追单",
    ]


def test_adjacent_same_label_is_merged(initialized):
    db_path = initialized
    view = reconcile.register_range(db_path, "WB-", "1", "6")
    for serial in ("000001", "000002", "000004", "000005"):
        upload(db_path, f"WB-{serial}")
    assert labels(reconcile.reconcile_view(db_path, view["id"])) == [
        ("booked", 1, 2),
        ("outstanding", 3, 3),
        ("booked", 4, 5),
        ("outstanding", 6, 6),
    ]


def test_late_ticket_after_seal_counts_as_booked(initialized):
    db_path = initialized
    reconcile.register_range(db_path, "WB-", "1", "5")
    upload(db_path, "WB-000002")  # September ticket, booked in October
    service.seal_month(db_path, "2026-10")

    # The late ticket for the sealed month rolls into November as usual ...
    result = upload(db_path, "WB-000003", collection="2026-09", weight="30")
    assert result["pending_month"] == "2026-11"
    view = service.month_view(db_path, "2026-11")
    assert view["table"]["totals"]["adjustment_grams"] == 30_000

    # ... and reconciliation lists it as booked.
    ranges = reconcile.list_ranges(db_path)
    item = reconcile.reconcile_view(db_path, ranges[0]["id"])
    booked = [i for i in item["intervals"] if i["label"] == "booked"]
    serials = {(i["start_serial"], i["end_serial"]) for i in booked}
    assert serials == {(2, 3)}  # merged into one contiguous run
    assert item["summary"]["booked"] == 2


def test_upload_and_seal_still_work_while_reconciling(initialized):
    db_path = initialized
    reconcile.register_range(db_path, "WB-", "1", "3")
    upload(db_path, "WB-000001")
    # Viewing reconciliation performs no writes and does not block uploads.
    reconcile.reconcile_view(db_path, 1)
    upload(db_path, "WB-000002")
    service.seal_month(db_path, "2026-10")
    assert service.state_view(db_path)["current_pending_month"] == "2026-11"


# ------------------------------------------------------------------ voids


def test_void_only_outstanding_serials(initialized):
    db_path = initialized
    reconcile.register_range(db_path, "WB-", "1", "10")
    upload(db_path, "WB-000005")

    record = reconcile.void_segment(db_path, "WB-", "3", "4", "重复领用")
    assert record["ticket_count"] == 2
    assert record["start_ticket"] == "WB-000003"

    view = reconcile.reconcile_view(db_path, 1)
    assert labels(view) == [
        ("outstanding", 1, 2),
        ("voided", 3, 4),
        ("booked", 5, 5),
        ("outstanding", 6, 10),
    ]


def test_void_touching_booked_rolls_back_whole_segment(initialized):
    db_path = initialized
    reconcile.register_range(db_path, "WB-", "1", "10")
    upload(db_path, "WB-000006")

    with pytest.raises(VoidRejected) as excinfo:
        reconcile.void_segment(db_path, "WB-", "4", "7", "污损")
    messages = " ".join(item["message"] for item in excinfo.value.details)
    assert "该票号已入账" in messages
    assert any(item["ticket_no"] == "WB-000006" for item in excinfo.value.details)

    # Nothing was voided: 4, 5 and 7 are still outstanding.
    view = reconcile.reconcile_view(db_path, 1)
    assert view["summary"]["voided"] == 0

    # And nothing was booked / altered by the failed void.
    assert view["summary"]["booked"] == 1


def test_void_touching_voided_rolls_back(initialized):
    db_path = initialized
    reconcile.register_range(db_path, "WB-", "1", "10")
    reconcile.void_segment(db_path, "WB-", "4", "6", "污损")

    with pytest.raises(VoidRejected) as excinfo:
        reconcile.void_segment(db_path, "WB-", "6", "8", "其它原因")
    assert any("已作废" in item["message"] for item in excinfo.value.details)
    # The original void is unchanged and 7–8 remain outstanding.
    view = reconcile.reconcile_view(db_path, 1)
    assert labels(view) == [
        ("outstanding", 1, 3),
        ("voided", 4, 6),
        ("outstanding", 7, 10),
    ]


def test_void_outside_claimed_range_is_refused(initialized):
    db_path = initialized
    reconcile.register_range(db_path, "WB-", "10", "20")
    with pytest.raises(VoidRejected):
        reconcile.void_segment(db_path, "WB-", "18", "25", "污损")
    with pytest.raises(VoidRejected):
        reconcile.void_segment(db_path, "WD-", "10", "12", "污损")
    assert reconcile.reconcile_view(db_path, 1)["summary"]["voided"] == 0


def test_void_requires_reason(initialized):
    db_path = initialized
    reconcile.register_range(db_path, "WB-", "1", "10")
    with pytest.raises(ValidationError):
        reconcile.void_segment(db_path, "WB-", "1", "2", "   ")


# ------------------------------------------------------- upload rejection


def test_upload_with_voided_ticket_rejects_whole_batch(initialized):
    db_path = initialized
    reconcile.register_range(db_path, "WB-", "1", "10")
    reconcile.void_segment(db_path, "WB-", "4", "5", "票据污损")

    with pytest.raises(BatchRejected) as excinfo:
        service.upload_batch(
            db_path,
            "late.csv",
            csv_bytes(
                [
                    ("WB-000002", "2026-10", "城东", "10", 1),
                    ("WB-000004", "2026-10", "城南", "20", 1),
                ]
            ),
        )
    details = excinfo.value.details
    assert [item["ticket_no"] for item in details] == ["WB-000004"]
    assert "作废" in details[0]["message"]

    # The valid row was not written either.
    table = service.month_view(db_path, "2026-10")["table"]
    assert table["rows"] == []


def test_upload_of_non_voided_ticket_still_works(initialized):
    db_path = initialized
    reconcile.register_range(db_path, "WB-", "1", "10")
    reconcile.void_segment(db_path, "WB-", "4", "5", "票据污损")
    result = upload(db_path, "WB-000003")
    assert result["summary"]["new"] == 1
    view = reconcile.reconcile_view(db_path, 1)
    assert ("booked", 3, 3) in labels(view)


def test_void_after_upload_does_not_rewrite_ledger(initialized):
    """A void only succeeds for outstanding tickets, so it can never remove a
    booked ticket from an already sealed table."""
    db_path = initialized
    reconcile.register_range(db_path, "WB-", "1", "10")
    upload(db_path, "WB-000002")
    service.seal_month(db_path, "2026-10")
    with pytest.raises(VoidRejected):
        reconcile.void_segment(db_path, "WB-", "1", "3", "污损")
    total = service.get_snapshot(db_path, "2026-10")["totals"]["total_grams"]
    assert total == 10_000


# ------------------------------------------------------ first commit wins


def test_concurrent_void_and_upload_first_commit_wins(initialized):
    db_path = initialized
    reconcile.register_range(db_path, "WB-", "1", "10")

    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}
    lock = threading.Lock()

    def do_upload():
        barrier.wait(timeout=10)
        try:
            service.upload_batch(
                db_path,
                "a.csv",
                csv_bytes([("WB-000003", "2026-10", "城东", "10", 1)]),
            )
            result = "upload_ok"
        except BatchRejected:
            result = "upload_rejected"
        with lock:
            outcomes["upload"] = result

    def do_void():
        barrier.wait(timeout=10)
        try:
            reconcile.void_segment(db_path, "WB-", "3", "3", "污损")
            result = "void_ok"
        except VoidRejected:
            result = "void_rejected"
        with lock:
            outcomes["void"] = result

    threads = [threading.Thread(target=do_upload), threading.Thread(target=do_void)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    # Exactly one side wins; the loser is rejected as a whole.
    winners = [value for value in outcomes.values() if value.endswith("_ok")]
    assert len(winners) == 1, outcomes

    view = reconcile.reconcile_view(db_path, 1)
    booked = view["summary"]["booked"]
    voided = view["summary"]["voided"]
    assert booked + voided == 1  # serial 3 is exactly one class
    if winners[0] == "upload_ok":
        assert booked == 1 and voided == 0
    else:
        assert voided == 1 and booked == 0


def _race(db_path, upload_first: bool):
    """Run one side shortly after the other and return (outcomes, view)."""

    reconcile.register_range(db_path, "WB-", "1", "10")
    outcomes: dict[str, str] = {}

    def do_upload():
        try:
            service.upload_batch(
                db_path,
                "a.csv",
                csv_bytes([("WB-000003", "2026-10", "城东", "10", 1)]),
            )
            outcomes["upload"] = "ok"
        except BatchRejected:
            outcomes["upload"] = "rejected"

    def do_void():
        try:
            reconcile.void_segment(db_path, "WB-", "3", "3", "污损")
            outcomes["void"] = "ok"
        except VoidRejected:
            outcomes["void"] = "rejected"

    first, second = (do_upload, do_void) if upload_first else (do_void, do_upload)
    first()
    second()
    return outcomes, reconcile.reconcile_view(db_path, 1)


def test_upload_commits_first_wins_over_void(initialized):
    outcomes, view = _race(initialized, upload_first=True)
    assert outcomes == {"upload": "ok", "void": "rejected"}
    assert view["summary"] == {"booked": 1, "voided": 0, "outstanding": 9}


def test_void_commits_first_wins_over_upload(initialized):
    outcomes, view = _race(initialized, upload_first=False)
    assert outcomes == {"void": "ok", "upload": "rejected"}
    assert view["summary"] == {"booked": 0, "voided": 1, "outstanding": 9}
