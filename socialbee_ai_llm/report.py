"""SocialBee AI/LLM monthly GA4 session-source/medium report.

Sessions: sessions, dimension sessionSourceMedium, no event/channel filter.
Signups: keyEvents, dimension sessionSourceMedium, eventName equals sign_up.
No organic-only filter is applied to either query.
"""
from __future__ import annotations

import argparse
import calendar
import json
import logging
import os
import re
from datetime import date, timedelta

from google.analytics.data_v1beta import BetaAnalyticsDataClient
from google.analytics.data_v1beta.types import (
    DateRange, Dimension, Filter, FilterExpression, Metric, RunReportRequest,
)
from google.oauth2 import service_account
from googleapiclient.discovery import build

LOG = logging.getLogger("socialbee_ai_llm")
PROPERTY_ID = "352350939"
SHEET_NAME = os.getenv("SOCIALBEE_AI_TAB", "AI/LLM Traffic").strip()
SCOPES = [
    "https://www.googleapis.com/auth/analytics.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
]
# Row numbers are 1-based, confirmed in the actual existing Sheet.
SECTIONS = [
    ("All AI Sources (Total)", 1, 2, 3),
    ("chatgpt.com", 5, 6, 7),
    ("perplexity.ai", 9, 10, 11),
    ("gemini.google.com", 13, 14, 15),
    ("grok.com", 17, 18, 19),
    ("copilot.com", 21, 22, 23),
    ("claude.ai", 25, 26, 27),
]
PLATFORMS = tuple(s[0] for s in SECTIONS[1:])


def get_credentials():
    raw = os.getenv("GOOGLE_CREDENTIALS_JSON", "").strip()
    if not raw:
        raise RuntimeError("Missing GOOGLE_CREDENTIALS_JSON secret")
    try:
        info = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("GOOGLE_CREDENTIALS_JSON must be valid JSON") from exc
    return service_account.Credentials.from_service_account_info(info, scopes=SCOPES)


def normalize_source(source_medium: str) -> str | None:
    """Exact source host matches (before ' / ' separator), with optional www.

    Deliberately does not treat a domain appearing in medium as a source.
    """
    source = source_medium.split(" / ", 1)[0].strip().lower().rstrip(".")
    if source.startswith("www."):
        source = source[4:]
    return source if source in PLATFORMS else None


def sum_results(rows):
    totals = {p: 0 for p in PLATFORMS}
    for row in rows:
        dimension = row.dimension_values[0].value
        platform = normalize_source(dimension)
        if platform:
            number = float(row.metric_values[0].value)
            if not number.is_integer():
                raise RuntimeError(f"Unexpected fractional count for {dimension}: {number}")
            totals[platform] += int(number)
    return totals


def fetch_ga4(client, start: str, end: str, *, key_events: bool):
    request = RunReportRequest(
        property=f"properties/{PROPERTY_ID}",
        date_ranges=[DateRange(start_date=start, end_date=end)],
        dimensions=[Dimension(name="sessionSourceMedium")],
        metrics=[Metric(name="keyEvents" if key_events else "sessions")],
        limit=100000,
        offset=0,
    )
    if key_events:
        request.dimension_filter = FilterExpression(
            filter=Filter(
                field_name="eventName",
                string_filter=Filter.StringFilter(
                    match_type=Filter.StringFilter.MatchType.EXACT,
                    value="sign_up",
                ),
            )
        )
    # No sessionDefaultChannelGroup filter: all traffic, including referral etc.
    report = client.run_report(request)
    if report.row_count > len(report.rows):
        raise RuntimeError(
            f"GA4 returned only {len(report.rows)} of {report.row_count} rows; "
            "pagination required to prevent incomplete totals"
        )
    LOG.info("GA4 metric=%s start=%s end=%s rows=%s", "keyEvents(sign_up)" if key_events else "sessions", start, end, len(report.rows))
    return sum_results(report.rows)


def month_dates(month: str):
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        raise ValueError("Month must be YYYY-MM")
    year, m = map(int, month.split("-"))
    if not 1 <= m <= 12:
        raise ValueError("Month must be YYYY-MM")
    return date(year, m, 1), date(year, m, calendar.monthrange(year, m)[1])


def last_eligible_month(today: date, days_delay: int):
    candidate = today.replace(day=1) - timedelta(days=1)
    if today < candidate + timedelta(days=days_delay):
        candidate = candidate.replace(day=1) - timedelta(days=1)
    return f"{candidate.year:04d}-{candidate.month:02d}"


def col_letter(index: int):
    chars = ""
    while index:
        index, rem = divmod(index - 1, 26)
        chars = chr(65 + rem) + chars
    return chars


def month_header(month: str):
    y, m = map(int, month.split("-"))
    return f"{calendar.month_abbr[m]}'{y % 100:02d}"


def find_month(headers, month):
    target = month_header(month).lower()
    for c, cell in enumerate(headers, start=2):
        if str(cell).strip().lower().startswith(target):
            return c
    return None


def read_values(service, spreadsheet_id, range_name):
    return service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range=range_name,
        valueRenderOption="FORMATTED_VALUE",
    ).execute().get("values", [])


def run(month, *, dry_run, overwrite, min_delay=3):
    first, last = month_dates(month)
    from datetime import datetime
    from zoneinfo import ZoneInfo
    current_day = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    if current_day < last + timedelta(days=min_delay):
        raise ValueError(f"Month {month} not eligible until {last + timedelta(days=min_delay)}")
    spreadsheet_id = os.getenv("SPREADSHEET_ID", "").strip()
    if not spreadsheet_id:
        raise RuntimeError("Missing SPREADSHEET_ID. Reuse the existing SocialBee reporting spreadsheet ID.")
    creds = get_credentials()
    ga = BetaAnalyticsDataClient(credentials=creds)
    sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)
    meta = sheets.spreadsheets().get(spreadsheetId=spreadsheet_id, fields="sheets(properties(sheetId,title))").execute()
    target = next((s["properties"] for s in meta["sheets"] if s["properties"]["title"] == SHEET_NAME), None)
    if not target:
        names = [s["properties"]["title"] for s in meta["sheets"]]
        raise RuntimeError(f"Sheet tab {SHEET_NAME!r} not found in existing spreadsheet. Available tabs: {names}. Set SOCIALBEE_AI_TAB to the exact tab name.")
    tab_id = target["sheetId"]
    existing = read_values(sheets, spreadsheet_id, f"'{SHEET_NAME.replace(chr(39), chr(39)*2)}'!A1:AZ27")
    for title, hrow, srow, krow in SECTIONS:
        for row_no, expected in ((hrow, title), (srow, "Sessions"), (krow, "Signups")):
            actual = existing[row_no - 1][0] if len(existing) >= row_no and existing[row_no - 1] else ""
            if str(actual).strip().lower() != expected.lower():
                raise RuntimeError(f"Sheet label mismatch A{row_no}: expected {expected!r}; found {actual!r}")
    headers = existing[0][1:] if existing and len(existing[0]) > 1 else []
    dest = find_month(headers, month)
    is_new = dest is None
    if dest and not overwrite:
        LOG.info(
            "SKIP: month %s already exists in column %s; keeping historical data unchanged",
            month_header(month), col_letter(dest),
        )
        return

    start, end = first.isoformat(), last.isoformat()
    session_data = fetch_ga4(ga, start, end, key_events=False)
    key_event_data = fetch_ga4(ga, start, end, key_events=True)
    result = {p: (session_data[p], key_event_data[p]) for p in PLATFORMS}
    result["All AI Sources (Total)"] = (sum(v[0] for v in result.values()), sum(v[1] for v in result.values()))
    LOG.info("Monthly %s report; destination=%s; is_new=%s; dry_run=%s", month, "new column B" if is_new else col_letter(dest), is_new, dry_run)
    for name, *_ in SECTIONS:
        LOG.info("%-24s sessions=%d sign_up keyEvents=%d", name, *result[name])
    if dry_run:
        LOG.info("DRY RUN: zero sheet changes")
        return

    if is_new:
        # Insert a new B column, shifting older months right without overwriting.
        sheets.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={
            "requests": [{"insertDimension": {"range": {"sheetId": tab_id, "dimension": "COLUMNS", "startIndex": 1, "endIndex": 2}, "inheritFromBefore": False}}]
        }).execute()
        dest = 2
    letter = col_letter(dest)
    header = month_header(month)
    body = []
    for name, hrow, srow, krow in SECTIONS:
        sessions, key_events = result[name]
        body.extend([
            {"range": f"'{SHEET_NAME}'!{letter}{hrow}", "values": [[header]]},
            {"range": f"'{SHEET_NAME}'!{letter}{srow}", "values": [[sessions]]},
            {"range": f"'{SHEET_NAME}'!{letter}{krow}", "values": [[key_events]]},
        ])
    sheets.spreadsheets().values().batchUpdate(spreadsheetId=spreadsheet_id, body={
        "valueInputOption": "RAW", "data": body
    }).execute()
    LOG.info("SUCCESS: wrote month %s to %s, 7 sections, 14 metrics", month, letter)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--month", help="YYYY-MM; default most recently finalized month")
    parser.add_argument("--dry-run", action="store_true", help="Preview without changing spreadsheet")
    parser.add_argument("--overwrite", action="store_true", help="Explicitly update an existing month column")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    from zoneinfo import ZoneInfo
    from datetime import datetime
    current_day = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    month = args.month or last_eligible_month(current_day, 3)
    run(month, dry_run=args.dry_run, overwrite=args.overwrite)


if __name__ == "__main__":
    main()
