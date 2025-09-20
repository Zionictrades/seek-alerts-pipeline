import base64
import os
import re
import time
import json
import hashlib
import random
from typing import Dict, Any, List, Optional
import datetime

from dotenv import load_dotenv
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from openai import OpenAI
import logging
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

# Scopes
GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

# --- Seek URL detection for bundle splitting ---
SEEK_JOB_URL_RE = re.compile(r'(https?://(?:[\w.-]+\.)?seek\.com\.au/[^ \t\n\r<>"]*?job[^ \t\n\r<>"]*)', re.I)
SEEK_TRACK_URL_RE = re.compile(r'(https?://(?:link|email)\.seek\.com\.au/[^ \t\n\r<>"]*)', re.I)

def normalize_seek_url(url: str) -> str:
    if not url:
        return ""
    url = url.strip(" <>'\"")
    url = url.split("?")[0]
    return url.rstrip(").,;")

def find_seek_job_links(text: str) -> List[str]:
    links = set()
    for m in SEEK_JOB_URL_RE.findall(text or ""):
        links.add(normalize_seek_url(m))
    for m in SEEK_TRACK_URL_RE.findall(text or ""):
        links.add(normalize_seek_url(m))
    return list(links)

def blocks_around_links(text: str, links: List[str], window: int = 400) -> List[Dict[str, str]]:
    blocks = []
    for link in links:
        idx = text.find(link)
        if idx == -1:
            idx = text.find(normalize_seek_url(link))
        if idx == -1:
            continue
        start = max(0, idx - window)
        end = min(len(text), idx + len(link) + window)
        blocks.append({"link": link, "context": text[start:end]})
    return blocks

def fallback_line_blocks(text: str) -> List[Dict[str, str]]:
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    blocks, buf = [], []
    for ln in lines:
        buf.append(ln)
        if re.search(r'\b(View job|Apply|More details)\b', ln, re.I):
            blocks.append("\n".join(buf)); buf = []
    if buf:
        blocks.append("\n".join(buf))
    return [{"link":"", "context":b} for b in blocks] if blocks else [{"link":"", "context":text}]

def make_job_key(job_url: str, company: str, role: str, location: str) -> str:
    if job_url:
        return hashlib.sha1(job_url.encode("utf-8")).hexdigest()
    basis = f"{company}|{role}|{location}".lower().strip()
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()

# --- Config & Auth ---
def load_env():
    load_dotenv()
    cfg = {
        "OPENAI_API_KEY": os.getenv("OPENAI_API_KEY", ""),
        "OPENAI_MODEL": os.getenv("OPENAI_MODEL", "gpt-4.1"),
        "GMAIL_QUERY": os.getenv("GMAIL_QUERY", "label:Leads is:unread"),
        "SHEET_ID": os.getenv("SHEET_ID", ""),
        "SHEET_TAB_NAME": os.getenv("SHEET_TAB_NAME", "").strip(),
        "DEFAULT_SOURCE": os.getenv("DEFAULT_SOURCE", "Seek"),
        "MARK_AS_READ": os.getenv("MARK_AS_READ", "true").lower() == "true",
        "ADD_LABEL": os.getenv("ADD_LABEL", "").strip(),
    }
    missing = [k for k,v in cfg.items() if k in ("OPENAI_API_KEY","SHEET_ID") and not v]
    if missing:
        raise RuntimeError(f"Missing required .env values: {missing}")
    return cfg

def get_google_creds(scopes) -> Credentials:
    creds = None
    if os.path.exists("token.json"):
        creds = Credentials.from_authorized_user_file("token.json", scopes)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file("credentials.json", scopes)
            creds = flow.run_local_server(port=0)
        with open("token.json", "w") as token:
            token.write(creds.to_json())
    return creds

# --- Gmail helpers ---
def gmail_search_messages(service, query: str) -> List[Dict[str, Any]]:
    msgs, page_token = [], None
    while True:
        resp = service.users().messages().list(userId="me", q=query, pageToken=page_token).execute()
        if "messages" in resp:
            msgs.extend(resp["messages"])
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return msgs

def gmail_get_message(service, msg_id: str) -> Dict[str, Any]:
    for attempt in range(3):
        try:
            return service.users().messages().get(userId="me", id=msg_id, format="full").execute()
        except Exception as e:
            print(f"Error fetching message {msg_id}: {e}")
            time.sleep(2)  # Wait before retrying
    return {}

def get_label_id(service, label_name: str) -> Optional[str]:
    if not label_name:
        return None
    labels = service.users().labels().list(userId="me").execute().get("labels", [])
    for lbl in labels:
        if lbl["name"].lower() == label_name.lower():
            return lbl["id"]
    new_label = service.users().labels().create(userId="me", body={
        "name": label_name, "labelListVisibility": "labelShow", "messageListVisibility": "show"
    }).execute()
    return new_label["id"]

def extract_plaintext_from_message(msg: Dict[str, Any]) -> str:
    payload = msg.get("payload", {})
    parts = payload.get("parts", [])
    if "data" in payload.get("body", {}):
        try:
            return base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="ignore")
        except Exception:
            pass
    def walk(parts):
        text = []
        for p in parts or []:
            mime = p.get("mimeType", "")
            if "multipart" in mime:
                text.append(walk(p.get("parts", [])))
            else:
                b = p.get("body", {})
                if mime == "text/plain" and "data" in b:
                    try: text.append(base64.urlsafe_b64decode(b["data"]).decode("utf-8", errors="ignore"))
                    except Exception: pass
                elif mime == "text/html" and "data" in b:
                    try:
                        html = base64.urlsafe_b64decode(b["data"]).decode("utf-8", errors="ignore")
                        cleaned = re.sub("<br ?/?>", "\n", html, flags=re.I)
                        cleaned = re.sub("<[^>]+>", " ", cleaned)
                        cleaned = re.sub(r"\s+", " ", cleaned)
                        text.append(cleaned.strip())
                    except Exception: pass
        return "\n".join([t for t in text if t])
    return walk(parts)

# --- OpenAI parsing ---
def openai_parse(email_text: str, default_source: str, model: str, api_key: str) -> Dict[str, Any]:
    client = OpenAI(api_key=api_key)
    system_prompt = open("prompt_system.txt", "r", encoding="utf-8").read()
    user_tmpl = open("prompt_user_template.txt", "r", encoding="utf-8").read()
    user_prompt = user_tmpl.replace("{{EMAIL_TEXT}}", email_text).replace("{{DEFAULT_SOURCE}}", default_source)
    resp = client.chat.completions.create(
        model=model,
        messages=[{"role": "system", "content": system_prompt},
                  {"role": "user", "content": user_prompt}],
        temperature=0.0,
    )
    content = resp.choices[0].message.content.strip()
    try:
        data = json.loads(content)
        return {
            "company": data.get("company", "").strip(),
            "role": data.get("role", "").strip(),
            "location": data.get("location", "").strip(),
            "salary": data.get("salary", "").strip(),
            "source": data.get("source", default_source).strip() or default_source,
            "first_name": data.get("first_name", "").strip(),
            "email": data.get("email", "").strip(),
        }
    except Exception:
        return {
            "company": "",
            "role": "",
            "location": "",
            "salary": "",
            "source": default_source,
            "first_name": "",
            "email": "",
        }

def ask_openai(prompt, model="gpt-4.0"):
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        logging.error("OpenAI API key not found.")
        return None
    client = OpenAI(api_key=api_key)
    try:
        response = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}]
        )
        return response.choices[0].message.content
    except Exception as e:
        logging.error(f"OpenAI API error: {e}")
        return None

# --- Sheets helpers ---
def get_or_create_sheet(service, sheet_id: str, tab_name: Optional[str]) -> Dict[str, Any]:
    ss = service.spreadsheets().get(spreadsheetId=sheet_id).execute()
    if not tab_name:
        s0 = ss["sheets"][0]["properties"]
        return {"spreadsheet": ss, "sheet_id": s0["sheetId"], "title": s0["title"]}
    for sh in ss["sheets"]:
        if sh["properties"]["title"].lower() == tab_name.lower():
            return {"spreadsheet": ss, "sheet_id": sh["properties"]["sheetId"], "title": sh["properties"]["title"]}
    service.spreadsheets().batchUpdate(
        spreadsheetId=sheet_id,
        body={"requests": [{"addSheet": {"properties": {"title": tab_name}}}]}
    ).execute()
    ss = service.spreadsheets().get(spreadsheetId=sheet_id).execute()
    for sh in ss["sheets"]:
        if sh["properties"]["title"].lower() == tab_name.lower():
            return {"spreadsheet": ss, "sheet_id": sh["properties"]["sheetId"], "title": sh["properties"]["title"]}
    raise RuntimeError("Failed to create/find target sheet")

def read_existing_ids(service, sheet_id: str, title: str) -> set:
    rng = f"'{title}'!A1:Z1000000"
    resp = service.spreadsheets().values().get(spreadsheetId=sheet_id, range=rng).execute()
    values = resp.get("values", [])
    existing = set()
    if not values:
        return existing
    header = [h.strip().lower() for h in values[0]]
    if "job_key" in header:
        idx = header.index("job_key")
        for row in values[1:]:
            if len(row) > idx and row[idx]:
                existing.add(row[idx])
    return existing

def append_rows(service, sheet_id: str, title: str, rows: List[List[str]]):
    rng = f"'{title}'!A1"
    body = {"values": rows}
    service.spreadsheets().values().append(
        spreadsheetId=sheet_id,
        range=rng,
        valueInputOption="USER_ENTERED",
        insertDataOption="INSERT_ROWS",
        body=body
    ).execute()

def mark_message_processed(service, msg_id: str, mark_read: bool, add_label_id: Optional[str]):
    mods = {"addLabelIds": [], "removeLabelIds": []}
    if mark_read:
        mods["removeLabelIds"].append("UNREAD")
    if add_label_id:
        mods["addLabelIds"].append(add_label_id)
    try:
        service.users().messages().modify(userId="me", id=msg_id, body=mods).execute()
    except Exception as e:
        print(f"Error marking message {msg_id} as processed: {e}")

def extract_days_ago(page_text: str) -> str:
    # Try to find a date like "Posted on 17 Sep 2025"
    match = re.search(r'Posted on (\d{1,2} \w{3} \d{4})', page_text)
    if match:
        try:
            posted_date = datetime.datetime.strptime(match.group(1), "%d %b %Y")
            days_ago = (datetime.datetime.now() - posted_date).days
            return str(days_ago)
        except Exception:
            pass
    return ""

def scrape_seek_job(url: str) -> dict:
    """
    Scrapes the Seek job ad page for relevant fields.
    Returns a dictionary with extracted info.
    """
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
        }
        resp = requests.get(url, headers=headers, timeout=10)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        # Example selectors (update as needed for Seek's HTML structure)
        title = soup.find("h1").get_text(strip=True) if soup.find("h1") else ""
        company = soup.find("span", {"data-automation": "advertiser-name"}).get_text(strip=True) if soup.find("span", {"data-automation": "advertiser-name"}) else ""
        location = soup.find("span", {"data-automation": "job-detail-location"}).get_text(strip=True) if soup.find("span", {"data-automation": "job-detail-location"}) else ""
        salary = soup.find("span", {"data-automation": "job-detail-salary"}).get_text(strip=True) if soup.find("span", {"data-automation": "job-detail-salary"}) else ""
        # Add more fields as needed

        return {
            "company": company,
            "role": title,
            "location": location,
            "salary": salary,
            "source": url,
        }
    except Exception as e:
        print(f"Error scraping {url}: {e}")
        return {}

def scrape_seek_job_playwright(url: str, context: str, cfg: dict) -> dict:
    """
    Scrapes the Seek job ad page for relevant fields using Playwright.
    Returns a dictionary with extracted info, or falls back to OpenAI if blocked/sign-in.
    """
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=False)  # <-- Changed to True
            page = browser.new_page()
            page.goto(url, timeout=30000)
            page.wait_for_timeout(3000)

            html = page.content()
            # If sign-in page or no job info, fallback
            if "Sign in" in html or "Just a moment..." in html:
                print(f"[DEBUG] Sign-in or block detected for {url}, falling back to OpenAI.")
                browser.close()
                return openai_parse(
                    email_text=context,
                    default_source=cfg["DEFAULT_SOURCE"],
                    model=cfg["OPENAI_MODEL"],
                    api_key=cfg["OPENAI_API_KEY"],
                )

            title = page.query_selector("h1")
            company = page.query_selector('span[data-automation="advertiser-name"]')
            location = page.query_selector('span[data-automation="job-detail-location"]')
            salary = page.query_selector('span[data-automation="job-detail-salary"]')

            # Try to extract first name and email from page text
            page_text = page.inner_text("body")
            first_name = ""
            email = ""
            import re
            email_match = re.search(r'[\w\.-]+@[\w\.-]+', page_text)
            if email_match:
                email = email_match.group(0)
            name_match = re.search(r'(?i)(?:contact|name|recruiter)[^\n:]*[:\s]+([A-Z][a-z]+)', page_text)
            if name_match:
                first_name = name_match.group(1)

            days_ago_posted = extract_days_ago(page_text)
            result = {
                "first_name": first_name,
                "email": email,
                "company": company.inner_text().strip() if company else "",
                "role": title.inner_text().strip() if title else "",
                "location": location.inner_text().strip() if location else "",
                "salary": salary.inner_text().strip() if salary else "",
                "source": url,
                "days_ago_posted": days_ago_posted,
            }
            browser.close()

            # If no company/role/location/salary found, fallback to OpenAI
            if not any([result["company"], result["role"], result["location"], result["salary"]]):
                print(f"[DEBUG] No job info found for {url}, excluding entry or falling back.")
                return openai_parse(
                    email_text=context,
                    default_source=cfg["DEFAULT_SOURCE"],
                    model=cfg["OPENAI_MODEL"],
                    api_key=cfg["OPENAI_API_KEY"],
                )
            return result
    except Exception as e:
        print(f"Error scraping {url} with Playwright: {e}")
        return {}

def ensure_sheet_header(service, sheet_id: str, title: str, header: List[str]):
    rng = f"'{title}'!A1:Z1"
    resp = service.spreadsheets().values().get(spreadsheetId=sheet_id, range=rng).execute()
    values = resp.get("values", [])
    if not values or [h.strip().lower() for h in values[0]] != [h.lower() for h in header]:
        body = {"values": [header]}
        service.spreadsheets().values().update(
            spreadsheetId=sheet_id,
            range=f"'{title}'!A1",
            valueInputOption="RAW",
            body=body
        ).execute()

def create_sheet_if_missing(service, sheet_id: str, sheet_name: str):
    ss = service.spreadsheets().get(spreadsheetId=sheet_id).execute()
    for sh in ss["sheets"]:
        if sh["properties"]["title"].lower() == sheet_name.lower():
            return
    service.spreadsheets().batchUpdate(
        spreadsheetId=sheet_id,
        body={"requests": [{"addSheet": {"properties": {"title": sheet_name}}}]}
    ).execute()

# --- Orchestrator ---
def main():
    print("Seek Alerts Pipeline started.")
    cfg = load_env()

    all_scopes = list(set(GMAIL_SCOPES + SHEETS_SCOPES))
    creds = get_google_creds(all_scopes)
    gmail = build("gmail", "v1", credentials=creds)
    sheets = build("sheets", "v4", credentials=creds)

    target = get_or_create_sheet(sheets, cfg["SHEET_ID"], cfg["SHEET_TAB_NAME"] or None)
    existing_keys = read_existing_ids(sheets, cfg["SHEET_ID"], target["title"])

    processed_label_id = get_label_id(gmail, cfg["ADD_LABEL"]) if cfg["ADD_LABEL"] else None

    # --- Ensure header row ---
    header = [
        "DateTime", "Company", "Role",
        "Location", "Salary", "Source", "Days Ago Posted", "Gmail Msg ID", "Thread ID",
        "Gmail Link", "Job URL", "Job Key", "First Name", "Email"
    ]
    ensure_sheet_header(sheets, cfg["SHEET_ID"], target["title"], header)

    messages = gmail_search_messages(gmail, cfg["GMAIL_QUERY"])
    print(f"Found {len(messages)} messages matching query: {cfg['GMAIL_QUERY']}")

    out_rows = []
    ROLE_SHEET_MAP = {
        "plumber": "Plumber",
        "boilermaker": "Boilermaker",
        "mechanical fitter": "Mechanical Fitter",
        "hvac": "HVAC",
        "electrician": "Electrical",
        # Add more as needed
    }

    def get_sheet_for_role(role: str, company: str) -> str:
        role_company = f"{role} {company}".lower()
        if "air conditioning" in role_company or "hvac" in role_company:
            return "HVAC"
        if "electrical" in role_company or "electrician" in role_company:
            return "Electrical"
        if "plumber" in role_company:
            return "Plumber"
        if "boilermaker" in role_company:
            return "Boilermaker"
        if "mechanical fitter" in role_company or "mechanical" in role_company:
            return "Mechanical Fitter"
        # Add more as needed
        return "Other"

    sheet_rows = {}
    for m in messages:
        msg_id = m["id"]
        msg = gmail_get_message(gmail, msg_id)
        thread_id = msg.get("threadId", "")
        snippet = msg.get("snippet", "")
        body_text = extract_plaintext_from_message(msg) or snippet or ""

        links = find_seek_job_links(body_text)
        blocks = blocks_around_links(body_text, links) if links else fallback_line_blocks(body_text)

        for blk in blocks:
            context = blk["context"]
            job_url = normalize_seek_url(blk.get("link",""))

            # Random sleep between 2 and 8 seconds before each scrape
            sleep_time = random.uniform(2, 8)
            print(f"Sleeping for {sleep_time:.2f} seconds to mimic human behavior...")
            time.sleep(sleep_time)

            if job_url:
                parsed = scrape_seek_job_playwright(job_url, context, cfg)
            else:
                parsed = openai_parse(
                    email_text=context,
                    default_source=cfg["DEFAULT_SOURCE"],
                    model=cfg["OPENAI_MODEL"],
                    api_key=cfg["OPENAI_API_KEY"],
                )

            job_key = make_job_key(job_url, parsed.get("company",""), parsed.get("role",""), parsed.get("location",""))

            # --- DEBUG PRINTS ---
            print(f"\nBlock context:\n{context[:200]}...")  # Print first 200 chars
            print(f"Parsed: {parsed}")
            print(f"Job URL: {job_url}")
            print(f"Job Key: {job_key}")
            print(f"Already exists: {job_key in existing_keys}")

            if job_key in existing_keys:
                continue
            existing_keys.add(job_key)

            row = [
                time.strftime("%Y-%m-%d %H:%M:%S"),
                parsed.get("company",""),
                parsed.get("role",""),
                parsed.get("location",""),
                parsed.get("salary",""),
                parsed.get("source", cfg["DEFAULT_SOURCE"]),
                parsed.get("days_ago_posted",""),
                msg_id,
                thread_id,
                f"https://mail.google.com/mail/u/0/#inbox/{msg_id}",
                job_url,
                job_key,
                parsed.get("first_name",""),
                parsed.get("email",""),
            ]
            out_rows.append(row)

            sheet_name = get_sheet_for_role(parsed.get("role",""), parsed.get("company",""))
            if sheet_name not in sheet_rows:
                sheet_rows[sheet_name] = []
            sheet_rows[sheet_name].append(row)

        mark_message_processed(gmail, msg_id, cfg["MARK_AS_READ"], processed_label_id)

    if out_rows:
        append_rows(sheets, cfg["SHEET_ID"], target["title"], out_rows)
        print(f"Appended {len(out_rows)} row(s) to sheet '{target['title']}'.")
    else:
        print("No new rows to append (all processed or none matched).")

    # After processing all messages, append to each sheet:
    for sheet_name, rows in sheet_rows.items():
        create_sheet_if_missing(sheets, cfg["SHEET_ID"], sheet_name)
        ensure_sheet_header(sheets, cfg["SHEET_ID"], sheet_name, header)
        append_rows(sheets, cfg["SHEET_ID"], sheet_name, rows)
        print(f"Appended {len(rows)} row(s) to sheet '{sheet_name}'.")

if __name__ == "__main__":
    main()
