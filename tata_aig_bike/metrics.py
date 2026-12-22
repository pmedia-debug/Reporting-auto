"""Tata AIG Bike Insurance GSC-only weekly/monthly reporting engine."""
from __future__ import annotations

import calendar
import logging
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from google.oauth2 import service_account
from googleapiclient.discovery import build

LOG = logging.getLogger("tata_aig_bike")
SCOPES = [
    "https://www.googleapis.com/auth/webmasters.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
]

# Exact order from the Bike Insurance metric specification.
# Labels are expected in column B, rows 2:35.
LABELS = [
    "Impressions - GSC (non blog)",
    "Clicks - GSC (non blog)",
    "CTR",
    '"Bike Insurance" - Impressions (Overall)',
    '"Bike Insurance" - Clicks',
    '"Bike Insurance" - CTR',
    '"Two Wheeler Insurance" - Impressions (Overall)',
    '"Two Wheeler Insurance" - Clicks',
    '"Two Wheeler Insurance" - CTR',
    "TATA AIG Bike Insurance - Impressions (Overall)",
    "TATA AIG Bike Insurance - Clicks",
    "TATA AIG Bike Insurance - CTR",
    "AMP Impressions - GSC",
    "AMP Clicks - GSC",
    "CTR",
    "Rich Snippet Impressions (without AMP & Good Page Experience)",
    "Rich Snippet Clicks (without AMP & Good Page Experience)",
    "Rich Snippet CTR (without AMP)",
    "Mobile Impressions -GSC",
    "Mobile Clicks - GSC",
    "CTR",
    "Desktop Impressions -GSC",
    "Desktop Clicks - GSC",
    "CTR",
    "Brand Impressions - GSC",
    "Brand Clicks - GSC",
    "CTR",
    "Non Brand Impressions - GSC",
    "Non Brand Clicks - GSC",
    "CTR",
    "Blog Impressions GSC",
    "Blog Clicks GSC",
    "CTR",
    "Blog Organic Sessions GA",
]

BLANK_LABEL_INDEXES = {12, 13, 14, 33}  # AMP (3) + GA4 blog sessions (1)
RICH_APPEARANCES = ("REVIEW_SNIPPET", "TRANSLATED_RESULT", "PRODUCT_SNIPPETS")


def load_config(path: str) -> dict:
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
        raise ValueError("Invalid YAML config")
    p, r, s = (cfg[k] for k in ("properties", "report", "segments"))
    for key in ("gsc_site_url", "site_base_url"):
        value = str(p.get(key, "")).strip()
        if not value or value.startswith("REPLACE_"):
            raise ValueError(f"Configure properties.{key} in {path}")
    if len(LABELS) != 34:
        raise AssertionError("Wrong Bike Insurance KPI count")
    if not r.get("label_column"):
        raise ValueError("Set report.label_column to the metric-label column")
    return cfg


def credentials():
    import json
    raw = os.getenv("GOOGLE_CREDENTIALS_JSON")
    if not raw:
        raise RuntimeError("Missing GOOGLE_CREDENTIALS_JSON GitHub secret")
    return service_account.Credentials.from_service_account_info(
        json.loads(raw), scopes=SCOPES
    )


def column_number(value: str) -> int:
    number = 0
    for char in value.upper():
        if char < "A" or char > "Z":
            raise ValueError(f"Invalid column: {value}")
        number = number * 26 + ord(char) - 64
    return number


def column_name(number: int) -> str:
    result = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        result = chr(65 + remainder) + result
    return result


def quote_tab(tab: str) -> str:
    return "'" + tab.replace("'", "''") + "'"


def month_end(day: date) -> date:
    return date(day.year, day.month, calendar.monthrange(day.year, day.month)[1])


def next_month(day: date) -> date:
    return (month_end(day) + timedelta(days=1)).replace(day=1)


def week_period(start: date) -> tuple[date, date]:
    # Tata AIG reporting weeks: 1-7, 8-14, 15-21, 22-28, and 29-month-end.
    if start.day not in (1, 8, 15, 22, 29):
        raise ValueError(f"Invalid reporting week start: {start}")
    return start, min(start + timedelta(days=6), month_end(start))


def next_week(start: date) -> date:
    return week_period(start)[1] + timedelta(days=1)


def parse_period(start_text: str, end_text: str) -> tuple[date, date]:
    start, end = date.fromisoformat(start_text), date.fromisoformat(end_text)
    if end < start:
        raise ValueError("End date is before start date")
    return start, end


def period_for(cfg: dict, cadence: str, completed: list[tuple[date, date]]) -> tuple[date, date]:
    report = cfg["report"]
    if cadence == "weekly":
        start = date.fromisoformat(report["first_week_start"])
        if completed:
            expected = start
            for actual_start, actual_end in completed:
                if actual_start != expected or week_period(actual_start)[1] != actual_end:
                    raise RuntimeError("Historical weekly headers have a gap or incorrect period")
                expected = next_week(actual_start)
            start = expected
        return week_period(start)

    start = date.fromisoformat(report["first_month"] + "-01")
    if completed:
        expected = start
        for actual_start, actual_end in completed:
            if actual_start != expected or month_end(actual_start) != actual_end:
                raise RuntimeError("Historical monthly headers have a gap or incorrect period")
            expected = next_month(actual_start)
        start = expected
    return start, month_end(start)


def period_key(start: date, end: date) -> str:
    return f"{start.isoformat()} to {end.isoformat()}"


def get_headers(sheets, spreadsheet_id: str, tab: str, report: dict):
    first_col = column_number(report["first_column"])
    result = sheets.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f'{quote_tab(tab)}!{column_name(first_col)}{report["header_row"]}:ZZ{report["header_row"]}',
        valueRenderOption="FORMATTED_VALUE",
    ).execute()
    values = result.get("values", [[]])[0]
    filled = [(index, str(value).strip()) for index, value in enumerate(values) if str(value).strip()]
    if filled and [index for index, _ in filled] != list(range(filled[-1][0] + 1)):
        raise RuntimeError("Blank gap in reporting headers; refusing to select a column")

    periods = []
    for _, header in filled:
        match = re.fullmatch(r"(\d{4}-\d\d-\d\d) to (\d{4}-\d\d-\d\d)", header)
        if not match:
            raise RuntimeError(f"Unexpected date header {header!r}; expected YYYY-MM-DD to YYYY-MM-DD")
        periods.append(parse_period(*match.groups()))
    return periods, column_name(first_col + len(filled))


def ensure_destination_is_empty_and_labels_match(
    sheets, spreadsheet_id: str, tab: str, target_col: str, report: dict
):
    first_row = int(report["metric_start_row"])
    last_row = first_row + len(LABELS) - 1
    ranges = [
        f'{quote_tab(tab)}!{target_col}{report["header_row"]}',
        f"{quote_tab(tab)}!{target_col}{first_row}:{target_col}{last_row}",
    ]
    existing = sheets.spreadsheets().values().batchGet(
        spreadsheetId=spreadsheet_id, ranges=ranges, valueRenderOption="FORMULA"
    ).execute()
    if any(item.get("values") for item in existing.get("valueRanges", [])):
        raise RuntimeError(f"{tab}!{target_col} already contains values in target cells; refusing to overwrite")

    label_col = report["label_column"]
    label_range = (
        f'{quote_tab(tab)}!{label_col}{first_row}:{label_col}{last_row}'
    )
    result = sheets.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range=label_range, valueRenderOption="FORMATTED_VALUE"
    ).execute()
    actual = [str(row[0]).strip() if row else "" for row in result.get("values", [])]
    if len(actual) != len(LABELS):
        raise RuntimeError(
            f"Expected {len(LABELS)} metric labels in {label_range}; found {len(actual)}"
        )
    for offset, (found, expected) in enumerate(zip(actual, LABELS), start=first_row):
        if found != expected:
            raise RuntimeError(
                f"Metric label mismatch at {label_col}{offset}: "
                f"expected {expected!r}, found {found!r}"
            )


def make_filter(dimension: str, operator: str, expression: str) -> dict:
    return {"dimension": dimension, "operator": operator, "expression": expression}


def url_contains(path: str) -> str:
    # Case-insensitive URL substring filter as specified for the Bike support/blog sections.
    return re.escape(path.strip("/"))


def gsc_query(client, site: str, start: date, end: date, filters=None, dimensions=None):
    body = {
        "startDate": start.isoformat(),
        "endDate": end.isoformat(),
        "type": "web",
        "dataState": "final",
        "dimensions": dimensions or [],
        "aggregationType": "byProperty",
        "rowLimit": 25000,
    }
    if filters:
        body["dimensionFilterGroups"] = [{"groupType": "and", "filters": filters}]

    rows = []
    offset = 0
    while True:
        body["startRow"] = offset
        result = client.searchanalytics().query(siteUrl=site, body=body).execute()
        batch = result.get("rows", [])
        rows.extend(batch)
        if len(batch) < 25000:
            break
        offset += 25000
        if offset >= 50000:
            raise RuntimeError("GSC returned 50K rows; query needs more granularity")
    return rows


def aggregate(rows) -> tuple[float, float, float]:
    clicks = sum(float(row.get("clicks", 0)) for row in rows)
    impressions = sum(float(row.get("impressions", 0)) for row in rows)
    return impressions, clicks, (clicks / impressions if impressions else 0.0)


def gsc_metrics(client, site: str, start: date, end: date, filters=None):
    return aggregate(gsc_query(client, site, start, end, filters=filters))


def require_gsc_final(client, site: str, start: date, end: date):
    rows = gsc_query(client, site, start, end, dimensions=["date"])
    found = {row["keys"][0] for row in rows}
    expected = {
        (start + timedelta(days=offset)).isoformat()
        for offset in range((end - start).days + 1)
    }
    if not expected.issubset(found):
        missing = sorted(expected - found)
        raise RuntimeError(
            "GSC final data missing dates: " + ", ".join(missing)
        )


def compute(cfg: dict, gsc, start: date, end: date) -> list:
    properties = cfg["properties"]
    segments = cfg["segments"]
    site = properties["gsc_site_url"]

    require_gsc_final(gsc, site, start, end)

    support_filter = make_filter(
        "page", "includingRegex", url_contains(segments["support_path"])
    )
    blog_filter = make_filter(
        "page", "includingRegex", url_contains(segments["blog_path"])
    )

    values = []

    # 1-3: Support-page totals (non-blog).
    values.extend(gsc_metrics(gsc, site, start, end, [support_filter]))

    # 4-6, 7-9, 10-12: Exact query totals across the whole GSC property.
    for query in (
        "Bike Insurance",
        "Two Wheeler Insurance",
        "TATA AIG Bike Insurance",
    ):
        values.extend(
            gsc_metrics(
                gsc, site, start, end,
                [make_filter("query", "includingRegex", rf"(?i)^{re.escape(query)}$")],
            )
        )

    # 13-15: AMP positions intentionally blank (GSC-only specification excludes AMP reporting).
    values.extend(["", "", ""])

    # 16-18: Sum of Review Snippet + Translated Results + Product Snippets,
    # scoped to Bike Insurance support URLs. This excludes AMP and Page Experience
    # because only the three explicitly requested appearance types are queried.
    rich_impressions = 0.0
    rich_clicks = 0.0
    for appearance in RICH_APPEARANCES:
        impressions, clicks, _ = gsc_metrics(
            gsc, site, start, end,
            [
                support_filter,
                make_filter("searchAppearance", "equals", appearance),
            ],
        )
        rich_impressions += impressions
        rich_clicks += clicks
    values.extend([
        rich_impressions,
        rich_clicks,
        rich_clicks / rich_impressions if rich_impressions else 0.0,
    ])

    # 19-21: Mobile support-page metrics.
    values.extend(
        gsc_metrics(
            gsc, site, start, end,
            [support_filter, make_filter("device", "equals", "MOBILE")],
        )
    )

    # 22-24: Desktop support-page metrics.
    values.extend(
        gsc_metrics(
            gsc, site, start, end,
            [support_filter, make_filter("device", "equals", "DESKTOP")],
        )
    )

    # 25-27: Brand queries on Bike Insurance support pages.
    values.extend(
        gsc_metrics(
            gsc, site, start, end,
            [support_filter, make_filter("query", "includingRegex", segments["brand_regex"])],
        )
    )

    # 28-30: Non-brand queries on Bike Insurance support pages.
    values.extend(
        gsc_metrics(
            gsc, site, start, end,
            [support_filter, make_filter("query", "excludingRegex", segments["brand_regex"])],
        )
    )

    # 31-33: Bike Insurance blog URL metrics.
    values.extend(gsc_metrics(gsc, site, start, end, [blog_filter]))

    # 34: Blog Organic Sessions GA intentionally blank; no GA4 client or API is used.
    values.append("")

    if len(values) != len(LABELS):
        raise AssertionError(f"Expected 34 KPI positions, got {len(values)}")
    return values


def run(cadence: str, config_path: str, dry_run: bool, today_override: str | None = None):
    if cadence not in ("weekly", "monthly"):
        raise ValueError("cadence must be weekly or monthly")

    cfg = load_config(config_path)
    report = cfg["report"]
    spreadsheet_id = os.getenv(report["sheet_id_env"])
    if not spreadsheet_id:
        raise RuntimeError(f'Missing {report["sheet_id_env"]} GitHub secret')

    if not dry_run and not report.get("approved_layout", False):
        raise RuntimeError(
            "Live write blocked: verify Bike tab labels/rows/columns, "
            "then set report.approved_layout: true"
        )

    today = (
        date.fromisoformat(today_override)
        if today_override
        else datetime.now(ZoneInfo(report["timezone"])).date()
    )

    auth = credentials()
    sheets = build("sheets", "v4", credentials=auth, cache_discovery=False)
    tab = report[f"{cadence}_tab"]

    completed, target_col = get_headers(sheets, spreadsheet_id, tab, report)
    start, end = period_for(cfg, cadence, completed)

    if end + timedelta(days=int(report["min_days_after_end"])) > today:
        LOG.info(
            "%s period not eligible yet: %s (today %s)",
            cadence, period_key(start, end), today
        )
        return

    LOG.info(
        "%s: %s -> %s!%s (34 positions; 4 intentionally blank), dry_run=%s",
        cadence, period_key(start, end), tab, target_col, dry_run
    )
    ensure_destination_is_empty_and_labels_match(
        sheets, spreadsheet_id, tab, target_col, report
    )

    gsc = build("searchconsole", "v1", credentials=auth, cache_discovery=False)
    values = compute(cfg, gsc, start, end)

    # Recheck before writing to protect against concurrent/manual sheet edits.
    _, current_target_col = get_headers(sheets, spreadsheet_id, tab, report)
    if current_target_col != target_col:
        raise RuntimeError("Sheet changed while generating report; refusing to overwrite")
    ensure_destination_is_empty_and_labels_match(
        sheets, spreadsheet_id, tab, target_col, report
    )

    if dry_run:
        for row, (label, value) in enumerate(
            zip(LABELS, values), start=int(report["metric_start_row"])
        ):
            LOG.info("PREVIEW %s!%s%d: %s = %s", tab, target_col, row, label, value)
        LOG.info("DRY RUN: no Sheet values written")
        return

    entries = [{
        "range": f'{quote_tab(tab)}!{target_col}{report["header_row"]}',
        "values": [[period_key(start, end)]],
    }]
    for row, value in enumerate(values, start=int(report["metric_start_row"])):
        entries.append({
            "range": f"{quote_tab(tab)}!{target_col}{row}",
            "values": [[value]],
        })

    result = sheets.spreadsheets().values().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={"valueInputOption": "RAW", "data": entries},
    ).execute()

    expected_cells = len(entries)
    if result.get("totalUpdatedCells") != expected_cells:
        raise RuntimeError(
            f'Unexpected updated-cell count {result.get("totalUpdatedCells")}; '
            f"expected {expected_cells}"
        )
    LOG.info(
        "SUCCESS: wrote %s, %d KPI positions to %s!%s",
        period_key(start, end), len(values), tab, target_col
    )
