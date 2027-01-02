"""Local, bounded checks for plain spreadsheet previews. No provider calls."""

from collections import Counter, defaultdict
from datetime import datetime
from hashlib import sha256
import logging
import re

import pandas as pd

logger = logging.getLogger(__name__)
MAX_CHECKED_CELLS = 300_000
MAX_FIXES = 24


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


def _inspect_sheet(frame, name, limit, offer):
    data = frame.head(limit)
    issues, alerts = [], []
    summary = f"{name} has {_count(len(frame), 'record')} and {_count(len(frame.columns), 'column')}."
    fields = ", ".join(c.replace("_", " ") for c in frame.columns[:6])
    summary += f" Fields include {fields}."
    if not len(data):
        return dict(summary=summary, checked=0, total=len(frame), issues=[], alerts=[])
    duplicates = data.duplicated()
    if duplicates.any():
        issues.append(f"{_count(duplicates.sum(), 'repeated row')}")
        for index in duplicates[duplicates].index[:MAX_FIXES]:
            offer(f"Remove duplicate data row {index + 1} (keep the first copy)", None, index, None)

    dates = None
    for col in data:
        series = data[col]
        label = col.replace("_", " ")
        blank = series.isna()
        if not pd.api.types.is_numeric_dtype(series):
            blank |= series.astype(str).str.strip().eq("")
        if blank.any():
            issues.append(f"{blank.sum():,} missing in {label}")
        values = series[~blank]
        if values.empty:
            continue
        if col.endswith("_id") and values.duplicated().any():
            issues.append(f"{label.capitalize()} repeats in {_count(values.duplicated().sum(), 'row')}")
        if col == "date" or col.endswith("_date"):
            parsed = values.map(_date)
            if parsed.isna().any():
                issues.append(f"{_count(parsed.isna().sum(), 'unrecognised date')} in {label} (expected YYYY-MM-DD or DD-MM-YYYY)")
            if dates is None and parsed.notna().any():
                dates = parsed.dropna()
                summary += f" {label.capitalize()} ranges from {dates.min()} to {dates.max()} in checked rows."
        if col in {"city", "region", "state", "category", "product", "product_name", "branch", "name", "student_name", "customer_name"}:
            groups = defaultdict(Counter)
            for value in values:
                if isinstance(value, str) and len(value) <= 80:
                    groups[value.strip().casefold()][value] += 1
            variants = [counts for counts in groups.values() if len(counts) > 1]
            if variants:
                issues.append(f"{_count(len(variants), 'name')} with inconsistent spelling in {label}")
            for counts in variants[:MAX_FIXES]:
                preferred = counts.most_common(1)[0][0].strip()
                for old, count in list(counts.items())[:MAX_FIXES]:
                    if old != preferred:
                        offer(f'{label} · “{old}” → “{preferred}” ({_count(count, "row")})', col, old, preferred)

    # Avoid drawing business conclusions from a truncated sheet.
    if len(data) == len(frame):
        for col in data:
            if col in {"attendance", "attendance_pct", "attendance_percent", "attendance_percentage"}:
                rates = pd.to_numeric(data[col].astype(str).str.rstrip("%"), errors="coerce").dropna()
                if not rates.between(0, 100).all() or rates.empty:
                    continue
                if rates.max() <= 1 and not data[col].astype(str).str.endswith("%").any():
                    if col == "attendance":
                        continue  # Could be a binary presence flag.
                    rates = rates * 100
                low = (rates < 60).sum()
                if low:
                    alerts.append(f"{_count(low, 'record')} below 60% attendance.")
            if dates is not None and col in {"sales", "sales_amount", "revenue", "refund_amount", "refunds"}:
                amounts = pd.to_numeric(data[col], errors="coerce")
                if amounts.isna().any() or len(dates) != len(data):
                    continue
                daily = amounts.groupby(dates).sum().sort_index().tail(8)
                if len(daily) == 8:
                    baseline = daily.iloc[:-1].mean()
                    if baseline > 0:
                        change = 100 * ((float(daily.iloc[-1]) - baseline) / baseline)
                        if 40 <= abs(change) < float("inf"):
                            direction = "below" if change < 0 else "above"
                            alerts.append(
                                f"{col.replace('_', ' ').capitalize()} on {daily.index[-1]} was "
                                f"{abs(change):.0f}% {direction} the previous 7 recorded days’ average. "
                                "Check whether the day is complete."
                            )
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

        def offer(label, col, old, new):
            if len(fixes) >= MAX_FIXES:
                return
            token = sha256(repr((digest, name, col, old, new)).encode()).hexdigest()
            actions[token] = (name, col, old, new)
            fixes.append(dict(id=token, label=label))

        try:
            report = _inspect_sheet(frame, name, limit, offer)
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
        fields = {c.replace(" ", "_") for c in columns}
        suffix = f" in {table}" if len(tables) > 1 else ""
        fallback.append(f"How many records are in {table}?")

        def match(options):
            return next((c.replace("_", " ") for c in options.split() if c in fields), None)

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
