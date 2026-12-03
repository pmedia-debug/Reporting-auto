#!/usr/bin/env python3
"""SolusVM AI source monthly report. Shares existing SolusVM spreadsheet and GA4 service account.

Sessions: GA4 sessions, sessionSourceMedium (all channels).
Free Trials: GA4 keyEvents filtered to sign_up (configurable).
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
    DateRange, Dimension, Filter, FilterExpression, Metric, RunReportRequest
)
from google.oauth2 import service_account
from googleapiclient.discovery import build

LOG = logging.getLogger("solusvm_ai_llm")
PROPERTY_ID = os.getenv("SOLUSVM_GA4_PROPERTY_ID", "352118200")
TAB = os.getenv("SOLUSVM_AI_TAB", "AI/LLM Traffic")
KEY_EVENT = os.getenv("SOLUSVM_AI_KEY_EVENT", "sign_up")
SHEET_ID_ENV = "SOLUSVM_SHEET_ID"
START_COL = 2  # B, because column A stores the labels
SECTIONS = (
    ("All", 2, 3, None),
    ("Chatgpt", 6, 7, "chatgpt.com"),
    ("Perplexity.ai", 10, 11, "perplexity.ai"),
    ("gemini.google.com", 14, 15, "gemini.google.com"),
    ("grok.com", 18, 19, "grok.com"),
    ("copilot", 22, 23, "copilot.com"),
    ("claude.ai", 26, 27, "claude.ai"),
)
DOMAINS = {s[3] for s in SECTIONS if s[3]}


def creds_from_environment():
    raw = os.getenv("GOOGLE_CREDENTIALS_JSON", "").strip()
    if not raw:
        raise RuntimeError("Missing GOOGLE_CREDENTIALS_JSON GitHub Actions secret")
    info = json.loads(raw)
    return service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/spreadsheets",
                      "https://www.googleapis.com/auth/analytics.readonly"]
    )


def month_dates(month: str):
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        raise ValueError("Month must be YYYY-MM, for example 2026-11")
    year, mo = map(int, month.split("-"))
    last = calendar.monthrange(year, mo)[1]
    return date(year, mo, 1), date(year, mo, last)


def latest_eligible_month(today: date, delay: int = 3):
    first_this_month = today.replace(day=1)
    last_previous = first_this_month - timedelta(days=1)
    if today >= last_previous + timedelta(days=delay):
        return last_previous.strftime("%Y-%m")
    last_two_back = last_previous.replace(day=1) - timedelta(days=1)
    return last_two_back.strftime("%Y-%m")


def source_domain(source_medium: str):
    # Matches GA4 Session source / medium: 'chatgpt.com / referral'.
    source = source_medium.split(" / ", 1)[0].strip().lower()
    return source[4:] if source.startswith("www.") else source


def read_ga4(client, start: date, end: date, metric: str, event: str | None = None):
    kwargs = {
        "property": f"properties/{PROPERTY_ID}",
        "date_ranges": [DateRange(start_date=start.isoformat(), end_date=end.isoformat())],
        "dimensions": [Dimension(name="sessionSourceMedium")],
        "metrics": [Metric(name=metric)],
        "limit": 100000,
    }
    if event:
        kwargs["dimension_filter"] = FilterExpression(filter=Filter(
            field_name="eventName",
            string_filter=Filter.StringFilter(
                match_type=Filter.StringFilter.MatchType.EXACT, value=event
            ),
        ))
    response = client.run_report(RunReportRequest(**kwargs))
    totals = {domain: 0 for domain in DOMAINS}
    for row in response.rows:
        domain = source_domain(row.dimension_values[0].value)
        if domain in totals:
            totals[domain] += int(float(row.metric_values[0].value))
    return totals


def sheets_quote(name):
    return "'" + name.replace("'", "''") + "'"


def col_letters(n: int):
    out = ""
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def identify_target_tab(sheets, spreadsheet_id):
    meta = sheets.spreadsheets().get(
        spreadsheetId=spreadsheet_id, fields="sheets(properties(title))"
    ).execute()
    names = [s["properties"]["title"] for s in meta.get("sheets", [])]
    if TAB not in names:
        raise RuntimeError(f"Target tab {TAB!r} not found; available tabs: {names}. "
                           "Set SOLUSVM_AI_TAB to the exact existing tab title.")
    return TAB


def validate_layout(sheets, spreadsheet_id, tab):
    result = sheets.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"{sheets_quote(tab)}!A1:A27"
    ).execute().get("values", [])
    def val(row):
        return str(result[row - 1][0]).strip().lower() if len(result) >= row and result[row-1] else ""
    for title, sr, fr, domain in SECTIONS:
        header_row = sr - 1
        actual_title = val(header_row)
        # Section labels may be abbreviated; check specific platform labels loosely.
        options = {"All": ("all",), "Chatgpt": ("chatgpt",),
                   "Perplexity.ai": ("perplexity",), "gemini.google.com": ("gemini",),
                   "grok.com": ("grok",), "copilot": ("copilot",),
                   "claude.ai": ("claude",)}
        if not any(s in actual_title for s in options[title]):
            raise RuntimeError(f"Unexpected section at {tab}!A{header_row}: {actual_title!r}; "
                               f"expected {title!r}")
        if val(sr) != "sessions" or val(fr) not in ("free trials", "free trial"):
            raise RuntimeError(f"Unexpected metric labels at {tab}!A{sr}/A{fr}: "
                               f"{val(sr)!r}, {val(fr)!r}")


def parse_month_header(value):
    """Normalize existing formats: Oct'26, June'26, Apr-25, 2026-11, Nov 2026."""
    raw = str(value).strip()
    if not raw:
        return None
    if re.fullmatch(r"\d{4}-\d{2}", raw):
        return raw
    m = re.fullmatch(r"([A-Za-z]+)[\s\'\-]+(\d{2}|\d{4})", raw)
    if not m:
        return None
    names = {"jan":1,"feb":2,"mar":3,"apr":4,"may":5,"jun":6,"jul":7,
             "aug":8,"sep":9,"oct":10,"nov":11,"dec":12}
    mon = names.get(m.group(1)[:3].lower())
    if not mon:
        return None
    yr = int(m.group(2))
    if yr < 100:
        yr += 2000
    return f"{yr:04d}-{mon:02d}"


def header_label(month):
    year, mo = map(int, month.split("-"))
    return f"{calendar.month_abbr[mo]}'{str(year)[-2:]}"


def choose_column(sheets, sid, tab, month: str, overwrite: bool):
    headers = sheets.spreadsheets().values().get(
        spreadsheetId=sid, range=f"{sheets_quote(tab)}!B1:ZZ1"
    ).execute().get("values", [])
    values = headers[0] if headers else []
    for idx, text in enumerate(values):
        if parse_month_header(text) == month:
            if not overwrite:
                LOG.info("Month %s already exists at %s1: SKIP (no overwrite)",
                         month, col_letters(START_COL + idx))
                return None
            return START_COL + idx
    # Append to next empty month column, preserving any historical columns.
    col = START_COL + len(values)
    if col > 702:
        raise RuntimeError("Too many populated month columns; cannot safely append")
    return col


def run(month: str | None, dry_run: bool, overwrite: bool):
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    delay = int(os.getenv("SOLUSVM_AI_DELAY_DAYS", "3"))
    eligible = latest_eligible_month(today, delay)
    month = month or eligible
    start, end = month_dates(month)
    if end + timedelta(days=delay) > today:
        raise ValueError(f"{month} not eligible until {end + timedelta(days=delay)}")
    sheet_id = os.getenv(SHEET_ID_ENV, "").strip()
    if not sheet_id:
        raise RuntimeError(f"Missing {SHEET_ID_ENV} (reuse the existing SolusVM Sheet secret)")
    creds = creds_from_environment()
    sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)
    tab = identify_target_tab(sheets, sheet_id)
    validate_layout(sheets, sheet_id, tab)
    col = choose_column(sheets, sheet_id, tab, month, overwrite)
    if col is None:
        return
    col_name = col_letters(col)
    # Never overwrite populated values unless --overwrite was explicitly set.
    existing = sheets.spreadsheets().values().get(
        spreadsheetId=sheet_id, range=f"{sheets_quote(tab)}!{col_name}1:{col_name}27"
    ).execute().get("values", [])
    if not overwrite and any(any(str(v).strip() for v in row) for row in existing):
        raise RuntimeError(f"Destination {tab}!{col_name}1:{col_name}27 isn't empty. "
                           "Refusing to overwrite existing report values.")
    ga = BetaAnalyticsDataClient(credentials=creds)
    sessions = read_ga4(ga, start, end, "sessions")
    trials = read_ga4(ga, start, end, "keyEvents", event=KEY_EVENT)
    lines = [[""] for _ in range(27)]
    lines[0] = [header_label(month)]
    for _, sessions_row, trials_row, domain in SECTIONS:
        sess = sum(sessions.values()) if domain is None else sessions[domain]
        trial = sum(trials.values()) if domain is None else trials[domain]
        lines[sessions_row - 1] = [sess]
        lines[trials_row - 1] = [trial]
        LOG.info("%s: sessions=%d, keyEvents(%s)=%d", domain or "All AI Sources", sess, KEY_EVENT, trial)
    LOG.info("Destination %s!%s1:%s27, month=%s, dry_run=%s", tab, col_name, col_name, month, dry_run)
    if dry_run:
        LOG.info("Dry run: no Google Sheet changes")
        return
    ranges = [{"range": f"{sheets_quote(tab)}!{col_name}{sr - 1}", "values": [[header_label(month)]]} for _, sr, _, _ in SECTIONS]
    for _, sr, fr, domain in SECTIONS:
        ranges.append({"range": f"{sheets_quote(tab)}!{col_name}{sr}", "values": [lines[sr - 1]]})
        ranges.append({"range": f"{sheets_quote(tab)}!{col_name}{fr}", "values": [lines[fr - 1]]})
    sheets.spreadsheets().values().batchUpdate(
        spreadsheetId=sheet_id, body={"valueInputOption": "RAW", "data": ranges}
    ).execute()
    LOG.info("Wrote %s: %s", month, tab)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--month", help="YYYY-MM; default latest eligible completed month")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--overwrite", action="store_true", help="Explicitly update an existing month")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.month, args.dry_run, args.overwrite)


if __name__ == "__main__":
    main()
