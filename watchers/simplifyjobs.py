import re
from typing import Dict, List, Optional

import requests
from bs4 import BeautifulSoup

from filtering import canadian_location
from models import Posting
from utils import normalize_url, strip_html_tags

RAW_README_URL = "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/README.md"
SUBROW_MARKER = "\u21b3"


def fetch_readme_raw(url: str = RAW_README_URL, timeout: int = 15) -> str:
    r = requests.get(url, timeout=timeout)
    r.raise_for_status()
    return r.text


def extract_first_markdown_table(section_md: str) -> Optional[List[str]]:
    lines = section_md.splitlines()
    table_lines = []
    in_table = False
    for line in lines:
        if line.strip().startswith("|"):
            in_table = True
            table_lines.append(line.rstrip())
        elif in_table:
            break
    return table_lines or None


def parse_markdown_table(table_lines: List[str]) -> List[Dict[str, str]]:
    cleaned = [ln.strip().strip("|").strip() for ln in table_lines if ln.strip()]
    if len(cleaned) < 2:
        return []
    header_row = cleaned[0]
    if re.match(r"^\s*-+\s*(\|\s*-+\s*)*$", cleaned[1]):
        data_rows = cleaned[2:]
    else:
        data_rows = cleaned[1:]
    headers = [h.strip() for h in header_row.split("|")]
    out = []
    for row in data_rows:
        cells = [c.strip() for c in row.split("|")]
        while len(cells) < len(headers):
            cells.append("")
        out.append({headers[i]: cells[i] for i in range(len(headers))})
    return out


def parse_html_table(html_fragment: str) -> Optional[List[Dict[str, str]]]:
    soup = BeautifulSoup(html_fragment, "lxml")
    table = soup.find("table")
    if not table:
        return None
    ths = table.find_all("th")
    if ths:
        headers = [th.get_text(strip=True) for th in ths]
    else:
        first_tr = table.find("tr")
        if not first_tr:
            return None
        headers = [cell.get_text(strip=True) for cell in first_tr.find_all(["td", "th"])]
    rows = []
    all_trs = table.find_all("tr")
    start_idx = 1 if all_trs and all_trs[0].find_all("th") else 0
    for tr in all_trs[start_idx:]:
        cells = tr.find_all(["td", "th"])
        if not cells:
            continue
        cell_raw = [str(cell) for cell in cells]
        cell_text = [cell.get_text(strip=True) for cell in cells]
        while len(cell_raw) < len(headers):
            cell_raw.append("")
            cell_text.append("")
        rows.append({headers[i]: cell_raw[i].strip() for i in range(len(headers))})
    return rows


def build_normalized_rows(raw_rows: List[Dict[str, str]]) -> List[Dict[str, str]]:
    normalized = []
    for r in raw_rows:
        row = {}
        for k, v in r.items():
            if isinstance(v, str) and ("<" in v and ">" in v and "href" in v):
                row[f"{k}_raw"] = v
                row[k] = strip_html_tags(v)
            else:
                row[k] = strip_html_tags(v)
                row[f"{k}_raw"] = v
        normalized.append(row)
    return normalized


def extract_link_from_cell(cell_text_or_html: str) -> Optional[str]:
    if not cell_text_or_html:
        return None

    try:
        bs = BeautifulSoup(cell_text_or_html, "lxml")
        anchors = bs.find_all("a", href=True)
        if anchors:
            for a in anchors:
                href = a.get("href", "").strip()
                if href and href.lower().startswith(("http://", "https://")) and "simplify.jobs/p/" not in href.lower():
                    return normalize_url(href)
            for a in anchors:
                href = a.get("href", "").strip()
                if href and href.lower().startswith(("http://", "https://")):
                    return normalize_url(href)
    except Exception:
        pass

    m = re.fullmatch(r"\[.*\]\((https?://\S+)\)", cell_text_or_html.strip())
    if m:
        return normalize_url(m[1])
    m = re.search(r"\[.*?\]\((https?://[^\s)]+)\)", cell_text_or_html)
    if m:
        return normalize_url(m.group(1))

    m = re.search(r"href=[\"\'](https?://[^\"\']+)[\"\']", cell_text_or_html)
    if m:
        return normalize_url(m.group(1))

    m = re.search(r"(https?://[^\s\)\]]+)", cell_text_or_html)
    if m:
        return normalize_url(m.group(1))

    return None


def fetch_postings() -> List[Posting]:
    md = fetch_readme_raw(RAW_README_URL)
    # Anchor headings, not the table of contents. Large sections are split
    # into multiple tables around GitHub's preview cutoff.
    sections = re.split(r'(?m)^##\s+', md)[1:]
    selected = [section for section in sections if re.match(
        r'[^\w\n]*(?:Software Engineering|Data Science, AI & Machine Learning|Hardware Engineering) Internship Roles', section)]
    if not any('Software Engineering Internship Roles' in s.splitlines()[0] for s in selected):
        raise ValueError('Simplify internship sections missing')
    postings = []
    for section in selected:
        tables = re.findall(r'<table\b[^>]*>.*?</table>', section, re.I | re.S)
        groups = [parse_html_table(table) for table in tables]
        if not groups:
            groups = [parse_markdown_table(extract_first_markdown_table(section) or [])]
        for rows in groups:
            if not rows:
                raise ValueError('Simplify listing table missing or empty')
            jobs = _postings(rows)
            if 'Software Engineering Internship Roles' not in section.splitlines()[0]:
                # These additional tables also contain unrelated business roles.
                jobs = [p for p in jobs if re.search(
                    r'\b(?:software|embedded|firmware|robotics|fpga|asic|machine learning|deep learning|'
                    r'data (?:science|scientist|analy\w*|engineer\w*|developer)|computer vision|'
                    r'cybersecurity|devops|test automation|ai engineer\w*|it support)\b', p.title, re.I)]
            postings.extend(jobs)
    return postings


def _postings(rows):
    normalized_rows = build_normalized_rows(rows)

    headers = list(normalized_rows[0].keys())
    human_headers = [h for h in headers if not h.endswith("_raw")]

    application_header = next((h for h in human_headers if "apply" in h.lower() or "application" in h.lower()), None)
    location_header = next((h for h in human_headers if "location" in h.lower()), None)
    company_header = next((h for h in human_headers if "company" in h.lower()), human_headers[0] if human_headers else "Company")
    role_header = next((h for h in human_headers if "role" in h.lower() or "position" in h.lower()), human_headers[1] if len(human_headers) > 1 else "Role")
    age_header = next((h for h in human_headers if "age" in h.lower()), None)

    if not application_header or not location_header or not age_header:
        raise ValueError('Simplify application, age or location column missing')
    postings: List[Posting] = []
    previous_company = None
    for item in normalized_rows:
        location = item.get(location_header, "")
        age = item.get(age_header, "")

        app_raw_key = (application_header + "_raw") if application_header else None
        app_raw_val = item.get(app_raw_key or "", "") if app_raw_key else ""
        current_link = extract_link_from_cell(app_raw_val) or extract_link_from_cell(item.get(application_header or "", ""))

        company_text_raw = item.get(company_header, "")
        company_text_stripped = strip_html_tags(company_text_raw).strip() if company_text_raw else ""

        if company_text_stripped and company_text_stripped != SUBROW_MARKER:
            previous_company = company_text_stripped

        if not canadian_location(location):
            continue

        # A closed/missing link must never inherit another role's application.
        if not current_link or '🔒' in app_raw_val or re.search(r'\bclosed\b', item.get(application_header, ''), re.I):
            continue

        company_display = previous_company if company_text_stripped == SUBROW_MARKER and previous_company else company_text_stripped
        role_display = strip_html_tags(item.get(role_header, ""))
        loc_display = strip_html_tags(location)

        postings.append(
            Posting(
                source="simplifyjobs",
                company=company_display or "Unknown",
                title=role_display or "Unknown",
                location=loc_display or "Unknown",
                age=age or None,
                url=current_link,
                job_id=None,
                posted_at=None,
            )
        )

    return postings
