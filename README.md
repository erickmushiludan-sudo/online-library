# Shelfwise â€” Online Library Management System

Shelfwise is a configurable library management app for public, school, academic, workplace, community, and specialist libraries. It includes a catalog, member register, checkout and returns workflow, overdue tracking, collection reports, and settings for each library. Its code uses OOP domain classes (`Book`, `Member`, `Loan`), a `LibraryService` for library workflows, and a `LibraryRepository` for database access.

## Run locally

Requires Python 3.10 or newer.

```bash
python -m venv .venv
# Windows PowerShell
.venv\Scripts\Activate.ps1
# macOS / Linux: source .venv/bin/activate
pip install -r requirements.txt
streamlit run app.py
```

The first launch asks you to create an organization and owner account. It uses the existing `library.db` file if present, preserving its records. New workspaces start empty unless you choose sample records during setup. Database files are excluded from Git.

## Staff accounts and organization separation

On first launch, Shelfwise asks you to create the library organization and its owner account. Existing `library.db` records are retained and assigned to that first organization. Sample records are optional during setup. Passwords are stored as salted PBKDF2 hashes; the app rate-limits repeated sign-in failures.

An Owner or Administrator can create staff accounts with Administrator, Librarian, or Viewer roles. Librarians can manage catalog and member records and use circulation; Viewers have read-only access. Owners can create additional organizations. Each organization receives its own SQLite database file, and the Staff access page includes a CSV audit log and a database backup download.

## Put it online

Deploy the repository to a Streamlit-compatible host and set its start command to `streamlit run app.py`. The current version adds accounts, basic staff roles, organization-level file separation, audit history, and manual database backups. It still uses local SQLite files. That is suitable for a local pilot, but it is **not yet a large-company production deployment**: multiple app servers will not share these files, automated backup restoration is not configured, and authentication does not yet include company SSO or MFA.

Before company-wide use, move organization data to managed PostgreSQL, deploy on persistent shared infrastructure, configure HTTPS and company SSO/MFA, automate encrypted backups and restore drills, and run load and security reviews. User accounts currently use a single-factor password login. Hosting provider credentials and organization identity-provider details are needed to complete those deployment integrations.

## Features

- Configurable library name, type, loan period, currency, contact, and fine settings
- Searchable catalog with copy availability and shelf locations
- Member register with optional unique member IDs
- Checkout and return tracking with due dates and overdue status
- Collection mix and checkout reports with CSV export
- Interactive charts, tables, and metrics that respond to category, search, chart type, and date filters
- Sample catalog and records on first launch

