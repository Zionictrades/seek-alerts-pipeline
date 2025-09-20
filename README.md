# Seek Alerts Pipeline

Automates parsing Seek job alert emails from Gmail and appending structured BD leads to Google Sheets using GPT.

## Features
- Watches Gmail for unread emails with label `Leads`
- Splits bundle alerts into individual job records
- Uses GPT to extract: company, role, location, salary, source
- Dedupes jobs (SHA1 key)
- Appends rows to Google Sheets
- Marks processed emails as read and labels them `Processed`

## Setup
1. Enable Gmail & Google Sheets APIs in Google Cloud
2. Create OAuth 2.0 Desktop Client, download `credentials.json`
3. Create a Google Sheet with header:
   `timestamp,company,role,location,salary,source,gmail_message_id,gmail_thread_id,raw_url,job_url,job_key`
4. Get OpenAI API key
5. Copy `.env.example` to `.env` and fill in values
6. Install dependencies: `pip install -r requirements.txt`
7. Place `credentials.json` next to `main.py`
8. Run: `python main.py`

## Automation
- Use cron, Docker, or GitHub Actions for scheduled/cloud runs.

See comments in each file for details.