import logging
import time
from dataclasses import dataclass

import requests


@dataclass
class CheckResult:
    triggered: bool
    subject_tag: str
    rows_html: str
    plain: str
    chart_png: bytes | None = None
    always_include: bool = False


def fetch_with_retry(url, params=None, retries=2, timeout=10, delay=3):
    """GET url, retrying on network/HTTP errors. Returns the Response."""
    for attempt in range(retries + 1):
        try:
            r = requests.get(url, params=params, timeout=timeout)
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            if attempt < retries:
                logging.warning(f"Request to {url} failed (attempt {attempt + 1}), retrying: {e}")
                time.sleep(delay)
            else:
                raise


def section_header(title, accent, subtitle=""):
    """Section header row with a coloured left accent. title and subtitle are HTML."""
    subtitle_html = ""
    if subtitle:
        subtitle_html = f"""
          <span style="font-weight:400;text-transform:none;letter-spacing:0;
                       margin-left:8px;font-size:11px;color:#94a3b8">
            {subtitle}
          </span>"""
    return f"""
    <tr>
      <td style="background:#f8fafc;padding:10px 24px 10px 21px;
                 border-top:1px solid #e2e8f0;border-bottom:1px solid #e2e8f0;
                 border-left:3px solid {accent}">
        <p style="margin:0;font-size:11px;font-weight:700;color:#64748b;
                  text-transform:uppercase;letter-spacing:0.08em">
          {title}{subtitle_html}
        </p>
      </td>
    </tr>"""
