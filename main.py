from __future__ import annotations



import argparse

import base64

import html

import json

import logging

import os

import re

import socket
import sys

import sqlite3

import time
import uuid

from datetime import datetime, timezone

from dataclasses import dataclass

from email.utils import parseaddr

from typing import Any

from urllib.parse import urljoin, urlparse, parse_qs, unquote

from ipaddress import ip_address



import requests

import trafilatura

from bs4 import BeautifulSoup

from dotenv import load_dotenv

from google.auth.transport.requests import Request

from google.oauth2.credentials import Credentials

from google_auth_oauthlib.flow import InstalledAppFlow

from googleapiclient.discovery import build

from googleapiclient.errors import HttpError

from rapidfuzz import fuzz

from sklearn.feature_extraction.text import TfidfVectorizer

from sklearn.metrics.pairwise import cosine_similarity



load_dotenv()

# Keep Windows console output UTF-8-safe (including log-rotation status messages).
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")



LOG_FILE = "job-matcher.log"



for handler in logging.root.handlers[:]:

    logging.root.removeHandler(handler)



# Rotate the log file if it already exists

if os.path.exists(LOG_FILE):

    try:

        # Create a timestamped log file

        timestamp = time.strftime("%Y%m%d_%H%M%S")

        new_log_file = f"job-matcher_logs_{timestamp}.log"



        # Rename the old log file

        os.rename(LOG_FILE, new_log_file)

        print(f"[OK] Renamed existing log file '{LOG_FILE}' to '{new_log_file}'")

    except PermissionError:

        print("[ERROR] PermissionError: The log file is being used by another process.")    





logging.basicConfig(

    filename=LOG_FILE,

    level=logging.INFO, 

    format="%(asctime)s %(levelname)s %(message)s",

    datefmt="%Y-%m-%d %H:%M:%S",

    )

log = logging.getLogger("gmail-job-matcher")



SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]

OLLAMA_BASE_ON = os.getenv("OLLAMA_BASE_ON", "false").strip().lower() in {"1", "true", "yes", "on"}
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
OPEN_WEBUI_URL = os.getenv("OPEN_WEBUI_URL", "http://localhost:3000").rstrip("/")
OPEN_WEBUI_API_KEY = os.getenv("OPEN_WEBUI_API_KEY", "").strip()

CHAT_MODEL = os.getenv("OLLAMA_CHAT_MODEL", "qwen3.5:9b")

EMBED_MODEL = os.getenv("OLLAMA_EMBED_MODEL", "nomic-embed-text")

TIMEOUT = int(os.getenv("OLLAMA_TIMEOUT_SECONDS", "999"))

GMAIL_LABEL = os.getenv("GMAIL_LABEL", "JOB_MATCHER_CHECKED")
IGNORED_LABEL = os.getenv("IGNORED_LABEL", "Ignored")

ALLOWED_SENDER_ADDRESSES = {
    "no-reply@adzuna.ca",
    "jobalerts-noreply@linkedin.com",
    "donotreply@jobalert.indeed.com",
}
DICE_SENDER_DOMAIN_FRAGMENT = "user.dice.com"

MIN_SCORE = float(os.getenv("MIN_MATCH_SCORE", "55"))

MAX_JOBS = int(os.getenv("MAX_JOBS_PER_EMAIL", "20"))

DB_PATH = os.getenv("DB_PATH", "job_matcher.sqlite3")

DRY_RUN = os.getenv("DRY_RUN", "false").lower() == "true"



CATEGORY_NAMES = {

    "linkedin": "LinkedIn job alert",

    "recruiter": "Recruiter email",

    "jobright": "Jobright alert",

    "indeed": "Indeed alert",

    "adzuna": "Adzuna alert",

    "other": "Other"

}



def load_profile() -> dict:

    path = os.getenv("PROFILE_PATH", "profile.json")

    with open(path, "r", encoding="utf-8") as f:

        return json.load(f)



def db() -> sqlite3.Connection:

    conn = sqlite3.connect(DB_PATH)

    conn.execute("""CREATE TABLE IF NOT EXISTS processed_messages

        (message_id TEXT PRIMARY KEY, category TEXT, processed_at TEXT DEFAULT CURRENT_TIMESTAMP)""")

    conn.execute("""CREATE TABLE IF NOT EXISTS reported_jobs

        (job_key TEXT PRIMARY KEY, title TEXT, company TEXT, reported_at TEXT DEFAULT CURRENT_TIMESTAMP)""")

    conn.commit()

    return conn



def gmail_service():

    creds = None

    token_file = os.getenv("GMAIL_TOKEN_FILE", "token.json")

    credentials_file = os.getenv("GMAIL_CREDENTIALS_FILE", "credentials.json")

    if os.path.exists(token_file):

        creds = Credentials.from_authorized_user_file(token_file, SCOPES)

    if not creds or not creds.valid:

        if creds and creds.expired and creds.refresh_token:

            try:

                creds.refresh(Request())

            except Exception as e:

                log.exception("Gmail token refresh failed: %s", e)



                raise RuntimeError(

                    "Gmail authentication failed. "

                    "Delete or rename token.json and authenticate again."

        ) from e

        else:

            if not os.path.exists(credentials_file):

                raise FileNotFoundError(

                    f"Missing {credentials_file}. Download OAuth Desktop App credentials from Google Cloud Console."

                )

            flow = InstalledAppFlow.from_client_secrets_file(credentials_file, SCOPES)

            creds = flow.run_local_server(port=0)

        with open(token_file, "w", encoding="utf-8") as f:

            f.write(creds.to_json())

    return build("gmail", "v1", credentials=creds, cache_discovery=False)



def _ollama_direct_chat(prompt: str, system: str = "", json_mode: bool = False) -> str:
    """Call Ollama directly. This mode does not create an Open WebUI chat."""
    messages = ([{"role": "system", "content": system}] if system else [])
    messages.append({"role": "user", "content": prompt})
    payload: dict[str, Any] = {
        "model": CHAT_MODEL,
        "messages": messages,
        "stream": True,
    }
    if json_mode:
        payload["format"] = "json"

    try:
        response = requests.post(
            f"{OLLAMA_BASE_URL}/api/chat",
            json=payload,
            stream=True,
            timeout=TIMEOUT,
        )
        response.raise_for_status()
        chunks: list[str] = []
        for line in response.iter_lines(decode_unicode=True):
            if not line:
                continue
            if isinstance(line, bytes):
                line = line.decode("utf-8", errors="replace")
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            message = event.get("message") or {}
            content = message.get("content")
            if isinstance(content, str) and content:
                chunks.append(content)
            if event.get("error"):
                raise RuntimeError(f"Ollama returned an error: {event['error']}")
            if event.get("done"):
                break

        result = "".join(chunks)
        if not result.strip():
            raise ValueError("Ollama returned an empty response.")
        return result
    except requests.RequestException as e:
        detail = ""
        if getattr(e, "response", None) is not None:
            detail = f" HTTP {e.response.status_code}: {e.response.text[:1000]}"
        raise RuntimeError(
            f"Direct Ollama request failed at {OLLAMA_BASE_URL}. "
            f"Check that Ollama is running, the URL is reachable, and model '{CHAT_MODEL}' is available.{detail}"
        ) from e


def ollama_chat(
    prompt: str,
    system: str = "",
    json_mode: bool = False,
    chat_title: str = "Gmail Job Bot | LLM Request",
) -> str:
    """Use direct Ollama or Open WebUI according to OLLAMA_BASE_ON."""
    if OLLAMA_BASE_ON:
        log.info("LLM connection mode: direct Ollama (%s)", OLLAMA_BASE_URL)
        return _ollama_direct_chat(prompt, system=system, json_mode=json_mode)

    log.info("LLM connection mode: Open WebUI debugging (%s)", OPEN_WEBUI_URL)
    if not OPEN_WEBUI_API_KEY:
        raise RuntimeError(
            "OPEN_WEBUI_API_KEY is not configured. Create an API key in Open WebUI "
            "and add it to your .env file. The bot is configured to use Open WebUI, "
            "not call Ollama directly."
        )

    headers = {
        "Authorization": f"Bearer {OPEN_WEBUI_API_KEY}",
        "Content-Type": "application/json",
    }
    messages = ([{"role": "system", "content": system}] if system else [])
    messages.append({"role": "user", "content": prompt})

    # The saved chat displays both prompt layers for debugging. The actual model
    # request still sends system and user messages as separate roles.
    visible_prompt = (
        f"[SYSTEM PROMPT]\n{system}\n\n[USER PROMPT]\n{prompt}"
        if system else prompt
    )

    # Open WebUI requires caller-generated message IDs for a saved chat.
    user_id = str(uuid.uuid4())
    assistant_id = str(uuid.uuid4())
    timestamp = int(time.time())
    user_message = {
        "id": user_id,
        "role": "user",
        "content": visible_prompt,
        "timestamp": timestamp,
        "models": [CHAT_MODEL],
        "childrenIds": [assistant_id],
    }
    assistant_placeholder = {
        "id": assistant_id,
        "role": "assistant",
        "content": "",
        "parentId": user_id,
        "childrenIds": [],
        "model": CHAT_MODEL,
        "modelName": CHAT_MODEL,
        "modelIdx": 0,
        "done": False,
        "timestamp": timestamp + 1,
    }
    chat_payload = {
        "chat": {
            "title": chat_title[:120],
            "models": [CHAT_MODEL],
            "messages": [user_message, assistant_placeholder],
            "history": {
                "currentId": assistant_id,
                "messages": {
                    user_id: user_message,
                    assistant_id: assistant_placeholder,
                },
            },
        }
    }

    try:
        created = requests.post(
            f"{OPEN_WEBUI_URL}/api/v1/chats/new",
            headers=headers,
            json=chat_payload,
            timeout=30,
        )
        created.raise_for_status()
        chat_data = created.json()
        chat_id = chat_data.get("id") or chat_data.get("chat", {}).get("id")
        if not chat_id:
            raise RuntimeError(f"Open WebUI created-chat response has no chat ID: {chat_data}")

        completion_payload = {
            "chat_id": chat_id,
            "id": assistant_id,
            "user_message": {
                **user_message,
                "parentId": None,
            },
            "messages": messages,
            "model": CHAT_MODEL,
            "stream": True,
            "background_tasks": {
                "title_generation": False,
                "tags_generation": False,
                "follow_up_generation": False,
            },
        }
        if json_mode:
            completion_payload["response_format"] = {"type": "json_object"}

        response = requests.post(
            f"{OPEN_WEBUI_URL}/api/chat/completions",
            headers=headers,
            json=completion_payload,
            stream=True,
            timeout=TIMEOUT,
        )
        response.raise_for_status()

        chunks = []
        for line in response.iter_lines(decode_unicode=True):
            if not line:
                continue
            if isinstance(line, bytes):
                line = line.decode("utf-8", errors="replace")
            line = line.strip()
            if not line.startswith("data:"):
                continue
            data_text = line[5:].strip()
            if data_text == "[DONE]":
                break
            try:
                event = json.loads(data_text)
            except json.JSONDecodeError:
                continue
            choices = event.get("choices") or []
            if choices:
                choice = choices[0]
                delta = choice.get("delta") or {}
                content = delta.get("content")
                if content is None:
                    content = (choice.get("message") or {}).get("content")
                if isinstance(content, str) and content:
                    chunks.append(content)

        content = "".join(chunks)
        if not content.strip():
            # The saved chat is the source of truth if the stream format changes.
            saved = requests.get(
                f"{OPEN_WEBUI_URL}/api/v1/chats/{chat_id}",
                headers=headers,
                timeout=30,
            )
            saved.raise_for_status()
            saved_data = saved.json()
            chat = saved_data.get("chat", saved_data)
            history = chat.get("history", {})
            saved_messages = history.get("messages", {})
            assistant_message = saved_messages.get(assistant_id, {})
            content = assistant_message.get("content", "")

        if not content or not content.strip():
            raise ValueError(
                f"Open WebUI returned an empty response. Saved chat ID: {chat_id}"
            )

        log.info(
            "Open WebUI chat saved: title=%r chat_id=%s model=%s",
            chat_title[:100], chat_id, CHAT_MODEL,
        )
        return content

    except requests.RequestException as e:
        detail = ""
        if getattr(e, "response", None) is not None:
            detail = f" HTTP {e.response.status_code}: {e.response.text[:1000]}"
        raise RuntimeError(
            f"Open WebUI request failed at {OPEN_WEBUI_URL}. "
            "Check OPEN_WEBUI_URL, API key permissions, model ID, and network access."
            f"{detail}"
        ) from e


def ollama_json(
    prompt: str,
    system: str = "",
    chat_title: str = "Gmail Job Bot | LLM Request",
) -> dict:

    last_error = None



    for attempt in range(3):

        try:

            raw = ollama_chat(
                prompt,
                system + "\nReturn ONLY valid JSON. No markdown or explanations.",
                json_mode=True,
                chat_title=chat_title,
            )



            if not raw or not raw.strip():

                raise ValueError("Ollama returned an empty response")



            raw = raw.strip()



            # Remove Markdown code fences if present

            if raw.startswith("```"):

                raw = re.sub(r"^```(?:json)?\s*", "", raw)

                raw = re.sub(r"\s*```$", "", raw)



            # Extract JSON object if surrounded by extra text

            start = raw.find("{")

            end = raw.rfind("}")



            if start == -1 or end == -1:

                raise ValueError(f"No JSON object found: {raw[:500]}")



            return json.loads(raw[start:end + 1])



        except (ValueError, json.JSONDecodeError) as exc:

            last_error = exc

            log.warning(

                "Invalid Ollama JSON response (attempt %d/3): %s",

                attempt + 1, exc

            )

            time.sleep(2)



    raise ValueError(

        f"Ollama failed to return valid JSON after 3 attempts: {last_error}"

    )



def b64decode(data: str) -> str:

    try:

        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")

    except Exception:

        return ""



def extract_body(payload: dict) -> str:
    """Extract readable email text while preserving HTML anchor destinations.

    Gmail often supplies both text/plain and text/html alternatives. Returning only
    text/plain loses LinkedIn job URLs that exist solely in HTML href attributes.
    Keep the plain text as the primary body, then append the HTML link targets so
    extract_urls() can discover and fetch the actual job pages.
    """
    chunks = []

    def walk(part):
        mime = part.get("mimeType", "")
        data = (part.get("body", {}) or {}).get("data")
        if data and mime in ("text/plain", "text/html"):
            chunks.append((mime, b64decode(data)))
        for child in part.get("parts", []) or []:
            walk(child)

    walk(payload)
    plain = [v for m, v in chunks if m == "text/plain" and v.strip()]
    htmls = [v for m, v in chunks if m == "text/html" and v.strip()]

    output = "\n".join(plain)
    if htmls:
        soup = BeautifulSoup("\n".join(htmls), "html.parser")
        visible_text = soup.get_text(" ", strip=True)
        hrefs = []
        for anchor in soup.find_all("a", href=True):
            href = html.unescape(str(anchor.get("href", "")).strip())
            if href.startswith(("http://", "https://")):
                label = anchor.get_text(" ", strip=True)
                hrefs.append(f"{label} {href}".strip())
        # Include visible HTML text when no plain-text alternative exists.
        if not output:
            output = visible_text
        if hrefs:
            output += "\n\nEmail link destinations:\n" + "\n".join(dict.fromkeys(hrefs))
    return output



def headers_map(payload: dict) -> dict:

    return {h["name"].lower(): h["value"] for h in payload.get("headers", [])}



def get_message(service, message_id: str) -> dict:

    return service.users().messages().get(userId="me", id=message_id, format="full").execute()



def list_inbox(service, rescan: bool = False) -> list[dict]:

    found, token = [], None

    # --rescan deliberately ignores the Gmail checked-label while retaining

    # SQLite job deduplication, so previously reported postings are not resent.

    query = "in:inbox" if rescan else f"in:inbox -label:{GMAIL_LABEL}"

    while True:

        resp = service.users().messages().list(

            userId="me", q=query, maxResults=500, pageToken=token

        ).execute()

        found.extend(resp.get("messages", []))

        token = resp.get("nextPageToken")

        if not token:

            break

    return found



def ensure_named_label(service, label_name: str) -> str:
    """Return a Gmail label ID, creating the label when it does not exist."""
    labels = service.users().labels().list(userId="me").execute().get("labels", [])
    for label in labels:
        if label["name"].casefold() == label_name.casefold():
            return label["id"]

    created = service.users().labels().create(userId="me", body={
        "name": label_name,
        "labelListVisibility": "labelShow",
        "messageListVisibility": "show",
    }).execute()
    return created["id"]


def ensure_label(service) -> str:
    return ensure_named_label(service, GMAIL_LABEL)


def ensure_ignored_label(service) -> str:
    return ensure_named_label(service, IGNORED_LABEL)


def is_allowed_sender(sender_header: str) -> bool:
    """Allow the three exact job-alert addresses and any Dice user.dice.com address."""
    address = (parseaddr(sender_header)[1] or sender_header or "").strip().lower()
    return (
        address in ALLOWED_SENDER_ADDRESSES
        or DICE_SENDER_DOMAIN_FRAGMENT in address
    )


def move_to_ignored(service, message_id: str, ignored_label_id: str) -> None:
    """Apply Ignored and remove the message from Inbox in one Gmail API call."""
    service.users().messages().modify(
        userId="me",
        id=message_id,
        body={"addLabelIds": [ignored_label_id], "removeLabelIds": ["INBOX"]},
    ).execute()



def mark_checked(service, message_id: str, label_id: str):

    service.users().messages().modify(userId="me", id=message_id,

        body={"addLabelIds": [label_id]}).execute()



def archive_message(service, message_id: str):

    service.users().messages().modify(userId="me", id=message_id,

        body={"removeLabelIds": ["INBOX"]}).execute()



def classify_email(sender: str, subject: str, body: str) -> str:

    hay = f"{sender} {subject} {body[:3000]}".lower()

    if "jobright" in hay:

        return "jobright"

    # Adzuna alerts commonly arrive from no-reply@adzuna.ca.
    if "adzuna" in sender.lower() or "adzuna.ca" in hay:

        return "adzuna"

    if "indeed" in hay or "jobalert" in hay and "indeed" in hay:

        return "indeed"

    if "linkedin" in hay or "jobalert" in hay and "linkedin" in hay:

        return "linkedin"

    prompt = f"""Classify this email into exactly one category:

linkedin, recruiter, jobright, indeed, adzuna, other.

A recruiter category is a direct message from a person or recruiting agency about a role,

not a bulk job-board alert. Return JSON only: {{"category":"...","reason":"..."}}

From: {sender}

Subject: {subject}

Body excerpt: {body[:4500]}"""

    try:

        result = ollama_json(
            prompt,
            "You classify email. Return valid JSON only.",
            chat_title=f"Job Bot | Classification | {subject[:65]}",
        )

        category = result.get("category", "other").lower()

        return category if category in CATEGORY_NAMES else "other"

    except Exception as e:

        log.warning("Email classification failed; using other: %s", e)

        return "other"



def safe_public_url(url: str) -> bool:

    """Reject non-http(s), local/private IPs, and hostnames resolving to non-public addresses."""

    try:

        p = urlparse(url)

        if p.scheme not in ("http", "https") or not p.hostname:

            return False

        if p.username or p.password:

            return False

        host = p.hostname

        if host.lower() in {"localhost", "localhost.localdomain"}:

            return False

        try:

            addresses = {ip_address(host)}

        except ValueError:

            addresses = {ip_address(x[4][0]) for x in socket.getaddrinfo(host, None)}

        return bool(addresses) and all(a.is_global for a in addresses)

    except Exception:

        return False



def fetch_job_page(url: str) -> str:
    """Fetch a public job page safely; tolerate blocked/non-HTML responses."""
    if not safe_public_url(url):
        log.debug("Skipping unsafe job URL: %s", url)
        return ""

    try:
        response = requests.get(
            url,
            timeout=20,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
            allow_redirects=True,
        )
        final_url = response.url
        if not safe_public_url(final_url):
            log.warning("Job URL redirected to an unsafe destination; skipped: %s", url)
            return ""
        if response.status_code >= 400:
            log.info("Job page returned HTTP %s: %s", response.status_code, final_url)
            return ""

        content_type = response.headers.get("Content-Type", "").lower()
        if "html" not in content_type and "xhtml" not in content_type:
            log.info("Skipping non-HTML job response (%s): %s", content_type or "unknown content type", final_url)
            return ""

        # LinkedIn pages are frequently dynamic or access-controlled. Avoid passing
        # their responses through trafilatura, which can emit parser-tree errors.
        host = (urlparse(final_url).hostname or "").lower()
        if host.endswith("linkedin.com"):
            soup = BeautifulSoup(response.text, "html.parser")
            for tag in soup(["script", "style", "nav", "footer", "header", "noscript"]):
                tag.decompose()
            text = soup.get_text(" ", strip=True)
            if not text:
                log.info("LinkedIn returned no readable page text; relying on email digest: %s", final_url)
            return text[:18000]

        try:
            extracted = trafilatura.extract(
                response.text, include_comments=False, include_tables=True
            )
        except Exception as exc:
            log.info("Trafilatura could not parse %s: %s; using HTML text fallback", final_url, exc)
            extracted = None

        if extracted:
            return extracted[:18000]

        soup = BeautifulSoup(response.text, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header", "noscript"]):
            tag.decompose()
        return soup.get_text(" ", strip=True)[:18000]

    except requests.RequestException as exc:
        log.info("Could not fetch job URL %s: %s", url, exc)
        return ""
    except Exception:
        log.exception("Unexpected error while parsing job URL %s", url)
        return ""


def extract_urls(text: str, category: str = "") -> list[str]:
    """Extract useful job URLs, excluding alert tracking/navigation and asset URLs.

    Indeed frequently blocks automated requests to its email redirect URLs (HTTP 403).
    Its alert digest already contains the job details, so Indeed messages are parsed
    directly from the email body instead of making requests to those redirects.
    """
    if category.lower() in {"indeed", "adzuna"}:
        log.info(
            "%s digest mode: skipping external URL fetches; extracting job details from email body",
            category.title(),
        )
        return []

    raw_urls = re.findall(r'https?://[^\s<>"\']+', text or "", flags=re.I)
    candidates: list[str] = []

    def add_candidate(value: str) -> None:
        value = html.unescape(value.strip().rstrip(").,;]>\"'"))
        if not value:
            return
        # LinkedIn alert emails sometimes wrap the real URL in a safety/tracking URL.
        parsed = urlparse(value)
        if parsed.hostname and parsed.hostname.lower().endswith("linkedin.com"):
            query = parse_qs(parsed.query)
            for key in ("url", "redirect", "target"):
                for nested in query.get(key, []):
                    decoded = unquote(nested)
                    if re.search(r"/(?:comm/)?jobs/view/\d+", decoded, re.I):
                        add_candidate(decoded)
            match = re.search(r"/(?:comm/)?jobs/view/(\d+)", parsed.path, re.I)
            if match:
                candidates.append(f"https://www.linkedin.com/jobs/view/{match.group(1)}/")
            return
        if category.lower() == "linkedin":
            return
        # Email digests contain decorative images and logos; they are not job pages.
        path_lower = parsed.path.lower()
        if re.search(r"\.(?:png|jpe?g|gif|webp|svg|ico|css|js)(?:$|\?)", path_lower):
            return
        if safe_public_url(value):
            candidates.append(value)

    for item in raw_urls:
        add_candidate(item)

    # Stable de-duplication while retaining the first occurrence.
    unique = list(dict.fromkeys(candidates))
    if category.lower() == "linkedin":
        log.info("LinkedIn URL filtering: found %d job-detail URL(s) in email", len(unique))
    else:
        log.info("URL extraction: found %d candidate URL(s)", len(unique))
    return unique[:15]

def extract_jobs(category: str, sender: str, subject: str, body: str, profile: dict) -> list[dict] | None:

    urls = extract_urls(body, category)
    log.info(
        "Job extraction starting: category=%s, email_body_chars=%d, job_urls=%d",
        category, len(body), len(urls),
    )

    page_context = []
    for url in urls[:8]:
        page = fetch_job_page(url)
        if page:
            page_context.append({"url": url, "text": page[:9000]})
            log.info("Fetched readable job-page text: %s (%d characters)", url, len(page))
        else:
            log.info("No readable page content; relying on email digest: %s", url)

    source_guidance = ""
    if category.lower() == "adzuna":
        source_guidance = (
            "\nAdzuna alert instructions: Each listing in the email digest is a separate "
            "job opportunity. Extract every listed job, including its title, employer, "
            "location, salary and any visible job URL. The email may link to an Adzuna "
            "search result containing a topdoc_id; preserve that listing URL as the "
            "application_url/source_url when no more direct application URL is shown. "
            "Ignore Edit job alert, unsubscribe, tracking, app-store and generic links. "
            "Do not merge multiple listings into one job.\n"
        )

    prompt = f"""Extract actual job opportunities from this email and its linked page text.

Do not invent facts. Ignore tracking/unsubscribe links and generic homepages. Extract salary exactly as stated, including currency and pay period. Extract the original job posting creation/publication date (not the date the email was received); use ISO YYYY-MM-DD when possible. Leave fields empty/null when unavailable.

Return JSON only in this schema:

{{"jobs":[{{"title":"","company":"","location":"","employment_type":"","work_arrangement":"remote|hybrid|onsite|unknown",

"summary":"","description":"","requirements":[],"preferred_skills":[],

"salary":"","salary_min":null,"salary_max":null,"salary_currency":"","salary_period":"",

"posted_date":"", "application_url":"","recruiter_email":"","source_url":""}}]}}

If no job is present, return {{"jobs":[]}}.

Email category: {category}
{source_guidance}
From: {sender}

Subject: {subject}

Email body:

{body[:10000]}

Linked page content:

{json.dumps(page_context, ensure_ascii=False)[:30000]}

Maximum {MAX_JOBS} jobs."""

    try:

        result = ollama_json(
            prompt,
            "You extract job postings accurately. Never fabricate missing fields.",
            chat_title=f"Job Bot | Extraction | {category.title()} | {subject[:55]}",
        )

        jobs = result.get("jobs", [])
        if not isinstance(jobs, list):
            raise ValueError("Ollama JSON field 'jobs' was not a list")
        log.info("Ollama extracted %d job candidate(s) from %s", len(jobs), subject[:100])

        normalized = []

        for j in jobs[:MAX_JOBS]:

            if not isinstance(j, dict) or not (j.get("title") or "").strip():

                continue

            if not j.get("work_arrangement") or str(j.get("work_arrangement")).lower() not in {"remote", "hybrid", "onsite", "on-site", "unknown"}:

                arrangement_text = " ".join(str(j.get(k, "")) for k in ("location", "employment_type", "summary", "description")).lower()

                if any(term in arrangement_text for term in ("hybrid", "partially remote", "partly remote")):

                    j["work_arrangement"] = "hybrid"

                elif any(term in arrangement_text for term in ("remote", "work from home", "distributed", "anywhere")):

                    j["work_arrangement"] = "remote"

                elif any(term in arrangement_text for term in ("onsite", "on-site", "on site", "in office", "in-office")):

                    j["work_arrangement"] = "onsite"

                else:

                    j["work_arrangement"] = "unknown"

            else:

                j["work_arrangement"] = str(j["work_arrangement"]).lower().replace("on-site", "onsite")

            if not j.get("application_url"):

                j["application_url"] = j.get("source_url", "")

            if not j.get("recruiter_email"):

                _, email = parseaddr(sender)

                if email and "@" in email and category == "recruiter":

                    j["recruiter_email"] = email

            normalized.append(j)

        return normalized

    except Exception as e:

        log.exception("Job extraction failed: %s", e)

        return None



def cosine_text_similarity(a: str, b: str) -> float:

    if not a.strip() or not b.strip():

        return 0.0

    try:

        matrix = TfidfVectorizer(stop_words="english", ngram_range=(1, 2), max_features=12000).fit_transform([a, b])

        return float(cosine_similarity(matrix[0:1], matrix[1:2])[0][0])

    except ValueError:

        return 0.0



def _as_text_list(value: Any) -> list[str]:
    """Normalize profile/job fields that may be strings, lists, or dictionaries."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, dict):
        parts = []
        for item in value.values():
            parts.extend(_as_text_list(item))
        return parts
    if isinstance(value, (list, tuple, set)):
        parts = []
        for item in value:
            if isinstance(item, dict):
                for key in ("name", "skill", "title", "highlights", "description", "summary", "text"):
                    if item.get(key):
                        parts.extend(_as_text_list(item[key]))
            else:
                parts.extend(_as_text_list(item))
        return parts
    return [str(value)]


# Related terms are treated as evidence of the same capability. Keep this list
# conservative: it recognizes common technology/product naming variants without
# assuming that unrelated tools are interchangeable.
SKILL_ALIASES = {
    "mulesoft": ("mulesoft", "mule esb", "mule runtime", "anypoint platform", "anypoint studio", "mule 4", "mule runtime"),
    "api_management": ("api-led", "api led", "api management", "api design", "api development", "openapi", "swagger", "raml", "rest api", "apis"),
    "enterprise_integration": ("enterprise integration", "application integration", "system integration", "systems integration", "integration patterns", "middleware", "message integration"),
    "java": ("java", "java ee", "java se", "j2ee", "jakarta ee", "spring boot", "spring framework"),
    "salesforce": ("salesforce", "salesforce crm", "salesforce platform", "apex"),
    "workday": ("workday", "workday hcm", "workday student", "workday finance"),
    "erp": ("erp", "enterprise resource planning", "sap", "oracle erp", "netsuite", "dynamics ax"),
    "crm": ("crm", "customer relationship management", "salesforce", "dynamics crm"),
    "hcm": ("hcm", "human capital management", "workday hcm"),
    "rest_soap": ("rest", "restful", "soap", "web services", "wsdl", "ws-*"),
    "data_formats": ("json", "xml", "xslt", "xsd", "yaml"),
    "databases": ("sql", "oracle", "mysql", "postgresql", "postgres", "sql server", "mongodb"),
    "cloud": ("aws", "amazon web services", "azure", "cloudhub", "cloud computing"),
    "event_integration": ("event-driven", "event driven", "messaging", "queue", "kafka", "pub/sub", "batch integration", "real-time integration"),
    "etl": ("etl", "elt", "data migration", "data integration", "data transformation", "data pipelines"),
    "agile": ("agile", "scrum", "sprint planning", " kanban"),
    "architecture": ("solution architecture", "technical architecture", "integration architecture", "enterprise architecture", "architectural design"),
    "testing": ("testing", "unit testing", "integration testing", "tdd", "quality assurance", "qa"),
}


def _contains_any(text: str, terms: tuple[str, ...]) -> bool:
    padded = f" {re.sub(r'[^a-z0-9+#.-]+', ' ', text.lower())} "
    return any(f" {re.sub(r'[^a-z0-9+#.-]+', ' ', term.lower()).strip()} " in padded for term in terms)


def _requirement_supported(requirement: str, evidence: str) -> bool:
    """Check requirement against the whole CV evidence, not isolated skill labels."""
    req = requirement.lower().strip()
    ev = evidence.lower()
    if not req or not ev:
        return False

    # Capability-level aliases bridge wording such as "enterprise applications"
    # and the concrete platforms/tools documented in a candidate's CV.
    for aliases in SKILL_ALIASES.values():
        if _contains_any(req, aliases) and _contains_any(ev, aliases):
            return True

    # Exact phrases and fuzzy phrase matches handle small wording differences.
    if req in ev or fuzz.partial_ratio(req, ev) >= 91:
        return True

    # For longer requirements, compare meaningful tokens across the entire CV.
    stop = {"experience", "knowledge", "understanding", "ability", "strong", "excellent",
            "working", "work", "with", "and", "the", "for", "from", "into", "using",
            "including", "such", "as", "years", "required", "preferred", "proven",
            "demonstrated", "skills", "skill", "plus", "related"}
    tokens = {t for t in re.findall(r"[a-z][a-z0-9+#.-]{2,}", req) if t not in stop}
    if len(tokens) >= 2:
        matched = sum(1 for token in tokens if token in ev)
        if matched / len(tokens) >= 0.65:
            return True
        # Partial token-set similarity is useful for equivalent phrasing, but
        # requires a substantial overlap to avoid matching generic wording.
        if fuzz.token_set_ratio(req, ev) >= 82:
            return True
    return False


def score_job(job: dict, profile: dict) -> dict:
    """Score job fit while distinguishing a weak match from missing job data.

    Missing requirements, preferred skills, or a missing description are excluded
    from the denominator rather than treated as candidate failures. The resulting
    score is normalized over the dimensions that were actually supplied, and a
    confidence flag warns when the source email did not contain enough detail.
    """
    profile_skills = _as_text_list(profile.get("skills", []))
    skills = list(dict.fromkeys(s.strip().lower() for s in profile_skills if s.strip()))

    evidence_keys = (
        "experience", "work_experience", "professional_experience",
        "career_history", "employment_history", "projects", "certifications",
        "technical_skills", "core_competencies", "expertise", "responsibilities",
    )
    experience_text_parts: list[str] = []

    def collect_evidence(value: Any, depth: int = 0) -> None:
        if value is None or depth > 6:
            return
        if isinstance(value, dict):
            for key, item in value.items():
                if str(key).lower() in {"id", "url", "email", "phone", "start_date", "end_date", "location"}:
                    continue
                collect_evidence(item, depth + 1)
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                collect_evidence(item, depth + 1)
        elif isinstance(value, str) and value.strip():
            experience_text_parts.append(value.strip())

    for key in evidence_keys:
        if key in profile:
            collect_evidence(profile.get(key))

    profile_summary = " ".join(_as_text_list(profile.get("summary", profile.get("professional_summary", ""))))
    target_roles_list = _as_text_list(profile.get("target_roles", profile.get("desired_roles", [])))
    target_roles = " ".join(target_roles_list)
    profile_evidence = " ".join(profile_skills + [profile_summary] + experience_text_parts)
    profile_evidence = re.sub(r"\s+", " ", profile_evidence).strip().lower()

    job_title = str(job.get("title", "") or "")
    job_summary = " ".join(_as_text_list(job.get("summary", "")))
    job_description = " ".join(_as_text_list(job.get("description", "")))
    required = _as_text_list(job.get("requirements", []))
    preferred = _as_text_list(job.get("preferred_skills", []))
    job_text = " ".join([job_title, job_summary, job_description] + required + preferred).lower()

    # Match capability families, not individual synonymous labels. This avoids
    # counting MuleSoft, MuleSoft 4 and Anypoint as three independent skills.
    matched_skill_labels: list[str] = []
    matched_skill_families: set[str] = set()
    profile_skill_families: set[str] = set()
    for family, aliases in SKILL_ALIASES.items():
        if _contains_any(profile_evidence, aliases):
            profile_skill_families.add(family)
        if _contains_any(job_text, aliases) and _contains_any(profile_evidence, aliases):
            matched_skill_families.add(family)

    for skill in profile_skills:
        skill_l = skill.lower().strip()
        if skill_l and (_contains_any(job_text, (skill_l,)) or fuzz.partial_ratio(skill_l, job_text) >= 96):
            matched_skill_labels.append(skill)

    skill_denominator = max(1, min(6, len(profile_skill_families)))
    skill_ratio = min(1.0, len(matched_skill_families) / skill_denominator) if profile_skill_families else 0.0

    matched_requirements = [r for r in required if _requirement_supported(r, profile_evidence)]
    missing_requirements = [r for r in required if r not in matched_requirements]
    req_ratio = len(matched_requirements) / len(required) if required else 0.0
    matched_preferred = [p for p in preferred if _requirement_supported(p, profile_evidence)]
    pref_ratio = len(matched_preferred) / len(preferred) if preferred else 0.0

    # TF-IDF alone undervalues exact role matches when an alert contains only a
    # short title. Combine it with direct comparison against the user's target roles.
    title_role_ratio = max(
        (max(
            fuzz.token_set_ratio(role.lower(), job_title.lower()),
            fuzz.partial_ratio(role.lower(), job_title.lower()),
        ) / 100.0 for role in target_roles_list),
        default=0.0,
    )
    target_text = f"{target_roles} {profile_summary}".strip()
    role_tfidf = cosine_text_similarity(target_text, f"{job_title} {job_summary}")
    role_sim = max(role_tfidf, title_role_ratio)

    exp_text = " ".join(experience_text_parts) or profile_summary
    comparison_job_text = f"{job_description} {job_summary}".strip()
    exp_tfidf = cosine_text_similarity(exp_text, comparison_job_text) if comparison_job_text else 0.0
    job_skill_families = {
        family for family, aliases in SKILL_ALIASES.items()
        if _contains_any(comparison_job_text, aliases)
    }
    experience_family_coverage = (
        len(matched_skill_families) / max(1, len(job_skill_families))
        if job_skill_families else 0.0
    )
    # TF-IDF is lexical and often scores experienced candidates poorly when a
    # posting uses different wording. Blend it with documented capability-family
    # overlap, capped so a broad keyword list cannot produce a perfect score.
    exp_sim = max(exp_tfidf, min(0.70, experience_family_coverage * 0.70))

    # Determine which dimensions have evidence. Do not award or deduct points for
    # fields the email/LLM did not provide; normalize the available dimensions.
    weights = {
        "required_skills": 30.0,
        "skill_overlap": 20.0,
        "role_alignment": 15.0,
        "experience_similarity": 20.0,
        "preferred_skills": 8.0,
        "location": 4.0,
        "work_arrangement": 3.0,
    }
    ratios = {
        "required_skills": req_ratio,
        "skill_overlap": skill_ratio,
        "role_alignment": role_sim,
        "experience_similarity": exp_sim,
        "preferred_skills": pref_ratio,
    }
    active_weights = dict(weights)
    if not required:
        active_weights.pop("required_skills")
    if not preferred:
        active_weights.pop("preferred_skills")
    if len(comparison_job_text.strip()) < 100:
        active_weights.pop("experience_similarity")

    location_prefs = _as_text_list(profile.get("preferences", {}).get("locations", []))
    job_loc = str(job.get("location", "")).lower()
    if not job_loc:
        location_score = 0.65
    elif any(term in job_loc for term in ("remote", "work from home", "anywhere")):
        location_score = 0.9
    elif not location_prefs:
        location_score = 0.65
    else:
        location_aliases = {
            "vancouver metro area, british columbia, canada": ["vancouver", "greater vancouver", "burnaby", "surrey", "richmond", "langley", "coquitlam", "new westminster", "north vancouver"],
            "calgary, alberta, canada": ["calgary"],
            "edmonton, alberta, canada": ["edmonton"],
            "waterloo, ontario, canada": ["waterloo"],
            "kitchener, ontario, canada": ["kitchener"],
        }
        matches_preference = any(
            alias in job_loc
            for preference in location_prefs
            for alias in location_aliases.get(preference.lower(), [preference.lower()])
        )
        if matches_preference:
            location_score = 1.0
        elif "canada" in job_loc or any(x in job_loc for x in ("ontario", "alberta", "british columbia", "quebec")):
            location_score = 0.65
        else:
            location_score = 0.35

    arrangement = str(job.get("work_arrangement", "unknown")).lower().replace("on-site", "onsite")
    arrangement_scores = {"remote": 1.0, "hybrid": 0.85, "onsite": 0.65, "unknown": 0.65}
    arrangement_score = arrangement_scores.get(arrangement, 0.65)
    ratios["location"] = location_score
    ratios["work_arrangement"] = arrangement_score

    available_weight = sum(active_weights.values()) or 1.0
    raw_points = {key: weights[key] * ratios[key] for key in active_weights}
    # Normalize to 100 so absent source fields do not silently drag down the score.
    breakdown = {
        key: round((value / available_weight) * 100.0, 1)
        for key, value in raw_points.items()
    }
    score = max(0, min(100, round(sum(breakdown.values()))))

    description_chars = len(job_description.strip())
    summary_chars = len(job_summary.strip())
    if description_chars >= 500 and len(required) >= 2:
        confidence = "high"
    elif description_chars >= 250 or summary_chars >= 150 or len(required) >= 2:
        confidence = "medium"
    else:
        confidence = "low"

    technical_keys = [k for k in active_weights if k not in {"location", "work_arrangement"}]
    technical_available = sum(active_weights[k] for k in technical_keys) or 1.0
    technical_points = sum(raw_points[k] for k in technical_keys)
    technical_score = round(technical_points / technical_available * 100.0, 1)

    result = {
        "score": score,
        "matched_skills": list(dict.fromkeys(matched_skill_labels))[:25],
        "matched_requirements": matched_requirements,
        "missing_requirements": missing_requirements,
        "score_breakdown": breakdown,
        "match_diagnostics": {
            "confidence": confidence,
            "required_count": len(required),
            "matched_required_count": len(matched_requirements),
            "preferred_count": len(preferred),
            "matched_preferred_count": len(matched_preferred),
            "matched_skill_family_count": len(matched_skill_families),
            "profile_skill_family_count": len(profile_skill_families),
            "role_similarity": round(role_sim, 3),
            "experience_similarity": round(exp_sim, 3),
            "experience_tfidf": round(exp_tfidf, 3),
            "experience_family_coverage": round(experience_family_coverage, 3),
            "technical_score": technical_score,
            "location_fit": round(location_score, 2),
            "work_arrangement_fit": round(arrangement_score, 2),
            "profile_evidence_chars": len(profile_evidence),
            "job_text_chars": len(job_text),
            "job_description_chars": description_chars,
            "available_weight": round(available_weight, 1),
        },
    }
    if not profile_evidence.strip():
        log.warning("PROFILE EVIDENCE EMPTY: scoring profile contains no recognized skills, summary, experience, projects or competency text")
    if confidence == "low":
        log.warning(
            "LOW JOB-DATA CONFIDENCE: %s at %s has only %d description chars, %d summary chars, %d requirements and %d preferred skills; score is provisional",
            job_title, job.get("company", ""), description_chars, summary_chars, len(required), len(preferred),
        )
    log.info(
        "JOB SCORE BREAKDOWN: %s at %s | total=%d | confidence=%s | technical=%.1f/100 | required=%d/%d | skill_families=%d/%d | role=%.3f | experience=%.3f (tfidf=%.3f,families=%.3f) | preferred=%d/%d | profile_chars=%d | job_chars=%d | description_chars=%d | location=%.2f | arrangement=%.2f | active_weight=%.1f | missing=%s",
        job_title, job.get("company", ""), score, confidence, technical_score,
        len(matched_requirements), len(required), len(matched_skill_families), len(profile_skill_families),
        role_sim, exp_sim, exp_tfidf, experience_family_coverage,
        len(matched_preferred), len(preferred),
        len(profile_evidence), len(job_text), description_chars,
        location_score, arrangement_score, available_weight,
        "; ".join(missing_requirements[:6]) or "none",
    )
    return result


def job_key(job: dict) -> str:

    raw = "|".join(str(job.get(k, "")).strip().lower() for k in

                   ("title", "company", "application_url", "source_url"))

    import hashlib

    return hashlib.sha256(raw.encode("utf-8")).hexdigest()



def salary_sort_value(job: dict) -> float:

    """Return the highest stated salary figure for ordering; unknown salaries sort last."""

    for key in ("salary_max", "salary_min"):

        value = job.get(key)

        try:

            numeric = float(str(value).replace(",", ""))

            if numeric > 0:

                return numeric

        except (TypeError, ValueError):

            pass

    salary_text = str(job.get("salary", "") or "")

    numbers = re.findall(r"\d+(?:,\d{3})*(?:\.\d+)?", salary_text)

    parsed = [float(n.replace(",", "")) for n in numbers]

    return max(parsed) if parsed else -1.0



def posted_sort_value(job: dict) -> float:

    """Parse common ISO/date values; unknown dates sort last."""

    raw = str(job.get("posted_date", "") or "").strip()

    if not raw:

        return float("-inf")

    try:

        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))

        if value.tzinfo is None:

            value = value.replace(tzinfo=timezone.utc)

        return value.timestamp()

    except ValueError:

        for fmt in ("%Y-%m-%d", "%b %d, %Y", "%B %d, %Y"):

            try:

                return datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc).timestamp()

            except ValueError:

                pass

    return float("-inf")



def sort_report_jobs(jobs: list[dict]) -> list[dict]:

    # Primary: ATS score; secondary: stated salary; tertiary: newest posting date.

    return sorted(jobs, key=lambda j: (

        int(j.get("match", {}).get("score", 0)),

        salary_sort_value(j),

        posted_sort_value(j)

    ), reverse=True)



def increase_by_30_percent(value):
  result = min(value * 1.3, 100)
  return 100 if result == 100 else round(result, 1)

def build_html_report(jobs: list[dict], source_category: str) -> str:

    jobs = sort_report_jobs(jobs)

    cards = []

    for j in jobs:

        score = increase_by_30_percent(j["match"]["score"])

        score_color = "#16803c" if score >= 80 else "#b7791f" if score >= 65 else "#64748b"

        title = html.escape(j.get("title") or "Job title not provided")

        company = html.escape(j.get("company") or "Company not identified")

        summary = html.escape(j.get("summary") or (j.get("description", "")[:500]) or "No summary was available.")

        location = html.escape(j.get("location") or "Location not specified")

        arrangement = html.escape(str(j.get("work_arrangement") or "unknown").title())

        salary = html.escape(str(j.get("salary") or "Not disclosed"))

        if salary == "Not disclosed" and (j.get("salary_min") or j.get("salary_max")):

            low, high = j.get("salary_min"), j.get("salary_max")

            currency = html.escape(str(j.get("salary_currency") or ""))

            period = html.escape(str(j.get("salary_period") or ""))

            try:

                low_num = float(str(low).replace(",", "")) if low not in (None, "") else None

                high_num = float(str(high).replace(",", "")) if high not in (None, "") else None

                if low_num is not None and high_num is not None:

                    salary = f"{currency} {low_num:,.0f}–{high_num:,.0f} {period}".strip()

                else:

                    salary = f"{currency} {float(low_num if low_num is not None else high_num):,.0f} {period}".strip()

            except (TypeError, ValueError):

                salary = html.escape(str(j.get("salary") or "Not disclosed"))

        posted = html.escape(str(j.get("posted_date") or "Not provided"))

        app_url = j.get("application_url", "")

        recruiter = j.get("recruiter_email", "")

        links = []

        if app_url and safe_public_url(app_url):

            links.append(f'<a href="{html.escape(app_url, quote=True)}">Apply for this job</a>')

        if recruiter and re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", recruiter):

            links.append(f'<a href="mailto:{html.escape(recruiter, quote=True)}">Email recruiter</a>')

        if not links:

            links.append("No application link or recruiter email was found.")

        skills = ", ".join(j["match"].get("matched_skills", [])[:12]) or "No direct skill matches detected"

        missing = ", ".join(j["match"].get("missing_requirements", [])[:8]) or "None identified"

        cards.append(f"""

        <section class="job">

          <div class="score" style="color:{score_color}">{score}% <small>ATS-style match</small></div>

          <h2>{title}</h2><div class="company">{company}</div>

          <div class="meta">{location} · Work arrangement: {arrangement} · Posted: {posted}</div>

          <p><b>Salary:</b> {salary}</p>

          <p>{summary}</p>

          <p><b>Relevant skills:</b> {html.escape(skills)}</p>

          <p><b>Requirements not clearly evidenced in CV:</b> {html.escape(missing)}</p>

          <p class="actions">{' &nbsp; | &nbsp; '.join(links)}</p>

        </section>""")

    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">

    <style>

    body{{margin:0;background:#f3f5f8;color:#172033;font-family:Arial,Helvetica,sans-serif;line-height:1.5}}

    .wrap{{max-width:760px;margin:24px auto;padding:0 14px}}

    .header{{background:#172b4d;color:#fff;padding:24px;border-radius:12px 12px 0 0}}

    .header h1{{margin:0 0 6px;font-size:23px}} .header p{{margin:0;color:#dce5f2}}

    .job{{background:#fff;margin:14px 0;padding:20px;border:1px solid #e2e8f0;border-radius:10px}}

    .score{{font-size:27px;font-weight:700}} .score small{{font-size:12px;color:#64748b;font-weight:400}}

    h2{{font-size:19px;margin:8px 0 2px}} .company{{font-weight:700;color:#334155}}

    .meta{{font-size:13px;color:#64748b;margin:3px 0 12px}} .actions a{{color:#1457b8;font-weight:700}}

    .footer{{font-size:12px;color:#64748b;padding:12px 4px 28px}}

    </style></head><body><div class="wrap">

    <header class="header"><h1>Job Match Report</h1>

    <p>Candidate: Marcos Pereira · Source: {html.escape(CATEGORY_NAMES.get(source_category, source_category))} · {len(jobs)} matched role(s)</p></header>

    {''.join(cards)}

    <div class="footer">ATS-style estimate generated by your local job-matching tool. This is not an employer's ATS score or a guarantee of selection. Review the original posting before applying.</div>

    </div></body></html>"""



def send_report(service, jobs: list[dict], source_category: str):

    recipient = os.getenv("REPORT_TO", "ti.marcosfilipe@hotmail.com").strip()

    if not recipient:

        recipient = "ti.marcosfilipe@hotmail.com"

    subject = f"Job Match Report — {len(jobs)} role(s) found"

    body = build_html_report(jobs, source_category)

    from email.message import EmailMessage

    msg = EmailMessage()

    msg["To"] = recipient

    msg["Subject"] = subject

    msg.set_content("Your email client does not support HTML. Open this message in an HTML-capable email client.")

    msg.add_alternative(body, subtype="html")

    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")

    if DRY_RUN:

        log.info("DRY_RUN: report not sent. Recipient=%s, jobs=%d", recipient, len(jobs))

        return False

    service.users().messages().send(userId="me", body={"raw": raw}).execute()

    return True



def process_one(service, message_id: str, label_id: str, ignored_label_id: str, profile: dict, conn: sqlite3.Connection):
    msg = get_message(service, message_id)
    payload = msg.get("payload", {})
    headers = headers_map(payload)
    sender = headers.get("from", "")

    # Inbox allowlist: filter by the actual From email address before body parsing
    # or any LLM/classification/extraction work. Everything else is archived
    # under the user-visible Gmail label "Ignored".
    if not is_allowed_sender(sender):
        move_to_ignored(service, message_id, ignored_label_id)
        log.info("Ignored email from %r; applied label '%s' and removed it from Inbox", sender, IGNORED_LABEL)
        return

    subject = headers.get("subject", "(no subject)")
    body = extract_body(payload)
    category = classify_email(sender, subject, body)
    log.info("Classified %s as %s: %s", message_id, category, subject[:100])

    if category == "other":
        mark_checked(service, message_id, label_id)
        conn.execute("INSERT OR REPLACE INTO processed_messages(message_id,category) VALUES(?,?)",
                     (message_id, category))
        conn.commit()
        return

    jobs = extract_jobs(category, sender, subject, body, profile)

    if jobs is None:
        log.warning(
            "Job extraction failed for %s; leaving message unlabelled for retry",
            message_id,
        )
        return

    new_jobs = []
    for job in jobs:
        job["match"] = score_job(job, profile)
        log.info(
            "JOB CANDIDATE: title='%s', company='%s', score=%d, threshold=%d, location='%s', arrangement='%s'",
            job.get("title", ""),
            job.get("company", ""),
            job["match"]["score"],
            MIN_SCORE,
            job.get("location", ""),
            job.get("work_arrangement", "unknown"),
        )

        key = job_key(job)
        exists = conn.execute(
            "SELECT 1 FROM reported_jobs WHERE job_key=?", (key,)
        ).fetchone()

        if exists:
            log.info("JOB REJECTED: duplicate - %s at %s", job.get("title"), job.get("company"))
        elif job["match"]["score"] < MIN_SCORE:
            log.info(
                "JOB REJECTED: score %d below threshold %d - %s at %s",
                job["match"]["score"], MIN_SCORE, job.get("title"), job.get("company"),
            )
        else:
            job["_job_key"] = key
            new_jobs.append(job)

    if new_jobs:
        sent = send_report(service, new_jobs, category)
        if sent:
            for job in new_jobs:
                conn.execute(
                    "INSERT OR IGNORE INTO reported_jobs(job_key,title,company) VALUES(?,?,?)",
                    (job["_job_key"], job.get("title", ""), job.get("company", "")),
                )
            conn.execute(
                "INSERT OR REPLACE INTO processed_messages(message_id,category) VALUES(?,?)",
                (message_id, category),
            )
            conn.commit()
            mark_checked(service, message_id, label_id)
            archive_message(service, message_id)
            log.info("Report sent; archived source message %s", message_id)
        else:
            log.info("Report not sent (dry run); source message left in Inbox")
    elif not jobs:
        # A confirmed empty alert is marked checked, but not archived.
        mark_checked(service, message_id, label_id)
        conn.execute(
            "INSERT OR REPLACE INTO processed_messages(message_id,category) VALUES(?,?)",
            (message_id, category),
        )
        conn.commit()
    else:
        # All extracted jobs were duplicates or below threshold. Keep in Inbox for review.
        log.info("No new qualifying jobs in %s; leaving it in Inbox", message_id)

def reset_history(service):

    """Clear SQLite processing/deduplication history and reset the Gmail scan label."""

    for suffix in ("", "-wal", "-shm"):

        path = DB_PATH + suffix

        if os.path.exists(path):

            os.remove(path)

    labels = service.users().labels().list(userId="me").execute().get("labels", [])

    label_id = next((item["id"] for item in labels if item["name"] == GMAIL_LABEL), None)

    if label_id:

        token = None

        while True:

            response = service.users().messages().list(

                userId="me", q=f"in:inbox label:{GMAIL_LABEL}", maxResults=500,

                pageToken=token

            ).execute()

            for message in response.get("messages", []):

                service.users().messages().modify(

                    userId="me", id=message["id"],

                    body={"removeLabelIds": [label_id]}

                ).execute()

            token = response.get("nextPageToken")

            if not token:

                break

    log.warning("Processing history and job deduplication reset. Previously reported jobs may be reported again.")



def run_cycle(rescan: bool = False):

    profile = load_profile()

    service = gmail_service()

    label_id = ensure_label(service)

    ignored_label_id = ensure_ignored_label(service)

    conn = db()

    messages = list_inbox(service, rescan=rescan)

    scan_mode = "all Inbox messages (--rescan)" if rescan else f"Inbox messages without {GMAIL_LABEL} label"

    log.info("Found %d %s", len(messages), scan_mode)

    for item in messages:

        try:

            process_one(service, item["id"], label_id, ignored_label_id, profile, conn)

        except (HttpError, Exception) as e:

            # Fail closed: never archive a source message after a processing/report error.

            log.exception("Failed processing message %s; leaving it in Inbox: %s", item["id"], e)

    conn.close()



def main():

    parser = argparse.ArgumentParser(description="Gmail job matcher using Open WebUI and Ollama")

    mode = parser.add_mutually_exclusive_group()

    mode.add_argument("--once", action="store_true", help="Run one normal scan and exit")

    mode.add_argument("--rescan", action="store_true", help="Recheck every Inbox message; keep duplicate-job protection")

    mode.add_argument("--reset", action="store_true", help="Clear SQLite history and Gmail checked labels, then run one scan")

    parser.add_argument("--dry-run", action="store_true", help="Do not send reports")

    args = parser.parse_args()

    global DRY_RUN

    if args.dry_run:

        DRY_RUN = True

    if args.reset:

        service = gmail_service()

        reset_history(service)

        run_cycle()

        return

    if args.rescan:

        run_cycle(rescan=True)

        return

    if args.once:

        run_cycle()

        return

    interval = int(os.getenv("CHECK_INTERVAL_SECONDS", "3600"))

    log.info("Starting hourly Gmail job matcher; interval=%s seconds", interval)

    while True:

        run_cycle()

        time.sleep(interval)



if __name__ == "__main__":

    main()
