#!/usr/bin/env python3
"""Comet Backup AI/LLM monthly Sessions and Purchase *key events*.

Uses existing COMETBACKUP_SHEET_ID, GA4 property 376842358 and the AI/LLM tab.
Unlike Comet SEO reports, this has no Organic Search restriction.
Never overwrites an existing reporting month unless --overwrite is explicit.
"""
from __future__ import annotations

import argparse
import calendar
import json
import logging
import os
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from google.analytics.data_v1beta import BetaAnalyticsDataClient
from google.analytics.data_v1beta.types import (
    DateRange, Dimension, Filter, FilterExpression, Metric, RunReportRequest,
)
from google.oauth2 import service_account
from googleapiclient.discovery import build

LOG = logging.getLogger("cometbackup_ai_llm")
SCOPES = ("https://www.googleapis.com/auth/analytics.readonly",
          "https://www.googleapis.com/auth/spreadsheets")
GA4_PROPERTY = os.environ.get("COMETBACKUP_GA4_PROPERTY_ID", "376842358")
TAB = os.environ.get("COMETBACKUP_AI_TAB", "AI/LLM Traffic")
KEY_EVENT = os.environ.get("COMETBACKUP_AI_KEY_EVENT", "purchase")
SHEET_ID_ENV = "COMETBACKUP_SHEET_ID"
START_COLUMN = 2  # Column A stores row labels; B is earliest month.
# (expected section title, sessions row, purchases row, GA4 session source)
SECTIONS = (
    ("All", 2, 3, None),
    ("ChatGPT", 6, 7, "chatgpt.com"),
    ("Perplexity", 10, 11, "perplexity.ai"),
    ("Gemini", 14, 15, "gemini.google.com"),
    ("Grok", 18, 19, "grok.com"),
    ("Copilot", 22, 23, "copilot.com"),
    ("Claude", 26, 27, "claude.ai"),
)
DOMAINS = tuple(s[3] for s in SECTIONS if s[3])


def credentials():
    raw = os.environ.get("GOOGLE_CREDENTIALS_JSON", "").strip()
    if not raw:
        raise RuntimeError("GOOGLE_CREDENTIALS_JSON secret is missing")
    return service_account.Credentials.from_service_account_info(
        json.loads(raw), scopes=list(SCOPES))


def quote_tab(name):
    return "'" + name.replace("'", "''") + "'"


def col_name(number):
    output = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        output = chr(65 + remainder) + output
    return output


def month_dates(month):
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        raise ValueError("Month must be YYYY-MM, such as 2026-11")
    year, mon = map(int, month.split("-"))
    return date(year, mon, 1), date(year, mon, calendar.monthrange(year, mon)[1])


def latest_eligible_month(today, delay=3):
    last = today.replace(day=1) - timedelta(days=1)
    if today >= last + timedelta(days=delay):
        return last.strftime("%Y-%m")
    return (last.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")


def source_domain(source_medium):
    # GA4 Session source / medium values look like 'chatgpt.com / referral'.
    source = str(source_medium).split(" / ", 1)[0].strip().lower()
    return source.removeprefix("www.")


def read_ga4(client, start, end, metric, event=None):
    req = {
        "property": f"properties/{GA4_PROPERTY}",
        "date_ranges": [DateRange(start_date=start.isoformat(), end_date=end.isoformat())],
        "dimensions": [Dimension(name="sessionSourceMedium")],
        "metrics": [Metric(name=metric)],
        "limit": 100000,
    }
    if event:
        req["dimension_filter"] = FilterExpression(filter=Filter(
            field_name="eventName",
            string_filter=Filter.StringFilter(
                match_type=Filter.StringFilter.MatchType.EXACT,
                value=event,
            ),
        ))
    response = client.run_report(RunReportRequest(**req))
    if response.row_count > len(response.rows):
        raise RuntimeError(f"GA4 {metric} returned truncated rows. Refusing partial totals.")
    totals = {domain: 0 for domain in DOMAINS}
    for row in response.rows:
        domain = source_domain(row.dimension_values[0].value)
        if domain in totals:
            totals[domain] += int(float(row.metric_values[0].value))
    return totals


def parse_month_header(value):
    raw = str(value).strip()
    if not raw:
        return None
    if re.fullmatch(r"\d{4}-\d{2}", raw):
        return raw
    # Existing Comet report has month headings such as Apr-25, June'26, Oct'26.
    match = re.fullmatch(r"([A-Za-z]+)[\s'\-]+(\d{2}|\d{4})", raw)
    if not match:
        return None
    month_names = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
                   "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
    mon = month_names.get(match.group(1)[:3].lower())
    if mon is None:
        return None
    year = int(match.group(2))
    if year < 100:
        year += 2000
    return f"{year:04d}-{mon:02d}"


def month_label(month):
    year, mon = map(int, month.split("-"))
    return f"{calendar.month_abbr[mon]}'{str(year)[-2:]}"


def select_tab(sheets, spreadsheet_id):
    result = sheets.spreadsheets().get(
        spreadsheetId=spreadsheet_id, fields="sheets(properties(title))"
    ).execute()
    names = [s["properties"]["title"] for s in result.get("sheets", [])]
    if TAB not in names:
        raise RuntimeError(
            f"AI tab {TAB!r} not found. Available tabs: {names}. "
            "Set COMETBACKUP_AI_TAB to the exact tab title in the existing spreadsheet."
        )
    return TAB


def read_labels(sheets, sid, tab):
    result = sheets.spreadsheets().values().get(
        spreadsheetId=sid, range=f"{quote_tab(tab)}!A1:A27"
    ).execute().get("values", [])
    def label(row):
        return str(result[row - 1][0]).strip().lower() if len(result) >= row and result[row - 1] else ""
    for title, session_row, purchase_row, _ in SECTIONS:
        actual = label(session_row - 1)
        if title.lower() not in actual and not (
            title == "All" and "all" in actual
        ) and not (title == "ChatGPT" and "chatgpt" in actual) and not (
            title == "Perplexity" and "perplexity" in actual
        ):
            raise RuntimeError(f"{tab}!A{session_row - 1} must name {title}, found {actual!r}")
        if label(session_row) != "sessions":
            raise RuntimeError(f"{tab}!A{session_row}: expected Sessions, found {label(session_row)!r}")
        if label(purchase_row) not in ("purchase", "purchases"):
            raise RuntimeError(
                f"{tab}!A{purchase_row}: expected 'Purchase' or 'Purchases', "
                f"found {label(purchase_row)!r}. Rename the six source rows and total row "
                "from Free Trials to Purchases before enabling this report."
            )


def next_column(sheets, sid, tab, month, overwrite):
    response = sheets.spreadsheets().values().get(
        spreadsheetId=sid, range=f"{quote_tab(tab)}!B1:ZZ1"
    ).execute().get("values", [])
    headers = response[0] if response else []
    parsed = [parse_month_header(value) for value in headers]
    existing = [START_COLUMN + i for i, val in enumerate(parsed) if val == month]
    if len(existing) > 1:
        raise RuntimeError(f"Duplicate {month} headers exist in {tab}; fix manually before writing")
    if existing:
        if not overwrite:
            LOG.info("SKIP: %s already exists in %s!%s1", month, tab, col_name(existing[0]))
            return None
        return existing[0]
    if any(str(header).strip() and parsed[i] is None for i, header in enumerate(headers)):
        raise RuntimeError(f"Unexpected month headings found in {tab}!B1:ZZ1; refusing to append")
    next_col = START_COLUMN + len(headers)
    if next_col > 702:
        raise RuntimeError("No safe column available")
    return next_col


def report(month=None, dry_run=False, overwrite=False, today=None):
    today = today or datetime.now(ZoneInfo("Asia/Kolkata")).date()
    delay = int(os.environ.get("COMETBACKUP_AI_DELAY_DAYS", "3"))
    eligible = latest_eligible_month(today, delay)
    month = month or eligible
    start, end = month_dates(month)
    if end + timedelta(days=delay) > today:
        raise RuntimeError(f"Month {month} isn't eligible until {end + timedelta(days=delay)}")
    sid = os.environ.get(SHEET_ID_ENV, "").strip()
    if not sid:
        raise RuntimeError(f"Missing {SHEET_ID_ENV}; reuse Comet Backup's existing spreadsheet secret")
    if not KEY_EVENT or KEY_EVENT != "purchase":
        raise ValueError("COMETBACKUP_AI_KEY_EVENT must be the verified GA4 purchase event name")
    creds = credentials()
    sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)
    tab = select_tab(sheets, sid)
    read_labels(sheets, sid, tab)
    target_col = next_column(sheets, sid, tab, month, overwrite)
    if target_col is None:
        return
    col = col_name(target_col)
    existing = sheets.spreadsheets().values().get(
        spreadsheetId=sid, range=f"{quote_tab(tab)}!{col}1:{col}27",
        valueRenderOption="FORMULA",
    ).execute().get("values", [])
    if not overwrite and any(any(str(x).strip() for x in row) for row in existing):
        raise RuntimeError(f"Refusing to overwrite data in {tab}!{col}1:{col}27")
    client = BetaAnalyticsDataClient(credentials=creds)
    sessions = read_ga4(client, start, end, "sessions")
    purchases = read_ga4(client, start, end, "keyEvents", event=KEY_EVENT)
    rows = []
    for title, session_row, purchase_row, domain in SECTIONS:
        s = sum(sessions.values()) if domain is None else sessions[domain]
        p = sum(purchases.values()) if domain is None else purchases[domain]
        LOG.info("%s: Sessions=%s, Purchase keyEvents=%s", title, s, p)
        rows.extend([
            {"range": f"{quote_tab(tab)}!{col}{session_row - 1}", "values": [[month_label(month)]]},
            {"range": f"{quote_tab(tab)}!{col}{session_row}", "values": [[s]]},
            {"range": f"{quote_tab(tab)}!{col}{purchase_row}", "values": [[p]]},
        ])
    LOG.info("AI/LLM target %s!%s (%s); dry_run=%s overwrite=%s", tab, col, month, dry_run, overwrite)
    if dry_run:
        LOG.info("Dry run completed; no sheet values modified")
        return
    # Recheck destination immediately before writes; do not silently reuse columns.
    again = next_column(sheets, sid, tab, month, overwrite)
    if again != target_col:
        raise RuntimeError("Target column changed during GA4 fetch; aborting safely")
    if not overwrite:
        fresh = sheets.spreadsheets().values().get(
            spreadsheetId=sid, range=f"{quote_tab(tab)}!{col}1:{col}27",
            valueRenderOption="FORMULA"
        ).execute().get("values", [])
        if any(any(str(v).strip() for v in row) for row in fresh):
            raise RuntimeError("Target changed during GA4 fetch; aborting safely")
    result = sheets.spreadsheets().values().batchUpdate(
        spreadsheetId=sid, body={"valueInputOption": "RAW", "data": rows}
    ).execute()
    if result.get("totalUpdatedCells") != len(rows):
        raise RuntimeError(f"Expected {len(rows)} updated cells, got {result.get('totalUpdatedCells')}")
    LOG.info("SUCCESS: wrote %s into %s!%s", month, tab, col)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--month", help="YYYY-MM, default latest eligible completed month")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--overwrite", action="store_true", help="Explicitly overwrite an existing month")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    report(args.month, args.dry_run, args.overwrite)


if __name__ == "__main__":
    main()
