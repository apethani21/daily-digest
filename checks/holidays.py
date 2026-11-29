import logging
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd

from checks import CheckResult, fetch_with_retry
from checks import section_header as make_section_header

LONDON_TZ = ZoneInfo("Europe/London")

try:
    from exchange_calendars.errors import InvalidCalendarName
except ImportError:
    InvalidCalendarName = ValueError

# Event type -> (badge background, badge text colour, badge label, legend description)
BADGES = {
    "bank": ("#7c3aed", "white", "UK Bank Holiday", None),
    "closed": ("#e0f2fe", "#0369a1", "Closed", "Exchange closure"),
    "early": ("#fef3c7", "#b45309", "Early close", "Shortened session"),
    "clocks": ("#e2e8f0", "#334155", "Clocks", "Daylight saving change"),
}


def fetch_uk_bank_holidays(url, division):
    return fetch_with_retry(url).json()[division]["events"]


def get_bank_holiday_events(config, window_start, window_end):
    url = config["bank_holidays"]["url"]
    division = config["bank_holidays"]["division"]
    raw = fetch_uk_bank_holidays(url, division)
    events = {}
    for event in raw:
        event_date = date.fromisoformat(event["date"])
        if window_start <= event_date <= window_end:
            events[event_date] = event["title"]
    return events


def load_calendars(config):
    calendars = []
    for exchange in config["exchanges"]:
        calendar_name = exchange["calendar"]
        try:
            cal = xcals.get_calendar(calendar_name)
        except InvalidCalendarName:
            logging.warning(f"Invalid calendar name '{calendar_name}' — skipping")
            continue
        except Exception as e:
            logging.warning(f"Failed to load calendar '{calendar_name}': {e} — skipping")
            continue
        calendars.append((exchange["label"], calendar_name, cal))
    return calendars


def get_exchange_holiday_events(calendars, window_start, window_end):
    weekdays = []
    current = window_start
    while current <= window_end:
        if current.weekday() < 5:
            weekdays.append(current)
        current += timedelta(days=1)

    events = {}
    for label, calendar_name, cal in calendars:
        try:
            holiday_names = cal.regular_holidays.holidays(
                start=pd.Timestamp(window_start),
                end=pd.Timestamp(window_end),
                return_name=True,
            )
        except Exception:
            holiday_names = pd.Series(dtype=str)

        for day in weekdays:
            ts = pd.Timestamp(day)
            try:
                is_session = cal.is_session(ts)
            except Exception:
                continue
            if not is_session:
                try:
                    name = holiday_names.get(ts)
                    if name is None or (isinstance(name, float) and pd.isna(name)):
                        name = "Exchange Holiday"
                    else:
                        name = str(name)
                except Exception:
                    name = "Exchange Holiday"
                events.setdefault(day, []).append((label, calendar_name, name))

    logging.info(f"Exchange holiday dates found: {len(events)}")
    return events


def get_exchange_early_closes(calendars, window_start, window_end):
    start, end = pd.Timestamp(window_start), pd.Timestamp(window_end)
    events = {}
    for label, calendar_name, cal in calendars:
        try:
            early = cal.early_closes
            early = early[(early >= start) & (early <= end)]
        except Exception as e:
            logging.warning(f"Failed to get early closes for '{calendar_name}': {e}")
            continue
        if early.empty:
            continue

        names = {}
        for _, rules in cal.special_closes:
            try:
                names.update(rules.holidays(start, end, return_name=True).to_dict())
            except Exception:
                pass

        for ts in early:
            close = cal.session_close(ts)
            close_time = close.tz_convert(cal.tz).strftime("%H:%M %Z")
            if str(cal.tz) != "Europe/London":
                close_time += f" ({close.tz_convert(LONDON_TZ).strftime('%H:%M')} London)"
            events.setdefault(ts.date(), []).append((label, names.get(ts, "Early close"), close_time))

    logging.info(f"Exchange early-close dates found: {len(events)}")
    return events


def _hours_text(delta):
    hours = abs(delta.total_seconds()) / 3600
    return f"{hours:g} hour{'s' if hours != 1 else ''}"


def _clock_change_on(d, tz):
    """Describe the daylight saving change in tz on local date d, or None."""
    nxt = d + timedelta(days=1)
    midnight = datetime(d.year, d.month, d.day, tzinfo=tz)
    next_midnight = datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz)
    before, after = midnight.utcoffset(), next_midnight.utcoffset()
    if before == after:
        return None

    # Step through the day in UTC to find when the offset switches
    t = midnight.astimezone(timezone.utc)
    end = next_midnight.astimezone(timezone.utc)
    while t < end and t.astimezone(tz).utcoffset() == before:
        t += timedelta(minutes=15)
    old_name = (t - timedelta(minutes=15)).astimezone(tz).tzname()
    new_name = t.astimezone(tz).tzname()
    return {
        "direction": "forward" if after > before else "back",
        "shift": _hours_text(after - before),
        "from": f"{(t + before):%H:%M} {old_name}",
        "to": f"{(t + after):%H:%M} {new_name}",
    }


def _london_gap_note(d, tz, label):
    """If the time difference between London and tz changes on d, describe it."""
    def gap(day):
        noon = datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc)
        return noon.astimezone(LONDON_TZ).utcoffset() - noon.astimezone(tz).utcoffset()

    before, after = gap(d - timedelta(days=1)), gap(d)
    if before == after:
        return None
    if after == timedelta(0):
        note = f"{label} is now on the same time as London"
    else:
        relation = "behind" if after > timedelta(0) else "ahead of"
        note = f"{label} is now {_hours_text(after)} {relation} London (was {_hours_text(before)})"

    # Mismatched periods (e.g. US changes before the UK) only last a few weeks
    for i in range(1, 46):
        day = d + timedelta(days=i)
        if gap(day) != after:
            note += f" until {day.strftime('%a %-d %b')}"
            break
    return note


def get_clock_changes(zones, window_start, window_end):
    non_london = [z for z in zones if z["tz"] != "Europe/London"]
    events = {}
    d = window_start
    while d <= window_end:
        for zone in zones:
            change = _clock_change_on(d, ZoneInfo(zone["tz"]))
            if not change:
                continue
            # A London change shifts the gap to every other zone; any other change only to itself
            affected = non_london if zone["tz"] == "Europe/London" else [zone]
            change["label"] = zone["label"]
            change["notes"] = [
                note for z in affected if (note := _london_gap_note(d, ZoneInfo(z["tz"]), z["label"]))
            ]
            events.setdefault(d, []).append(change)
        d += timedelta(days=1)

    logging.info(f"Clock changes found: {sum(len(v) for v in events.values())}")
    return events


def _closures(d, ev):
    """Exchange closures on d, minus LSE when it's already shown as a UK bank holiday."""
    return [
        (label, cal_name, name)
        for label, cal_name, name in ev["closed"].get(d, [])
        if not (d in ev["bank"] and cal_name == "XLON")
    ]


def _badge(kind, small=False):
    bg, fg, text, _ = BADGES[kind]
    if small:
        size_style = "font-size:10px;padding:2px 7px;"
    else:
        size_style = "font-size:11px;padding:2px 8px;margin-right:8px;vertical-align:middle;"
    return f"""<span style="display:inline-block;background:{bg};color:{fg};{size_style}
                   font-weight:700;letter-spacing:0.06em;border-radius:3px;
                   text-transform:uppercase">{text}</span>"""


def _event_row(kind, content_html):
    return f"""
            <tr>
              <td style="padding:10px 24px;border-bottom:1px solid #f1f5f9">
                <table width="100%" cellpadding="0" cellspacing="0">
                  <tr>
                    <td style="font-size:13px;color:#475569;vertical-align:middle">
                      {_badge(kind)}
                      {content_html}
                    </td>
                  </tr>
                </table>
              </td>
            </tr>"""


_DOT = '<span style="color:#94a3b8;margin:0 6px">&middot;</span>'


def _date_block_html(d, ev):
    rows_html = ""

    if d in ev["bank"]:
        rows_html += _event_row("bank", f'<span style="color:#1e293b;font-weight:500">{ev["bank"][d]}</span>')

    for label, _, holiday_name in _closures(d, ev):
        rows_html += _event_row(
            "closed",
            f'<span style="color:#1e293b;font-weight:500">{label}</span>{_DOT}'
            f'<span style="color:#64748b">{holiday_name}</span>',
        )

    for label, name, close_time in ev["early"].get(d, []):
        rows_html += _event_row(
            "early",
            f'<span style="color:#1e293b;font-weight:500">{label}</span>{_DOT}'
            f'<span style="color:#64748b">{name}</span>{_DOT}'
            f'<span style="color:#1e293b">closes {close_time}</span>',
        )

    for c in ev["clocks"].get(d, []):
        rows_html += _event_row(
            "clocks",
            f'<span style="color:#1e293b;font-weight:500">{c["label"]}</span>{_DOT}'
            f'<span style="color:#64748b">clocks go {c["direction"]} {c["shift"]}</span>{_DOT}'
            f'<span style="color:#1e293b">{c["from"]} &rarr; {c["to"]}</span>',
        )
        for note in c["notes"]:
            rows_html += f"""
            <tr>
              <td style="padding:8px 24px;border-bottom:1px solid #f1f5f9;font-size:12px;color:#64748b">
                {note}
              </td>
            </tr>"""

    return f"""
        <tr>
          <td style="background:#f8fafc;padding:10px 24px 6px;
                     border-top:1px solid #e2e8f0;border-bottom:1px solid #e2e8f0">
            <span style="font-size:13px;font-weight:700;color:#1e293b">{d.strftime("%A")}</span>
            <span style="font-size:13px;color:#64748b;margin-left:6px">{d.strftime("%-d %B %Y")}</span>
          </td>
        </tr>
        {rows_html}"""


def _all_dates(ev):
    return sorted(set(ev["bank"]) | set(ev["closed"]) | set(ev["early"]) | set(ev["clocks"]))


def build_section_rows(ev, window_start, window_end):
    all_dates = _all_dates(ev)
    counts = {
        "bank": len(ev["bank"]),
        "closed": sum(len(_closures(d, ev)) for d in ev["closed"]),
        "early": sum(len(v) for v in ev["early"].values()),
        "clocks": sum(len(v) for v in ev["clocks"].values()),
    }
    total = sum(counts.values())
    summary = f"{total} event{'s' if total != 1 else ''} across {len(all_dates)} day{'s' if len(all_dates) != 1 else ''}"

    date_blocks = "".join(_date_block_html(d, ev) for d in all_dates)

    legend_items = ""
    for kind, count in counts.items():
        if not count:
            continue
        description = BADGES[kind][3]
        description_html = (
            f'<span style="font-size:11px;color:#94a3b8;margin-left:6px">{description}</span>' if description else ""
        )
        legend_items += f"""
        <span style="display:inline-flex;align-items:center;margin-right:16px">
          {_badge(kind, small=True)}{description_html}
        </span>"""

    section_header = make_section_header(
        "Trading &amp; Holidays",
        "#0369a1",
        f'{window_start.strftime("%a %-d %b")} &ndash; {window_end.strftime("%a %-d %b %Y")}'
        f" &nbsp;&middot;&nbsp; {summary}",
    )

    return f"""
    {section_header}
    <tr>
      <td style="background:white">
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="padding:12px 24px 4px">{legend_items}
            </td>
          </tr>
          <tr><td style="height:4px"></td></tr>
        </table>
      </td>
    </tr>
    <tr><td style="background:#f1f5f9;height:4px"></td></tr>
    <tr>
      <td style="background:white">
        <table width="100%" cellpadding="0" cellspacing="0">
          {date_blocks}
          <tr><td style="height:8px"></td></tr>
        </table>
      </td>
    </tr>"""


def build_plain_section(ev, window_start, window_end):
    lines = [f"Window: {window_start.strftime('%a %-d %b')} – {window_end.strftime('%a %-d %b %Y')}", ""]
    for d in _all_dates(ev):
        lines.append(d.strftime("%A %-d %B %Y"))
        if d in ev["bank"]:
            lines.append(f"  - UK Bank Holiday: {ev['bank'][d]}")
        for label, _, holiday_name in _closures(d, ev):
            lines.append(f"  - {label} closed: {holiday_name}")
        for label, name, close_time in ev["early"].get(d, []):
            lines.append(f"  - {label} early close {close_time}: {name}")
        for c in ev["clocks"].get(d, []):
            lines.append(f"  - {c['label']} clocks go {c['direction']} {c['shift']} ({c['from']} → {c['to']})")
            for note in c["notes"]:
                lines.append(f"    {note}")
        lines.append("")
    return "\n".join(lines)


def run(config) -> CheckResult:
    hol_config = config["holidays"]
    today = datetime.now(LONDON_TZ).date()
    lookahead = hol_config.get("lookahead_days", 7)
    window_start = today + timedelta(days=1)
    window_end = today + timedelta(days=lookahead)

    logging.info(f"Holidays window: {window_start} to {window_end}")

    bank_holidays = get_bank_holiday_events(hol_config, window_start, window_end)
    logging.info(f"UK bank holidays found: {len(bank_holidays)}")

    calendars = load_calendars(hol_config)
    ev = {
        "bank": bank_holidays,
        "closed": get_exchange_holiday_events(calendars, window_start, window_end),
        "early": get_exchange_early_closes(calendars, window_start, window_end),
        "clocks": get_clock_changes(hol_config.get("clock_changes", []), window_start, window_end),
    }

    triggered = any(ev.values())
    logging.info(f"Holidays: {'TRIGGERED' if triggered else 'clear'}")

    rows_html = build_section_rows(ev, window_start, window_end)
    plain = build_plain_section(ev, window_start, window_end)

    return CheckResult(
        triggered=triggered,
        subject_tag="Trading & Holidays",
        rows_html=rows_html,
        plain=plain,
    )
