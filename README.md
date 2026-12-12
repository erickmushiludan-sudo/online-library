# Shelfwise â€” Library Management

Shelfwise supports public, academic, school, workplace, community, and specialist libraries. The app uses OOP domain models (`Book`, `Member`, and `Loan`), a `LibraryService` for workflows, and a `LibraryRepository` for database access.

## Local development

Requires Python 3.10 or newer.

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
streamlit run app.py
```

With no deployment secrets configured, the app uses local SQLite and password sign-in. The first run asks you to create an organization and owner. Local database and secret files are excluded from Git.

## Shared production database and company SSO

The app can connect to PostgreSQL using `database_url`. Organization records are stored in separate PostgreSQL schemas; staff and organization registry data live in `public`. PostgreSQL supports multiple app instances sharing one database. `psycopg` is installed from `requirements.txt`.

For hosted deployments, add secrets in the hosting provider's secret manager. Do not commit actual credentials. A configuration template is in `.streamlit/secrets.toml.example`:

- `database_url`: managed PostgreSQL connection URL with TLS enabled.
- `bootstrap_token`: a long random, one-time token. It protects initial owner setup while the database has no accounts. Remove or rotate it after setup.
- `[auth]`: Streamlit OIDC configuration for the company's identity provider. Configure the exact redirect URL in the identity provider console. Supported providers depend on OIDC metadata availability.

When OIDC is configured, password login is disabled. A library administrator provisions each staff member by their exact verified company email under **Staff access** and assigns a role. OIDC confirms identity; Shelfwise roles grant app permissions. The initial owner username must be their company email. Set allowed users/groups and MFA policy in the identity provider.

## Production operations still required

This is a production-oriented foundation, not a completed enterprise service. Before company-wide use:

1. Choose a managed PostgreSQL provider and a Streamlit-compatible host in the company's approved cloud/network.
2. Configure OIDC, TLS, access restrictions, secrets, and a one-time bootstrap token.
3. Move any existing local `auth.db` and organization database records to PostgreSQL before switching the live app. The app does not automatically migrate existing SQLite data; export and migration should be rehearsed against a copy first.
4. Configure encrypted automated backups, retention, monitoring, and a tested restore procedure with your database host.
5. Have the deployment reviewed for company privacy, retention, accessibility, threat model, and applicable data-protection requirements. Use synthetic data until approved.
6. Load-test expected users and record counts, especially catalog/member search and circulation screens, before setting capacity targets.

The Staff access page's download is a CSV data export when PostgreSQL is enabled; it is not a full database backup. Use the managed PostgreSQL backup service for recovery. PostgreSQL schemas separate organization namespaces within one database; use separate databases/credentials or database-enforced row-level security if your threat model requires hard tenant boundaries.

## Main features

- Searchable catalog, member register, circulation, returns, renewals, overdue tracking, and fines
- CSV catalog import, reports, interactive charts, and export
- Configurable library identity, loan period, currency, and fine rules
- Owner, Administrator, Librarian, and Viewer access roles
- Organization workspaces and audit history

