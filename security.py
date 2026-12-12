"""Authentication, organization isolation, and staff access for Shelfwise."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
from pathlib import Path
from database import open_connection


class AuthService:
    """Stores staff accounts separately from each organization's library data."""

    ROLES = ("Owner", "Administrator", "Librarian", "Viewer")
    ITERATIONS = 600_000

    def __init__(self, auth_path: Path, data_dir: Path, database_url: str = ""):
        self.auth_path = auth_path
        self.data_dir = data_dir
        self.database_url=database_url

    def connect(self):
        return open_connection(self.database_url,self.auth_path,"public")

    def initialize(self) -> None:
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
            CREATE TABLE IF NOT EXISTS organizations(
              id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
              library_type TEXT NOT NULL, database_name TEXT NOT NULL UNIQUE,
              active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS staff_users(
              id INTEGER PRIMARY KEY AUTOINCREMENT, organization_id INTEGER NOT NULL REFERENCES organizations(id),
              username TEXT NOT NULL UNIQUE, full_name TEXT NOT NULL, password_hash TEXT NOT NULL,
              role TEXT NOT NULL CHECK(role IN ('Owner','Administrator','Librarian','Viewer')),
              active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS security_events(
              id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL, event TEXT NOT NULL,
              occurred_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
            """)

    def needs_setup(self) -> bool:
        with self.connect() as db:
            return db.execute("SELECT COUNT(*) FROM staff_users").fetchone()[0] == 0

    def _hash_password(self, password: str) -> str:
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, self.ITERATIONS)
        return f"pbkdf2_sha256${self.ITERATIONS}${salt.hex()}${digest.hex()}"

    def _verify_password(self, password: str, encoded: str) -> bool:
        try:
            scheme, rounds, salt_hex, expected = encoded.split("$", 3)
            if scheme != "pbkdf2_sha256":
                return False
            actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(rounds)).hex()
            return hmac.compare_digest(actual, expected)
        except (ValueError, TypeError):
            return False

    def create_organization(self, name: str, library_type: str, data_file: str = "") -> int:
        with self.connect() as db:
            pending_name = f"pending_{secrets.token_hex(8)}"
            cursor = db.execute("INSERT INTO organizations(name,library_type,database_name) VALUES (?,?,?) RETURNING id", (name.strip(), library_type, pending_name)) if self.database_url else db.execute("INSERT INTO organizations(name,library_type,database_name) VALUES (?,?,?)", (name.strip(), library_type, pending_name))
            organization_id = int(cursor.fetchone()[0]) if self.database_url else int(cursor.lastrowid)
            database_name=f"library_org_{organization_id}" if self.database_url else (data_file or f"library_org_{organization_id}.db")
            if self.database_url: db.create_schema(database_name)
            db.execute("UPDATE organizations SET database_name=? WHERE id=?", (database_name, organization_id))
            return organization_id

    def create_owner(self, organization_id: int, username: str, full_name: str, password: str) -> None:
        with self.connect() as db:
            db.execute("INSERT INTO staff_users(organization_id,username,full_name,password_hash,role) VALUES (?,?,?,?,?)",
                       (organization_id, username.strip().lower(), full_name.strip(), self._hash_password(password), "Owner"))

    def create_workspace(self, name: str, library_type: str, username: str, full_name: str,
                         password: str, preserve_database: bool = False) -> int:
        if len(password) < 12:
            raise ValueError("Use a password with at least 12 characters.")
        encoded_password=self._hash_password(password)
        with self.connect() as db:
            pending_name=f"pending_{secrets.token_hex(8)}"
            cursor=db.execute("INSERT INTO organizations(name,library_type,database_name) VALUES (?,?,?) RETURNING id",(name.strip(),library_type,pending_name)) if self.database_url else db.execute("INSERT INTO organizations(name,library_type,database_name) VALUES (?,?,?)",(name.strip(),library_type,pending_name))
            organization_id=int(cursor.fetchone()[0]) if self.database_url else int(cursor.lastrowid)
            database_name=f"library_org_{organization_id}" if self.database_url else ("library.db" if preserve_database else f"library_org_{organization_id}.db")
            if self.database_url: db.create_schema(database_name)
            db.execute("UPDATE organizations SET database_name=? WHERE id=?",(database_name,organization_id))
            db.execute("INSERT INTO staff_users(organization_id,username,full_name,password_hash,role) VALUES (?,?,?,?,?)",
                       (organization_id,username.strip().lower(),full_name.strip(),encoded_password,"Owner"))
            return organization_id

    def authenticate(self, username: str, password: str) -> dict | None:
        normalized = username.strip().lower()
        with self.connect() as db:
            recent_failures = db.execute("""SELECT COUNT(*) FROM security_events WHERE username=? AND event='login_failed'
                AND occurred_at >= datetime('now','-15 minutes')""", (normalized,)).fetchone()[0]
            if recent_failures >= 8:
                db.execute("INSERT INTO security_events(username,event) VALUES (?,?)", (normalized, "login_rate_limited"))
                return None
            row = db.execute("""SELECT u.id,u.organization_id,u.username,u.full_name,u.password_hash,u.role,
                o.name AS organization,o.library_type,o.database_name
                FROM staff_users u JOIN organizations o ON o.id=u.organization_id
                WHERE u.username=? AND u.active=1 AND o.active=1""", (normalized,)).fetchone()
            if not row or not self._verify_password(password, row["password_hash"]):
                db.execute("INSERT INTO security_events(username,event) VALUES (?,?)", (normalized, "login_failed"))
                return None
            db.execute("INSERT INTO security_events(username,event) VALUES (?,?)", (normalized, "login_success"))
            user = dict(zip(row.keys(), row))
            user.pop("password_hash", None)
            database_name=user.pop("database_name")
            if self.database_url: user["database_schema"]=database_name
            else: user["database_path"]=str(self.data_dir/database_name)
            return user

    def authenticate_oidc(self, email: str) -> dict | None:
        """Resolve an already-provisioned staff account by verified OIDC email."""
        normalized = email.strip().lower()
        if not normalized:
            return None
        with self.connect() as db:
            row = db.execute("""SELECT u.id,u.organization_id,u.username,u.full_name,u.role,
                o.name AS organization,o.library_type,o.database_name
                FROM staff_users u JOIN organizations o ON o.id=u.organization_id
                WHERE u.username=? AND u.active=1 AND o.active=1""", (normalized,)).fetchone()
            if not row:
                return None
            user = dict(zip(row.keys(), row))
            database_name = user.pop("database_name")
            if self.database_url:
                user["database_schema"] = database_name
            else:
                user["database_path"] = str(self.data_dir / database_name)
            return user

    def create_user(self, organization_id: int, username: str, full_name: str, password: str, role: str) -> None:
        if role not in ("Administrator", "Librarian", "Viewer"):
            raise ValueError("Choose Administrator, Librarian, or Viewer for a staff account.")
        if len(password) < 12:
            raise ValueError("Use a password with at least 12 characters.")
        with self.connect() as db:
            db.execute("INSERT INTO staff_users(organization_id,username,full_name,password_hash,role) VALUES (?,?,?,?,?)",
                       (organization_id, username.strip().lower(), full_name.strip(), self._hash_password(password), role))

    def create_oidc_user(self, organization_id: int, email: str, full_name: str, role: str) -> None:
        """Provision an account for SSO; no local password is issued or exposed."""
        self.create_user(organization_id, email, full_name, secrets.token_urlsafe(32), role)

    def list_users(self, organization_id: int):
        with self.connect() as db:
            return db.execute("SELECT id,username,full_name,role,active,created_at FROM staff_users WHERE organization_id=? ORDER BY full_name", (organization_id,)).fetchall()

    def get_active_session(self, user_id: int) -> dict | None:
        with self.connect() as db:
            row = db.execute("""SELECT u.id,u.organization_id,u.username,u.full_name,u.role,
                o.name AS organization,o.library_type,o.database_name
                FROM staff_users u JOIN organizations o ON o.id=u.organization_id
                WHERE u.id=? AND u.active=1 AND o.active=1""", (user_id,)).fetchone()
            if not row:
                return None
            user = dict(zip(row.keys(), row))
            database_name=user.pop("database_name")
            if self.database_url: user["database_schema"]=database_name
            else: user["database_path"]=str(self.data_dir/database_name)
            return user

    def update_user(self, actor: dict, user_id: int, role: str, active: bool) -> None:
        if role not in self.ROLES[1:]:
            raise ValueError("Owners cannot be reassigned through staff management.")
        if user_id == actor["id"] and not active:
            raise ValueError("You cannot deactivate your own signed-in account.")
        with self.connect() as db:
            db.execute("UPDATE staff_users SET role=?,active=? WHERE id=? AND organization_id=? AND role!='Owner'",
                       (role, int(active), user_id, actor["organization_id"]))

    def reset_password(self, organization_id: int, user_id: int, new_password: str) -> None:
        if len(new_password) < 12:
            raise ValueError("Use a password with at least 12 characters.")
        with self.connect() as db:
            db.execute("UPDATE staff_users SET password_hash=? WHERE id=? AND organization_id=?",
                       (self._hash_password(new_password), user_id, organization_id))

    def organization_exists(self, name: str) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM organizations WHERE name=?", (name.strip(),)).fetchone() is not None


