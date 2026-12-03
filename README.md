# Local AI-Powered Gmail Job Matching Bot

A local-first job discovery and matching workflow built with **Python, Gmail API, SQLite, Ollama, and Open WebUI**.

The application monitors Gmail Inbox messages from a configured sender allowlist, classifies supported job-alert emails, extracts structured job postings with an LLM, optionally enriches postings from safe public URLs, evaluates each role against a candidate profile, and emails a ranked HTML report for new opportunities that meet a configurable match threshold.

> **Portfolio positioning:** Applied AI + enterprise API integration + workflow automation + information retrieval + explainable ranking.

## The problem this project addresses

Job searches generate repetitive alert emails, duplicate postings, inconsistent job descriptions, and substantial manual effort comparing requirements against an individual's experience. This project automates the first-pass review so that the candidate can focus attention on potentially relevant opportunities.

## Key benefits

- **Automated email triage:** checks incoming messages and filters unsupported senders before body parsing or LLM processing.
- **Personalized job matching:** evaluates postings against a structured candidate profile, including skills, experience evidence, target roles, and preferences.
- **Explainable match results:** reports a score, matched skills, matched and missing requirements, and confidence diagnostics.
- **Duplicate reduction:** persists reported-job fingerprints in SQLite.
- **Local model options:** supports direct Ollama inference or Open WebUI as the LLM gateway and debugging interface.
- **Human-in-the-loop workflow:** sends recommendations for review; it does not automatically apply to jobs.
- **Operational controls:** Gmail labels, dry-run, rescan, reset, logging, and scheduled execution.

The match score is a heuristic ranking aid. It is **not** an employer ATS score, a probability of receiving an interview, or a hiring guarantee.

## Architecture

```mermaid
flowchart TD
    A[Incoming Gmail Inbox] --> B[Gmail API: list and get message]
    B --> C[Parse From header]
    C --> D{Sender allowlisted?}
    D -- No --> E[Apply Ignored label]
    E --> F[Remove INBOX label]
    D -- Yes --> G[Extract MIME body]
    G --> H[Classify email]
    H --> I{Supported category?}
    I -- No --> J[Apply checked label and record message]
    I -- Yes --> K[LLM job extraction]
    K --> L[Optional safe public-page enrichment]
    L --> M[Normalize extracted job fields]
    M --> N[Load candidate profile]
    N --> O[Weighted scoring and confidence]
    O --> P[SQLite duplicate check and score threshold]
    P --> Q{New qualifying job?}
    Q -- No --> R[Leave source message in Inbox for review]
    Q -- Yes --> S[Build HTML report]
    S --> T{Dry run?}
    T -- Yes --> U[Do not send; leave source in Inbox]
    T -- No --> V[Send report through Gmail API]
    V --> W[Commit job and message records]
    W --> X[Apply checked label]
    X --> Y[Archive source message]
```

### Main components

| Component | Responsibility |
|---|---|
| Gmail API | Read Inbox messages, manage labels, archive messages, and send reports |
| Sender allowlist | Allows three configured exact sender addresses plus the Dice sender-fragment rule |
| MIME parser | Extracts text from plain-text and HTML message parts |
| Email classifier | Uses deterministic hints, then LLM classification fallback |
| Job extractor | Extracts structured job data; can enrich from safe public job URLs |
| URL safety checks | Restrict enrichment to HTTP(S) and reject localhost/private/non-global destinations |
| Candidate profile | Supplies skills, experience, target roles, and location preferences |
| Matching engine | Calculates normalized weighted score and match diagnostics |
| SQLite | Stores processed message IDs and reported-job keys |
| Report builder | Creates a sorted HTML email with role details and match evidence |
| Ollama / Open WebUI | Provides LLM inference; Open WebUI mode also creates saved chats for debugging |

## End-to-end data flow

1. **Find Inbox messages.** Normal mode queries `in:inbox -label:JOB_MATCHER_CHECKED`. `--rescan` queries all Inbox messages, while SQLite job de-duplication remains active.
2. **Check the sender.** The `From` address is parsed and compared with the allowlist. Non-allowlisted messages are labelled `Ignored` and removed from Inbox before body parsing or LLM work.
3. **Extract and classify.** Allowed messages are parsed for subject and MIME body. Deterministic hints identify common alert sources; an LLM fallback classifies remaining messages.
4. **Extract job postings.** The LLM returns structured job fields. If an eligible public job URL is present, the page may be fetched and used as additional context.
5. **Normalize and score.** Job details are compared with the candidate profile. Missing job data is excluded from selected scoring denominators rather than automatically treated as a mismatch.
6. **Deduplicate and filter.** A SHA-256 key is created from normalized title, company, application URL, and source URL. Only new jobs meeting `MIN_MATCH_SCORE` are report candidates.
7. **Send and commit.** Qualifying jobs are sorted and sent in an HTML report. After a successful send, job/message history is committed, the checked label is applied, and the source message is archived.
8. **Preserve review cases.** Extraction failures, dry runs, and messages containing only duplicates/below-threshold jobs remain in Inbox according to the state rules below.

## Matching and ranking model

The source defines these base weights:

| Dimension | Weight |
|---|---:|
| Required skills / requirements | 30 |
| Skill-family overlap | 20 |
| Role alignment | 15 |
| Experience similarity | 20 |
| Preferred skills | 8 |
| Location | 4 |
| Work arrangement | 3 |
| **Total** | **100** |

### Scoring approach

- **Required and preferred requirements:** checked against text evidence in the candidate profile.
- **Skill-family overlap:** related terms and product aliases are grouped into capability families to avoid counting synonyms as separate capabilities.
- **Role alignment:** combines TF-IDF similarity with fuzzy comparison between the job title and configured target roles.
- **Experience similarity:** combines TF-IDF similarity with documented capability-family coverage; the family contribution is capped.
- **Location:** uses configured location preferences and aliases. A missing location is treated neutrally; remote location text receives a positive score.
- **Work arrangement:** Remote = 1.00, Hybrid = 0.85, Onsite = 0.65, Unknown/default = 0.65.

The implementation normalizes the result across dimensions for which the job provides usable evidence. The required-skills dimension is omitted if no requirements are supplied; preferred skills are omitted if none are supplied; experience similarity is omitted when job description plus summary text is shorter than 100 characters.

### Confidence indicator

| Confidence | Current rule |
|---|---|
| High | Description has at least 500 characters and at least two required items |
| Medium | Description has at least 250 characters, or summary has at least 150 characters, or at least two required items |
| Low | Otherwise |

Confidence describes the amount of job-posting evidence available. It is not confidence in a hiring outcome.

## Gmail message state rules

| Condition | Gmail behavior | SQLite behavior |
|---|---|---|
| Sender not allowlisted | Add `Ignored`; remove `INBOX` | No processing record |
| Allowed sender classified as `other` | Add `JOB_MATCHER_CHECKED`; leave in Inbox | Record processed message |
| Extraction returns `None` (failure) | Leave in Inbox and unlabelled for retry | No success record |
| Valid alert returns no jobs | Add checked label; leave in Inbox | Record processed message |
| New qualifying jobs; report sent | Add checked label and archive source | Store job keys and message record |
| Dry run with qualifying jobs | Do not send; leave in Inbox | Do not commit new job/message records |
| All extracted jobs are duplicates or below threshold | Leave in Inbox and unlabelled for review | No processed-message commit |
| Processing/report exception | Leave in Inbox for retry | No success commit |

**Operational implication:** duplicate-only and below-threshold messages remain unlabelled in Inbox and can be evaluated again in later scans. This is current behavior, not a claim that they are permanently discarded.

## Sequence diagrams

### Successful processing of an allowlisted job alert

```mermaid
sequenceDiagram
    autonumber
    participant S as Scheduler / main.py
    participant G as Gmail API
    participant L as Ollama or Open WebUI
    participant P as Public job page
    participant D as SQLite
    participant R as Report recipient

    S->>G: List Inbox messages
    G-->>S: Message IDs
    S->>G: Get message headers and MIME payload
    G-->>S: Message content
    S->>S: Check From address allowlist
    S->>L: Classify email
    L-->>S: Category JSON
    S->>L: Extract job fields
    L-->>S: Structured job data
    opt Safe public URL available
        S->>P: Fetch public job page
        P-->>S: Page content
        S->>L: Enrich/extract from page
        L-->>S: Updated job fields
    end
    S->>S: Compare job with candidate profile
    S->>D: Check generated job key
    D-->>S: New or duplicate
    alt New job meets threshold
        S->>R: Send HTML report via Gmail
        R-->>S: Gmail send accepted
        S->>D: Store reported jobs and message
        S->>G: Apply checked label
        S->>G: Remove INBOX label (archive)
    else No qualifying new job
        S->>S: Keep source message in Inbox
    end
```

### Non-allowlisted sender

```mermaid
sequenceDiagram
    autonumber
    participant B as Bot
    participant G as Gmail API

    B->>G: Get message headers
    G-->>B: From header
    B->>B: Parse sender and check allowlist
    B->>G: Add Ignored label + remove INBOX
    G-->>B: Modification accepted
    Note over B: No body extraction, classification, or LLM call
```

## Use cases

| ID | Use case | Expected result |
|---|---|---|
| UC-01 | Process an allowlisted job alert | Classify, extract, score, deduplicate, and report qualifying new roles |
| UC-02 | Ignore an unrelated sender | Apply `Ignored` and remove from Inbox before LLM processing |
| UC-03 | Extract multiple postings from one alert | Extract up to `MAX_JOBS_PER_EMAIL` jobs |
| UC-04 | Enrich a job from a public page | Fetch eligible safe HTTP(S) page content for additional extraction context |
| UC-05 | Rank a job against the candidate profile | Calculate normalized score, matched skills, missing requirements, and confidence |
| UC-06 | Prevent repeated recommendations | Compare SHA-256 job key with SQLite `reported_jobs` |
| UC-07 | Preview a run | Use `--dry-run`; do not send the report or commit qualifying jobs |
| UC-08 | Recheck Inbox | Use `--rescan`; bypass checked-label filter but retain job de-duplication |
| UC-09 | Reset processing history | Use `--reset`; clear SQLite history and remove checked labels from Inbox |
| UC-10 | Run periodically | Use built-in interval loop or external scheduler with `--once` |

## LLM integration modes

Set `OLLAMA_BASE_ON` in the environment:

- `true`: direct request to Ollama at `OLLAMA_BASE_URL` (default `http://localhost:11434`).
- `false`: Open WebUI mode at `OPEN_WEBUI_URL` (default `http://localhost:3000`) using `OPEN_WEBUI_API_KEY`.

The configured chat model defaults to `qwen3.5:9b`. The source also defines `OLLAMA_EMBED_MODEL`, but the current matching path does not call an embedding endpoint. Similarity scoring uses scikit-learn TF-IDF and cosine similarity, together with RapidFuzz comparisons.

## Configuration

| Environment variable | Purpose / source default |
|---|---|
| `OLLAMA_BASE_ON` | `false` selects Open WebUI; `true` selects direct Ollama |
| `OLLAMA_BASE_URL` | `http://localhost:11434` |
| `OPEN_WEBUI_URL` | `http://localhost:3000` |
| `OPEN_WEBUI_API_KEY` | Required in Open WebUI mode |
| `OLLAMA_CHAT_MODEL` | `qwen3.5:9b` |
| `OLLAMA_EMBED_MODEL` | `nomic-embed-text` (declared; not used by current scoring path) |
| `OLLAMA_TIMEOUT_SECONDS` | `999` |
| `GMAIL_LABEL` | `JOB_MATCHER_CHECKED` |
| `IGNORED_LABEL` | `Ignored` |
| `MIN_MATCH_SCORE` | `55` |
| `MAX_JOBS_PER_EMAIL` | `20` |
| `DB_PATH` | `job_matcher.sqlite3` |
| `PROFILE_PATH` | `profile.json` |
| `GMAIL_TOKEN_FILE` | `token.json` |
| `GMAIL_CREDENTIALS_FILE` | `credentials.json` |
| `REPORT_TO` | Defaults to a personal email in the current source; override before sharing |
| `DRY_RUN` | `false` |
| `CHECK_INTERVAL_SECONDS` | `3600` (one hour) |

### Current sender allowlist

The current source allows these exact addresses:

- `no-reply@adzuna.ca`
- `jobalerts-noreply@linkedin.com`
- `donotreply@jobalert.indeed.com`

It also allows any parsed sender address containing `user.dice.com`. This is a substring test, not strict domain-suffix validation. Although the classifier has categories for Jobright and recruiter messages, those categories do not override the sender allowlist.

## Running the application

```powershell
# One normal scan, then exit
python main.py --once

# Scan all Inbox messages; SQLite job deduplication remains active
python main.py --rescan

# Do not send reports during this run
python main.py --once --dry-run

# Destructive reset of SQLite history and checked labels, then scan
python main.py --reset

# Without a one-shot mode, run repeatedly (default interval: 1 hour)
python main.py
```

For a 30-minute Windows Task Scheduler schedule, run `python main.py --once` every 30 minutes. This is an external scheduling configuration; the application's own default loop is one hour.

## Security, privacy, and responsible use

- Gmail OAuth uses the `gmail.modify` scope, which permits reading and modifying messages and sending reports.
- Keep `.env`, OAuth credentials, refresh tokens, API keys, profile data, SQLite databases, logs, and real email samples out of public source control.
- The sender allowlist is a workflow gate, not proof of sender authenticity.
- The Dice sender check should be tightened to strict domain validation before production use.
- URL checks provide defense-in-depth against local/private destinations; use network egress controls for stronger SSRF protection.
- Candidate profile and email content may contain personal information. Use a private repository and sanitized test fixtures.
- Always review the original job posting before making an application decision.

### Suggested `.gitignore`

```gitignore
.env
.env.*
!.env.example
credentials.json
token.json
profile.json
job_matcher.sqlite3*
*.db
*.log
__pycache__/
.venv/
venv/
dist/
build/
```

## Current limitations and future improvements

### Current implementation considerations

- Sender allowlist is hard-coded in `main.py`; the Dice rule is a substring check.
- Job de-duplication key includes application/source URLs, so URL variations can result in different keys for the same posting.
- Duplicate-only and below-threshold messages remain unlabelled in Inbox and may be reprocessed.
- `--reset` deletes history and may cause previously reported jobs to be sent again.
- Classification and extraction quality depend on LLM output and source content.
- Match score is a heuristic, not a calibrated probability or employer ATS score.
- The supplied implementation is a single Python module; a test suite was not present in the supplied source.

### Roadmap

1. Move sender rules into validated configuration and enforce strict domain matching.
2. Add unit/integration tests with mocked Gmail, LLM, and HTTP services.
3. Split Gmail, extraction, scoring, persistence, and reporting into maintainable modules.
4. Add structured JSON logs, metrics, and run summaries.
5. Improve canonical job identity with stable posting IDs and normalized company/title/location.
6. Add safer reset confirmation, database backup, and retention policies.
7. Create a labeled evaluation dataset for extraction and ranking quality.
8. Capture user relevance feedback to tune scoring weights transparently.
9. Pin dependencies and document reproducible setup and deployment.

## Portfolio highlights

This project demonstrates:

- **Enterprise integration:** Gmail API, OAuth 2.0, HTTP APIs, and external content retrieval.
- **Applied AI engineering:** LLM-based classification and structured extraction, JSON validation, retry handling, and local model orchestration.
- **Information retrieval:** TF-IDF, cosine similarity, fuzzy matching, capability taxonomies, and weighted ranking.
- **Data engineering:** MIME parsing, normalization, SQLite persistence, deterministic fingerprints, and de-duplication.
- **Workflow automation:** Gmail labels, message state transitions, dry-run, retries, and scheduled execution.
- **Security awareness:** sender gating, OAuth credential handling, URL validation, and local-first inference options.

### LinkedIn portfolio description

> Designed and developed a local AI-powered Gmail job-matching automation using Python, Gmail API, SQLite, Ollama, and Open WebUI. The solution filters incoming job-alert emails, extracts structured job data with an LLM, enriches postings from safe public URLs, and ranks opportunities against a configurable candidate profile using explainable weighted scoring, TF-IDF similarity, fuzzy matching, and capability-family analysis. It includes sender allowlisting, duplicate detection, Gmail label/state management, dry-run support, and automated HTML reporting. The project showcases API integration, applied AI, data processing, workflow automation, and privacy-conscious local model orchestration.

## Suggested repository layout

```text
gmail-job-matcher/
├── main.py
├── README.md
├── requirements.txt
├── .env.example
├── profile.example.json
├── docs/
│   └── Gmail_Job_Matching_Bot_Solution_Design.docx
├── tests/
│   └── (recommended automated tests)
└── .gitignore
```

## Disclaimer

This is a personal portfolio project and an assistive job-discovery tool. Extracted information may be incomplete or incorrect. The score is a heuristic estimate of profile-to-posting alignment, not an ATS result or hiring prediction. The user remains responsible for reviewing the original posting and deciding whether to apply.
