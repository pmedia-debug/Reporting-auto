# Tata AIG Bike Insurance — GSC-only automation

This is a separate automation package from `tata_aig/`. It writes to the existing
Tata AIG Google Sheet, using the tabs `Bike weekly` and `Bike monthly`.

## Files

- `metrics.py`: GSC-only reporting engine
- `weekly.py`: weekly entry point
- `monthly.py`: monthly entry point
- `config.yaml`: Bike-specific sheet and URL configuration
- `requirements.txt`: GSC/Sheets dependencies only

## Before enabling live runs

1. In `config.yaml`, replace `REPLACE_WITH_EXACT_GSC_PROPERTY` with the exact
   Search Console property string used for Tata AIG. Do not guess between a
   Domain property and URL-prefix property.
2. Confirm the metric labels in column `B`, rows `2:35`, exactly match the
   34 labels supplied for the Bike report.
3. Confirm date headers are in row `1`, starting at column `C`, in the format
   `YYYY-MM-DD to YYYY-MM-DD`.
4. Confirm the two tab names are exactly `Bike weekly` and `Bike monthly`.
5. After verifying the layout, set `approved_layout: true`.
6. Ensure GitHub repository secrets `GOOGLE_CREDENTIALS_JSON` and
   `TATA_AIG_SHEET_ID` are configured. The service account needs access to the
   Sheet and the GSC property.

## Metric treatment

- 30 metric positions are calculated from GSC.
- AMP Impressions, AMP Clicks, AMP CTR are blank.
- Blog Organic Sessions GA is blank.
- CTR is calculated as clicks / impressions (0 when impressions are zero).
- Rich snippet metrics sum the Review Snippet, Translated Results, and
  Product Snippets appearance filters, scoped to the Bike Insurance support URL.
  AMP and Page Experience are not included in that sum.
- Exact-query metrics are property-wide; support-page brand/non-brand/device
  metrics are scoped to the Bike Insurance support URL.
- Blog GSC metrics are scoped to the Bike Insurance blog URL path.

## Reporting periods

- Weekly periods: 1–7, 8–14, 15–21, 22–28, and 29–month-end.
- Monthly period: first through last calendar day.
- Time zone: Asia/Kolkata.
- A period is eligible after the configured 3-day delay.
- Existing columns are preserved; the script appends only to the next empty
  reporting column and refuses to overwrite populated destination cells.

## Local preview

From the repository root:

```bash
python -m pip install -r tata_aig_bike/requirements.txt
export GOOGLE_CREDENTIALS_JSON='...'
export TATA_AIG_SHEET_ID='...'
python tata_aig_bike/weekly.py --dry-run
python tata_aig_bike/monthly.py --dry-run
```

Use `--today YYYY-MM-DD` only for period-selection testing.
