"""Tata AIG Fire Insurance GSC-only weekly/monthly reporting engine."""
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

LOG = logging.getLogger("tata_aig_fire")

SCOPES = [
    "https://www.googleapis.com/auth/webmasters.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
]

# Exact order from the Fire Insurance metric specification.
# Labels are expected in column B, rows 2:29.
LABELS = [
    "Impressions - GSC (non blog)",
    "Clicks - GSC (non blog)",
    "CTR",
    '"Fire Burglary Insurance" - Impressions (Overall)',
    '"Fire Burglary Insurance" - Clicks',
    '"Fire Burglary Insurance" - CTR',
    "TATA AIG Fire Burglary Insurance - Impressions (Overall)",
    "TATA AIG Fire Burglary Insurance - Clicks",
    "TATA AIG Fire Burglary Insurance - CTR",
    "Rich Snippet Impressions (without AMP)",
    "Rich Snippet Clicks (without AMP)",
    "Rich Snippet CTR (without AMP)",
    "Mobile Impressions -GSC",
    "Mobile Clicks - GSC",
    "CTR - GSC",
    "Desktop Impressions -GSC",
    "Desktop Clicks - GSC",
    "CTR - GSC",
    "Brand Impressions - GSC",
    "Brand Clicks - GSC",
    "CTR - GSC",
    "Non Brand Impressions - GSC",
    "Non Brand Clicks - GSC",
    "CTR - GSC",
    "Blog Organic Sessions GA",
    "Blog Impressions GSC",
    "Blog Clicks GSC",
    "CTR - GSC",
]

# compute() returns None for rows this GSC-only report must not write (GA4).
SKIP = None


def load_config(path: str) -> dict:
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8"))

    if not isinstance(cfg, dict):
        raise ValueError("Invalid YAML config")

    p, r, s = (
        cfg[k] for k in ("properties", "report", "segments")
    )

    for key in ("gsc_site_url", "site_base_url"):
        value = str(p.get(key, "")).strip()
        if not value or value.startswith("REPLACE_"):
            raise ValueError(f"Configure properties.{key} in {path}")

    if len(LABELS) != 28:
        raise AssertionError("Wrong Fire Insurance KPI count")

    if not r.get("label_column"):
        raise ValueError(
            "Set report.label_column to the metric-label column"
        )

    return cfg


def credentials():
    import json

    raw = os.getenv("GOOGLE_CREDENTIALS_JSON")

    if not raw:
        raise RuntimeError(
            "Missing GOOGLE_CREDENTIALS_JSON GitHub secret"
        )

    return service_account.Credentials.from_service_account_info(
        json.loads(raw),
        scopes=SCOPES,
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
    return date(
        day.year,
        day.month,
        calendar.monthrange(day.year, day.month)[1],
    )


def next_month(day: date) -> date:
    return (month_end(day) + timedelta(days=1)).replace(day=1)


def week_period(start: date) -> tuple[date, date]:
    # Reporting weeks: 1-7, 8-14, 15-21, 22-28, and 29-month-end.
    if start.day not in (1, 8, 15, 22, 29):
        raise ValueError(f"Invalid reporting week start: {start}")

    return start, min(
        start + timedelta(days=6),
        month_end(start),
    )


def next_week(start: date) -> date:
    return week_period(start)[1] + timedelta(days=1)


def parse_period(
    start_text: str,
    end_text: str,
) -> tuple[date, date]:
    start = date.fromisoformat(start_text)
    end = date.fromisoformat(end_text)

    if end < start:
        raise ValueError("End date is before start date")

    return start, end


def period_for(
    cfg: dict,
    cadence: str,
    completed: list[tuple[date, date]],
) -> tuple[date, date]:

    report = cfg["report"]

    if cadence == "weekly":
        start = date.fromisoformat(
            report["first_week_start"]
        )

        if completed:
            expected = start

            for actual_start, actual_end in completed:
                if (
                    actual_start != expected
                    or week_period(actual_start)[1] != actual_end
                ):
                    raise RuntimeError(
                        "Historical weekly headers have a gap "
                        "or incorrect period"
                    )

                expected = next_week(actual_start)

            start = expected

        return week_period(start)

    start = date.fromisoformat(
        report["first_month"] + "-01"
    )

    if completed:
        expected = start

        for actual_start, actual_end in completed:
            if (
                actual_start != expected
                or month_end(actual_start) != actual_end
            ):
                raise RuntimeError(
                    "Historical monthly headers have a gap "
                    "or incorrect period"
                )

            expected = next_month(actual_start)

        start = expected

    return start, month_end(start)


def period_key(start: date, end: date) -> str:
    return f"{start.isoformat()} to {end.isoformat()}"


def get_headers(
    sheets,
    spreadsheet_id: str,
    tab: str,
    report: dict,
):
    first_col = column_number(report["first_column"])

    result = sheets.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=(
            f'{quote_tab(tab)}!'
            f'{column_name(first_col)}{report["header_row"]}:'
            f'ZZ{report["header_row"]}'
        ),
        valueRenderOption="FORMATTED_VALUE",
    ).execute()

    values = result.get("values", [[]])[0]

    filled = [
        (index, str(value).strip())
        for index, value in enumerate(values)
        if str(value).strip()
    ]

    if filled and [
        index for index, _ in filled
    ] != list(range(filled[-1][0] + 1)):
        raise RuntimeError(
            "Blank gap in reporting headers; "
            "refusing to select a column"
        )

    periods = []

    for _, header in filled:
        match = re.fullmatch(
            r"(\d{4}-\d\d-\d\d) to (\d{4}-\d\d-\d\d)",
            header,
        )

        if not match:
            raise RuntimeError(
                f"Unexpected date header {header!r}; "
                "expected YYYY-MM-DD to YYYY-MM-DD"
            )

        periods.append(parse_period(*match.groups()))

    return periods, column_name(first_col + len(filled))


def ensure_destination_is_empty_and_labels_match(
    sheets,
    spreadsheet_id: str,
    tab: str,
    target_col: str,
    report: dict,
):
    first_row = int(report["metric_start_row"])
    last_row = first_row + len(LABELS) - 1

    ranges = [
        (
            f'{quote_tab(tab)}!'
            f'{target_col}{report["header_row"]}'
        ),
        (
            f"{quote_tab(tab)}!"
            f"{target_col}{first_row}:"
            f"{target_col}{last_row}"
        ),
    ]

    existing = sheets.spreadsheets().values().batchGet(
        spreadsheetId=spreadsheet_id,
        ranges=ranges,
        valueRenderOption="FORMULA",
    ).execute()

    if any(
        item.get("values")
        for item in existing.get("valueRanges", [])
    ):
        raise RuntimeError(
            f"{tab}!{target_col} already contains values "
            "in target cells; refusing to overwrite"
        )

    label_col = report["label_column"]

    label_range = (
        f"{quote_tab(tab)}!"
        f"{label_col}{first_row}:"
        f"{label_col}{last_row}"
    )

    result = sheets.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=label_range,
        valueRenderOption="FORMATTED_VALUE",
    ).execute()

    # Ignore a stray backtick (the source spec has one after row 6's CTR label).
    actual = [
        str(row[0]).strip(" \t\r\n`") if row else ""
        for row in result.get("values", [])
    ]

    if len(actual) != len(LABELS):
        raise RuntimeError(
            f"Expected {len(LABELS)} metric labels "
            f"in {label_range}; found {len(actual)}"
        )

    for offset, (found, expected) in enumerate(
        zip(actual, LABELS),
        start=first_row,
    ):
        if found != expected:
            raise RuntimeError(
                f"Metric label mismatch at {label_col}{offset}: "
                f"expected {expected!r}, found {found!r}"
            )


def make_filter(
    dimension: str,
    operator: str,
    expression: str,
) -> dict:
    return {
        "dimension": dimension,
        "operator": operator,
        "expression": expression,
    }


def url_contains(base_url: str, path: str) -> str:
    # Full-URL substring filter for Fire Insurance support and blog sections.
    return re.escape(f'{base_url.rstrip("/")}/{path.strip("/")}')


def gsc_query(
    client,
    site: str,
    start: date,
    end: date,
    filters=None,
    dimensions=None,
):
    body = {
        "startDate": start.isoformat(),
        "endDate": end.isoformat(),
        "type": "web",
        "dataState": "final",
        "dimensions": dimensions or [],
        "aggregationType": "AUTO",
        "rowLimit": 25000,
    }

    if filters:
        body["dimensionFilterGroups"] = [
            {
                "groupType": "and",
                "filters": filters,
            }
        ]

    rows = []
    offset = 0

    while True:
        body["startRow"] = offset

        result = client.searchanalytics().query(
            siteUrl=site,
            body=body,
        ).execute()

        batch = result.get("rows", [])
        rows.extend(batch)

        if len(batch) < 25000:
            break

        offset += 25000

        if offset >= 50000:
            raise RuntimeError(
                "GSC returned 50K rows; "
                "query needs more granularity"
            )

    return rows


def aggregate(rows) -> tuple[float, float, float]:
    clicks = sum(
        float(row.get("clicks", 0))
        for row in rows
    )

    impressions = sum(
        float(row.get("impressions", 0))
        for row in rows
    )

    ctr = clicks / impressions if impressions else 0.0

    return impressions, clicks, ctr


def gsc_metrics(
    client,
    site: str,
    start: date,
    end: date,
    filters=None,
):
    return aggregate(
        gsc_query(
            client,
            site,
            start,
            end,
            filters=filters,
        )
    )


def require_gsc_final(
    client,
    site: str,
    start: date,
    end: date,
):
    rows = gsc_query(
        client,
        site,
        start,
        end,
        dimensions=["date"],
    )

    found = {
        row["keys"][0]
        for row in rows
    }

    if not found:
        raise RuntimeError(
            f"GSC returned no final data for "
            f"{start.isoformat()} to {end.isoformat()}. "
            "Check the property, dates, and service-account access."
        )


def compute(
    cfg: dict,
    gsc,
    start: date,
    end: date,
) -> list:

    properties = cfg["properties"]
    segments = cfg["segments"]
    site = properties["gsc_site_url"]
    base_url = properties["site_base_url"]

    require_gsc_final(
        gsc,
        site,
        start,
        end,
    )

    support_filter = make_filter(
        "page",
        "includingRegex",
        url_contains(base_url, segments["support_path"]),
    )

    blog_filter = make_filter(
        "page",
        "includingRegex",
        url_contains(base_url, segments["blog_path"]),
    )

    values = []

    # 1-3: Fire Insurance support-page totals.
    values.extend(
        gsc_metrics(
            gsc,
            site,
            start,
            end,
            [support_filter],
        )
    )

    # 4-6 and 7-9: Exact queries across the whole GSC property.
    for query in (
        "Fire Burglary Insurance",
        "TATA AIG Fire Burglary Insurance",
    ):
        values.extend(
            gsc_metrics(
                gsc,
                site,
                start,
                end,
                [
                    make_filter(
                        "query",
                        "includingRegex",
                        rf"(?i)^{re.escape(query)}$",
                    )
                ],
            )
        )

    # 10-12: Review + Translated + Product appearance totals.
    # Scoped to Fire Insurance support URLs.
    rich_impressions = 0.0
    rich_clicks = 0.0

    for appearance in segments["rich_search_appearances"]:
        impressions, clicks, _ = gsc_metrics(
            gsc,
            site,
            start,
            end,
            [
                support_filter,
                make_filter(
                    "searchAppearance",
                    "equals",
                    appearance,
                ),
            ],
        )

        rich_impressions += impressions
        rich_clicks += clicks

    values.extend([
        rich_impressions,
        rich_clicks,
        (
            rich_clicks / rich_impressions
            if rich_impressions
            else 0.0
        ),
    ])

    # 13-15: Mobile support-page metrics.
    values.extend(
        gsc_metrics(
            gsc,
            site,
            start,
            end,
            [
                support_filter,
                make_filter(
                    "device",
                    "equals",
                    "MOBILE",
                ),
            ],
        )
    )

    # 16-18: Desktop support-page metrics.
    values.extend(
        gsc_metrics(
            gsc,
            site,
            start,
            end,
            [
                support_filter,
                make_filter(
                    "device",
                    "equals",
                    "DESKTOP",
                ),
            ],
        )
    )

    # 19-21: Brand queries on Fire Insurance support pages.
    values.extend(
        gsc_metrics(
            gsc,
            site,
            start,
            end,
            [
                support_filter,
                make_filter(
                    "query",
                    "includingRegex",
                    segments["brand_regex"],
                ),
            ],
        )
    )

    # 22-24: Non-brand queries on Fire Insurance support pages.
    values.extend(
        gsc_metrics(
            gsc,
            site,
            start,
            end,
            [
                support_filter,
                make_filter(
                    "query",
                    "excludingRegex",
                    segments["brand_regex"],
                ),
            ],
        )
    )

    # 25: Blog Organic Sessions GA - GA4 metric, row left untouched.
    values.append(SKIP)

    # 26-28: Fire Insurance blog URL metrics.
    values.extend(
        gsc_metrics(
            gsc,
            site,
            start,
            end,
            [blog_filter],
        )
    )

    # Validate exactly 28 KPI positions.
    if len(values) != len(LABELS):
        raise AssertionError(
            f"Expected {len(LABELS)} KPI positions, "
            f"got {len(values)}"
        )

    return values


def run(
    cadence: str,
    config_path: str,
    dry_run: bool,
    today_override: str | None = None,
):
    if cadence not in ("weekly", "monthly"):
        raise ValueError(
            "cadence must be weekly or monthly"
        )

    cfg = load_config(config_path)
    report = cfg["report"]

    spreadsheet_id = os.getenv(
        report["sheet_id_env"]
    )

    if not spreadsheet_id:
        raise RuntimeError(
            f'Missing {report["sheet_id_env"]} GitHub secret'
        )

    if not dry_run and not report.get(
        "approved_layout",
        False,
    ):
        raise RuntimeError(
            "Live write blocked: verify Fire Insurance tab labels/rows/columns, "
            "then set report.approved_layout: true"
        )

    today = (
        date.fromisoformat(today_override)
        if today_override
        else datetime.now(
            ZoneInfo(report["timezone"])
        ).date()
    )

    auth = credentials()

    sheets = build(
        "sheets",
        "v4",
        credentials=auth,
        cache_discovery=False,
    )

    tab = report[f"{cadence}_tab"]

    completed, target_col = get_headers(
        sheets,
        spreadsheet_id,
        tab,
        report,
    )

    start, end = period_for(
        cfg,
        cadence,
        completed,
    )

    if (
        end + timedelta(
            days=int(report["min_days_after_end"])
        )
        > today
    ):
        LOG.info(
            "%s period not eligible yet: %s (today %s)",
            cadence,
            period_key(start, end),
            today,
        )
        return

    LOG.info(
        "%s: %s -> %s!%s "
        "(28 positions; GA row skipped), dry_run=%s",
        cadence,
        period_key(start, end),
        tab,
        target_col,
        dry_run,
    )

    ensure_destination_is_empty_and_labels_match(
        sheets,
        spreadsheet_id,
        tab,
        target_col,
        report,
    )

    gsc = build(
        "searchconsole",
        "v1",
        credentials=auth,
        cache_discovery=False,
    )

    values = compute(
        cfg,
        gsc,
        start,
        end,
    )

    # Recheck before writing to protect against concurrent edits.
    _, current_target_col = get_headers(
        sheets,
        spreadsheet_id,
        tab,
        report,
    )

    if current_target_col != target_col:
        raise RuntimeError(
            "Sheet changed while generating report; "
            "refusing to overwrite"
        )

    ensure_destination_is_empty_and_labels_match(
        sheets,
        spreadsheet_id,
        tab,
        target_col,
        report,
    )

    if dry_run:
        for row, (label, value) in enumerate(
            zip(
                LABELS,
                values,
            ),
            start=int(report["metric_start_row"]),
        ):
            LOG.info(
                "PREVIEW %s!%s%d: %s = %s",
                tab,
                target_col,
                row,
                label,
                "(skipped: GA4)" if value is SKIP else value,
            )

        LOG.info(
            "DRY RUN: no Sheet values written"
        )
        return

    entries = [
        {
            "range": (
                f'{quote_tab(tab)}!'
                f'{target_col}{report["header_row"]}'
            ),
            "values": [[period_key(start, end)]],
        }
    ]

    for row, value in enumerate(
        values,
        start=int(report["metric_start_row"]),
    ):
        if value is SKIP:
            continue

        entries.append({
            "range": (
                f"{quote_tab(tab)}!"
                f"{target_col}{row}"
            ),
            "values": [[value]],
        })

    result = sheets.spreadsheets().values().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={
            "valueInputOption": "RAW",
            "data": entries,
        },
    ).execute()

    expected_cells = len(entries)

    if result.get("totalUpdatedCells") != expected_cells:
        raise RuntimeError(
            f'Unexpected updated-cell count '
            f'{result.get("totalUpdatedCells")}; '
            f"expected {expected_cells}"
        )

    LOG.info(
        "SUCCESS: wrote %s, %d KPI values to %s!%s",
        period_key(start, end),
        len(entries) - 1,
        tab,
        target_col,
    )
