"""Shelfwise - a configurable library management application."""
from __future__ import annotations

import sqlite3
import os
import io
import zipfile
import hmac
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import streamlit as st
from database import open_connection
from security import AuthService

DB_PATH = Path(__file__).with_name("library.db")
AUTH_PATH = Path(__file__).with_name("auth.db")
try:
    DATABASE_URL=os.getenv("DATABASE_URL","") or st.secrets.get("database_url","")
except Exception:
    DATABASE_URL=os.getenv("DATABASE_URL","")
auth = AuthService(AUTH_PATH, DB_PATH.parent, DATABASE_URL)
try:
    OIDC_ENABLED = bool(st.secrets.get("auth", {}).get("client_id"))
    BOOTSTRAP_TOKEN = os.getenv("SHELFWISE_BOOTSTRAP_TOKEN", "") or st.secrets.get("bootstrap_token", "")
except Exception:
    OIDC_ENABLED = False
    BOOTSTRAP_TOKEN = os.getenv("SHELFWISE_BOOTSTRAP_TOKEN", "")


@dataclass
class Book:
    """A catalog title and its physical or digital copies."""
    id: int
    title: str
    author: str
    category: str
    total_copies: int
    available_copies: int

    @property
    def is_available(self) -> bool:
        return self.available_copies > 0


@dataclass
class Member:
    """A person authorized to borrow library resources."""
    id: int
    name: str
    member_type: str
    member_code: str | None = None

    @property
    def label(self) -> str:
        return f"{self.name}" + (f" - {self.member_code}" if self.member_code else "")


@dataclass
class Loan:
    """A resource checkout, including its due date and return state."""
    id: int
    due_date: date
    returned_on: date | None = None

    @property
    def is_overdue(self) -> bool:
        return self.returned_on is None and self.due_date < date.today()

    def fine(self, daily_rate: float, as_of: date | None = None) -> float:
        end = self.returned_on or as_of or date.today()
        return max((end - self.due_date).days, 0) * daily_rate


class LibraryRepository:
    """Database boundary: all SQL reads and writes pass through this class."""
    def fetch(self, sql: str, params=()) -> pd.DataFrame:
        with connect() as db:
            cursor=db.execute(sql,params)
            rows=cursor.fetchall()
            columns=[column.name if hasattr(column,"name") else column[0] for column in (cursor.description or [])]
            return pd.DataFrame(rows,columns=columns)

    def execute(self, sql: str, params=()) -> None:
        with connect() as db:
            db.execute(sql, params)

    def setting(self, key: str, default: str = "") -> str:
        with connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return row[0] if row else default


class LibraryService:
    """Library workflows and business rules used by the interface."""
    def __init__(self, repository: LibraryRepository):
        self.repository = repository

    def catalog(self) -> pd.DataFrame:
        return self.repository.fetch("""SELECT b.id AS ID,b.title AS Title,b.author AS Author,b.isbn AS "ISBN / ID",b.category AS Category,b.location AS Location,
          b.total_copies AS Copies,(b.total_copies-COALESCE(x.borrowed,0)) AS Available FROM books b
          LEFT JOIN (SELECT book_id,COUNT(*) borrowed FROM loans WHERE returned_on IS NULL GROUP BY book_id) x ON x.book_id=b.id ORDER BY b.title""")

    def members(self, include_archived: bool = False) -> pd.DataFrame:
        status_clause = "" if include_archived else "WHERE m.active=1"
        return self.repository.fetch(f"""SELECT m.id AS ID,COALESCE(m.member_code,'-') AS "Member ID",m.name AS Name,m.member_type AS Type,
          m.email AS Email,m.phone AS Phone,m.joined_on AS "Joined",COALESCE(l.open_loans,0) AS "On loan",
          CASE WHEN m.active=1 THEN 'Active' ELSE 'Archived' END AS Status
          FROM members m LEFT JOIN (SELECT member_id,COUNT(*) open_loans FROM loans WHERE returned_on IS NULL GROUP BY member_id) l ON l.member_id=m.id
          {status_clause} ORDER BY m.name""")

    def remove_member(self, member_id: int) -> str:
        """Archive members with loan records; delete only records with no history."""
        with connect() as db:
            has_history = db.execute("SELECT EXISTS(SELECT 1 FROM loans WHERE member_id=?)", (member_id,)).fetchone()[0]
            if has_history:
                db.execute("UPDATE members SET active=0 WHERE id=?", (member_id,))
                return "archived"
            db.execute("DELETE FROM members WHERE id=?", (member_id,))
            return "deleted"

    def check_out(self, book: Book, member: Member, due_date: date) -> None:
        if not book.is_available:
            raise ValueError("There are no available copies of that resource.")
        with connect() as db:
            db.lock_row("books", book.id)
            available = db.execute("SELECT total_copies-(SELECT COUNT(*) FROM loans WHERE book_id=books.id AND returned_on IS NULL) FROM books WHERE id=?", (book.id,)).fetchone()
            if available is None or available[0] < 1:
                raise ValueError("There are no available copies of that resource.")
            db.execute("INSERT INTO loans(book_id,member_id,checked_out,due_date) VALUES (?,?,?,?)", (book.id, member.id, date.today().isoformat(), due_date.isoformat()))

    def return_loan(self, loan_id: int, returned_on: date) -> None:
        with connect() as db:
            db.execute("UPDATE loans SET returned_on=? WHERE id=? AND returned_on IS NULL", (returned_on.isoformat(), loan_id))

    def renew_loan(self, loan_id: int, new_due_date: date) -> None:
        with connect() as db:
            row=db.execute("SELECT due_date FROM loans WHERE id=? AND returned_on IS NULL",(loan_id,)).fetchone()
            if row is None:
                raise ValueError("That loan is no longer active.")
            if new_due_date<=date.fromisoformat(row[0]):
                raise ValueError("Choose a new due date later than the current due date.")
            db.execute("UPDATE loans SET due_date=? WHERE id=?",(new_due_date.isoformat(),loan_id))

    def import_books(self, frame: pd.DataFrame) -> tuple[int,int]:
        columns={str(column).strip().lower():column for column in frame.columns}
        required={"title","author"}
        if not required.issubset(columns):
            raise ValueError("The CSV needs at least these columns: title, author. Optional columns: isbn, category, location, copies.")
        rows=[]
        for number,(_,item) in enumerate(frame.iterrows(),start=2):
            title=str(item[columns["title"]]).strip()
            author=str(item[columns["author"]]).strip()
            if not title or title.lower()=="nan" or not author or author.lower()=="nan":
                raise ValueError(f"Row {number} is missing a title or author.")
            def optional(name, default=""):
                column=columns.get(name)
                value=item[column] if column is not None else default
                return default if pd.isna(value) else str(value).strip()
            try:
                copies=int(float(optional("copies","1")))
            except ValueError as error:
                raise ValueError(f"Row {number} has an invalid copies value.") from error
            if copies<1:
                raise ValueError(f"Row {number} must have at least one copy.")
            rows.append((title,author,optional("isbn"),optional("category","General") or "General",optional("location"),copies))
        with connect() as db:
            before=db.total_changes
            db.executemany("INSERT INTO books(title,author,isbn,category,location,total_copies) VALUES (?,?,?,?,?,?)",rows)
            added=db.total_changes-before
        return added,len(rows)-added


repository = LibraryRepository()
library = LibraryService(repository)


def connect():
    active_user=st.session_state.get("auth_user",{})
    db_path=Path(active_user.get("database_path",DB_PATH))
    schema=active_user.get("database_schema","public")
    return open_connection(DATABASE_URL,db_path,schema)


def integrity_errors():
    try:
        import psycopg
        return (sqlite3.IntegrityError,psycopg.IntegrityError)
    except ImportError:
        return (sqlite3.IntegrityError,)


def workspace_export():
    if DATABASE_URL:
        output=io.BytesIO()
        with zipfile.ZipFile(output,"w",compression=zipfile.ZIP_DEFLATED) as archive:
            for table in ("books","members","loans","settings","audit_log"):
                archive.writestr(f"{table}.csv",query(f"SELECT * FROM {table}").to_csv(index=False))
        return output.getvalue(),"shelfwise-workspace-export.zip","application/zip"
    with sqlite3.connect(st.session_state["auth_user"]["database_path"]) as source:
        backup_db=sqlite3.connect(":memory:")
        source.backup(backup_db)
        backup_bytes=backup_db.serialize()
        backup_db.close()
    return backup_bytes,f"shelfwise-{st.session_state['auth_user']['organization_id']}-backup.db","application/octet-stream"


def initialize(seed_demo=False):
    with connect() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS audit_log (
          id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT NOT NULL, action TEXT NOT NULL,
          details TEXT NOT NULL DEFAULT '', occurred_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS books (
          id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, author TEXT NOT NULL,
          isbn TEXT DEFAULT '', category TEXT DEFAULT 'General', location TEXT DEFAULT '',
          total_copies INTEGER NOT NULL DEFAULT 1, added_on TEXT NOT NULL DEFAULT CURRENT_DATE);
        CREATE TABLE IF NOT EXISTS members (
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, email TEXT DEFAULT '',
          phone TEXT DEFAULT '', member_type TEXT DEFAULT 'Reader', member_code TEXT UNIQUE,
          joined_on TEXT NOT NULL DEFAULT CURRENT_DATE, active INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS loans (
          id INTEGER PRIMARY KEY AUTOINCREMENT, book_id INTEGER NOT NULL REFERENCES books(id),
          member_id INTEGER NOT NULL REFERENCES members(id), checked_out TEXT NOT NULL,
          due_date TEXT NOT NULL, returned_on TEXT DEFAULT NULL);
        CREATE INDEX IF NOT EXISTS loans_open ON loans(returned_on, due_date);
        CREATE INDEX IF NOT EXISTS loans_book_open ON loans(book_id, returned_on);
        CREATE INDEX IF NOT EXISTS loans_member_open ON loans(member_id, returned_on);
        CREATE INDEX IF NOT EXISTS books_title ON books(title);
        CREATE INDEX IF NOT EXISTS books_category ON books(category);
        CREATE INDEX IF NOT EXISTS members_name ON members(name);
        CREATE INDEX IF NOT EXISTS members_code ON members(member_code);
        """)
        defaults = {"organization": "Community Library", "organization_type": "Public library",
                    "loan_days": "14", "currency": "KES", "fine_per_day": "0", "contact": ""}
        db.executemany("INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)", defaults.items())
        count = db.execute("SELECT COUNT(*) FROM books").fetchone()[0]
        if not count and seed_demo:
            db.executemany("INSERT INTO books(title,author,isbn,category,location,total_copies) VALUES (?,?,?,?,?,?)", [
                ("The Quiet Architecture", "Mara Ellis", "978-1-5555-0101-1", "Design", "A-12", 4),
                ("Field Notes on Tomorrow", "Jonah Reed", "978-1-5555-0102-8", "Science", "B-04", 3),
                ("A Map of Small Things", "Amara Njeri", "978-1-5555-0103-5", "Literature", "C-09", 2),
                ("The Practical Handbook", "Robin Okafor", "978-1-5555-0104-2", "Reference", "R-01", 5),
                ("Learning Together", "Mina Patel", "978-1-5555-0105-9", "Education", "D-03", 3)])
            db.executemany("INSERT INTO members(name,email,phone,member_type,member_code) VALUES (?,?,?,?,?)", [
                ("Amina Hassan", "amina@example.org", "+254 700 000 001", "Student", "MBR-1001"),
                ("Daniel Mwangi", "daniel@example.org", "+254 700 000 002", "Staff", "MBR-1002"),
                ("Grace Wanjiku", "grace@example.org", "+254 700 000 003", "Reader", "MBR-1003"),
                ("Noah Otieno", "noah@example.org", "+254 700 000 004", "Researcher", "MBR-1004")])
            db.executemany("INSERT INTO loans(book_id,member_id,checked_out,due_date) VALUES (?,?,?,?)", [
                (1, 1, (date.today()-timedelta(days=5)).isoformat(), (date.today()+timedelta(days=9)).isoformat()),
                (2, 2, (date.today()-timedelta(days=20)).isoformat(), (date.today()-timedelta(days=6)).isoformat()),
                (3, 3, (date.today()-timedelta(days=3)).isoformat(), (date.today()+timedelta(days=11)).isoformat())])


def audit(action: str, details: str = ""):
    actor = st.session_state.get("auth_user", {}).get("username", "system")
    with connect() as db:
        db.execute("INSERT INTO audit_log(actor,action,details) VALUES (?,?,?)", (actor, action, details[:500]))


def query(sql, params=()):
    return repository.fetch(sql, params)


def setting(key, default=""):
    return repository.setting(key, default)


def metric_data():
    with connect() as db:
        books = db.execute("SELECT COALESCE(SUM(total_copies),0) FROM books").fetchone()[0]
        on_loan = db.execute("SELECT COUNT(*) FROM loans WHERE returned_on IS NULL").fetchone()[0]
        members = db.execute("SELECT COUNT(*) FROM members WHERE active=1").fetchone()[0]
        overdue = db.execute("SELECT COUNT(*) FROM loans WHERE returned_on IS NULL AND due_date < ?", (date.today().isoformat(),)).fetchone()[0]
    return books, on_loan, members, overdue


st.set_page_config(page_title="Shelfwise | Library workspace", page_icon="S", layout="wide", initial_sidebar_state="expanded")
auth.initialize()
st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700&family=Manrope:wght@400;500;600;700;800&display=swap');
:root{--ink:#49352e;--muted:#746b68;--green:#704b3b;--mint:#e1edf7;--paper:#eff6fb;--line:#dce7ef}
.stApp{background:var(--paper);font-family:'DM Sans',sans-serif;color:var(--ink)}
[data-testid="stSidebar"]{background:#e4eff8;border-right:1px solid var(--line)}
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p{color:var(--muted)}
h1,h2,h3{font-family:'Manrope',sans-serif!important;letter-spacing:-.035em;color:var(--ink)}
h1{font-size:2.15rem!important;font-weight:700!important} h2{font-size:1.35rem!important;font-weight:700!important}
.eyebrow{font-size:.7rem;font-weight:700;letter-spacing:.14em;text-transform:uppercase;color:var(--green);margin-bottom:.45rem}
.subtitle{color:var(--muted);font-size:.94rem;margin-top:-.65rem;margin-bottom:1.5rem}
[data-testid="stMetric"]{background:#fbfdff;border:1px solid var(--line);padding:1.15rem 1.25rem;border-radius:13px;box-shadow:0 3px 10px #49352e0a}
[data-testid="stMetricLabel"]{color:var(--muted)!important;font-size:.78rem!important}
[data-testid="stMetricValue"]{font-family:'Manrope',sans-serif;color:var(--ink);font-size:1.8rem!important;font-weight:700}
div.stButton>button[kind="primary"]{background:var(--green);border:0;border-radius:9px;font-weight:600;color:#fff}
div.stButton>button{border-radius:9px} .stTextInput input,.stNumberInput input,.stSelectbox>div>div{border-radius:8px}
[data-testid="stForm"]{border:0!important;padding:0!important}
[data-testid="stVerticalBlockBorderWrapper"]{background:#fbfdff;border:1px solid var(--line);border-radius:18px;box-shadow:0 14px 40px #49352e12}
div[data-testid="stDataFrame"]{border:1px solid var(--line);border-radius:11px;overflow:hidden}
.note{padding:1rem 1.1rem;background:var(--mint);border-radius:10px;color:#573d33;font-size:.88rem}
.auth-brand{text-align:center;color:var(--green);font-size:.78rem;font-weight:800;letter-spacing:.2em;margin:.15rem 0 1.25rem}
.auth-help{text-align:center;color:var(--muted);font-size:.9rem;margin-top:-.4rem;margin-bottom:1.4rem}
footer{visibility:hidden}
</style>""", unsafe_allow_html=True)

if auth.needs_setup():
    if DATABASE_URL and not BOOTSTRAP_TOKEN:
        st.error("Company database setup is locked. Configure SHELFWISE_BOOTSTRAP_TOKEN as a deployment secret before creating the first owner account.")
        st.stop()
    st.markdown("<div class='eyebrow'>First time setup</div>", unsafe_allow_html=True)
    st.title("Create your secure library workspace")
    st.markdown("Set up your organization and owner account. Passwords are stored as salted PBKDF2 hashes.")
    with st.form("first_owner_setup"):
        bootstrap_entry=st.text_input("One-time setup token",type="password") if DATABASE_URL else ""
        organization_name=st.text_input("Organization name")
        library_types=["Public library","School library","Academic library","Workplace library","Specialist library","Community library","Other"]
        library_type=st.selectbox("Library type",library_types)
        full_name=st.text_input("Owner's full name")
        username=st.text_input("Owner username")
        password=st.text_input("Password (at least 12 characters)",type="password")
        confirm_password=st.text_input("Confirm password",type="password")
        include_demo=st.checkbox("Start with sample books and members",value=False)
        submitted=st.form_submit_button("Create secure workspace",type="primary")
    if submitted:
        if DATABASE_URL and not hmac.compare_digest(bootstrap_entry,BOOTSTRAP_TOKEN): st.error("The one-time setup token is incorrect.")
        elif not all((organization_name.strip(),full_name.strip(),username.strip())): st.error("Complete the organization name, owner name, and username.")
        elif len(password)<12: st.error("Use a password with at least 12 characters.")
        elif password!=confirm_password: st.error("The passwords do not match.")
        elif auth.organization_exists(organization_name): st.error("An organization with that name already exists.")
        else:
            try:
                org_id=auth.create_workspace(organization_name,library_type,username,full_name,password,preserve_database=True)
                user=auth.authenticate(username,password)
                st.session_state["auth_user"]=user
                initialize(seed_demo=include_demo)
                with connect() as db:
                    db.executemany("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                   [("organization",organization_name.strip()),("organization_type",library_type)])
                audit("workspace_created",organization_name.strip())
                st.rerun()
            except integrity_errors():
                st.error("That username is already in use. Choose another one.")
    st.stop()

if OIDC_ENABLED:
    if st.user.is_logged_in:
        oidc_email = str(st.user.email or "").strip().lower()
        oidc_user = auth.authenticate_oidc(oidc_email)
        if oidc_user is None:
            st.error("Your company account is not provisioned for a Shelfwise library. Ask your library administrator to add your company email under Staff access.")
            if st.button("Sign out of company account"):
                st.logout()
            st.stop()
        st.session_state["auth_user"] = oidc_user
    else:
        st.session_state.pop("auth_user", None)

if not st.session_state.get("auth_user"):
    _, auth_column, _ = st.columns([1.1, 1.05, 1.1])
    with auth_column:
        with st.container(border=True):
            st.markdown("<div class='auth-brand'>SHELFWISE</div>", unsafe_allow_html=True)
            if st.session_state.get("exit_requested"):
                st.title("Youâ€™re signed out")
                st.markdown("<div class='auth-help'>Your Shelfwise session has ended. You can close this browser tab to leave the system.</div>", unsafe_allow_html=True)
                if st.button("Return to sign in",type="primary",use_container_width=True):
                    st.session_state["exit_requested"] = False
                    st.rerun()
                st.stop()
            st.title("Welcome back")
            st.markdown("<div class='auth-help'>Sign in to your library workspace.</div>", unsafe_allow_html=True)
            if st.session_state.pop("signed_out_notice", False):
                st.success("You have signed out successfully.")
            if OIDC_ENABLED:
                if st.button("Sign in with company account",type="primary",use_container_width=True):
                    st.login()
            else:
                with st.form("staff_login"):
                    login_name=st.text_input("Username",placeholder="Enter your staff username")
                    login_password=st.text_input("Password",type="password",placeholder="Enter your password")
                    login_submitted=st.form_submit_button("Sign in",type="primary",use_container_width=True)
                if login_submitted:
                    signed_in=auth.authenticate(login_name,login_password)
                    if signed_in:
                        st.session_state["auth_user"]=signed_in
                        st.session_state["signed_out_notice"] = False
                        st.session_state["exit_requested"] = False
                        st.rerun()
                    st.error("Sign-in failed. Check your details; repeated failed attempts are temporarily rate-limited.")
            st.divider()
            if st.button("Exit Shelfwise",use_container_width=True):
                st.session_state["exit_requested"] = True
                st.rerun()
    st.stop()

current_user=auth.get_active_session(int(st.session_state["auth_user"]["id"]))
if current_user is None:
    st.session_state.pop("auth_user",None)
    st.error("This staff account has been deactivated. Contact your organization administrator.")
    st.stop()
st.session_state["auth_user"]=current_user
initialize()
can_manage=current_user["role"] in ("Owner","Administrator","Librarian")
is_admin=current_user["role"] in ("Owner","Administrator")

with st.sidebar:
    st.markdown("<div style='font-family:Manrope;font-size:1.28rem;font-weight:800;color:#49352e;padding:.4rem 0 1.2rem'>SHELFWISE</div>", unsafe_allow_html=True)
    st.markdown(f"**{setting('organization')}**  \n{setting('organization_type')}  \n{current_user['full_name']} | {current_user['role']}")
    st.divider()
    pages=["Overview","Books","Members","Reports"]
    if current_user["role"]!="Viewer": pages.append("Circulation")
    if is_admin: pages.extend(["Staff access","Settings"])
    section = st.radio("WORKSPACE", pages, label_visibility="visible")
    st.divider()
    st.caption("Organization data is isolated from other libraries.")
    if st.button("Sign out",use_container_width=True):
        st.session_state.pop("auth_user",None)
        st.session_state["signed_out_notice"] = True
        st.session_state["exit_requested"] = False
        if OIDC_ENABLED and st.user.is_logged_in:
            st.logout()
        st.rerun()

org = setting("organization")
if section == "Overview":
    st.markdown("<div class='eyebrow'>Your library at a glance</div>", unsafe_allow_html=True)
    st.title(f"Good day, {org}.")
    st.markdown("<div class='subtitle'>Here's what's happening in your collection today.</div>", unsafe_allow_html=True)
    total, loans, members, overdue = metric_data()
    a,b,c,d = st.columns(4)
    a.metric("Collection", f"{total:,}", "total copies")
    b.metric("On loan", f"{loans:,}", "active checkouts")
    c.metric("Active members", f"{members:,}", "registered readers")
    d.metric("Overdue", f"{overdue:,}", delta=f"{overdue} late" if overdue else "All clear", help="Needs attention: active loans past their due date.", delta_color="inverse")
    st.write("")
    left, right = st.columns([1.55,1], gap="large")
    with left:
        st.subheader("Due dates & checkouts")
        recent = query("""SELECT b.title AS Title,m.name AS Member,l.checked_out AS "Checked out",l.due_date AS "Due date",
          CASE WHEN l.due_date < date('now','localtime') THEN 'Overdue' ELSE 'On time' END AS Status
          FROM loans l JOIN books b ON b.id=l.book_id JOIN members m ON m.id=l.member_id
          WHERE l.returned_on IS NULL ORDER BY l.due_date LIMIT 7""")
        if recent.empty: st.info("No books are currently checked out.")
        else: st.dataframe(recent, use_container_width=True, hide_index=True, column_config={"Status":st.column_config.TextColumn("Status")})
        st.caption("Loan length and fine rules can be adjusted in Settings.")
    with right:
        st.subheader("Collection mix")
        categories = query("SELECT category AS Category, SUM(total_copies) AS Copies FROM books GROUP BY category ORDER BY Copies DESC")
        if not categories.empty:
            measure=st.radio("Show",["Copies","Available"],horizontal=True,key="overview_stock_measure")
            if measure=="Available":
                categories=query("""SELECT b.category AS Category,SUM(b.total_copies-COALESCE(x.borrowed,0)) AS Available FROM books b
                  LEFT JOIN (SELECT book_id,COUNT(*) borrowed FROM loans WHERE returned_on IS NULL GROUP BY book_id) x ON x.book_id=b.id
                  GROUP BY b.category ORDER BY Available DESC""")
            st.bar_chart(categories, x="Category", y=measure, color="#805642", height=245)
        st.markdown("<div class='note'>Tip: Add clear shelf locations to help your team find a title quickly.</div>", unsafe_allow_html=True)

elif section == "Books":
    st.markdown("<div class='eyebrow'>Collection</div>", unsafe_allow_html=True); st.title("Books & resources")
    st.markdown("<div class='subtitle'>Catalog books, learning materials, equipment, or any resource your library lends.</div>", unsafe_allow_html=True)
    if can_manage:
        with st.expander("+ Add a title to the catalog", expanded=False):
            with st.form("add_book", clear_on_submit=True):
                c1,c2 = st.columns(2); title=c1.text_input("Title *"); author=c2.text_input("Author / creator *")
                c1,c2,c3 = st.columns(3); isbn=c1.text_input("ISBN / reference ID"); category=c2.text_input("Category", value="General"); location=c3.text_input("Shelf / location")
                copies=st.number_input("Number of copies", min_value=1, value=1, step=1)
                if st.form_submit_button("Add to collection", type="primary"):
                    if not title.strip() or not author.strip(): st.error("Enter a title and author to continue.")
                    else:
                        with connect() as db: db.execute("INSERT INTO books(title,author,isbn,category,location,total_copies) VALUES (?,?,?,?,?,?)",(title.strip(),author.strip(),isbn.strip(),category.strip() or "General",location.strip(),copies))
                        audit("book_added",title.strip())
                        st.success(f'Added "{title}" to the collection.'); st.rerun()
        with st.expander("Import a catalog from CSV"):
            st.caption("Required columns: title, author. Optional columns: isbn, category, location, copies.")
            template=pd.DataFrame([{"title":"Example resource","author":"Creator name","isbn":"REF-001","category":"General","location":"A-01","copies":2}])
            st.download_button("Download CSV template",template.to_csv(index=False).encode("utf-8-sig"),"shelfwise-catalog-template.csv","text/csv")
            catalog_file=st.file_uploader("Choose a catalog CSV",type=["csv"],key="catalog_csv_upload")
            if catalog_file is not None:
                try:
                    import_frame=pd.read_csv(catalog_file)
                    st.caption(f"Preview | {len(import_frame)} rows")
                    st.dataframe(import_frame.head(8),use_container_width=True,hide_index=True)
                    if st.button("Import catalog rows",type="primary",key="import_catalog"):
                        added,skipped=library.import_books(import_frame)
                        audit("catalog_imported",f"added={added}; skipped={skipped}")
                        st.success(f"Imported {added} titles."); st.rerun()
                except (ValueError,UnicodeDecodeError,pd.errors.ParserError) as error:
                    st.error(f"Could not import this CSV: {error}")
    books=library.catalog()
    search_col, category_col, stock_col = st.columns([2,1,1])
    find=search_col.text_input("Search the catalog", placeholder="Search title, author, category, or ID...")
    book_categories=sorted(books["Category"].dropna().unique().tolist()) if not books.empty else []
    category_filter=category_col.selectbox("Category",["All"]+book_categories,key="catalog_category")
    stock_filter=stock_col.selectbox("Availability",["All","Available now","Fully borrowed"],key="catalog_stock")
    if find: books=books[books.astype(str).apply(lambda col: col.str.contains(find,case=False,na=False)).any(axis=1)]
    if category_filter!="All": books=books[books["Category"]==category_filter]
    if stock_filter=="Available now": books=books[books["Available"]>0]
    elif stock_filter=="Fully borrowed": books=books[books["Available"]==0]
    st.caption(f"{len(books)} titles in view"); st.dataframe(books, use_container_width=True, hide_index=True)

elif section == "Members":
    st.markdown("<div class='eyebrow'>People</div>", unsafe_allow_html=True); st.title("Members")
    st.markdown("<div class='subtitle'>Manage member records and keep contact details ready for the lending desk.</div>", unsafe_allow_html=True)
    registration,directory=st.columns([0.9,1.65],gap="large")
    with registration:
        with st.container(border=True):
            st.markdown("### Register a member")
            st.caption("Create a member profile for borrowing access.")
            if can_manage:
                with st.form("add_member",clear_on_submit=True):
                    name=st.text_input("Full name *",placeholder="e.g. Amina Hassan")
                    kind=st.selectbox("Member type",["Reader","Student","Staff","Researcher","Faculty","Guest","Other"])
                    code=st.text_input("Member ID",placeholder="Optional library card number")
                    st.markdown("**Contact details**")
                    email=st.text_input("Email address",placeholder="name@example.com")
                    phone=st.text_input("Phone number",placeholder="Include country code")
                    st.caption("Only the full name is required. Member IDs must be unique.")
                    if st.form_submit_button("Register member",type="primary",use_container_width=True):
                        if not name.strip(): st.error("Enter the member's name.")
                        else:
                            try:
                                with connect() as db: db.execute("INSERT INTO members(name,email,phone,member_type,member_code) VALUES (?,?,?,?,?)",(name.strip(),email.strip(),phone.strip(),kind,code.strip() or None))
                                audit("member_registered",name.strip())
                                st.success(f"Registered {name}."); st.rerun()
                            except integrity_errors(): st.error("That member ID is already in use.")
            else: st.info("Your account has read-only access to member records.")
    with directory:
        st.markdown("### Member directory")
        members=library.members(include_archived=True)
        active_count=int((members["Status"]=="Active").sum()) if not members.empty else 0
        archived_count=int((members["Status"]=="Archived").sum()) if not members.empty else 0
        active_loans=int(members.loc[members["Status"]=="Active","On loan"].sum()) if not members.empty else 0
        metric1,metric2,metric3=st.columns(3)
        metric1.metric("Active members",active_count)
        metric2.metric("Archived",archived_count)
        metric3.metric("Open loans",active_loans)
        search_col,type_col,status_col=st.columns([1.5,1,1])
        find=search_col.text_input("Search",placeholder="Name, ID, email, or phone...",key="member_search")
        member_types=sorted(members["Type"].dropna().unique().tolist()) if not members.empty else []
        member_filter=type_col.selectbox("Type",["All"]+member_types,key="member_type_filter")
        member_status=status_col.selectbox("Status",["Active","Archived","All"],key="member_status_filter")
        if member_status!="All": members=members[members["Status"]==member_status]
        if find: members=members[members.astype(str).apply(lambda col:col.str.contains(find,case=False,na=False)).any(axis=1)]
        if member_filter!="All": members=members[members["Type"]==member_filter]
        st.caption(f"{len(members)} member{'s' if len(members)!=1 else ''} found")
        st.dataframe(members,use_container_width=True,hide_index=True)
        if can_manage:
            with st.expander("Remove a member"):
                removable=library.members(include_archived=True)
                if removable.empty: st.info("There are no member records to remove.")
                else:
                    choices={f"{row.Name} | {row['Member ID']} | {row.Status}":int(row.ID) for _,row in removable.iterrows()}
                    selected=st.selectbox("Choose a member",list(choices),key="remove_member_select")
                    confirm=st.checkbox("I confirm that I want to remove this member.",key="remove_member_confirm")
                    if st.button("Remove member",type="primary",disabled=not confirm,key="remove_member_button"):
                        result=library.remove_member(choices[selected])
                        audit(f"member_{result}",selected)
                        if result=="archived": st.success("Member archived. Their borrowing history is preserved.")
                        else: st.success("Member deleted.")
                        st.rerun()

elif section == "Circulation":
    st.markdown("<div class='eyebrow'>Lending desk</div>", unsafe_allow_html=True); st.title("Circulation")
    st.markdown("<div class='subtitle'>Check out a resource, see what is due, and record returns.</div>", unsafe_allow_html=True)
    tab1,tab2=st.tabs(["Check out","Returns & active loans"])
    with tab1:
        books=query("""SELECT b.id,b.title,b.author,b.total_copies,(b.total_copies-COALESCE(x.n,0)) available FROM books b LEFT JOIN
          (SELECT book_id,COUNT(*) n FROM loans WHERE returned_on IS NULL GROUP BY book_id) x ON x.book_id=b.id
          WHERE b.total_copies>COALESCE(x.n,0) ORDER BY b.title""")
        members=query("SELECT id,name,member_code FROM members WHERE active=1 ORDER BY name")
        if books.empty: st.info("No copies are available right now. Record a return to make a copy available.")
        elif members.empty: st.info("Register a member before creating a checkout.")
        else:
            with st.form("checkout"):
                book_map={f"{r.title} - {r.author} ({r.available} available)":Book(int(r.id),r.title,r.author,"",int(r.total_copies),int(r.available)) for r in books.itertuples()}
                member_map={member.label:member for member in (Member(int(r.id),r.name,"",r.member_code) for r in members.itertuples())}
                book_label=st.selectbox("Resource",list(book_map)); member_label=st.selectbox("Member",list(member_map)); due=st.date_input("Due date",value=date.today()+timedelta(days=int(setting("loan_days","14"))),min_value=date.today())
                if st.form_submit_button("Confirm checkout",type="primary"):
                    try:
                        library.check_out(book_map[book_label],member_map[member_label],due)
                        audit("loan_checked_out",f"{book_label} -> {member_label}")
                        st.success(f"Checked out to {member_label}."); st.rerun()
                    except ValueError as error: st.error(str(error))
    with tab2:
        open_loans=query("""SELECT l.id AS Loan,b.title AS Resource,b.author AS Author,m.name AS Member,COALESCE(m.member_code,'-') AS "Member ID",
          l.checked_out AS "Checked out",l.due_date AS "Due date",CASE WHEN l.due_date<date('now','localtime') THEN 'Overdue' ELSE 'On time' END AS Status
          FROM loans l JOIN books b ON b.id=l.book_id JOIN members m ON m.id=l.member_id WHERE l.returned_on IS NULL ORDER BY l.due_date""")
        if open_loans.empty: st.info("No active loans.")
        else:
            rate=float(setting("fine_per_day","0"))
            open_loans["Estimated fine"] = open_loans.apply(lambda row:f"{setting('currency','KES')} {Loan(int(row['Loan']),date.fromisoformat(row['Due date'])).fine(rate):,.2f}",axis=1)
            st.dataframe(open_loans.drop(columns=["Loan"]),use_container_width=True,hide_index=True)
            loan_ids=dict(zip(open_loans.apply(lambda r:f"{r['Resource']} | {r['Member']} | due {r['Due date']}",axis=1),open_loans["Loan"].astype(int)))
            with st.form("return_book"):
                selection=st.selectbox("Select a loan to return",list(loan_ids)); returned=st.date_input("Return date",value=date.today())
                if st.form_submit_button("Record return",type="primary"):
                    library.return_loan(loan_ids[selection],returned)
                    audit("loan_returned",selection)
                    st.success("Return recorded."); st.rerun()
            with st.form("renew_loan"):
                renewal=st.selectbox("Select a loan to renew",list(loan_ids),key="renew_loan_selection")
                current_due=date.fromisoformat(open_loans.loc[open_loans["Loan"]==loan_ids[renewal],"Due date"].iloc[0])
                new_due=st.date_input("New due date",value=max(current_due,date.today())+timedelta(days=int(setting("loan_days","14"))),min_value=date.today(),key="renew_due_date")
                if st.form_submit_button("Renew loan"):
                    try:
                        library.renew_loan(loan_ids[renewal],new_due)
                        audit("loan_renewed",f"{renewal} -> {new_due.isoformat()}")
                        st.success("Loan renewed."); st.rerun()
                    except ValueError as error: st.error(str(error))

elif section == "Reports":
    st.markdown("<div class='eyebrow'>Insights</div>", unsafe_allow_html=True); st.title("Reports")
    st.markdown("<div class='subtitle'>Choose what to explore. The chart, summary, and history update together as you filter.</div>", unsafe_allow_html=True)
    all_categories=query("SELECT DISTINCT category AS Category FROM books ORDER BY category")["Category"].dropna().tolist()
    filters=st.columns([1.15,1.25,1.5,1.2])
    chart_kind=filters[0].selectbox("View",["Collection by category","Most borrowed titles","Checkout activity"],key="report_chart")
    category_choice=filters[1].selectbox("Category",["All categories"]+all_categories,key="report_category")
    search=filters[2].text_input("Find title or member",placeholder="Type to filter results...",key="report_search")
    date_range=filters[3].date_input("Checkout dates",value=(date.today()-timedelta(days=365),date.today()),key="report_dates")
    history=query("""SELECT l.id AS Loan,b.id AS BookID,b.title AS Resource,b.author AS Author,b.category AS Category,m.name AS Member,l.checked_out AS "Checked out",l.due_date AS "Due date",COALESCE(l.returned_on,'Active') AS Returned FROM loans l JOIN books b ON b.id=l.book_id JOIN members m ON m.id=l.member_id ORDER BY l.checked_out DESC""")
    book_data=library.catalog()
    if category_choice!="All categories":
        book_data=book_data[book_data["Category"]==category_choice]
        history=history[history["Category"]==category_choice]
    if search:
        book_mask=book_data[["Title","Author","Category","ISBN / ID"]].astype(str).apply(lambda col:col.str.contains(search,case=False,na=False)).any(axis=1)
        book_data=book_data[book_mask]
        history=history[history[["Resource","Author","Member"]].astype(str).apply(lambda col:col.str.contains(search,case=False,na=False)).any(axis=1)]
    if isinstance(date_range,tuple) and len(date_range)==2:
        start_date,end_date=date_range
        history=history[(history["Checked out"]>=start_date.isoformat())&(history["Checked out"]<=end_date.isoformat())]
    a,b,c=st.columns(3)
    a.metric("Titles in this view",f"{len(book_data):,}")
    b.metric("Copies in this view",f"{int(book_data['Copies'].sum()) if not book_data.empty else 0:,}")
    c.metric("Checkouts in selected period",f"{len(history):,}")
    left,right=st.columns([1.35,1],gap="large")
    with left:
        st.subheader(chart_kind)
        if chart_kind=="Collection by category":
            chart_data=book_data.groupby("Category",as_index=False).agg(Copies=("Copies","sum"),Available=("Available","sum"))
            if not chart_data.empty:
                stock_metric=st.radio("Measure",["Copies","Available"],horizontal=True,key="stock_measure")
                st.bar_chart(chart_data,x="Category",y=stock_metric,color="#805642",height=330)
            else: st.info("No collection items match these filters.")
        elif chart_kind=="Most borrowed titles":
            popular=history.groupby(["Resource","Author"],as_index=False).size().rename(columns={"size":"Checkouts"}).sort_values("Checkouts",ascending=False).head(10)
            if not popular.empty: st.bar_chart(popular.set_index("Resource")["Checkouts"],color="#805642",height=330)
            else: st.info("No checkouts match this category, search, and date range.")
        else:
            if not history.empty:
                activity=history.assign(Date=pd.to_datetime(history["Checked out"]).dt.to_period("M").astype(str)).groupby("Date",as_index=False).size().rename(columns={"size":"Checkouts"})
                st.line_chart(activity.set_index("Date")["Checkouts"],color="#805642",height=330)
            else: st.info("No checkouts match this category, search, and date range.")
    with right:
        st.subheader("Titles in this view")
        st.dataframe(book_data[["Title","Author","Category","Copies","Available"]],use_container_width=True,hide_index=True,height=330)
    st.subheader("Loan history | filtered results")
    rate=float(setting("fine_per_day","0")); today=date.today()
    due_dates=pd.to_datetime(history["Due date"],errors="coerce")
    returned_dates=pd.to_datetime(history["Returned"].replace("Active",today.isoformat()),errors="coerce")
    history["Overdue days"]=(returned_dates-due_dates).dt.days.clip(lower=0).fillna(0).astype(int)
    currency=setting("currency","KES")
    history["Fine"]=history["Overdue days"].map(lambda days:f"{currency} {days*rate:,.2f}")
    st.dataframe(history.drop(columns=["Loan","BookID","Category","Author"]),use_container_width=True,hide_index=True)
    st.download_button("Download filtered history | CSV",history.drop(columns=["Loan","BookID"]).to_csv(index=False).encode("utf-8-sig"),"library-loan-history.csv","text/csv")

elif section == "Staff access":
    st.markdown("<div class='eyebrow'>Security & governance</div>", unsafe_allow_html=True); st.title("Staff access")
    st.markdown("<div class='subtitle'>Manage who can use this library and review the activity history.</div>", unsafe_allow_html=True)
    with st.expander("+ Add a staff account"):
        with st.form("create_staff",clear_on_submit=True):
            c1,c2=st.columns(2); staff_name=c1.text_input("Full name"); staff_username=c2.text_input("Company email" if OIDC_ENABLED else "Username")
            if not OIDC_ENABLED:
                staff_password=st.text_input("Temporary password (12+ characters)",type="password")
            else:
                staff_password=""
                st.caption("Staff sign in with the company identity provider; provision the exact email address used by SSO.")
            staff_role=st.selectbox("Role",["Administrator","Librarian","Viewer"])
            if st.form_submit_button("Create staff account",type="primary"):
                if not staff_name.strip() or not staff_username.strip(): st.error("Enter a name and username.")
                else:
                    try:
                        if OIDC_ENABLED:
                            auth.create_oidc_user(current_user["organization_id"],staff_username,staff_name,staff_role)
                        else:
                            auth.create_user(current_user["organization_id"],staff_username,staff_name,staff_password,staff_role)
                        audit("staff_account_created",f"{staff_username.strip()} | {staff_role}")
                        st.success(f"Account created for {staff_name}."); st.rerun()
                    except (ValueError,)+integrity_errors() as error: st.error(str(error) if isinstance(error,ValueError) else "That username is already in use.")
    users=auth.list_users(current_user["organization_id"])
    if users:
        st.subheader("Accounts in this organization")
        st.dataframe(pd.DataFrame([dict(zip(user.keys(), user)) for user in users]).drop(columns=["id"]),use_container_width=True,hide_index=True)
        editable=[user for user in users if user["role"]!="Owner"]
        if editable:
            editable_by_id={int(user["id"]):user for user in editable}
            with st.expander("Update staff access"):
                selected_user_id=st.selectbox("Staff account",list(editable_by_id),format_func=lambda user_id:f"{editable_by_id[user_id]['full_name']} | {editable_by_id[user_id]['username']}",key="access_user")
                selected_user=editable_by_id[selected_user_id]
                with st.form("update_staff"):
                    updated_role=st.selectbox("Role",["Administrator","Librarian","Viewer"],index=["Administrator","Librarian","Viewer"].index(selected_user["role"]))
                    active=st.checkbox("Account active",value=bool(selected_user["active"]))
                    if st.form_submit_button("Save access changes",type="primary"):
                        auth.update_user(current_user,int(selected_user["id"]),updated_role,active)
                        audit("staff_access_updated",f"{selected_user['username']} | {updated_role} | active={active}")
                        st.success("Staff access updated."); st.rerun()
            with st.expander("Reset a staff password"):
                with st.form("reset_staff_password"):
                    reset_user_id=st.selectbox("Staff account",list(editable_by_id),format_func=lambda user_id:f"{editable_by_id[user_id]['full_name']} | {editable_by_id[user_id]['username']}",key="reset_user")
                    reset_user=editable_by_id[reset_user_id]
                    reset_password=st.text_input("New password (12+ characters)",type="password")
                    if st.form_submit_button("Reset password"):
                        try:
                            auth.reset_password(current_user["organization_id"],int(reset_user["id"]),reset_password)
                            audit("staff_password_reset",reset_user["username"])
                            st.success("Password reset. Share the new password with the staff member securely.")
                        except ValueError as error: st.error(str(error))
    with st.expander("Audit history"):
        audit_rows=query("SELECT occurred_at AS Time,actor AS Staff,action AS Action,details AS Details FROM audit_log ORDER BY id DESC LIMIT 200")
        st.dataframe(audit_rows,use_container_width=True,hide_index=True)
        st.download_button("Download audit history | CSV",audit_rows.to_csv(index=False).encode("utf-8-sig"),"shelfwise-audit.csv","text/csv")
    with st.expander("Download a library database backup"):
        if DATABASE_URL:
            st.warning("This CSV export contains member and loan records. It is not a substitute for automated PostgreSQL backups and restore testing.")
        else:
            st.warning("This backup contains member and loan records. Store it securely and limit access.")
        backup_bytes,backup_name,backup_type=workspace_export()
        st.download_button("Download workspace export",backup_bytes,backup_name,backup_type)
    if current_user["role"]=="Owner":
        with st.expander("Create a separate library organization"):
            st.caption("Each organization receives a separate local database and a separate owner account.")
            with st.form("new_organization"):
                new_org=st.text_input("Organization name"); new_type=st.selectbox("Library type",["Public library","School library","Academic library","Workplace library","Specialist library","Community library","Other"],key="new_org_type")
                new_owner=st.text_input("New owner username"); new_owner_name=st.text_input("New owner full name"); new_owner_password=st.text_input("New owner password (12+ characters)",type="password")
                if st.form_submit_button("Create organization"):
                    if not all((new_org.strip(),new_owner.strip(),new_owner_name.strip())): st.error("Complete all organization and owner fields.")
                    elif len(new_owner_password)<12: st.error("Use a password with at least 12 characters.")
                    elif auth.organization_exists(new_org): st.error("An organization with that name already exists.")
                    else:
                        try:
                            org_id=auth.create_workspace(new_org,new_type,new_owner,new_owner_name,new_owner_password)
                            old_user=current_user
                            if DATABASE_URL:
                                st.session_state["auth_user"]={**current_user,"database_schema":f"library_org_{org_id}"}
                            else:
                                st.session_state["auth_user"]={**current_user,"database_path":str(DB_PATH.parent/f"library_org_{org_id}.db")}
                            initialize()
                            with connect() as db:
                                db.executemany("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",[("organization",new_org.strip()),("organization_type",new_type)])
                            st.session_state["auth_user"]=old_user
                            audit("organization_created",new_org.strip())
                            st.success(f"Created separate workspace for {new_org}."); st.rerun()
                        except integrity_errors(): st.error("That username is already in use.")

elif section == "Settings":
    st.markdown("<div class='eyebrow'>Workspace</div>", unsafe_allow_html=True); st.title("Library settings")
    st.markdown("<div class='subtitle'>Make Shelfwise yours. These settings adapt to public, school, academic, workplace, and specialist libraries.</div>", unsafe_allow_html=True)
    with st.form("settings"):
        organization=st.text_input("Organization name",value=setting("organization")); kinds=["Public library","School library","Academic library","Workplace library","Specialist library","Community library","Other"]; selected=setting("organization_type"); organization_type=st.selectbox("Library type",kinds,index=kinds.index(selected) if selected in kinds else len(kinds)-1)
        a,b,c=st.columns(3); loan_days=a.number_input("Standard loan period (days)",min_value=1,max_value=365,value=int(setting("loan_days","14"))); currency=b.selectbox("Currency",["KES","USD","EUR","GBP","UGX","TZS","ZAR","INR","Other"],index=["KES","USD","EUR","GBP","UGX","TZS","ZAR","INR","Other"].index(setting("currency","KES")) if setting("currency","KES") in ["KES","USD","EUR","GBP","UGX","TZS","ZAR","INR","Other"] else 8); fine=c.number_input("Daily overdue fine",min_value=0.0,value=float(setting("fine_per_day","0")),step=1.0)
        contact=st.text_input("Contact email or phone",value=setting("contact"))
        if st.form_submit_button("Save settings",type="primary"):
            values={"organization":organization.strip() or "My Library","organization_type":organization_type,"loan_days":str(loan_days),"currency":currency,"fine_per_day":str(fine),"contact":contact.strip()}
            with connect() as db: db.executemany("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",values.items())
            audit("settings_updated",organization.strip())
            st.success("Library settings saved."); st.rerun()
    st.divider(); st.subheader("Your data")
    total,loans,members,overdue=metric_data(); st.markdown(f"<div class='note'>Your records are stored locally in <code>library.db</code> alongside this app. Current workspace: {total} copies | {members} members | {loans} active loans.</div>",unsafe_allow_html=True)


