import logging
import os
import re
from datetime import datetime, timedelta
from html import escape
from zoneinfo import ZoneInfo

from checks import CheckResult, fetch_with_retry
from checks import section_header as make_section_header

LONDON_TZ = ZoneInfo("Europe/London")

TFL_API = "https://api.tfl.gov.uk"
GOOD_SERVICE = 10
STRIKE_PAT = re.compile(r"strike|industrial action", re.IGNORECASE)
SUBJECT_TAG = "🚦 Line Status"
ACCENT = "#d97706"


def _parse_tfl_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(LONDON_TZ)


def fetch_line_statuses(line_ids, start, end):
    """Disruptions on TfL lines between two dates (inclusive), from the TfL Unified API.

    Returns one dict per distinct disruption: line, severity, reason, is_now, and
    validity periods as (start, end) datetimes in London time.
    """
    params = {}
    if os.environ.get("TFL_APP_KEY"):
        params["app_key"] = os.environ["TFL_APP_KEY"]
    # TfL treats the end date as 00:00 on that day, so ask for one more day to include all of `end`
    url = f"{TFL_API}/Line/{','.join(line_ids)}/Status/{start:%Y-%m-%d}/to/{end + timedelta(days=1):%Y-%m-%d}"
    now = datetime.now(LONDON_TZ)

    statuses = {}
    for line in fetch_with_retry(url, params=params, timeout=20).json():
        for s in line.get("lineStatuses", []):
            if s.get("statusSeverity") == GOOD_SERVICE:
                continue
            severity = s.get("statusSeverityDescription", "Disruption")
            reason = (s.get("reason") or "").strip()
            entry = statuses.setdefault(
                (line["name"], severity, reason),
                {"line": line["name"], "severity": severity, "reason": reason, "is_now": False, "periods": []},
            )
            for v in s.get("validityPeriods", []):
                if not (v.get("fromDate") and v.get("toDate")):
                    continue
                period = (_parse_tfl_time(v["fromDate"]), _parse_tfl_time(v["toDate"]))
                entry["periods"].append(period)
                if v.get("isNow") or period[0] <= now <= period[1]:
                    entry["is_now"] = True
    return list(statuses.values())


def _service_date(end):
    # The network runs past midnight, so an end time in the early hours belongs to the previous day
    return (end - timedelta(days=1)).date() if end.hour < 5 else end.date()


def date_span(periods):
    """'Sat 5 Dec' or 'Sat 5 Dec – Sun 6 Dec', covering all periods."""
    start = min(p[0] for p in periods)
    end_date = _service_date(max(p[1] for p in periods))
    if end_date <= start.date():
        return start.strftime("%a %-d %b")
    return f"{start:%a %-d %b} – {end_date:%a %-d %b}"


def _when(status, today):
    if not status["periods"]:
        return "Now" if status["is_now"] else ""
    if status["is_now"]:
        end_date = _service_date(max(p[1] for p in status["periods"]))
        return f"Now until {end_date:%a %-d %b}" if end_date > today else "Now"
    return date_span(status["periods"])


def _strip_line_prefix(status):
    # Reasons usually start "Jubilee Line: ..." which repeats the line name
    return re.sub(rf"^{re.escape(status['line'])}(\s+line)?\s*:\s*", "", status["reason"], flags=re.IGNORECASE)


def _severity_colour(severity):
    return "#dc2626" if re.search(r"suspend|clos|severe", severity, re.IGNORECASE) else "#d97706"


def build_section_rows(statuses, today, lookahead_days):
    rows = ""
    for s in statuses:
        rows += f"""
            <tr>
              <td style="padding:10px 24px;border-bottom:1px solid #f1f5f9">
                <span style="font-size:13px;font-weight:600;color:#1e293b">{escape(s['line'])}</span>
                <span style="color:#94a3b8;margin:0 6px">&middot;</span>
                <span style="font-size:13px;font-weight:600;color:{_severity_colour(s['severity'])}">{escape(s['severity'])}</span>
                <span style="color:#94a3b8;margin:0 6px">&middot;</span>
                <span style="font-size:13px;color:#475569">{_when(s, today)}</span>
                <div style="font-size:12px;color:#64748b;margin-top:2px">{escape(_strip_line_prefix(s))}</div>
              </td>
            </tr>"""

    return f"""
    {make_section_header(SUBJECT_TAG, ACCENT, f"next {lookahead_days} days")}
    <tr>
      <td style="background:white">
        <table width="100%" cellpadding="0" cellspacing="0">
          {rows}
          <tr>
            <td style="padding:8px 24px 12px;font-size:11px;color:#94a3b8">
              Source: TfL Unified API &nbsp;&middot;&nbsp; Strikes are shown in the Tube Strikes section.
            </td>
          </tr>
        </table>
      </td>
    </tr>"""


def build_plain_section(statuses, today, lookahead_days):
    lines = [f"🚦 LINE STATUS (next {lookahead_days} days)", ""]
    for s in statuses:
        lines.append(f"  {s['line']} · {s['severity']} · {_when(s, today)}")
        lines.append(f"    {_strip_line_prefix(s)}")
    lines.append("")
    lines.append("  Source: TfL Unified API. Strikes are shown in the Tube Strikes section.")
    return "\n".join(lines)


def _failure_result():
    plain = "⚠ Line status could not be retrieved from TfL — check tfl.gov.uk before travelling."
    rows_html = make_section_header(SUBJECT_TAG, ACCENT) + f"""
    <tr>
      <td style="background:white;padding:12px 24px;font-size:13px;color:#64748b">
        {plain}
      </td>
    </tr>"""
    return CheckResult(triggered=True, subject_tag=SUBJECT_TAG, rows_html=rows_html, plain=plain)


def run(config) -> CheckResult:
    ls_config = config.get("line_status", {})
    if not ls_config.get("enabled", True):
        logging.info("Line status check: disabled in config — skipping")
        return CheckResult(triggered=False, subject_tag=SUBJECT_TAG, rows_html="", plain="")

    line_ids = ls_config.get("lines", ["jubilee"])
    lookahead_days = ls_config.get("lookahead_days", 7)
    today = datetime.now(LONDON_TZ).date()

    logging.info(f"Line status check: querying TfL for {', '.join(line_ids)}")
    try:
        statuses = fetch_line_statuses(line_ids, today, today + timedelta(days=lookahead_days))
    except Exception as e:
        logging.warning(f"Line status check: TfL API request failed — {e}")
        return _failure_result()

    # Strikes get their own section (tube_strike), so leave them out here
    statuses = [s for s in statuses if not STRIKE_PAT.search(s["reason"])]
    if not statuses:
        logging.info("Line status check: good service, nothing planned — section omitted")
        return CheckResult(triggered=False, subject_tag=SUBJECT_TAG, rows_html="", plain="")

    statuses.sort(key=lambda s: (not s["is_now"], min((p[0] for p in s["periods"]), default=datetime.max.replace(tzinfo=LONDON_TZ))))
    logging.info(f"Line status check: {len(statuses)} disruption{'s' if len(statuses) != 1 else ''} found")

    return CheckResult(
        triggered=True,
        subject_tag=SUBJECT_TAG,
        rows_html=build_section_rows(statuses, today, lookahead_days),
        plain=build_plain_section(statuses, today, lookahead_days),
    )
