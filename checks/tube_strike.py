import logging
import re
from datetime import date, datetime, timedelta
from html import escape
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from checks import CheckResult, fetch_with_retry
from checks import section_header as make_section_header
from checks.line_status import STRIKE_PAT, date_span, fetch_line_statuses

LONDON_TZ = ZoneInfo("Europe/London")

TUBE_LINES = [
    "bakerloo", "central", "circle", "district", "hammersmith-city", "jubilee",
    "metropolitan", "northern", "piccadilly", "victoria", "waterloo-city",
]

MONTH_MAP = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

_WEEKDAY_PAT = r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)"
_DATE_PAT = re.compile(
    rf"\b({_WEEKDAY_PAT})\s+(\d{{1,2}})\s+([A-Za-z]+)(?:\s+(\d{{4}}))?\s+UPCOMING\b",
    re.IGNORECASE,
)

# Calendar rows/badges that are not an active strike. Anything else (upcoming,
# live, active, or a badge type we haven't seen yet) is treated as a strike date.
_INACTIVE_ROW_CLASSES = {"ts-past", "ts-suspended"}
_INACTIVE_BADGE_CLASSES = {"ts-badge-past", "ts-badge-suspended", "ts-badge-normal"}


def _parse_date_text(text):
    """Parse 'Tuesday 19 May' or 'Tuesday 19 May 2026' into a date, or None."""
    text = re.sub(r"\b(UPCOMING|PASSED)\b", "", text, flags=re.IGNORECASE).strip()
    m = re.search(r"(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})", text)
    if m:
        month = MONTH_MAP.get(m.group(2).lower())
        if month:
            try:
                return date(int(m.group(3)), month, int(m.group(1)))
            except ValueError:
                pass

    m = re.search(r"(\d{1,2})\s+([A-Za-z]+)", text)
    if m:
        month = MONTH_MAP.get(m.group(2).lower())
        if month:
            # The weekday pins down the year, so an old date can't roll forward a year
            wd = re.search(_WEEKDAY_PAT, text, re.IGNORECASE)
            weekday = WEEKDAYS.index(wd.group(0).lower()) if wd else None
            today = datetime.now(LONDON_TZ).date()
            for year in (today.year, today.year + 1):
                try:
                    d = date(year, month, int(m.group(1)))
                except ValueError:
                    continue
                if weekday is not None and d.weekday() != weekday:
                    continue
                if d >= today - timedelta(days=30):
                    return d
    return None


def _parse_page(soup, url):
    full_text = soup.get_text(" ", strip=True)

    last_updated = None
    m = re.search(
        r"(?:Last\s+)?updated[:\s]+(\d{1,2}\s+[A-Za-z]+\s+\d{4}(?:,\s*\d{1,2}:\d{2}(?:\s*(?:GMT|BST))?)?)",
        full_text,
        re.IGNORECASE,
    )
    if m:
        last_updated = m.group(1)

    update_note = None
    talks_el = soup.find(class_="ts-talks-update")
    if talks_el:
        update_note = talks_el.get_text(" ", strip=True)
    else:
        for p in soup.find_all("p"):
            p_text = p.get_text(" ", strip=True)
            strong = p.find("strong")
            strong_text = strong.get_text(strip=True) if strong else ""
            if re.match(r"^Update\s*\(", strong_text, re.IGNORECASE) or re.match(
                r"^Update\s*\(", p_text, re.IGNORECASE
            ):
                update_note = p_text
                break

    strikes = []

    cal_rows = soup.find_all("div", class_="ts-cal-row")
    if cal_rows:
        for row in cal_rows:
            label_el = row.find(class_="ts-cal-label")
            blurb_el = row.find(class_="ts-cal-pattern")
            badge_el = row.find(class_="ts-badge")
            if not label_el:
                continue
            badge_classes = set(badge_el.get("class", [])) if badge_el else set()
            if _INACTIVE_ROW_CLASSES & set(row.get("class", [])) or _INACTIVE_BADGE_CLASSES & badge_classes:
                continue
            day_label = label_el.get_text(" ", strip=True)
            if badge_el:
                day_label = day_label.replace(badge_el.get_text(" ", strip=True), "").strip()
            d = _parse_date_text(day_label)
            if d:
                blurb = blurb_el.get_text(" ", strip=True) if blurb_el else ""
                strikes.append({"date": d, "day_label": day_label, "blurb": blurb})
    else:
        cards = soup.find_all("div", class_="strike-date-card")
        if cards:
            for card in cards:
                status_el = card.find(class_="status")
                date_el = card.find(class_="date-day")
                if not status_el or not date_el:
                    continue
                if "UPCOMING" not in status_el.get_text(strip=True).upper():
                    continue
                day_label = date_el.get_text(strip=True)
                d = _parse_date_text(day_label)
                if d:
                    strikes.append({"date": d, "day_label": day_label, "blurb": ""})
        else:
            seen = set()
            for m in _DATE_PAT.finditer(full_text):
                day_label = f"{m.group(1)} {m.group(2)} {m.group(3)}"
                if m.group(4):
                    day_label += f" {m.group(4)}"
                d = _parse_date_text(day_label)
                if d and d not in seen:
                    seen.add(d)
                    strikes.append({"date": d, "day_label": day_label, "blurb": ""})
            if not strikes:
                # No known calendar markup and no dates in the text: the layout has
                # changed, so fail loudly rather than report "no strikes".
                raise ValueError("strike calendar not found on page — layout may have changed")

    strikes.sort(key=lambda s: s["date"])

    line_impact = None
    impact_box = soup.find("div", class_="ts-impact-box")
    if impact_box:
        impact_lines = []
        for row in impact_box.find_all(class_="ts-impact-row"):
            name_el = row.find(class_="ts-impact-line-name")
            status_el = row.find(class_="ts-impact-status")
            if name_el and status_el:
                impact_lines.append({
                    "line": name_el.get_text(" ", strip=True),
                    "status": status_el.get_text(" ", strip=True),
                })
        if impact_lines:
            heading_el = impact_box.find(["h2", "h3"])
            footnote_el = impact_box.find(class_="ts-impact-footnote")
            line_impact = {
                "heading": heading_el.get_text(" ", strip=True) if heading_el else "Likely Tube impact",
                "lines": impact_lines,
                "footnote": footnote_el.get_text(" ", strip=True) if footnote_el else None,
            }

    expected_to_run = None
    run_el = soup.find(class_="ts-expected-run-body")
    if run_el:
        expected_to_run = (run_el.find("p") or run_el).get_text(" ", strip=True)

    return {
        "upcoming_strikes": strikes,
        "last_updated": last_updated,
        "update_note": update_note,
        "line_impact": line_impact,
        "expected_to_run": expected_to_run,
        "source_url": url,
    }


def _fetch_tfl_strikes(start, end):
    """Strike notices TfL lists for tube lines between two dates, grouped across lines.

    Returns None if the TfL API request fails, so "none listed" can be told apart from "unknown".
    """
    try:
        statuses = fetch_line_statuses(TUBE_LINES, start, end)
    except Exception as e:
        logging.warning(f"Tube strike check: TfL API cross-check failed — {e}")
        return None
    grouped = {}
    for s in statuses:
        if STRIKE_PAT.search(s["reason"]) and s["periods"]:
            g = grouped.setdefault(s["reason"], {"reason": s["reason"], "periods": s["periods"], "lines": []})
            g["lines"].append(s["line"])
    strikes = sorted(grouped.values(), key=lambda g: min(p[0] for p in g["periods"]))
    for g in strikes:
        g["dates"] = date_span(g["periods"])
        g["lines_text"] = "all tube lines" if len(g["lines"]) == len(TUBE_LINES) else ", ".join(g["lines"])
    return strikes


def _subtitle(data):
    n = len(data["upcoming_strikes"])
    if n:
        return f"{n} date{'s' if n != 1 else ''} upcoming"
    k = len(data.get("tfl_strikes") or [])
    return f"{k} strike{'s' if k != 1 else ''} listed by TfL"


def _tfl_note(data):
    """(text, colour) comparing TfL's notices with the scraped dates, or None."""
    tfl = data.get("tfl_strikes")
    if data.get("scrape_failed"):
        return "⚠ tubenotifications.co.uk couldn't be read — showing TfL's notice only.", "#64748b"
    if tfl is None:
        return None
    if data["in_window"]:
        if tfl:
            return "✓ Confirmed by TfL: " + "; ".join(f"{g['dates']} ({g['lines_text']})" for g in tfl), "#16a34a"
        return "Not listed by TfL yet — check tfl.gov.uk.", "#94a3b8"
    if tfl:
        return "Listed by TfL but not yet on tubenotifications.co.uk.", "#64748b"
    return None


def _sources(data):
    sources = []
    if not data.get("scrape_failed"):
        sources.append(f"{data['source_url']} (last updated: {data['last_updated'] or 'unknown'})")
    if data.get("tfl_strikes") is not None:
        sources.append("TfL Unified API")
    return " + ".join(sources)


def _failure_result():
    plain = "⚠ Tube strike data could not be retrieved — check tfl.gov.uk manually."
    rows_html = make_section_header("🚇 Tube Strikes", "#dc2626") + """
    <tr>
      <td style="background:white;padding:12px 24px;font-size:13px;color:#64748b">
        ⚠ Tube strike data could not be retrieved — check tfl.gov.uk manually.
      </td>
    </tr>"""
    return CheckResult(
        triggered=True,
        subject_tag="🚇 Tube Strikes",
        rows_html=rows_html,
        plain=plain,
    )


def build_section_rows(data):
    strikes = data["upcoming_strikes"]
    update_note = data["update_note"]
    line_impact = data.get("line_impact")
    expected_to_run = data.get("expected_to_run")
    tfl = data.get("tfl_strikes")

    # Strikes only TfL knows about are listed first, in the same style as scraped dates
    date_rows = ""
    if tfl and not data["in_window"]:
        for g in tfl:
            date_rows += f"""
            <tr>
              <td style="padding:10px 24px;border-bottom:1px solid #f1f5f9">
                <span style="font-size:13px;font-weight:600;color:#1e293b">{escape(g['dates'])}</span>
                <span style="font-size:12px;color:#94a3b8;margin-left:6px">TfL &middot; {escape(g['lines_text'])}</span>
                <div style="font-size:12px;color:#64748b;margin-top:2px">{escape(g['reason'])}</div>
              </td>
            </tr>"""
    for s in strikes:
        blurb_html = ""
        if s.get("blurb"):
            blurb_html = f'<div style="font-size:12px;color:#64748b;margin-top:2px">{escape(s["blurb"])}</div>'
        date_rows += f"""
            <tr>
              <td style="padding:10px 24px;border-bottom:1px solid #f1f5f9">
                <span style="font-size:13px;font-weight:600;color:#1e293b">{escape(s['day_label'])}</span>
                {blurb_html}
              </td>
            </tr>"""

    tfl_note = _tfl_note(data)
    if tfl_note:
        date_rows += f"""
            <tr>
              <td style="padding:8px 24px 4px;font-size:12px;color:{tfl_note[1]}">{escape(tfl_note[0])}</td>
            </tr>"""

    lines_html = ""
    if line_impact or expected_to_run:
        impact_rows = ""
        if line_impact:
            impact_rows = f"""
              <tr>
                <td style="padding:10px 24px 4px;font-size:12px;font-weight:600;color:#1e293b">
                  {escape(line_impact['heading'])}
                </td>
              </tr>"""
            for li in line_impact["lines"]:
                impact_rows += f"""
              <tr>
                <td style="padding:3px 24px;font-size:12px;color:#475569">
                  <strong style="color:#dc2626">{escape(li['line'])}:</strong> {escape(li['status'])}
                </td>
              </tr>"""
            if line_impact.get("footnote"):
                impact_rows += f"""
              <tr>
                <td style="padding:4px 24px 2px;font-size:11px;color:#94a3b8">
                  {escape(line_impact['footnote'])}
                </td>
              </tr>"""
        run_row = ""
        if expected_to_run:
            run_row = f"""
              <tr>
                <td style="padding:8px 24px 4px;font-size:12px;color:#475569">
                  <strong style="color:#16a34a">Expected to run:</strong> {escape(expected_to_run)}
                </td>
              </tr>"""
        lines_html = f"""
        <tr><td style="background:#f1f5f9;height:6px"></td></tr>
        <tr>
          <td style="background:white">
            <table width="100%" cellpadding="0" cellspacing="0">
              {impact_rows}
              {run_row}
              <tr><td style="height:10px"></td></tr>
            </table>
          </td>
        </tr>"""

    note_html = ""
    if update_note:
        note_html = f"""
        <tr><td style="background:#f1f5f9;height:6px"></td></tr>
        <tr>
          <td style="background:white">
            <table width="100%" cellpadding="0" cellspacing="0">
              <tr>
                <td style="padding:10px 24px 14px;font-size:12px;color:#64748b">
                  ⚠&nbsp; {escape(update_note)}
                </td>
              </tr>
            </table>
          </td>
        </tr>"""

    section_header = make_section_header("🚇 Tube Strikes", "#dc2626", _subtitle(data))

    source_html = f"""
    <tr>
      <td style="background:white">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="padding:6px 24px 12px;font-size:11px;color:#94a3b8">
              Source: {escape(_sources(data))}
              &nbsp;&middot;&nbsp; Always check tfl.gov.uk before travelling.
            </td>
          </tr>
        </table>
      </td>
    </tr>"""

    return f"""
    {section_header}
    <tr>
      <td style="background:white">
        <table width="100%" cellpadding="0" cellspacing="0">
          {date_rows}
          <tr><td style="height:4px"></td></tr>
        </table>
      </td>
    </tr>
    {lines_html}
    {note_html}
    {source_html}"""


def build_plain_section(data):
    strikes = data["upcoming_strikes"]
    update_note = data["update_note"]
    line_impact = data.get("line_impact")
    expected_to_run = data.get("expected_to_run")
    tfl = data.get("tfl_strikes")

    lines = [f"🚇 TUBE STRIKES ({_subtitle(data)})", ""]
    if tfl and not data["in_window"]:
        for g in tfl:
            lines.append(f"  {g['dates']} (TfL · {g['lines_text']})")
            lines.append(f"    {g['reason']}")
    for s in strikes:
        lines.append(f"  {s['day_label']}")
        if s.get("blurb"):
            lines.append(f"    {s['blurb']}")
    tfl_note = _tfl_note(data)
    if tfl_note:
        lines.append(f"  {tfl_note[0]}")
    if line_impact:
        lines.append("")
        lines.append(f"  {line_impact['heading']}")
        for li in line_impact["lines"]:
            lines.append(f"    {li['line']}: {li['status']}")
        if line_impact.get("footnote"):
            lines.append(f"    ({line_impact['footnote']})")
    if expected_to_run:
        lines.append("")
        lines.append(f"  Expected to run: {expected_to_run}")
    if update_note:
        lines.append("")
        lines.append(f"  ⚠ {update_note}")
    lines.append("")
    lines.append(f"  Source: {_sources(data)}")
    lines.append("  Always check tfl.gov.uk before travelling.")
    return "\n".join(lines)


def run(config) -> CheckResult:
    ts_config = config.get("tube_strike", {})
    if not ts_config.get("enabled", True):
        logging.info("Tube strike check: disabled in config — skipping")
        return CheckResult(triggered=False, subject_tag="🚇 Tube Strikes", rows_html="", plain="")

    url = ts_config.get("url", "https://tubenotifications.co.uk/tube-strikes")
    lookahead_days = ts_config.get("lookahead_days", 7)

    today = datetime.now(LONDON_TZ).date()
    window_end = today + timedelta(days=lookahead_days)

    logging.info(f"Tube strike check: scraping {url}")
    try:
        resp = fetch_with_retry(url)
        data = _parse_page(BeautifulSoup(resp.text, "lxml"), url)
    except Exception as e:
        logging.warning(f"Tube strike check: scraping failed — {e}")
        data = None

    # TfL's own strike notices: a second source, so one broken scraper can't hide a strike
    tfl_strikes = _fetch_tfl_strikes(today, window_end)

    if data is None:
        if not tfl_strikes:
            return _failure_result()
        data = {
            "upcoming_strikes": [], "last_updated": None, "update_note": None, "line_impact": None,
            "expected_to_run": None, "source_url": url, "scrape_failed": True,
        }
        in_window = []
    else:
        all_upcoming = [s for s in data["upcoming_strikes"] if s["date"] >= today]
        in_window = [s for s in all_upcoming if s["date"] <= window_end]
        data["upcoming_strikes"] = all_upcoming
    data["in_window"] = bool(in_window)
    data["tfl_strikes"] = tfl_strikes

    if not in_window and not tfl_strikes:
        logging.info("Tube strike check: no upcoming strikes in window — section omitted")
        return CheckResult(triggered=False, subject_tag="🚇 Tube Strikes", rows_html="", plain="")

    if tfl_strikes and not in_window and not data.get("scrape_failed"):
        logging.warning("Tube strike check: TfL lists a strike in the window that tubenotifications.co.uk doesn't")
    n = len(data["upcoming_strikes"])
    logging.info(
        f"Tube strike check: found {n} upcoming strike date{'s' if n != 1 else ''} ({len(in_window)} within lookahead window); "
        f"TfL lists {'?' if tfl_strikes is None else len(tfl_strikes)} in window"
    )

    return CheckResult(
        triggered=True,
        subject_tag="🚇 Tube Strikes",
        rows_html=build_section_rows(data),
        plain=build_plain_section(data),
    )
