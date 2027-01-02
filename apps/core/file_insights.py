"""Local, bounded checks for plain spreadsheet previews. No provider calls."""

from collections import Counter, defaultdict
from datetime import datetime
from hashlib import sha256
import csv
import io
import logging
import re
import zipfile

import pandas as pd

logger = logging.getLogger(__name__)
MAX_CHECKED_CELLS = 300_000
MAX_FIXES = 24
PREVIEW_COLUMNS = 4
PREVIEW_VALUE_CHARS = 30

# Preferred date columns for sales alerts, most preferred first.
DATE_PREFERENCE = ("date", "sale_date", "sales_date", "invoice_date", "order_date")
SALES_COLUMNS = {"sales", "sales_amount", "revenue", "refund_amount", "refunds"}
ATTENDANCE_COLUMNS = {"attendance", "attendance_pct", "attendance_percent", "attendance_percentage"}
# Currency symbols and codes, thousands separators and spaces are removed before
# a sales value is read as a number.
_AMOUNT_NOISE = re.compile(r"(?i)(₹|\$|€|£|¥|\b(?:rs|inr|usd|eur|gbp)\b\.?|[,\s\u00a0\u202f])")


def _count(n, noun):
    return f"{n:,} {noun}" + ("" if n == 1 else "s")


def _date(value):
    if isinstance(value, datetime):
        return value.date()
    text = str(value).strip().replace("/", "-")
    if re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", text):
        try:
            return datetime.fromisoformat(text).date()
        except ValueError:
            return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _amount(value):
    """Read a sales amount, accepting currency symbols and thousands separators."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip()
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1]
    text = _AMOUNT_NOISE.sub("", text)
    try:
        number = float(text)
    except ValueError:
        return None
    return -number if negative else number


def _blank_mask(series):
    blank = series.isna()
    if not pd.api.types.is_numeric_dtype(series):
        blank |= series.astype(str).str.strip().eq("")
    return blank


def _short(value):
    if value is None or (not isinstance(value, (list, tuple)) and pd.isna(value)):
        return "(blank)"
    text = " ".join(str(value).split())
    if len(text) > PREVIEW_VALUE_CHARS:
        text = text[: PREVIEW_VALUE_CHARS - 1] + "…"
    return text


def _row_preview(frame, index):
    cells = [f"{str(col).replace('_', ' ')}: {_short(frame.at[index, col])}" for col in frame.columns[:PREVIEW_COLUMNS]]
    if len(frame.columns) > PREVIEW_COLUMNS:
        cells.append("…")
    return ", ".join(cells)


def _csv_rows(contents, expected):
    """Spreadsheet line of each data row, or None when the mapping is not certain."""
    try:
        text = contents.removeprefix(b"\xef\xbb\xbf").decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = contents.decode("cp1252")
        except UnicodeDecodeError:
            return None
    reader = csv.reader(io.StringIO(text, newline=""))
    lines = []
    try:
        for number, row in enumerate(reader):
            if number == 0 or not row:
                continue  # The header, or a blank line that pandas skips.
            lines.append(reader.line_num)
    except csv.Error:
        return None
    return lines if len(lines) == expected else None


def _xlsx_rows(contents, sheet, expected):
    """Spreadsheet row of each data row, or None when the mapping is not certain."""
    try:
        from openpyxl import load_workbook

        workbook = load_workbook(io.BytesIO(contents), read_only=True, data_only=True)
    except Exception:
        return None
    try:
        if sheet not in workbook.sheetnames:
            return None
        rows = list(workbook[sheet].iter_rows(values_only=True))
    except Exception:
        return None
    finally:
        workbook.close()
    # pandas treats the first row as the header, even when it is empty.
    lines = list(range(2, len(rows) + 1))
    return lines if len(lines) == expected else None


def spreadsheet_rows(contents, sheet, frame):
    """Map each data row (0-based) to its row number in the uploaded file."""
    if contents[:2] == b"PK" and zipfile.is_zipfile(io.BytesIO(contents)):
        return _xlsx_rows(contents, sheet, len(frame))
    return _csv_rows(contents, len(frame))


def _choose_date_column(candidates):
    """Pick the date column for sales alerts.

    A column with a valid date in every checked row is preferred, so one
    optional date column with blanks cannot hide the alert. Among those, the
    usual sales date names win; otherwise the first complete column is used.
    """
    complete = [c for c in candidates if c["complete"]]
    pool = complete or candidates
    for preferred in DATE_PREFERENCE:
        for candidate in pool:
            if candidate["col"] == preferred:
                return candidate
    return pool[0] if pool else None


def _inspect_sheet(frame, name, limit, offer, rows=None):
    data = frame.head(limit)
    issues, alerts = [], []
    ordered_alerts = []
    summary = f"{name} has {_count(len(frame), 'record')} and {_count(len(frame.columns), 'column')}."
    fields = ", ".join(str(c).replace("_", " ") for c in frame.columns[:6])
    summary += f" Fields include {fields}."
    if not len(data):
        return dict(summary=summary, checked=0, total=len(frame), issues=[], alerts=[])
    duplicates = data.duplicated()
    if duplicates.any():
        issues.append(f"{_count(duplicates.sum(), 'repeated row')}")
        for index in duplicates[duplicates].index[:MAX_FIXES]:
            where = f"data row {index + 1}"
            if rows is not None:
                where += f" (spreadsheet row {rows[index]})"
            offer(
                f"Remove duplicate {where}: {_row_preview(data, index)} (keep the first copy)",
                None, index, None,
            )

    date_candidates = []
    for col in data:
        series = data[col]
        label = str(col).replace("_", " ")
        blank = _blank_mask(series)
        if blank.any():
            issues.append(f"{blank.sum():,} missing in {label}")
        values = series[~blank]
        if values.empty:
            continue
        if str(col).endswith("_id") and values.duplicated().any():
            issues.append(f"{label.capitalize()} repeats in {_count(values.duplicated().sum(), 'row')}")
        if col == "date" or str(col).endswith("_date"):
            parsed = values.map(_date)
            if parsed.isna().any():
                issues.append(f"{_count(parsed.isna().sum(), 'unrecognised date')} in {label} (expected YYYY-MM-DD or DD-MM-YYYY)")
            if parsed.notna().any():
                date_candidates.append(dict(
                    col=col, label=label, parsed=parsed,
                    complete=not blank.any() and not parsed.isna().any(),
                ))
        if col in {"city", "region", "state", "category", "product", "product_name", "branch", "name", "student_name", "customer_name"}:
            groups = defaultdict(Counter)
            for value in values:
                if isinstance(value, str) and len(value) <= 80:
                    groups[" ".join(value.split()).casefold()][value] += 1
            variants = [counts for counts in groups.values() if len(counts) > 1]
            if variants:
                issues.append(f"{_count(len(variants), 'name')} with inconsistent spelling in {label}")
            for counts in variants[:MAX_FIXES]:
                preferred = " ".join(counts.most_common(1)[0][0].split())
                for old, count in list(counts.items())[:MAX_FIXES]:
                    if old != preferred:
                        offer(f'{label} · “{old}” → “{preferred}” ({_count(count, "row")})', col, old, preferred)

    chosen = _choose_date_column(date_candidates)
    if chosen is not None:
        valid = chosen["parsed"].dropna()
        summary += f" {chosen['label'].capitalize()} ranges from {valid.min()} to {valid.max()} in checked rows."

    # Avoid drawing business conclusions from a truncated sheet.
    if len(data) == len(frame):
        for col in data:
            if col in ATTENDANCE_COLUMNS:
                blank = _blank_mask(data[col])
                text = data[col].astype(str).str.strip()
                rates = pd.to_numeric(text.str.rstrip("%").str.strip(), errors="coerce")
                unreadable = int((rates.isna() & ~blank).sum())
                rates = rates.dropna()
                if unreadable:
                    issues.append(
                        f"{_count(unreadable, 'record')} in {str(col).replace('_', ' ')} "
                        f"{'is' if unreadable == 1 else 'are'} not a number, so the attendance check skips "
                        f"{'it' if unreadable == 1 else 'them'}."
                    )
                if not rates.between(0, 100).all() or rates.empty:
                    continue
                if rates.max() <= 1 and not text.str.endswith("%").any():
                    if col == "attendance":
                        continue  # Could be a binary presence flag.
                    rates = rates * 100
                low = (rates < 60).sum()
                if low:
                    ordered_alerts.append((list(data.columns).index(col), f"{_count(low, 'record')} below 60% attendance."))
        sales_columns = [col for col in data if col in SALES_COLUMNS]
        if sales_columns and date_candidates:
            if chosen is None or not chosen["complete"]:
                issues.append("Sales change was not checked because some dates are missing or unrecognised.")
            else:
                dates = chosen["parsed"].map(_date)
                for col in sales_columns:
                    label = str(col).replace("_", " ").capitalize()
                    amounts = data[col].map(_amount)
                    if amounts.isna().any():
                        issues.append(
                            f"{label} change was not checked because some {str(col).replace('_', ' ')} "
                            "values are missing or not numbers."
                        )
                        continue
                    daily = amounts.astype(float).groupby(dates).sum().sort_index().tail(8)
                    if len(daily) == 8:
                        baseline = daily.iloc[:-1].mean()
                        if baseline > 0:
                            change = 100 * ((float(daily.iloc[-1]) - baseline) / baseline)
                            if 40 <= abs(change) < float("inf"):
                                direction = "below" if change < 0 else "above"
                                ordered_alerts.append((list(data.columns).index(col),
                                    f"{label} on {daily.index[-1]} was "
                                    f"{abs(change):.0f}% {direction} the previous 7 recorded days’ average. "
                                    "Check whether the day is complete."
                                ))
    alerts = [text for _, text in sorted(ordered_alerts, key=lambda item: item[0])]
    return dict(summary=summary, checked=len(data), total=len(frame), issues=issues, alerts=alerts)


def review_frames(frames, contents, approved=""):
    """Recompute allowed changes from this file. Never accept client replacement values."""
    remaining = MAX_CHECKED_CELLS
    reports, actions = [], {}
    digest = sha256(contents).hexdigest()
    for name, frame in frames.items():
        frame.reset_index(drop=True, inplace=True)
        limit = min(25_000, remaining // max(1, len(frame.columns)))
        remaining -= min(len(frame), limit) * len(frame.columns)
        fixes = []

        def offer(label, col, old, new, fixes=fixes, name=name):
            if len(fixes) >= MAX_FIXES:
                return
            token = sha256(repr((digest, name, col, old, new)).encode()).hexdigest()
            actions[token] = (name, col, old, new)
            fixes.append(dict(id=token, label=label))

        try:
            rows = spreadsheet_rows(contents, name, frame)
            report = _inspect_sheet(frame, name, limit, offer, rows)
            # A replacement must never affect unreviewed rows.
            reports.append({**report, "fixes": fixes if len(frame) <= limit else []})
        except Exception as exc:
            logger.warning("Optional spreadsheet checks failed: %s", type(exc).__name__)
            reports.append(dict(summary=f"{name} · checks unavailable", fixes=[], issues=[], alerts=[]))
    selected = set(approved.split(",")) if approved else set()
    if not selected.issubset({fix["id"] for report in reports for fix in report["fixes"]}):
        raise ValueError("Review this file again before applying changes.")
    for token in selected:
        name, col, old, new = actions[token]
        if col is None:
            frames[name].drop(index=old, inplace=True)
        else:
            frames[name].loc[frames[name][col] == old, col] = new
    return reports


def questions_for(tables):
    """Choose prompts using only known columns from the same table."""
    questions, fallback = [], []
    for table, columns in tables.items():
        if not re.fullmatch(r"[\w ]{1,64}", table):
            continue
        # Match without regard to case, but show the column's own name.
        fields = {}
        for c in columns:
            fields.setdefault(str(c).replace(" ", "_").casefold(), str(c).replace("_", " "))
        suffix = f" in {table}" if len(tables) > 1 else ""
        fallback.append(f"How many records are in {table}?")

        def match(options, fields=fields):
            return next((fields[c] for c in options.split() if c in fields), None)

        date = match("date sale_date sales_date invoice_date appointment_date visit_date expense_date")
        if match("attendance_percent attendance_pct attendance_percentage attendance"):
            subject = "students" if match("student_id student_name") else "records"
            questions.append(f"Which {subject} have attendance below 60%{suffix}?")
        for metrics, groups in [
            ("sales_amount sales revenue quantity profit returns stock", "product product_name region category"),
            ("pending_amount fees_due outstanding_amount balance_due", "region class customer customer_name"),
            ("fees_paid fee_paid marks", "class grade subject"),
            ("expenses expense_amount invoice_amount", "category vendor"),
            ("funding donation_amount funds_used", "program project"),
            ("stock_quantity", "medicine medicine_name product"),
        ]:
            metric, group = match(metrics), match(groups)
            if metric:
                op = "average" if metric == "marks" else "total"
                by = f" by {group}" if group else ""
                questions.append(f"Show {op} {metric}{by}{suffix}.")
                if date and metric not in {"stock", "stock quantity"}:
                    questions.append(f"Show monthly {op} {metric} by {date}{suffix}.")
        for identifier, noun, groups in [
            ("appointment_id", "appointments", "doctor department status"),
            ("patient_id", "patients", "department doctor"),
            ("beneficiary_id", "beneficiaries", "program project region"),
            ("invoice_id", "invoices", "payment_status status vendor"),
        ]:
            if identifier in fields:
                group = match(groups)
                by = f" by {group}" if group else ""
                questions.append(f"How many distinct {noun} are there{by}{suffix}?")
        category = match("department doctor program status region category")
        if category:
            questions.append(f"How many records are there by {category}{suffix}?")
        if date and match("patient_id appointment_id visit_id beneficiary_id"):
            questions.append(f"How many records are there each month by {date}{suffix}?")
    return (questions + fallback)[:4]
