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


def _num(v) -> float:
    return float(v) if v not in ("", None) else 0.0


def sync_daily_results(rows: list[list]) -> int:
    """Add rows the Daily Results tab doesn't have and correct rows whose
    numbers differ, keeping the tab in date order. Rows only in the sheet are
    kept. Returns the number of rows added or corrected."""
    ws = _sheet().worksheet(DAILY_TAB)
    keys = ws.get("A2:B")                                           # dates as shown
    raw = ws.get("A2:J", value_render_option="UNFORMATTED_VALUE")   # numbers unrounded
    table: dict[tuple[str, str], list] = {}
    for k, r in zip(keys, raw):
        if len(k) < 2:
            continue
        r = list(r) + [""] * (10 - len(r))
        table[(k[0], k[1])] = [k[0]] + r[1:]
    changed = 0
    for r in rows:
        key, old = (str(r[0]), str(r[1])), table.get((str(r[0]), str(r[1])))
        if old and all(abs(_num(old[i]) - _num(r[i])) < 0.005 for i in (3, 4, 5, 7, 8)):
            continue
        table[key] = list(r)
        changed += 1
    if not changed:
        return 0
    rank = {str(r[1]): i for i, r in reversed(list(enumerate(rows)))}  # profiles in the order first seen
    ordered = sorted(table, key=lambda k: (k[0], rank.get(k[1], 999), k[1]))
    out = []
    for k in ordered:
        r = list(table[k])
        r[WIN_RATE_COL] = None  # null = leave the cell alone, so the column formula fills it
        out.append(r)
    ws.update(values=out, range_name=f"A2:J{len(out) + 1}", value_input_option="USER_ENTERED")
    return changed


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
