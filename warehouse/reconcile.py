"""Paper ticket reconciliation ("纸票核销").

A paper ticket number is a prefix plus six serial digits.  Clerks record
the ranges of numbers they have been issued (``ticket_ranges``).  A number
inside a claimed range is exactly one of:

* ``booked``      — it has a row in ``tickets`` (received on the weighbridge);
* ``voided``      — a void reason was registered for it;
* ``outstanding`` — claimed but neither booked nor voided ("待追单").

Booked and voided are mutually exclusive by construction: void registration
refuses any serial that is already booked or already voided, and uploads
refuse any CSV row whose ticket number has been voided.  Both run inside a
``BEGIN IMMEDIATE`` transaction, so when a void registration and an upload
touch the same ticket concurrently the one that commits first wins and the
other is rejected as a whole.

The three classes are always read inside one read transaction, so a page
rendered while uploads or seals are running still shows a single consistent
view of the ledger.
"""

from __future__ import annotations

import sqlite3

from .errors import RangeOverlap, ValidationError, VoidRejected
from .storage import read_tx, write_tx
from .utils import (
    InputError,
    MAX_SERIAL,
    format_ticket_number,
    now_iso,
    parse_serial,
    parse_ticket_number,
)

MAX_PREFIX_LENGTH = 64
MAX_REASON_LENGTH = 500
MAX_NOTE_LENGTH = 200
# How many conflicting ticket numbers to spell out before truncating.
MAX_DETAILS = 100


# --------------------------------------------------------------- validation


def _clean_prefix(value: object) -> str:
    prefix = str(value or "").strip()
    if len(prefix) > MAX_PREFIX_LENGTH:
        raise ValidationError(f"票号前缀过长（最多 {MAX_PREFIX_LENGTH} 个字符）")
    if any(ord(ch) < 32 for ch in prefix):
        raise ValidationError("票号前缀含控制字符")
    return prefix


def _clean_note(value: object) -> str:
    note = str(value or "").strip()
    if len(note) > MAX_NOTE_LENGTH:
        raise ValidationError(f"备注过长（最多 {MAX_NOTE_LENGTH} 个字符）")
    if any(ord(ch) < 32 for ch in note):
        raise ValidationError("备注含控制字符")
    return note


def _clean_reason(value: object) -> str:
    reason = str(value or "").strip()
    if not reason:
        raise ValidationError("请填写作废原因")
    if len(reason) > MAX_REASON_LENGTH:
        raise ValidationError(f"作废原因过长（最多 {MAX_REASON_LENGTH} 个字符）")
    if any(ord(ch) < 32 for ch in reason):
        raise ValidationError("作废原因含控制字符")
    return reason


def _clean_span(start: object, end: object) -> tuple[int, int]:
    try:
        first = parse_serial(start)
        last = parse_serial(end)
    except InputError as exc:
        raise ValidationError(str(exc)) from None
    if first > last:
        raise ValidationError(
            f"起始流水号 {first:06d} 不能大于结束流水号 {last:06d}"
        )
    return first, last


# ------------------------------------------------------------ range queries


def _range_row(row: sqlite3.Row) -> dict:
    prefix = row["prefix"]
    return {
        "id": row["id"],
        "prefix": prefix,
        "start_serial": int(row["start_serial"]),
        "end_serial": int(row["end_serial"]),
        "start_ticket": format_ticket_number(prefix, int(row["start_serial"])),
        "end_ticket": format_ticket_number(prefix, int(row["end_serial"])),
        "ticket_count": int(row["end_serial"]) - int(row["start_serial"]) + 1,
        "note": row["note"],
        "created_at": row["created_at"],
    }


def _claimed_ranges(
    conn: sqlite3.Connection, prefix: str, start: int, end: int
) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT * FROM ticket_ranges
         WHERE prefix = ? AND end_serial >= ? AND start_serial <= ?
         ORDER BY start_serial
        """,
        (prefix, start, end),
    ).fetchall()


def _booked_serials(
    conn: sqlite3.Connection, prefix: str, start: int, end: int
) -> list[int]:
    """Serials of canonical ticket numbers under ``prefix`` in ``[start,end]``."""

    return [serial for serial in _prefix_serials(conn, prefix) if start <= serial <= end]


def _prefix_serials(conn: sqlite3.Connection, prefix: str) -> list[int]:
    """All booked serials for ``prefix``, ascending.

    Ticket numbers are ``prefix + 6 digits``, so a range scan on the primary
    key finds exactly the numbers of this prefix.  Numbers that do not follow
    the paper format cannot belong to a claimed range and are skipped.
    """

    low = format_ticket_number(prefix, 0)
    high = format_ticket_number(prefix, MAX_SERIAL)
    found = []
    for row in conn.execute(
        "SELECT ticket_no FROM tickets WHERE ticket_no >= ? AND ticket_no <= ?",
        (low, high),
    ):
        try:
            ticket_prefix, serial = parse_ticket_number(row["ticket_no"])
        except InputError:
            continue
        # Only canonical numbers (prefix + exactly six digits) belong to a
        # claimed range.  This rejects e.g. a seven-digit serial that would
        # otherwise alias an existing number.
        if ticket_prefix == prefix and (
            format_ticket_number(ticket_prefix, serial) == row["ticket_no"]
        ):
            found.append(serial)
    found.sort()
    return found


def _void_ranges(
    conn: sqlite3.Connection, prefix: str, start: int, end: int
) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT * FROM void_ranges
         WHERE prefix = ? AND end_serial >= ? AND start_serial <= ?
         ORDER BY start_serial
        """,
        (prefix, start, end),
    ).fetchall()


# --------------------------------------------------------------- classify


def _classify(
    conn: sqlite3.Connection,
    prefix: str,
    start: int,
    end: int,
    *,
    booked: list[int] | None = None,
) -> list[dict]:
    """Return contiguous, non-overlapping labelled intervals over [start,end].

    Every serial in the interval carries exactly one label.  Adjacent
    intervals with the same label are merged, which is what makes the page
    read as contiguous runs rather than one row per ticket.
    """

    if booked is None:
        booked = _booked_serials(conn, prefix, start, end)
    voids = _void_ranges(conn, prefix, start, end)

    spans: list[tuple[int, int, str]] = [
        (serial, serial, "booked") for serial in booked if start <= serial <= end
    ]
    for row in voids:
        first = max(start, int(row["start_serial"]))
        last = min(end, int(row["end_serial"]))
        if first <= last:
            spans.append((first, last, "voided"))
    spans.sort()

    intervals: list[dict] = []

    def push(first: int, last: int, label: str) -> None:
        if first > last:
            return
        if (
            intervals
            and intervals[-1]["label"] == label
            and intervals[-1]["end_serial"] + 1 == first
        ):
            intervals[-1]["end_serial"] = last
        else:
            intervals.append(
                {"label": label, "start_serial": first, "end_serial": last}
            )

    cursor = start
    for first, last, label in spans:
        first = max(first, cursor)
        if first > last:
            continue
        if first > cursor:
            push(cursor, first - 1, "outstanding")
        push(first, last, label)
        cursor = last + 1
    if cursor <= end:
        push(cursor, end, "outstanding")

    for item in intervals:
        item["start_ticket"] = format_ticket_number(prefix, item["start_serial"])
        item["end_ticket"] = format_ticket_number(prefix, item["end_serial"])
        item["ticket_count"] = item["end_serial"] - item["start_serial"] + 1
    return intervals


LABELS = {"booked": "已入账", "voided": "已作废", "outstanding": "待追单"}


def _summarise(intervals: list[dict]) -> dict[str, int]:
    totals = {key: 0 for key in LABELS}
    for item in intervals:
        totals[item["label"]] += item["ticket_count"]
    return totals


# ------------------------------------------------------------------- reads


def _list_ranges(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM ticket_ranges ORDER BY prefix, start_serial"
    ).fetchall()
    by_prefix: dict[str, list[int]] = {}
    result = []
    for row in rows:
        prefix = row["prefix"]
        if prefix not in by_prefix:
            by_prefix[prefix] = _prefix_serials(conn, prefix)
        item = _range_row(row)
        intervals = _classify(
            conn,
            prefix,
            item["start_serial"],
            item["end_serial"],
            booked=by_prefix[prefix],
        )
        item["summary"] = _summarise(intervals)
        result.append(item)
    return result


def _reconcile_view(conn: sqlite3.Connection, target: int) -> dict:
    row = conn.execute("SELECT * FROM ticket_ranges WHERE id = ?", (target,)).fetchone()
    if row is None:
        raise ValidationError("号段不存在")
    item = _range_row(row)
    intervals = _classify(
        conn, item["prefix"], item["start_serial"], item["end_serial"]
    )
    item["intervals"] = intervals
    item["summary"] = _summarise(intervals)
    for interval in intervals:
        interval["label_text"] = LABELS[interval["label"]]
    voids = conn.execute(
        """
        SELECT * FROM void_ranges
         WHERE prefix = ? AND end_serial >= ? AND start_serial <= ?
         ORDER BY start_serial, id
        """,
        (item["prefix"], item["start_serial"], item["end_serial"]),
    ).fetchall()
    item["voids"] = [
        {
            "id": void["id"],
            "start_ticket": format_ticket_number(
                void["prefix"], int(void["start_serial"])
            ),
            "end_ticket": format_ticket_number(
                void["prefix"], int(void["end_serial"])
            ),
            "ticket_count": int(void["ticket_count"]),
            "reason": void["reason"],
            "voided_at": void["voided_at"],
        }
        for void in voids
    ]
    return item


def _parse_range_id(range_id: object) -> int:
    try:
        return int(str(range_id))
    except (TypeError, ValueError):
        raise ValidationError("请选择一个已登记的号段") from None


def list_ranges(db_path: str) -> list[dict]:
    with read_tx(db_path) as conn:
        return _list_ranges(conn)


def reconcile_view(db_path: str, range_id: object) -> dict:
    target = _parse_range_id(range_id)
    with read_tx(db_path) as conn:
        return _reconcile_view(conn, target)


def page_view(db_path: str, range_id: object | None) -> tuple[list[dict], dict | None]:
    """Sidebar ranges and the selected range from one consistent snapshot.

    Uploads, seals and void registrations can commit between two separate
    reads; reading both here inside one transaction means the three ticket
    classes on the page always come from the same ledger state.
    """

    target = None
    if range_id:
        try:
            target = _parse_range_id(range_id)
        except ValidationError:
            target = None
    with read_tx(db_path) as conn:
        ranges = _list_ranges(conn)
        view = None
        if target is not None:
            try:
                view = _reconcile_view(conn, target)
            except ValidationError:
                view = None
        if view is None and ranges:
            view = _reconcile_view(conn, ranges[0]["id"])
        return ranges, view


# --------------------------------------------------------------- mutations


def range_prefix(db_path: str, range_id: object) -> str:
    """Prefix of the selected claimed range, or ``ValidationError``."""

    try:
        target = int(str(range_id))
    except (TypeError, ValueError):
        raise ValidationError("请选择一个已登记的号段") from None
    with read_tx(db_path) as conn:
        row = conn.execute(
            "SELECT prefix FROM ticket_ranges WHERE id = ?", (target,)
        ).fetchone()
    if row is None:
        raise ValidationError("号段不存在")
    return row["prefix"]


def register_range(
    db_path: str, prefix: object, start: object, end: object, note: object = ""
) -> dict:
    clean_prefix = _clean_prefix(prefix)
    first, last = _clean_span(start, end)
    clean_note = _clean_note(note)
    stamp = now_iso()

    with write_tx(db_path) as conn:
        clash = conn.execute(
            """
            SELECT * FROM ticket_ranges
             WHERE prefix = ? AND NOT (end_serial < ? OR start_serial > ?)
             ORDER BY start_serial
             LIMIT 1
            """,
            (clean_prefix, first, last),
        ).fetchone()
        if clash is not None:
            raise RangeOverlap(
                "同一前缀的号段不能重叠："
                f"{format_ticket_number(clean_prefix, int(clash['start_serial']))}"
                f"–{format_ticket_number(clean_prefix, int(clash['end_serial']))}"
                " 已被登记"
            )
        cursor = conn.execute(
            """
            INSERT INTO ticket_ranges
                   (prefix, start_serial, end_serial, note, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (clean_prefix, first, last, clean_note, stamp),
        )
        row = conn.execute(
            "SELECT * FROM ticket_ranges WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
        return _range_row(row)


def _gap_serials(
    claimed: list[sqlite3.Row], start: int, end: int
) -> list[int]:
    """Serials in [start,end] not covered by any claimed range (bounded list)."""

    gaps: list[int] = []
    cursor = start
    for row in claimed:
        first = max(start, int(row["start_serial"]))
        last = min(end, int(row["end_serial"]))
        if first > cursor and len(gaps) < MAX_DETAILS:
            gaps.extend(range(cursor, min(first, cursor + MAX_DETAILS - len(gaps))))
        cursor = max(cursor, last + 1)
        if cursor > end:
            break
    if cursor <= end and len(gaps) < MAX_DETAILS:
        gaps.extend(range(cursor, min(end + 1, cursor + MAX_DETAILS - len(gaps))))
    return gaps


def void_segment(
    db_path: str, prefix: object, start: object, end: object, reason: object
) -> dict:
    clean_prefix = _clean_prefix(prefix)
    first, last = _clean_span(start, end)
    clean_reason = _clean_reason(reason)
    stamp = now_iso()

    with write_tx(db_path) as conn:
        claimed = _claimed_ranges(conn, clean_prefix, first, last)
        conflicts: list[dict] = []

        classified = [
            (serial, "该票号不在已领用的号段内，不能登记作废")
            for serial in _gap_serials(claimed, first, last)
        ]
        booked = _booked_serials(conn, clean_prefix, first, last)
        classified.extend(
            (serial, "该票号已入账，不能作废") for serial in booked
        )
        for serial, message in classified[:MAX_DETAILS]:
            conflicts.append(
                {"ticket_no": format_ticket_number(clean_prefix, serial), "message": message}
            )
        if len(classified) > MAX_DETAILS:
            conflicts[-1]["message"] += (
                f"（另有 {len(classified) - MAX_DETAILS} 个冲突票号未列出）"
            )

        # Report the voided overlap as one detail per existing void range.
        # A void can span a hundred thousand numbers, so spelling out each
        # serial would be both huge and useless to the clerk.
        for row in _void_ranges(conn, clean_prefix, first, last):
            overlap_start = max(first, int(row["start_serial"]))
            overlap_end = min(last, int(row["end_serial"]))
            if overlap_start > overlap_end:
                continue
            conflicts.append(
                {
                    "ticket_no": format_ticket_number(clean_prefix, overlap_start),
                    "ticket_range": (
                        format_ticket_number(clean_prefix, overlap_start)
                        + "–"
                        + format_ticket_number(clean_prefix, overlap_end)
                    ),
                    "message": (
                        "所选区段包含已作废票号 "
                        f"{format_ticket_number(clean_prefix, overlap_start)}"
                        f"–{format_ticket_number(clean_prefix, overlap_end)}"
                        f"（原因：{row['reason']}），整段退回"
                    ),
                }
            )

        if conflicts:
            conflicts.sort(key=lambda item: item["ticket_no"])
            raise VoidRejected(
                "作废登记未通过，整段退回，未写入任何数据", conflicts
            )

        cursor = conn.execute(
            """
            INSERT INTO void_ranges
                   (prefix, start_serial, end_serial, reason, ticket_count,
                    voided_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (clean_prefix, first, last, clean_reason, last - first + 1, stamp),
        )
        row = conn.execute(
            "SELECT * FROM void_ranges WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
        return {
            "id": row["id"],
            "prefix": row["prefix"],
            "start_ticket": format_ticket_number(row["prefix"], int(row["start_serial"])),
            "end_ticket": format_ticket_number(row["prefix"], int(row["end_serial"])),
            "ticket_count": int(row["ticket_count"]),
            "reason": row["reason"],
            "voided_at": row["voided_at"],
        }


# ------------------------------------------------------- upload integration


def voided_tickets(
    conn: sqlite3.Connection, ticket_numbers: list[str]
) -> dict[str, str]:
    """Map each voided ticket number in ``ticket_numbers`` to its reason.

    Only numbers that follow the paper format (prefix + six digits) can be
    voided, so any other number is ignored.  Callers must run this inside
    their write transaction: that is what makes "first commit wins" hold
    against a concurrent void registration.
    """

    by_prefix: dict[str, dict[int, str]] = {}
    for ticket_no in ticket_numbers:
        try:
            prefix, serial = parse_ticket_number(ticket_no)
        except InputError:
            continue
        by_prefix.setdefault(prefix, {})[serial] = ticket_no

    result: dict[str, str] = {}
    for prefix, serials in by_prefix.items():
        low, high = min(serials), max(serials)
        for row in conn.execute(
            """
            SELECT * FROM void_ranges
             WHERE prefix = ? AND end_serial >= ? AND start_serial <= ?
            """,
            (prefix, low, high),
        ):
            first = int(row["start_serial"])
            last = int(row["end_serial"])
            for serial, ticket_no in serials.items():
                if first <= serial <= last:
                    result[ticket_no] = row["reason"]
    return result
