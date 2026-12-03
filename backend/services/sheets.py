"""Write to the project's Google Sheet with a service account.

Setup (once; see README "Google Sheets"):
  1. In Google Cloud, create a service account and download its JSON key.
  2. Enable the Google Sheets API for that project.
  3. Share the sheet with the service account's email as Editor.
  4. In .env: GOOGLE_SHEET_ID=<id from the sheet's URL>,
     GOOGLE_SERVICE_ACCOUNT_FILE=<path to the JSON key>.

The key file is a password: keep it out of git (backend/.gitignore covers
*.json keys under backend/secrets/).
"""
from __future__ import annotations

from pathlib import Path

from config import settings

DAILY_TAB = "Daily Results"
SUGGESTIONS_TAB = "Suggestions"
SUGGESTION_COLUMNS = ["Date", "Applies to", "Suggestion", "Change", "Evidence", "Confidence", "Risk",
                      "Status", "Model"]
WIN_RATE_COL = 6  # column G holds one ARRAYFORMULA for the whole column; never write over it

_client = None


def _key_path() -> Path:
    p = Path(settings.google_service_account_file)
    return p if p.is_absolute() else Path(__file__).resolve().parent.parent / p


def configured() -> bool:
    return bool(settings.google_sheet_id and settings.google_service_account_file and _key_path().exists())


def _sheet():
    global _client
    import gspread  # only needed when Sheets is configured
    if _client is None:
        _client = gspread.service_account(filename=str(_key_path()))
    return _client.open_by_key(settings.google_sheet_id)


def service_account_email() -> str:
    import json
    return json.loads(_key_path().read_text(encoding="utf-8")).get("client_email", "")


def append_daily_results(rows: list[list]) -> int:
    """Add rows to the Daily Results tab, skipping (date, profile) pairs that
    are already there. Returns the number of rows written."""
    ws = _sheet().worksheet(DAILY_TAB)
    existing = ws.get("A2:B")
    have = {(r[0], r[1]) for r in existing if len(r) >= 2}
    new = [list(r) for r in rows if (str(r[0]), str(r[1])) not in have]
    if not new:
        return 0
    for r in new:
        r[WIN_RATE_COL] = None  # null = leave the cell alone, so the column formula fills it
    first = len(ws.col_values(1)) + 1
    ws.update(values=new, range_name=f"A{first}:J{first + len(new) - 1}", value_input_option="USER_ENTERED")
    return len(new)


def append_suggestions(day: str, model: str, suggestions: list) -> int:
    """Add the advisor's suggestions to the Suggestions tab with Status "New"
    (creating the tab if needed). Returns the number of rows written."""
    import gspread
    sh = _sheet()
    try:
        ws = sh.worksheet(SUGGESTIONS_TAB)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(SUGGESTIONS_TAB, rows=200, cols=len(SUGGESTION_COLUMNS))
        ws.update(values=[SUGGESTION_COLUMNS], range_name="A1:I1")
    if not suggestions:
        suggestions_rows = [[day, "all", "No changes suggested this week", "", "", "", "", "Info", model]]
    else:
        suggestions_rows = [[day, s.applies_to, s.title, s.change, s.evidence, s.confidence, s.risk, "New", model]
                            for s in suggestions]
    first = len(ws.col_values(1)) + 1
    if first + len(suggestions_rows) - 1 > ws.row_count:
        ws.add_rows(len(suggestions_rows) + 50)
    # RAW: the text is stored as written, never parsed into numbers, dates or formulas
    ws.update(values=suggestions_rows, range_name=f"A{first}:I{first + len(suggestions_rows) - 1}",
              value_input_option="RAW")
    return len(suggestions_rows)


def check() -> str:
    """One-line status for /health and the setup check."""
    if not settings.google_sheet_id or not settings.google_service_account_file:
        return "not configured"
    if not _key_path().exists():
        return f"key file not found: {_key_path()}"
    try:
        title = _sheet().title
        return f"ok: '{title}' as {service_account_email()}"
    except Exception as e:
        return f"error: {type(e).__name__} {e}"
