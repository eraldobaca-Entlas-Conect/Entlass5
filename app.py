import csv
import io
from html import escape
import os
import re
import secrets
import sqlite3
import threading

try:
    import psycopg
    from psycopg.rows import dict_row
except Exception:
    psycopg = None
    dict_row = None

from datetime import datetime, timedelta

from flask import (
    g,
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    session,
    flash,
    jsonify,
    send_file,
    abort
)

from werkzeug.security import (
    generate_password_hash,
    check_password_hash
)

from reportlab.lib.pagesizes import A4

from reportlab.platypus import (
    SimpleDocTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle
)

from reportlab.lib import colors

from reportlab.lib.styles import (
    getSampleStyleSheet
)

from reportlab.lib.enums import TA_CENTER

from notifications import (
    FAMILY_MESSAGES, notify_family, public_url, send_invoice,
    send_taxi_request
)
import pypdfium2 as pdfium
import ui


# =========================================================
# APPLICATION
# =========================================================

app = Flask(__name__)

# PDFium is not safe to use from two threads at once.
PDF_LOCK = threading.Lock()

ui.init_app(app)

app.secret_key = os.getenv(
    "SECRET_KEY",
    "demo-change-this-secret"
)


# =========================================================
# SESSION CONFIGURATION
# =========================================================

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,

    SESSION_COOKIE_SAMESITE=os.getenv(
        "SESSION_COOKIE_SAMESITE",
        "Lax"
    ),

    SESSION_COOKIE_SECURE=os.getenv(
        "SESSION_COOKIE_SECURE",
        "true"
    ).lower() == "true",

    SESSION_COOKIE_PATH="/",

    # Stay signed in when the app is closed, for one shift without use.
    # Longer would be risky: ward tablets are shared and show patient data.
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
)


# =========================================================
# DATABASE CONFIGURATION
# =========================================================

DB = os.getenv(
    "DATABASE_PATH",
    "entlass_connect.db"
)

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    ""
)

USE_POSTGRES = bool(
    DATABASE_URL
)

DEMO = os.getenv(
    "DEMO_MODE",
    "true"
).lower() == "true"


# =========================================================
# STATUS
# =========================================================

STATUS = [
    "NEW",
    "OFFERED",
    "ACCEPTED",
    "TO_PICKUP",
    "PICKED_UP",
    "TO_DESTINATION",
    "ARRIVED",
    "COMPLETED",
    "CANCELLED"
]


NEXT_STATUS = {
    "ACCEPTED": "TO_PICKUP",
    "TO_PICKUP": "PICKED_UP",
    "PICKED_UP": "TO_DESTINATION",
    "TO_DESTINATION": "ARRIVED",
    "ARRIVED": "COMPLETED"
}


# =========================================================
# OFFER TIMEOUT
# =========================================================

OFFER_TIMEOUT_MINUTES = 3


def _utc_now():
    return datetime.utcnow()


def _utc_now_iso():
    return _utc_now().isoformat()


def _parse_datetime(value):
    if not value:
        return None

    try:
        return datetime.fromisoformat(
            str(value).replace("Z", "")
        )
    except Exception:
        return None


def _rejected_driver_ids(c, order_id):
    """Drivers who declined this order; they are not offered it again automatically."""
    return {
        r["driver_id"]
        for r in c.execute(
            "SELECT driver_id FROM order_rejections WHERE order_id=?",
            (order_id,)
        ).fetchall()
    }


# =========================================================
# WHICH DRIVER GETS THE ORDER
# =========================================================

# A taxi is asked at the earliest this long before the pickup. Without this,
# an order entered in the evening for the next day would go to a taxi only
# because no driver is on duty at that moment.
TAXI_WINDOW_HOURS = 2

# A taxi company is asked by email, so it gets more time than a driver.
TAXI_MAIL_TIMEOUT_MINUTES = 10


def taxi_companies_by_mail(c, order_id, only_declined=False):
    """
    Active taxi companies with an email address, in driver form (id None).

    Companies that were already asked for this order are left out. By hand
    (only_declined) a company that did not answer can be asked again.
    """
    return [
        {
            "id": None,
            "name": co["name"],
            "capability": "sitzend",
            "company_id": co["id"],
            "company_name": co["name"],
            "company_kind": "taxi",
        }
        for co in c.execute(
            f"""
            SELECT co.* FROM companies co
            WHERE co.kind='taxi' AND co.active=1 AND COALESCE(co.email,'')<>''
            AND NOT EXISTS(
                SELECT 1 FROM taxi_offers t
                WHERE t.order_id=? AND t.company_id=co.id
                {"AND t.status IN ('DECLINED','CANCELLED')" if only_declined else ""}
            )
            ORDER BY
                (SELECT COUNT(*) FROM taxi_offers t WHERE t.company_id=co.id),
                co.name
            """,
            (order_id,)
        ).fetchall()
    ]


def open_taxi_offer(c, order_id, company):
    """
    One link per request. The email goes out after the response, when the
    offer is stored (see send_taxi_mails).
    """
    token = secrets.token_urlsafe(24)
    close_taxi_offers(c, order_id)
    c.execute(
        """
        INSERT INTO taxi_offers(order_id,company_id,token,status,created_at)
        VALUES(?,?,?,'OPEN',?)
        """,
        (order_id, company["company_id"], token, _utc_now_iso())
    )
    g.setdefault("taxi_mails", []).append(token)


def close_taxi_offers(c, order_id):
    c.execute(
        "UPDATE taxi_offers SET status='EXPIRED' WHERE order_id=? AND status='OPEN'",
        (order_id,)
    )


def taxi_suitable(order):
    """Only for patients who sit and get in and out without any help."""
    return (
        order["transport_type"] == "sitzend"
        and order["needs_help"] is not None
        and int(order["needs_help"]) == 0
    )


def _pickup_is_near(order):
    try:
        pickup = datetime.strptime(
            f"{order['date']} {order['pickup_time']}", "%Y-%m-%d %H:%M"
        ).replace(tzinfo=ui.BERLIN)
    except (TypeError, ValueError):
        return False
    return pickup - datetime.now(ui.BERLIN) <= timedelta(hours=TAXI_WINDOW_HOURS)


def driver_pool(c, order, exclude=(), by_hand=False):
    """
    Drivers who may get this order, best first, and a reason if there are none.

    1. Free drivers of the patient transport companies.
    2. Taxi companies ONLY if none of those is free AND the patient is suitable
       for a taxi AND the pickup is near. A company with an email address is
       asked by email, otherwise its drivers in the app are asked.

    Orders are spread evenly: whoever has waited longest for an offer is next.
    """
    rows = c.execute(
        """
        SELECT d.*, co.name company_name, co.kind company_kind,
            co.email company_email,
            (SELECT COUNT(*) FROM orders o
             WHERE o.driver_id=d.id AND o.status='OFFERED' AND o.id<>?) pending
        FROM drivers d
        LEFT JOIN companies co ON co.id=d.company_id
        WHERE d.available=1 AND (co.id IS NULL OR co.active=1)
        """,
        (order["id"],)
    ).fetchall()

    free = sorted(
        (
            d for d in rows
            if d["id"] not in exclude
            and capability_ok(d["capability"], order["transport_type"])
        ),
        key=lambda d: (d["pending"], d["last_offer_at"] or "", d["name"])
    )

    transport = [d for d in free if d["company_kind"] != "taxi"]

    if transport:
        return transport, ""

    taxis = taxi_companies_by_mail(c, order["id"], by_hand) + [
        d for d in free
        if d["company_kind"] == "taxi" and not d["company_email"]
    ]

    if not taxi_suitable(order):
        return [], "Kein passender Fahrer verfügbar. Ein Taxi kommt für diesen Patienten nicht infrage."
    if not _pickup_is_near(order):
        return [], (
            "Kein passender Fahrer verfügbar. Ein Taxi ist erst ab "
            f"{TAXI_WINDOW_HOURS} Stunden vor der Abholung möglich."
        )
    if not taxis:
        return [], "Kein passender Fahrer und kein Taxi verfügbar."

    return taxis, ""


def _expire_stale_offers(c):
    """
    Expires driver offers after 3 minutes.

    If another suitable available driver exists, the order is
    immediately offered to that driver. Otherwise the order is
    returned to NEW so it can be dispatched again.
    """

    now = _utc_now()

    stale = c.execute(
        """
        SELECT *
        FROM orders
        WHERE status='OFFERED'
        AND offer_started_at IS NOT NULL
        """
    ).fetchall()

    for order in stale:
        started = _parse_datetime(order["offer_started_at"])

        by_mail = order["driver_id"] is None
        minutes = TAXI_MAIL_TIMEOUT_MINUTES if by_mail else OFFER_TIMEOUT_MINUTES

        if not started or started > now - timedelta(minutes=minutes):
            continue

        previous_driver_id = order["driver_id"]

        close_taxi_offers(c, order["id"])

        candidates, _ = driver_pool(
            c,
            order,
            _rejected_driver_ids(c, order["id"]) | {previous_driver_id}
        )

        if candidates:
            d = candidates[0]

            if d["id"] is None:
                open_taxi_offer(c, order["id"], d)

            round_no = int(order["offer_round"] or 0) + 1
            new_time = _utc_now_iso()

            c.execute(
                """
                UPDATE orders
                SET
                    status='OFFERED',
                    driver_id=?,
                    company_id=?,
                    offer_started_at=?,
                    offer_round=?
                WHERE id=?
                AND status='OFFERED'
                """,
                (
                    d["id"],
                    d["company_id"],
                    new_time,
                    round_no,
                    order["id"]
                )
            )

            c.execute(
                """
                UPDATE drivers
                SET last_offer_at=?
                WHERE id=?
                """,
                (
                    new_time,
                    d["id"]
                )
            )

            c.execute(
                """
                INSERT INTO events(
                    order_id,
                    status,
                    note,
                    created_at
                )
                VALUES(?,?,?,?)
                """,
                (
                    order["id"],
                    "OFFERED",
                    (
                        f"{minutes}-Minuten-Angebot abgelaufen. "
                        f"Neues Angebot an {d['name']}."
                    ),
                    new_time
                )
            )

        else:
            c.execute(
                """
                UPDATE orders
                SET
                    status='NEW',
                    driver_id=NULL,
                    company_id=NULL,
                    offer_started_at=NULL
                WHERE id=?
                AND status='OFFERED'
                """,
                (
                    order["id"],
                )
            )

            c.execute(
                """
                INSERT INTO events(
                    order_id,
                    status,
                    note,
                    created_at
                )
                VALUES(?,?,?,?)
                """,
                (
                    order["id"],
                    "OFFER_EXPIRED",
                    (
                        f"{minutes}-Minuten-Angebot abgelaufen. "
                        "Kein weiterer passender Fahrer verfügbar."
                    ),
                    _utc_now_iso()
                )
            )


# =========================================================
# DATABASE WRAPPER
# =========================================================

class DBConn:
    """
    Small SQLite/PostgreSQL compatibility wrapper
    used by MobiVita.
    """

    def __init__(
        self,
        raw,
        postgres=False
    ):
        self.raw = raw
        self.postgres = postgres
        self._last_insert_id = None


    def _convert_sql(self, sql):

        if not self.postgres:
            return sql

        sql = sql.replace(
            "?",
            "%s"
        )

        # SQLite INTEGER PRIMARY KEY AUTOINCREMENT
        # -> PostgreSQL identity column
        sql = sql.replace(
            "INTEGER PRIMARY KEY AUTOINCREMENT",
            "INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY"
        )

        sql = sql.replace(
            "INTEGER PRIMARY KEY",
            "INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY"
        )

        # PostgreSQL supports IF NOT EXISTS
        # for ADD COLUMN.
        if (
            sql.lstrip().upper().startswith(
                "ALTER TABLE"
            )
            and
            "ADD COLUMN" in sql.upper()
        ):

            sql = sql.replace(
                " ADD COLUMN ",
                " ADD COLUMN IF NOT EXISTS "
            )

        # SQLite boolean aggregate
        # -> PostgreSQL compatible expression
        sql = sql.replace(
            "SUM(status='COMPLETED')",
            "SUM(CASE WHEN status='COMPLETED' THEN 1 ELSE 0 END)"
        )

        return sql


    def execute(
        self,
        sql,
        params=()
    ):

        if self.postgres:

            sql = self._convert_sql(
                sql
            )

            stripped = sql.lstrip()


            # -------------------------------------------------
            # SQLite INSERT OR IGNORE
            # -> PostgreSQL ON CONFLICT DO NOTHING
            # -------------------------------------------------

            if stripped.upper().startswith(
                "INSERT OR IGNORE INTO"
            ):

                sql = sql.replace(
                    "INSERT OR IGNORE INTO",
                    "INSERT INTO",
                    1
                )

                sql = (
                    sql.rstrip()
                    .rstrip(";")
                    + " ON CONFLICT DO NOTHING"
                )


            # -------------------------------------------------
            # PostgreSQL order creation
            # -------------------------------------------------

            if (
                "INSERT INTO orders(" in sql.upper()
                and
                "RETURNING" not in sql.upper()
            ):

                cur = self.raw.execute(
                    sql + " RETURNING id",
                    params
                )

                row = cur.fetchone()

                self._last_insert_id = (
                    row["id"]
                    if row
                    else None
                )

                return cur


            return self.raw.execute(
                sql,
                params
            )


        # SQLite
        return self.raw.execute(
            sql,
            params
        )


    def executemany(
        self,
        sql,
        seq
    ):

        if self.postgres:
            sql = self._convert_sql(
                sql
            )

        return self.raw.executemany(
            sql,
            seq
        )


    def executescript(
        self,
        sql
    ):

        if self.postgres:

            statements = [
                s.strip()
                for s in sql.split(";")
                if s.strip()
            ]

            for stmt in statements:

                self.raw.execute(
                    self._convert_sql(
                        stmt
                    )
                )

        else:

            self.raw.executescript(
                sql
            )


    def last_insert_id(self):

        if self.postgres:

            return self._last_insert_id

        return self.raw.execute(
            "SELECT last_insert_rowid() id"
        ).fetchone()["id"]


    def commit(self):
        self.raw.commit()


    def close(self):
        self.raw.close()


# =========================================================
# DATABASE CONNECTION
# =========================================================

def db():

    if USE_POSTGRES:

        if psycopg is None:

            raise RuntimeError(
                "psycopg fehlt – bitte "
                "psycopg[binary] in "
                "requirements.txt eintragen."
            )

        raw = psycopg.connect(
            DATABASE_URL,
            row_factory=dict_row
        )

        return DBConn(
            raw,
            postgres=True
        )


    c = sqlite3.connect(
        DB
    )

    c.row_factory = sqlite3.Row

    return DBConn(
        c,
        postgres=False
    )


# =========================================================
# DATABASE INITIALIZATION
# =========================================================

def init_db():

    c = db()


    # =====================================================
    # BASE TABLES
    # =====================================================

    c.executescript("""

    CREATE TABLE IF NOT EXISTS users(
      id INTEGER PRIMARY KEY,
      username TEXT UNIQUE,
      password_hash TEXT,
      role TEXT NOT NULL,
      name TEXT,
      active INTEGER DEFAULT 1
    );

    CREATE TABLE IF NOT EXISTS drivers(
      id INTEGER PRIMARY KEY,
      user_id INTEGER,
      name TEXT,
      phone TEXT,
      capability TEXT NOT NULL,
      available INTEGER DEFAULT 1,
      lat REAL,
      lng REAL,
      last_seen TEXT,
      shift_active INTEGER DEFAULT 0,
      notification_enabled INTEGER DEFAULT 0,
      gps_enabled INTEGER DEFAULT 0,
      last_offer_at TEXT,
      shift_started_at TEXT
    );

    CREATE TABLE IF NOT EXISTS orders(
      id INTEGER PRIMARY KEY,
      order_no TEXT UNIQUE,
      patient_name TEXT,
      patient_ref TEXT,
      pickup TEXT,
      destination TEXT,
      transport_type TEXT,
      date TEXT,
      pickup_time TEXT,
      payer TEXT,
      insurance_no TEXT,
      approval TEXT,
      reason TEXT,
      notes TEXT,
      status TEXT,
      driver_id INTEGER,
      created_by INTEGER,
      created_at TEXT,
      accepted_at TEXT,
      completed_at TEXT,
      tracking_token TEXT UNIQUE,
      price_cents INTEGER DEFAULT 0,
      invoice_no TEXT,
      direction TEXT DEFAULT 'hinfahrt',
      treatment_facility TEXT,
      distance_km REAL DEFAULT 12.4,
      copay_cents INTEGER DEFAULT 0,
      family_email TEXT,
      family_tracking_sent_at TEXT
    );

    CREATE TABLE IF NOT EXISTS shift_logs(
      id INTEGER PRIMARY KEY,
      driver_id INTEGER NOT NULL,
      started_at TEXT NOT NULL,
      ended_at TEXT,
      break_minutes INTEGER DEFAULT 0,
      created_at TEXT
    );

    CREATE TABLE IF NOT EXISTS events(
      id INTEGER PRIMARY KEY,
      order_id INTEGER,
      status TEXT,
      note TEXT,
      created_at TEXT,
      lat REAL,
      lng REAL
    );

    CREATE TABLE IF NOT EXISTS organizations(
      id INTEGER PRIMARY KEY,
      name TEXT UNIQUE NOT NULL,
      kind TEXT NOT NULL,
      address TEXT,
      created_at TEXT
    );

    CREATE TABLE IF NOT EXISTS companies(
      id INTEGER PRIMARY KEY,
      name TEXT UNIQUE NOT NULL,
      kind TEXT NOT NULL,
      ik TEXT,
      address TEXT,
      phone TEXT,
      email TEXT,
      active INTEGER DEFAULT 1,
      created_at TEXT
    );

    CREATE TABLE IF NOT EXISTS taxi_offers(
      id INTEGER PRIMARY KEY,
      order_id INTEGER NOT NULL,
      company_id INTEGER NOT NULL,
      token TEXT UNIQUE NOT NULL,
      status TEXT NOT NULL,
      created_at TEXT
    );

    CREATE TABLE IF NOT EXISTS order_rejections(
      id INTEGER PRIMARY KEY,
      order_id INTEGER NOT NULL,
      driver_id INTEGER NOT NULL,
      created_at TEXT
    );

    CREATE TABLE IF NOT EXISTS invoices(
      id INTEGER PRIMARY KEY,
      invoice_no TEXT UNIQUE,
      order_id INTEGER,
      payer TEXT,
      amount_cents INTEGER,
      pdf_path TEXT,
      created_at TEXT,
      sent_at TEXT
    );

    CREATE TABLE IF NOT EXISTS email_log(
      id INTEGER PRIMARY KEY,
      order_id INTEGER,
      recipient TEXT,
      subject TEXT,
      body TEXT,
      created_at TEXT,
      sent INTEGER DEFAULT 0
    );

    """)


    # =====================================================
    # IMPORTANT DATABASE MIGRATION
    # =====================================================

    invoice_columns = [

        (
            "invoice_no",
            "TEXT"
        ),

        (
            "order_id",
            "INTEGER"
        ),

        (
            "payer",
            "TEXT"
        ),

        (
            "amount_cents",
            "INTEGER DEFAULT 0"
        ),

        (
            "pdf_path",
            "TEXT"
        ),

        (
            "created_at",
            "TEXT"
        ),

        (
            "sent_at",
            "TEXT"
        ),

    ]


    for col, definition in invoice_columns:

        try:

            c.execute(
                f"""
                ALTER TABLE invoices
                ADD COLUMN {col} {definition}
                """
            )

        except Exception as exc:

            error_text = str(exc).lower()

            if (
                "already exists" not in error_text
                and
                "duplicate column" not in error_text
            ):

                pass


    # =====================================================
    # ORDER MIGRATIONS
    # =====================================================

    order_columns = [

        (
            "direction",
            "TEXT DEFAULT 'hinfahrt'"
        ),

        (
            "treatment_facility",
            "TEXT"
        ),

        (
            "distance_km",
            "REAL DEFAULT 12.4"
        ),

        (
            "copay_cents",
            "INTEGER DEFAULT 0"
        ),

        (
            "family_email",
            "TEXT"
        ),

        (
            "family_tracking_sent_at",
            "TEXT"
        ),

        (
            "offer_started_at",
            "TEXT"
        ),

        (
            "offer_round",
            "INTEGER DEFAULT 0"
        ),

    ]


    for table, col in (
        ("users", "org_id"),
        ("orders", "org_id"),
        ("users", "company_id"),
        ("drivers", "company_id"),
        ("orders", "company_id"),
        # NULL (orders from before) counts as "needs help": no taxi
        ("orders", "needs_help"),
    ):

        try:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col} INTEGER")
        except Exception:
            pass


    try:
        c.execute("ALTER TABLE organizations ADD COLUMN address TEXT")
    except Exception:
        pass

    try:
        # Ward of a facility account, part of the suggested pickup place
        c.execute("ALTER TABLE users ADD COLUMN ward TEXT")
    except Exception:
        pass

    for table, col in (
        # Who pays: 'kasse' or 'privat'
        ("orders", "pay_type"),
        ("orders", "invoice_email"),
        ("orders", "billing_address"),
        # Private trips: 'vor_ort' (paid in the vehicle) or 'rechnung'.
        # Set when a fare was entered by hand; 'kasse' for a taxi that
        # drives for a health insurer
        ("orders", "pay_method"),
        ("orders", "wait_minutes"),
        ("invoices", "paid_at"),
        ("companies", "bank"),
        ("companies", "tax_no"),
        ("companies", "vat_rate"),
    ):

        try:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
        except Exception:
            pass


    for col in ("status", "error"):

        try:
            c.execute(f"ALTER TABLE email_log ADD COLUMN {col} TEXT")
        except Exception:
            pass


    for col, definition in order_columns:

        try:

            c.execute(
                f"""
                ALTER TABLE orders
                ADD COLUMN {col} {definition}
                """
            )

        except Exception:
            pass


    # =====================================================
    # DRIVER MIGRATIONS
    # =====================================================

    driver_columns = [

        (
            "shift_active",
            "INTEGER DEFAULT 0"
        ),

        (
            "notification_enabled",
            "INTEGER DEFAULT 0"
        ),

        (
            "gps_enabled",
            "INTEGER DEFAULT 0"
        ),

        (
            "last_offer_at",
            "TEXT"
        ),

        (
            "shift_started_at",
            "TEXT"
        ),

    ]


    for col, definition in driver_columns:

        try:

            c.execute(
                f"""
                ALTER TABLE drivers
                ADD COLUMN {col} {definition}
                """
            )

        except Exception:
            pass


    # =====================================================
    # DEMO USERS
    # =====================================================

    users = [

        (
            "admin",
            "admin123",
            "admin",
            "Admin"
        ),

        (
            "dispatcher",
            "dispatch123",
            "dispatcher",
            "Dispatcher"
        ),

        (
            "station",
            "station123",
            "hospital",
            "Station / Krankenhaus"
        ),

        (
            "pflege",
            "pflege123",
            "hospital",
            "Pflegeheim"
        ),

    ]


    for u in users:

        c.execute(
            """
            INSERT OR IGNORE INTO users(
                username,
                password_hash,
                role,
                name
            )
            VALUES(?,?,?,?)
            """,
            (
                u[0],
                generate_password_hash(
                    u[1]
                ),
                u[2],
                u[3]
            )
        )


    # =====================================================
    # FIRST START WITH FACILITIES: demo clinic and nursing home,
    # existing orders go to the facility of the user who created them
    # =====================================================

    if not c.execute("SELECT id FROM organizations LIMIT 1").fetchone():

        for name, kind, username in (
            ("Demo-Klinik", "Krankenhaus", "station"),
            ("Demo-Pflegeheim", "Pflegeheim", "pflege"),
        ):
            c.execute(
                "INSERT INTO organizations(name,kind,created_at) VALUES(?,?,?)",
                (name, kind, datetime.utcnow().isoformat())
            )
            c.execute(
                """
                UPDATE users
                SET org_id=(SELECT id FROM organizations WHERE name=?)
                WHERE username=? AND role='hospital' AND org_id IS NULL
                """,
                (name, username)
            )

        c.execute(
            """
            UPDATE orders
            SET org_id=(SELECT u.org_id FROM users u WHERE u.id=orders.created_by)
            WHERE org_id IS NULL
            """
        )


    # =====================================================
    # DEMO DRIVERS
    # =====================================================

    driver_specs = [

        (
            "Max Müller",
            "+49 151 10000001",
            "liege"
        ),

        (
            "Anna Weber",
            "+49 151 10000002",
            "liege"
        ),

        (
            "Peter Klein",
            "+49 151 10000003",
            "rollstuhl"
        ),

        (
            "Sofia Becker",
            "+49 151 10000004",
            "rollstuhl"
        ),

        (
            "Lukas Wagner",
            "+49 151 10000005",
            "rollstuhl"
        ),

        (
            "Nina Fischer",
            "+49 151 10000006",
            "rollstuhl"
        ),

        (
            "Jonas Hoffmann",
            "+49 151 10000007",
            "rollstuhl"
        ),

        (
            "Laura Schmitt",
            "+49 151 10000008",
            "sitzend"
        ),

        (
            "Tim Schneider",
            "+49 151 10000009",
            "sitzend"
        ),

        (
            "Eva Bauer",
            "+49 151 10000010",
            "sitzend"
        ),

    ]


    for name, phone, cap in driver_specs:

        username = (
            "fahrer"
            + str(
                driver_specs.index(
                    (
                        name,
                        phone,
                        cap
                    )
                )
                + 1
            )
        )


        c.execute(
            """
            INSERT OR IGNORE INTO users(
                username,
                password_hash,
                role,
                name
            )
            VALUES(?,?,?,?)
            """,
            (
                username,
                generate_password_hash(
                    "fahrer123"
                ),
                "driver",
                name
            )
        )


        uid = c.execute(
            """
            SELECT id
            FROM users
            WHERE username=?
            """,
            (
                username,
            )
        ).fetchone()["id"]


        existing = c.execute(
            """
            SELECT id
            FROM drivers
            WHERE user_id=?
            """,
            (
                uid,
            )
        ).fetchone()


        if not existing:

            i = driver_specs.index(
                (
                    name,
                    phone,
                    cap
                )
            )

            lat = (
                50.11
                + i * 0.004
            )

            lng = (
                8.68
                + i * 0.005
            )


            c.execute(
                """
                INSERT INTO drivers(
                    user_id,
                    name,
                    phone,
                    capability,
                    available,
                    lat,
                    lng,
                    last_seen
                )
                VALUES(?,?,?,?,0,?,?,?)
                """,
                (
                    uid,
                    name,
                    phone,
                    cap,
                    lat,
                    lng,
                    datetime.utcnow()
                    .isoformat()
                )
            )


    # =====================================================
    # FIRST START WITH COMPANIES: three demo transport companies
    # and one demo taxi company
    # =====================================================

    # The one taxi company the platform starts with (first called Demo-Taxi).
    if not c.execute(
        "SELECT id FROM companies WHERE name='Taxi Bad Homburg'"
    ).fetchone():
        c.execute("UPDATE companies SET name='Taxi Bad Homburg' WHERE name='Demo-Taxi'")
        c.execute(
            "UPDATE users SET name='Taxi Bad Homburg' "
            "WHERE role='company' AND name='Demo-Taxi'"
        )

    if not c.execute("SELECT id FROM companies LIMIT 1").fetchone():

        def demo_user(username, password, role, name, company_id):
            c.execute(
                """
                INSERT OR IGNORE INTO users(
                    username, password_hash, role, name, company_id
                )
                VALUES(?,?,?,?,?)
                """,
                (username, generate_password_hash(password), role, name, company_id)
            )
            return c.execute(
                "SELECT id FROM users WHERE username=?", (username,)
            ).fetchone()["id"]

        ids = []

        for name, kind, username in (
            ("Demo-Fahrdienst A", "transport", "firma1"),
            ("Demo-Fahrdienst B", "transport", "firma2"),
            ("Demo-Fahrdienst C", "transport", "firma3"),
            ("Taxi Bad Homburg", "taxi", "taxi"),
        ):
            c.execute(
                "INSERT INTO companies(name,kind,ik,created_at) VALUES(?,?,?,?)",
                (name, kind, "DEMO", datetime.utcnow().isoformat())
            )
            ids.append(
                c.execute(
                    "SELECT id FROM companies WHERE name=?", (name,)
                ).fetchone()["id"]
            )
            demo_user(
                username,
                "taxi123" if kind == "taxi" else "firma123",
                "company",
                name,
                ids[-1]
            )

        for n, row in enumerate(
            c.execute(
                "SELECT id FROM drivers WHERE company_id IS NULL ORDER BY id"
            ).fetchall()
        ):
            c.execute(
                "UPDATE drivers SET company_id=? WHERE id=?",
                (ids[n % 3], row["id"])
            )

        for n in (1, 2):
            uid = demo_user(f"taxi{n}", "taxi123", "driver", f"Taxi {n}", None)
            if not c.execute(
                "SELECT id FROM drivers WHERE user_id=?", (uid,)
            ).fetchone():
                c.execute(
                    """
                    INSERT INTO drivers(
                        user_id,name,capability,available,lat,lng,company_id
                    )
                    VALUES(?,?,'sitzend',0,50.2268,8.6182,?)
                    """,
                    (uid, f"Taxi {n}", ids[3])
                )

        c.execute(
            """
            UPDATE orders
            SET company_id=(
                SELECT d.company_id FROM drivers d WHERE d.id=orders.driver_id
            )
            WHERE company_id IS NULL AND driver_id IS NOT NULL
            """
        )


    c.commit()
    c.close()


# =========================================================
# WHO MAY SEE WHICH ORDER
# =========================================================

def current_user():
    """
    The signed-in user as stored in the database right now, or None.

    Read on every request (not from the cookie), so that deactivating a
    user or moving them to another facility takes effect immediately.
    """
    if "user" not in g:
        g.user = None
        if session.get("user_id"):
            c = db()
            g.user = c.execute(
                """
                SELECT u.id, u.role, u.name, u.org_id, u.ward, o.name org_name, o.address org_address,
                    u.company_id, co.name company_name, co.kind company_kind
                FROM users u
                LEFT JOIN organizations o ON o.id=u.org_id
                LEFT JOIN companies co ON co.id=u.company_id
                WHERE u.id=? AND u.active=1
                """,
                (session["user_id"],)
            ).fetchone()
            c.close()
    return g.user


def order_scope(alias="orders"):
    """
    SQL condition and parameters for the orders the current user may see.
    EVERY query that shows orders to a user must use it.

    admin, dispatcher  all orders
    hospital           orders of the own facility; a user without a
                       facility sees only orders they created
    company            orders offered to or driven by the own drivers
    driver             orders assigned to this driver
    anyone else        nothing
    """
    u = current_user()

    if u and u["role"] in ("admin", "dispatcher"):
        return "1=1", []

    if u and u["role"] == "hospital":
        if u["org_id"]:
            return f"{alias}.org_id=?", [u["org_id"]]
        return f"({alias}.org_id IS NULL AND {alias}.created_by=?)", [u["id"]]

    if u and u["role"] == "company" and u["company_id"]:
        return f"{alias}.company_id=?", [u["company_id"]]

    if u and u["role"] == "driver":
        return (
            f"{alias}.driver_id IN (SELECT id FROM drivers WHERE user_id=?)",
            [u["id"]]
        )

    return "1=0", []


def require_order_access(order_id):
    """404 for foreign orders, so their existence is not revealed either."""
    scope, params = order_scope()
    c = db()
    found = c.execute(
        f"SELECT id FROM orders WHERE id=? AND {scope}",
        [order_id] + params
    ).fetchone()
    c.close()
    if not found:
        abort(404)


# =========================================================
# LOGIN REQUIRED
# =========================================================

def login_required(
    roles=None
):

    def deco(fn):

        from functools import wraps

        @wraps(fn)
        def wrapper(
            *a,
            **kw
        ):

            user = current_user()

            if not user:

                session.clear()

                return redirect(
                    url_for("login")
                )


            if (
                roles
                and
                user["role"]
                not in roles
            ):

                abort(403)


            return fn(
                *a,
                **kw
            )


        return wrapper

    return deco


# =========================================================
# CAPABILITY
# =========================================================

def capability_ok(
    driver_cap,
    requested
):

    return (
        driver_cap == "liege"
        or (
            driver_cap == "rollstuhl"
            and requested in (
                "rollstuhl",
                "sitzend"
            )
        )
        or (
            driver_cap == "sitzend"
            and requested == "sitzend"
        )
    )


# =========================================================
# DISTANCE
# =========================================================

def distance_km(
    lat1,
    lng1,
    lat2,
    lng2
):

    from math import (
        radians,
        sin,
        cos,
        sqrt,
        atan2
    )


    if None in (
        lat1,
        lng1,
        lat2,
        lng2
    ):

        return 9999


    R = 6371

    p1 = radians(lat1)
    p2 = radians(lat2)

    dp = radians(
        lat2 - lat1
    )

    dl = radians(
        lng2 - lng1
    )


    a = (
        sin(dp / 2) ** 2
        +
        cos(p1)
        *
        cos(p2)
        *
        sin(dl / 2) ** 2
    )


    return (
        2
        *
        R
        *
        atan2(
            sqrt(a),
            sqrt(1 - a)
        )
    )


# =========================================================
# TARIFF
# =========================================================

def tariff_for(order):

    km = float(
        order["distance_km"]
        or 12.4
    )


    transport_type = order[
        "transport_type"
    ]


    if transport_type == "sitzend":

        return {
            "code": "510000",
            "label": (
                "Sitzendkrankenfahrt "
                "– Grundpauschale"
            ),
            "base": 2.40,
            "km_price": 2.35,
            "km": km,
            "basis": (
                "Hessen 2026 Demo-Basis"
            )
        }


    if transport_type == "rollstuhl":

        return {
            "code": "R-Demo",
            "label": (
                "Rollstuhltransport "
                "– Demo-Tarif"
            ),
            "base": 19.00,
            "km_price": 2.20,
            "km": km,
            "basis": (
                "Illustrativer Demo-Wert "
                "– Vertrag erforderlich"
            )
        }


    return {
        "code": "L-Demo",
        "label": (
            "Liegendtransport "
            "– Demo-Tarif"
        ),
        "base": 49.00,
        "km_price": 2.50,
        "km": km,
        "basis": (
            "Illustrativer Demo-Wert "
            "– Vertrag erforderlich"
        )
    }


# =========================================================
# MAKE INVOICE
# =========================================================

def _private_invoice_notes(order, gross):
    """VAT and payment text of a private invoice."""
    c = db()
    co = c.execute(
        "SELECT * FROM companies WHERE id=?",
        (order["company_id"] or 0,)
    ).fetchone()
    c.close()

    rate = co["vat_rate"] if co else None

    if rate in ("7", "19"):
        vat = gross - gross / (1 + int(rate) / 100)
        vat_line = f"Im Betrag enthaltene Umsatzsteuer ({rate} %): {_money(vat)}"
    elif rate == "0":
        vat_line = "Umsatzsteuerfreie Leistung."
    else:
        vat_line = "Umsatzsteuersatz: vom Fahrdienst noch nicht hinterlegt."

    if order["pay_method"] == "vor_ort":
        pay_line = "Der Betrag wurde im Fahrzeug bezahlt. Vielen Dank."
    else:
        bank = co["bank"] if co else None
        pay_line = (
            "Bitte überweisen Sie den Betrag innerhalb von 14 Tagen unter Angabe "
            "der Rechnungsnummer. Bankverbindung: "
            + escape(bank or "vom Fahrdienst noch nicht hinterlegt")
        )

    return vat_line, pay_line


def _money(value):
    return f"{value:.2f}".replace(".", ",") + " €"


def _invoice_provider(order):
    """The company that drove issues the invoice, with its own IK."""
    co = None

    if order["company_id"]:
        c = db()
        co = c.execute(
            "SELECT * FROM companies WHERE id=?",
            (order["company_id"],)
        ).fetchone()
        c.close()

    if not co:
        return "Fahrdienst nicht zugeordnet<br/>IK: fehlt"

    lines = [co["name"]]
    if co["address"]:
        lines.append(co["address"])
    if is_private(order):
        lines.append("Steuernummer: " + (co["tax_no"] or "noch nicht hinterlegt"))
    else:
        lines.append("IK: " + (co["ik"] or "fehlt"))

    return "<br/>".join(escape(x) for x in lines)


def make_invoice(order):

    os.makedirs(
        "invoices",
        exist_ok=True
    )


    inv = (
        # Rebuilding a lost PDF must keep the number of the invoice.
        order["invoice_no"]
        or f"MV-{datetime.now():%Y%m%d}-{order['id']:05d}"
    )


    path = os.path.abspath(
        f"invoices/{inv}.pdf"
    )


    tariff = tariff_for(
        order
    )


    gross = round(
        tariff["base"]
        +
        tariff["km_price"]
        *
        tariff["km"],
        2
    )


    # Demo statutory co-payment
    copay = min(
        gross,
        max(
            5.00,
            min(
                10.00,
                gross * 0.10
            )
        )
    )


    payer_amount = max(
        0,
        gross - copay
    )


    private = is_private(order)

    if private:
        # The driver entered the fare; there is no tariff and no co-payment.
        gross = payer_amount = order["price_cents"] / 100
        copay = 0
    elif order["pay_method"]:
        # Taxi for a health insurer: fare as entered, co-payment as usual.
        gross = order["price_cents"] / 100
        copay = min(gross, max(5.00, min(10.00, gross * 0.10)))
        payer_amount = max(0, gross - copay)

    # A rebuilt PDF keeps the date of the invoice.
    c = db()
    known = c.execute(
        "SELECT created_at FROM invoices WHERE order_id=? ORDER BY id DESC LIMIT 1",
        (order["id"],)
    ).fetchone()
    c.close()
    created_at = (known and known["created_at"]) or datetime.utcnow().isoformat()

    # =====================================================
    # PDF
    # =====================================================

    styles = getSampleStyleSheet()


    navy = colors.HexColor(
        "#123b58"
    )

    teal = colors.HexColor(
        "#2e9a8b"
    )

    line = colors.HexColor(
        "#d8e5e2"
    )

    pale = colors.HexColor(
        "#eef7f4"
    )


    doc = SimpleDocTemplate(
        path,
        pagesize=A4,
        rightMargin=38,
        leftMargin=38,
        topMargin=35,
        bottomMargin=35
    )


    story = []


    # =====================================================
    # HEADER / LOGO
    # =====================================================

    logo_path = os.path.join(
        os.path.dirname(__file__),
        "static",
        "img",
        "logo.jpeg"
    )


    try:

        from reportlab.platypus import Image

        logo = Image(
            logo_path,
            width=62,
            height=62
        )


        header = Table(
            [[
                logo,

                Paragraph(
                    "<b>Mobi<font color='#2e9a8b'>Vita</font></b><br/>"
                    "<font size='8'>"
                    "DIGITAL. SICHER. GEMEINSAM."
                    "</font>",
                    styles["Normal"]
                ),

                Paragraph(
                    f"<b>{'RECHNUNG' if private else 'KOSTENTRÄGERRECHNUNG'}</b><br/>"
                    "<font size='9'>"
                    f"{'Privatfahrt' if private else 'Patiententransport'} · Demo"
                    "</font>",
                    styles["Normal"]
                )
            ]],
            colWidths=[
                70,
                230,
                210
            ]
        )


        header.setStyle(
            TableStyle([
                (
                    "VALIGN",
                    (0, 0),
                    (-1, -1),
                    "MIDDLE"
                ),
                (
                    "LINEBELOW",
                    (0, 0),
                    (-1, -1),
                    1,
                    teal
                ),
                (
                    "BOTTOMPADDING",
                    (0, 0),
                    (-1, -1),
                    10
                )
            ])
        )


        story.append(
            header
        )


    except Exception:

        story.append(
            Paragraph(
                "MobiVita",
                styles["Title"]
            )
        )


    story += [

        Spacer(
            1,
            15
        ),

        Paragraph(
            f"<b>Rechnungsnummer:</b> "
            f"{inv}",
            styles["Normal"]
        ),

        Paragraph(
            f"<b>Rechnungsdatum:</b> "
            f"{datetime.fromisoformat(created_at):%d.%m.%Y}",
            styles["Normal"]
        ),

        Paragraph(
            f"<b>Leistungsdatum:</b> "
            f"{order['date']}",
            styles["Normal"]
        ),

        Spacer(
            1,
            12
        )
    ]


    # =====================================================
    # RECIPIENT
    # =====================================================

    recipient = Table(
        [

            [
                Paragraph(
                    "<b>LEISTUNGSERBRINGER</b>",
                    styles["Normal"]
                ),

                Paragraph(
                    f"<b>{'RECHNUNG AN' if private else 'KOSTENTRÄGER'}</b>",
                    styles["Normal"]
                )
            ],

            [
                Paragraph(
                    _invoice_provider(order),
                    styles["Normal"]
                ),

                Paragraph(
                    (
                        "<br/>".join(
                            escape(x) for x in (
                                order["patient_name"],
                                order["billing_address"]
                            ) if x
                        )
                        if private else
                        escape(order["payer"] or "Krankenkasse")
                        + "<br/>Abrechnung Krankenbeförderung"
                    ),
                    styles["Normal"]
                )
            ]

        ],
        colWidths=[
            255,
            255
        ]
    )


    recipient.setStyle(
        TableStyle([

            (
                "BACKGROUND",
                (0, 0),
                (-1, 0),
                pale
            ),

            (
                "BOX",
                (0, 0),
                (-1, -1),
                .6,
                line
            ),

            (
                "INNERGRID",
                (0, 0),
                (-1, -1),
                .4,
                line
            ),

            (
                "VALIGN",
                (0, 0),
                (-1, -1),
                "TOP"
            ),

            (
                "TOPPADDING",
                (0, 0),
                (-1, -1),
                8
            ),

            (
                "BOTTOMPADDING",
                (0, 0),
                (-1, -1),
                8
            )

        ])
    )


    story.append(
        recipient
    )


    story.append(
        Spacer(
            1,
            15
        )
    )


    # =====================================================
    # PATIENT DATA
    # =====================================================

    patient = Table(
        [

            [
                "Patient / Fallnummer",
                order["patient_ref"] or "—",
                "Auftrag",
                order["order_no"]
            ],

            [
                "Patient",
                order["patient_name"] or "—",
                "Transportart",
                order["transport_type"].title()
            ],

            [
                "Abholung",
                order["pickup"],
                "Ziel",
                order["destination"]
            ],

            [
                "Fahrt",
                (
                    f"{order['date']} · "
                    f"{order['pickup_time']}"
                ),
                "Fahrtrichtung",
                (
                    order["direction"]
                    or "hinfahrt"
                )
                .replace(
                    "_",
                    " "
                )
                .title()
            ],

            [
                "Bezahlung" if private else "Versicherungs-Nr.",
                "Privat" if private else order["insurance_no"] or "—",
                "" if private else "Genehmigung",
                "" if private else order["approval"] or "—"
            ]

        ],
        colWidths=[
            120,
            145,
            100,
            145
        ]
    )


    patient.setStyle(
        TableStyle([

            (
                "BOX",
                (0, 0),
                (-1, -1),
                .6,
                line
            ),

            (
                "INNERGRID",
                (0, 0),
                (-1, -1),
                .4,
                line
            ),

            (
                "BACKGROUND",
                (0, 0),
                (0, -1),
                pale
            ),

            (
                "BACKGROUND",
                (2, 0),
                (2, -1),
                pale
            ),

            (
                "FONTNAME",
                (0, 0),
                (0, -1),
                "Helvetica-Bold"
            ),

            (
                "FONTNAME",
                (2, 0),
                (2, -1),
                "Helvetica-Bold"
            ),

            (
                "FONTSIZE",
                (0, 0),
                (-1, -1),
                8
            ),

            (
                "VALIGN",
                (0, 0),
                (-1, -1),
                "TOP"
            ),

            (
                "TOPPADDING",
                (0, 0),
                (-1, -1),
                6
            ),

            (
                "BOTTOMPADDING",
                (0, 0),
                (-1, -1),
                6
            )

        ])
    )


    story.append(
        patient
    )


    story.append(
        Spacer(
            1,
            18
        )
    )


    # =====================================================
    # POSITIONS
    # =====================================================

    positions = [

        [
            "Pos.",
            "Leistung",
            "Menge",
            "Einzelpreis",
            "Gesamt"
        ],

        [
            "1",
            tariff["label"],
            "1",
            _money(tariff["base"]),
            _money(tariff["base"])
        ],

        [
            "2",
            (
                f"Besetzt-km "
                f"({tariff['km']:.1f} km)"
            ),
            f"{tariff['km']:.1f}",
            _money(tariff["km_price"]),
            (
                _money(tariff["km_price"] * tariff["km"])
            )
        ]

    ]


    if order["pay_method"]:
        wait = order["wait_minutes"]
        positions[1:] = [[
            "1",
            (
                f"{'Privatfahrt' if private else 'Krankenfahrt'} "
                f"{order['transport_type']}"
                f"{f', inklusive {wait} Min. Wartezeit' if wait else ''}"
            ),
            "1",
            _money(gross),
            _money(gross)
        ]]

    pos = Table(
        positions,
        colWidths=[
            35,
            250,
            60,
            90,
            75
        ]
    )


    pos.setStyle(
        TableStyle([

            (
                "BACKGROUND",
                (0, 0),
                (-1, 0),
                navy
            ),

            (
                "TEXTCOLOR",
                (0, 0),
                (-1, 0),
                colors.white
            ),

            (
                "FONTNAME",
                (0, 0),
                (-1, 0),
                "Helvetica-Bold"
            ),

            (
                "BOX",
                (0, 0),
                (-1, -1),
                .6,
                line
            ),

            (
                "INNERGRID",
                (0, 0),
                (-1, -1),
                .4,
                line
            ),

            (
                "ALIGN",
                (2, 1),
                (-1, -1),
                "RIGHT"
            ),

            (
                "FONTSIZE",
                (0, 0),
                (-1, -1),
                8
            ),

            (
                "TOPPADDING",
                (0, 0),
                (-1, -1),
                7
            ),

            (
                "BOTTOMPADDING",
                (0, 0),
                (-1, -1),
                7
            )

        ])
    )


    story.append(
        pos
    )


    story.append(
        Spacer(
            1,
            10
        )
    )


    # =====================================================
    # TOTALS
    # =====================================================

    vat_line, pay_line = _private_invoice_notes(order, gross) if private else ("", "")

    totals = Table(
        [["Rechnungsbetrag", _money(gross)]] if private else [

            [
                "Gesamt-Brutto",
                _money(gross)
            ],

            [
                "Zuzahlung Versicherter",
                f"- {_money(copay)}"
            ],

            [
                "Rechnungsbetrag Kostenträger",
                _money(payer_amount)
            ]

        ],
        colWidths=[
            390,
            120
        ]
    )


    totals.setStyle(
        TableStyle([

            (
                "ALIGN",
                (1, 0),
                (1, -1),
                "RIGHT"
            ),

            (
                "BOX",
                (0, 0),
                (-1, -1),
                .6,
                line
            ),

            (
                "INNERGRID",
                (0, 0),
                (-1, -1),
                .4,
                line
            ),

            (
                "BACKGROUND",
                (0, -1),
                (-1, -1),
                pale
            ),

            (
                "FONTNAME",
                (0, -1),
                (-1, -1),
                "Helvetica-Bold"
            ),

            (
                "FONTSIZE",
                (0, 0),
                (-1, -1),
                9
            ),

            (
                "TOPPADDING",
                (0, 0),
                (-1, -1),
                7
            ),

            (
                "BOTTOMPADDING",
                (0, 0),
                (-1, -1),
                7
            )

        ])
    )


    story.append(
        totals
    )


    story.append(
        Spacer(
            1,
            15
        )
    )


    story.append(
        Paragraph(
            vat_line if private else
            "<b>Fahrpreis:</b> vom Taxi nach der Fahrt eingetragen." if order["pay_method"] else
            f"<b>Tarifgrundlage:</b> "
            f"{tariff['basis']}. "
            "Die konkrete Vergütung ist vor "
            "Produkteinsatz anhand des jeweiligen "
            "Krankenkassen-/Leistungserbringervertrags "
            "und Abrechnungswegs zu hinterlegen.",
            styles["Normal"]
        )
    )


    story.append(
        Spacer(
            1,
            8
        )
    )


    story.append(
        Paragraph(
            pay_line if private else
            "Zuzahlung: grundsätzlich 10 % je Fahrt, "
            "mindestens 5,00 € und höchstens 10,00 €, "
            "soweit keine Befreiung bzw. gesetzliche "
            "Ausnahme vorliegt.",
            styles["Normal"]
        )
    )


    story.append(
        Spacer(
            1,
            12
        )
    )


    story.append(
        Paragraph(
            "<b>DEMO-DOKUMENT</b> – Diese Rechnung dient "
            "ausschließlich der Funktionsdemonstration "
            "von MobiVita und ist keine echte "
            f"{'Rechnung' if private else 'Abrechnung mit einer Krankenkasse'}.",
            styles["Normal"]
        )
    )


    doc.build(
        story
    )


    # =====================================================
    # SAVE INVOICE TO DATABASE
    # =====================================================

    c = db()


    # -----------------------------------------------------
    # IMPORTANT:
    #
    # We intentionally DO NOT use:
    #
    # ON CONFLICT(invoice_no)
    #
    # because older Render databases may not have a UNIQUE
    # constraint on invoice_no.
    #
    # Instead we check the order_id.
    # -----------------------------------------------------

    existing_invoice = c.execute(
        """
        SELECT id
        FROM invoices
        WHERE order_id=?
        ORDER BY id DESC
        LIMIT 1
        """,
        (
            order["id"],
        )
    ).fetchone()


    if existing_invoice:

        # -------------------------------------------------
        # UPDATE EXISTING INVOICE
        # -------------------------------------------------

        c.execute(
            """
            UPDATE invoices
            SET
                invoice_no=?,
                payer=?,
                amount_cents=?,
                pdf_path=?,
                created_at=?
            WHERE id=?
            """,
            (
                inv,
                order["payer"],
                round(
                    payer_amount * 100
                ),
                path,
                created_at,
                existing_invoice["id"]
            )
        )


    else:

        # -------------------------------------------------
        # CREATE NEW INVOICE
        # -------------------------------------------------

        c.execute(
            """
            INSERT INTO invoices(
                invoice_no,
                order_id,
                payer,
                amount_cents,
                pdf_path,
                created_at
            )
            VALUES(
                ?,?,?,?,?,?
            )
            """,
            (
                inv,
                order["id"],
                order["payer"],
                round(
                    payer_amount * 100
                ),
                path,
                created_at
            )
        )


    # -----------------------------------------------------
    # UPDATE ORDER
    # -----------------------------------------------------

    c.execute(
        """
        UPDATE orders
        SET
            invoice_no=?,
            price_cents=?,
            copay_cents=?
        WHERE id=?
        """,
        (
            inv,
            round(
                gross * 100
            ),
            round(
                copay * 100
            ),
            order["id"]
        )
    )


    c.commit()
    c.close()


    return (
        inv,
        path
    )


# =========================================================
# TEMPLATE CONTEXT
# =========================================================

@app.context_processor
def inject():
    return {
        "session_user":
            session.get("name"),

        "session_role":
            session.get("role")
    }


# =========================================================
# ERROR 403
# =========================================================

@app.errorhandler(403)
def forbidden(error):

    if session.get(
        "role"
    ) == "driver":

        return redirect(
            url_for("driver")
        )


    return (
        "403 – Zugriff verweigert",
        403
    )


@app.errorhandler(405)
def wrong_method(error):
    """
    The phone reopened the address of a button (for example
    /driver/status/3) as a page. Nothing is changed by that; go to the start
    page, which leads everyone to the right view.
    """
    if request.path.startswith("/api/"):
        return jsonify(error="Diese Anfrage ist hier nicht möglich."), 405
    return redirect("/", code=303)


# =========================================================
# OTHER ERRORS: a readable page with a way back
# =========================================================

ERROR_TEXTS = {
    400: "Die Eingabe konnte nicht verarbeitet werden.",
    404: "Diese Seite oder dieser Auftrag wurde nicht gefunden.",
    500: "Da ist etwas schiefgelaufen. Bitte noch einmal versuchen.",
}


@app.errorhandler(400)
@app.errorhandler(404)
@app.errorhandler(500)
def error_page(error):
    code = getattr(error, "code", None) or 500
    if request.path.startswith("/api/"):
        return jsonify(error=ERROR_TEXTS[code]), code
    return render_template("error.html", text=ERROR_TEXTS[code]), code


# =========================================================
# MOBILE DETECTION
# =========================================================

def is_mobile_device():

    ua = (
        request.headers.get(
            "User-Agent"
        )
        or ""
    ).lower()


    mobile_tokens = (
        "iphone",
        "ipad",
        "ipod",
        "android",
        "mobile",
        "webos",
        "blackberry",
        "windows phone",
    )


    return any(
        token in ua
        for token in mobile_tokens
    )


# =========================================================
# INDEX
# =========================================================

@app.route("/")
def index():

    if session.get(
        "user_id"
    ):

        return redirect(
            url_for("dashboard")
        )


    if is_mobile_device():

        return render_template(
            "login_mobile_.html"
        )


    return render_template(
        "login.html"
    )


# =========================================================
# LOGIN
# =========================================================

@app.route(
    "/login",
    methods=[
        "GET",
        "POST"
    ]
)
def login():

    if request.method == "POST":

        c = db()


        u = c.execute(
            """
            SELECT *
            FROM users
            WHERE LOWER(username)=?
            AND active=1
            """,
            (
                request.form[
                    "username"
                ].strip().lower(),
            )
        ).fetchone()


        c.close()


        if (
            u
            and
            check_password_hash(
                u["password_hash"],
                request.form[
                    "password"
                ]
            )
        ):

            session.clear()
            session.permanent = True

            session["user_id"] = u[
                "id"
            ]

            session["username"] = u[
                "username"
            ]

            session["role"] = u[
                "role"
            ]

            session["name"] = u[
                "name"
            ]


            if u["role"] == "driver":

                return redirect(
                    url_for("driver")
                )


            return redirect(
                url_for("dashboard")
            )


        return render_template(
            (
                "login_mobile_.html"
                if is_mobile_device()
                else "login.html"
            ),
            error=(
                "Benutzername oder "
                "Passwort falsch."
            )
        )


    return render_template(
        (
            "login_mobile_.html"
            if is_mobile_device()
            else "login.html"
        )
    )


# =========================================================
# LOGOUT
# =========================================================

@app.route(
    "/logout"
)
def logout():

    session.clear()

    return redirect(
        url_for("index")
    )


# =========================================================
# DASHBOARD
# =========================================================

@app.route(
    "/dashboard"
)
@login_required(["admin", "dispatcher", "hospital", "company"])
def dashboard():

    c = db()

    # Nobody else may be looking: pass on offers nobody answered.
    _expire_stale_offers(c)
    c.commit()

    stats = {}

    scope, scope_params = order_scope("o")

    u = current_user()
    mine, mine_params = (
        ("d.company_id=?", [u["company_id"]])
        if u["role"] == "company"
        else ("1=1", [])
    )
    for status in STATUS:
        row = c.execute(
            f"SELECT COUNT(*) AS n FROM orders o WHERE o.status=? AND {scope}",
            [status] + scope_params
        ).fetchone()
        stats[status] = row["n"] if row else 0

    stats["today"] = c.execute(
        f"SELECT COUNT(*) AS n FROM orders o WHERE o.date=? AND {scope}",
        [datetime.now().strftime("%Y-%m-%d")] + scope_params
    ).fetchone()["n"]
    stats["open"] = sum(
        stats.get(x, 0) for x in (
            "NEW", "OFFERED", "ACCEPTED", "TO_PICKUP",
            "PICKED_UP", "TO_DESTINATION", "ARRIVED"
        )
    )
    stats["available"] = c.execute(
        f"SELECT COUNT(*) AS n FROM drivers d WHERE d.available=1 AND {mine}",
        mine_params
    ).fetchone()["n"]
    stats["completed"] = stats.get("COMPLETED", 0)

    recent = c.execute(
        f"""SELECT o.*, d.name driver_name, org.name org_name, co.name company_name, co.kind company_kind
           FROM orders o LEFT JOIN drivers d ON d.id=o.driver_id
           LEFT JOIN organizations org ON org.id=o.org_id
           LEFT JOIN companies co ON co.id=o.company_id
           WHERE {scope}
           ORDER BY o.id DESC LIMIT 100""",
        scope_params
    ).fetchall()

    # Driver list and invoices: transport side only, a company sees its own.
    staff = u["role"] in ("admin", "dispatcher", "company")

    drivers = c.execute(
        f"""SELECT d.*, co.name company_name FROM drivers d
            LEFT JOIN companies co ON co.id=d.company_id
            WHERE {mine} ORDER BY co.name, d.name""",
        mine_params
    ).fetchall() if staff else []

    alerts = c.execute(
        f"""SELECT o.id,o.order_no,o.status,o.pickup,o.destination,o.transport_type
           FROM orders o
           WHERE o.status IN ('PROBLEM','NEW') AND {scope}
           ORDER BY o.id DESC LIMIT 50""",
        scope_params
    ).fetchall()

    invoices = c.execute(
        f"""SELECT i.*, o.pay_type FROM invoices i JOIN orders o ON o.id=i.order_id
            WHERE {scope} ORDER BY i.id DESC LIMIT 50""",
        scope_params
    ).fetchall() if staff else []

    c.close()

    return render_template(
        "dashboard.html",
        stats=stats,
        staff=staff,
        org_name=u["org_name"] or u["company_name"],
        orders=recent,
        drivers=drivers,
        alerts=alerts,
        invoices=invoices
    )


# =========================================================
# NEW ORDER
# =========================================================

ORDER_PREFIX = {
    "sitzend": "S",
    "rollstuhl": "R",
    "liege": "L",
}


def next_order_no(c, transport_type, date):
    """
    Short order number with a meaning, e.g. R-020127-03:
    R = Rollstuhl (S = sitzend, L = Liege), transport on 02.01.27,
    third order of that day (counted across all transport types).
    """
    try:
        day = datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        day = datetime.now()

    key = f"{day:%d%m%y}"

    if USE_POSTGRES:
        # Two orders at the same moment must not get the same number.
        # The lock ends with this transaction.
        c.execute("SELECT pg_advisory_xact_lock(?)", (int(key),))

    rows = c.execute(
        "SELECT order_no FROM orders WHERE order_no LIKE ?",
        (f"_-{key}-%",)
    ).fetchall()

    last = max(
        (int(r["order_no"].rsplit("-", 1)[1]) for r in rows),
        default=0
    )

    return f"{ORDER_PREFIX.get(transport_type, 'T')}-{key}-{last + 1:02d}"


# =========================================================
# ORDER FORM: FILL IN AS MUCH AS POSSIBLE
# =========================================================

# Suggestions only, every other name can be typed as well.
PAYERS = (
    "AOK Hessen", "Techniker Krankenkasse", "BARMER", "DAK-Gesundheit",
    "IKK classic", "KKH", "hkk", "Knappschaft", "SVLFG",
)

PATIENT_FIELDS = (
    "patient_name", "patient_ref", "insurance_no", "payer",
    "transport_type", "needs_help", "pickup", "destination",
    "treatment_facility", "distance_km", "family_email",
    "pay_type", "invoice_email", "billing_address",
)


def is_private(order):
    """The patient pays himself, for example to the airport or to a shop."""
    return order["pay_type"] == "privat"


def order_form_defaults(user):
    """Start values: own address, next sensible time, or an earlier order."""
    now = datetime.now(ui.BERLIN)
    start = now + timedelta(minutes=60)
    start += timedelta(minutes=-start.minute % 15)

    values = {
        "transport_type": "sitzend",
        "needs_help": 1,
        "pay_type": "kasse",
        "direction": "hinfahrt",
        "date": f"{start:%Y-%m-%d}",
        "pickup_time": f"{start:%H:%M}",
        "distance_km": 12.4,
        "pickup": ", ".join(
            x for x in (user["org_name"], user["ward"], user["org_address"]) if x
        ),
    }

    c = db()
    scope, params = order_scope()

    # "Order again" and "return trip" start from an existing order.
    source = c.execute(
        f"SELECT * FROM orders WHERE id=? AND {scope}",
        [request.args.get("from", type=int) or 0] + params
    ).fetchone()

    if source:
        for k in PATIENT_FIELDS:
            values[k] = source[k]
        values["org_id"] = source["org_id"]
        if request.args.get("return"):
            values["pickup"] = source["destination"]
            values["destination"] = source["pickup"]
            values["direction"] = "rueckfahrt"

    # Most used places first.
    places = [
        x["place"] for x in c.execute(
            f"""
            SELECT place, COUNT(*) n FROM (
                SELECT destination place FROM orders WHERE {scope}
                UNION ALL
                SELECT pickup place FROM orders WHERE {scope}
            ) p
            WHERE place IS NOT NULL AND place<>''
            GROUP BY place
            ORDER BY n DESC, place
            LIMIT 40
            """,
            params + params
        ).fetchall()
    ]

    c.close()

    return {
        "v": values,
        "places": places,
        "payers": PAYERS,
        "today": f"{now:%Y-%m-%d}",
        "tomorrow": f"{now + timedelta(days=1):%Y-%m-%d}",
    }


@app.get("/api/patients")
@login_required(["admin", "dispatcher", "hospital"])
def api_patients():
    """Known patients of the own facility, newest data first."""
    text = request.args.get("q", "").strip().lower()

    if len(text) < 2:
        return jsonify([])

    scope, params = order_scope()

    # % and _ typed by the user are ordinary characters.
    pattern = re.sub(r"([\\\\%_])", r"\\\1", text) + "%"

    c = db()
    rows = c.execute(
        f"""
        SELECT {", ".join(PATIENT_FIELDS)}
        FROM orders
        WHERE {scope}
        AND (
            LOWER(patient_name) LIKE ? ESCAPE '\\'
            OR LOWER(patient_name) LIKE ? ESCAPE '\\'
        )
        ORDER BY id DESC
        LIMIT 60
        """,
        params + [pattern, "% " + pattern]
    ).fetchall()
    c.close()

    found = {}
    for x in rows:
        key = (x["patient_name"].strip().lower(), x["insurance_no"] or "")
        p = {k: x[k] for k in PATIENT_FIELDS}
        # Who pays depends on the trip, not on the patient.
        private = p.pop("pay_type") == "privat"
        if private:
            p["payer"] = ""
            # Same name with insurance data: one entry, not two.
            same = next((v for k, v in found.items() if k[0] == key[0]), None)
            if same:
                for k in ("invoice_email", "billing_address"):
                    same[k] = same[k] or p[k]
                continue
        else:
            earlier = found.pop((key[0], ""), None) if key[1] else None
            if earlier:
                for k in ("invoice_email", "billing_address"):
                    p[k] = p[k] or earlier[k]
        found.setdefault(key, p)

    response = jsonify(list(found.values())[:6])
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route(
    "/orders/new",
    methods=[
        "GET",
        "POST"
    ]
)
@login_required([
    "admin",
    "dispatcher",
    "hospital"
])
def new_order():

    user = current_user()

    if request.method == "GET":

        # The transport service can enter orders on behalf of a facility.
        orgs = []
        if user["role"] in ("admin", "dispatcher"):
            c = db()
            orgs = c.execute("SELECT * FROM organizations ORDER BY name").fetchall()
            c.close()

        return render_template(
            "new_order.html",
            **order_form_defaults(user),
            orgs=orgs,
            own_org=user["org_name"]
        )


    data = request.form

    private = data.get("pay_type") == "privat"


    c = db()


    # =====================================================
    # ORDER NUMBER
    # =====================================================

    # A facility always orders for itself; the form field is ignored then.
    org_id = user["org_id"]

    if user["role"] in ("admin", "dispatcher"):
        chosen = c.execute(
            "SELECT id FROM organizations WHERE id=?",
            (data.get("org_id", type=int),)
        ).fetchone()
        org_id = chosen["id"] if chosen else None


    order_no = next_order_no(
        c,
        data.get("transport_type", "sitzend").strip(),
        data.get("date", "").strip()
    )


    tracking_token = (
        secrets.token_urlsafe(
            20
        )
    )


    # =====================================================
    # CREATE ORDER
    # =====================================================

    cur = c.execute(
        """
        INSERT INTO orders(
            order_no,
            patient_name,
            patient_ref,
            pickup,
            destination,
            transport_type,
            date,
            pickup_time,
            payer,
            insurance_no,
            approval,
            reason,
            notes,
            status,
            created_by,
            created_at,
            tracking_token,
            price_cents,
            direction,
            treatment_facility,
            distance_km,
            copay_cents,
            family_email,
            org_id,
            needs_help,
            pay_type,
            invoice_email,
            billing_address
        )
        VALUES(
            ?,?,?,?,?,?,?,?,?,?,
            ?,?,?,?,?,?,?,?,?,?,
            ?,?,?,?,?,?,?,?
        )
        """,
        (
            order_no,

            data.get(
                "patient_name",
                ""
            ).strip(),

            data.get(
                "patient_ref",
                ""
            ).strip(),

            data.get(
                "pickup",
                ""
            ).strip(),

            data.get(
                "destination",
                ""
            ).strip(),

            data.get(
                "transport_type",
                "sitzend"
            ).strip(),

            data.get(
                "date",
                ""
            ).strip(),

            data.get(
                "pickup_time",
                ""
            ).strip(),

            "Privat" if private else data.get("payer", "").strip(),

            "" if private else data.get("insurance_no", "").strip(),

            "" if private else data.get("approval", "").strip(),

            data.get(
                "reason",
                ""
            ).strip(),

            data.get(
                "notes",
                ""
            ).strip(),

            "NEW",

            session[
                "user_id"
            ],

            datetime.utcnow()
            .isoformat(),

            tracking_token,

            0,

            data.get(
                "direction",
                "hinfahrt"
            ).strip(),

            data.get(
                "treatment_facility",
                ""
            ).strip(),

            float(
                data.get(
                    "distance_km"
                )
                or 12.4
            ),

            0,

            data.get(
                "family_email",
                ""
            ).strip(),

            org_id,

            # Only an explicit "no help" makes a taxi possible.
            0 if (
                data.get("transport_type") == "sitzend"
                and data.get("needs_help") == "0"
            ) else 1,

            "privat" if private else "kasse",
            data.get("invoice_email", "").strip() if private else "",
            data.get("billing_address", "").strip() if private else ""
        )
    )


    order_id = (
        c.last_insert_id()
    )


    # PostgreSQL safety fallback: if the wrapper could not expose
    # the generated ID, resolve it from the unique tracking token.
    if not order_id:

        inserted_order = c.execute(
            """
            SELECT id
            FROM orders
            WHERE tracking_token=?
            """,
            (
                tracking_token,
            )
        ).fetchone()

        if inserted_order:
            order_id = inserted_order["id"]


    if not order_id:

        c.close()

        raise RuntimeError(
            "Auftrag wurde erstellt, aber die Auftrags-ID konnte nicht ermittelt werden."
        )


    # =====================================================
    # EVENT
    # =====================================================

    c.execute(
        """
        INSERT INTO events(
            order_id,
            status,
            note,
            created_at
        )
        VALUES(?,?,?,?)
        """,
        (
            order_id,
            "NEW",
            (
                "Auftrag erstellt von "
                f"{session.get('name', 'User')}"
            ),
            datetime.utcnow()
            .isoformat()
        )
    )


    c.commit()
    c.close()


    return redirect(
        url_for(
            "order_detail",
            order_id=order_id
        )
    )


# =========================================================
# ORDER DETAIL
# =========================================================

@app.route(
    "/orders/<int:order_id>"
)
@login_required(["admin", "dispatcher", "hospital", "company", "driver"])
def order_detail(
    order_id
):

    require_order_access(order_id)

    c = db()

    # Nobody else may be looking: pass on offers nobody answered.
    _expire_stale_offers(c)
    c.commit()


    order = c.execute(
        """
        SELECT
            o.*,
            d.name driver_name,
            d.phone driver_phone,
            org.name org_name,
            co.name company_name,
            co.kind company_kind
        FROM orders o
        LEFT JOIN drivers d
            ON d.id=o.driver_id
        LEFT JOIN organizations org
            ON org.id=o.org_id
        LEFT JOIN companies co
            ON co.id=o.company_id
        WHERE o.id=?
        """,
        (
            order_id,
        )
    ).fetchone()


    if not order:

        c.close()

        abort(404)


    events = c.execute(
        """
        SELECT *
        FROM events
        WHERE order_id=?
        ORDER BY id
        """,
        (
            order_id,
        )
    ).fetchall()


    emails = c.execute(
        "SELECT * FROM email_log WHERE order_id=? AND COALESCE(status,'')<>'INVOICE' ORDER BY id DESC LIMIT 10",
        (order_id,)
    ).fetchall()


    c.close()


    return render_template(
        "order_detail.html",
        order=order,
        events=events,
        emails=emails,
        can_email=order["status"] in FAMILY_MESSAGES
    )


# =========================================================
# FAMILY EMAIL: SEND CURRENT STATUS AGAIN
# =========================================================

@app.post("/orders/<int:order_id>/email")
@login_required(["admin", "dispatcher", "hospital"])
def resend_family_email(order_id):

    require_order_access(order_id)

    c = db()

    order = c.execute(
        """
        SELECT o.*, d.name driver_name
        FROM orders o
        LEFT JOIN drivers d ON d.id=o.driver_id
        WHERE o.id=?
        """,
        (order_id,)
    ).fetchone()

    c.close()

    if not order:
        abort(404)

    if notify_family(order, order["driver_name"] or "", force=True):
        flash("E-Mail wird gesendet. Das Ergebnis erscheint gleich unten.")
    else:
        flash("Für diesen Status gibt es keine E-Mail oder keine Adresse.")

    return redirect(url_for("order_detail", order_id=order_id))


# =========================================================
# ORDER OFFER
# =========================================================

@app.post(
    "/orders/<int:order_id>/offer"
)
@login_required([
    "admin",
    "dispatcher",
    "hospital"
])
def offer_order(
    order_id
):

    require_order_access(order_id)

    # Use the same dispatch logic as the API, so that the offer is always
    # assigned to a concrete driver. Setting only status='OFFERED' left
    # driver_id empty and the order never appeared in the driver view.
    result, code = _dispatch_order(order_id)

    if code == 404:
        abort(404)

    if code != 200:
        flash(result.get("error", "Auftrag konnte nicht angeboten werden."))

    return redirect(
        url_for(
            "order_detail",
            order_id=order_id
        )
    )


# =========================================================
# DISPATCH
# =========================================================

@app.get("/orders/<int:order_id>/dispatch")
@login_required(["admin", "dispatcher", "hospital", "company"])
def dispatch(order_id):

    require_order_access(order_id)
    c = db()
    order = c.execute(
        """SELECT * FROM orders WHERE id=?""", (order_id,)
    ).fetchone()
    if not order:
        c.close()
        abort(404)

    pool, reason = driver_pool(c, order, _rejected_driver_ids(c, order_id), True)
    c.close()

    u = current_user()
    if u["role"] == "company":
        pool = [d for d in pool if d["company_id"] == u["company_id"]]
        reason = "Im Moment ist keiner Ihrer Fahrer frei."

    return render_template(
        "dispatch.html",
        order=order,
        pool=pool,
        reason=reason,
        taxi_ok=taxi_suitable(order),
        taxi_hours=TAXI_WINDOW_HOURS
    )



def _dispatch_order(order_id, requested_driver_id=None, company_id=None, by_hand=True):
    c = db()

    # First release offers that have already expired.
    _expire_stale_offers(c)
    c.commit()

    order = c.execute(
        "SELECT * FROM orders WHERE id=?",
        (order_id,)
    ).fetchone()

    if not order:
        c.close()
        return {"error": "Auftrag nicht gefunden."}, 404

    # PROBLEM: the dispatcher can hand the order to another driver.
    if order["status"] not in ("NEW", "OFFERED", "PROBLEM"):
        c.close()
        return {
            "error": "Auftrag ist nicht mehr disponierbar."
        }, 409

    # A driver who declined is skipped, unless the dispatcher picks him by hand.
    # That does not make a taxi possible: a free transport driver comes first.
    rejected = _rejected_driver_ids(c, order_id)
    candidates, reason = driver_pool(c, order, rejected, by_hand)

    if requested_driver_id:
        chosen = [d for d in candidates if d["id"] == requested_driver_id]
        if not chosen and requested_driver_id in rejected:
            again, _ = driver_pool(c, order, rejected - {requested_driver_id})
            chosen = [
                d for d in again
                if d["id"] == requested_driver_id and d["company_kind"] != "taxi"
            ]
        if not chosen:
            reason = (
                "Dieser Fahrer ist gerade nicht verfügbar. Taxis sind erst "
                "möglich, wenn kein Fahrdienst frei ist."
            )
        candidates = chosen

    # A company may only pass orders on to its own drivers.
    if company_id:
        candidates = [d for d in candidates if d["company_id"] == company_id]
        reason = "Im Moment ist keiner Ihrer Fahrer frei."

    if not candidates:
        c.close()
        return {"error": reason}, 409

    d = candidates[0]

    by_mail = d["id"] is None
    minutes = TAXI_MAIL_TIMEOUT_MINUTES if by_mail else OFFER_TIMEOUT_MINUTES

    if by_mail:
        open_taxi_offer(c, order_id, d)
    else:
        close_taxi_offers(c, order_id)

    now = _utc_now_iso()
    round_no = int(order["offer_round"] or 0) + 1

    c.execute(
        """
        UPDATE orders
        SET
            status='OFFERED',
            driver_id=?,
            company_id=?,
            offer_started_at=?,
            offer_round=?
        WHERE id=?
        """,
        (
            d["id"],
            d["company_id"],
            now,
            round_no,
            order_id
        )
    )

    c.execute(
        """
        UPDATE drivers
        SET last_offer_at=?
        WHERE id=?
        """,
        (
            now,
            d["id"]
        )
    )

    c.execute(
        """
        INSERT INTO events(
            order_id,
            status,
            note,
            created_at
        )
        VALUES(?,?,?,?)
        """,
        (
            order_id,
            "OFFERED",
            (
                f"{minutes}-Minuten-Angebot an {d['name']}"
                f"{' per E-Mail' if by_mail else ''}"
                f"{' (' + d['company_name'] + ')' if d['company_name'] and not by_mail else ''} "
                f"(Runde {round_no})"
            ),
            now
        )
    )

    c.commit()
    c.close()

    return {
        "ok": True,
        "driver": d["name"],
        "offer_round": round_no,
        "offer_timeout_minutes": minutes
    }, 200


@app.post("/api/dispatch/<int:order_id>")
@login_required(["admin", "dispatcher", "hospital", "company"])
def api_dispatch(order_id):
    require_order_access(order_id)

    payload = request.get_json(silent=True) or {}
    driver_id = payload.get("driver_id")
    try:
        driver_id = int(driver_id) if driver_id is not None else None
    except (TypeError, ValueError):
        return jsonify(error="Ungültige Fahrer-ID."), 400
    u = current_user()
    company_id = None

    if u["role"] == "company":
        # Once a driver is on his way, only the dispatcher changes the order.
        company_id = u["company_id"]

    result, code = _dispatch_order(order_id, driver_id, company_id)
    return jsonify(result), code


# =========================================================
# DRIVER
# =========================================================

@app.route(
    "/driver"
)
@login_required([
    "driver"
])
def driver():

    c = db()


    d = c.execute(
        """
        SELECT *
        FROM drivers
        WHERE user_id=?
        """,
        (
            session[
                "user_id"
            ],
        )
    ).fetchone()


    if not d:

        c.close()

        abort(403)


    _expire_stale_offers(c)
    c.commit()

    # Only the driver to whom an offer was actually assigned
    # may see and accept that offer.
    orders = c.execute(
        """
        SELECT *
        FROM orders
        WHERE status IN(
            'OFFERED',
            'ACCEPTED',
            'TO_PICKUP',
            'PICKED_UP',
            'TO_DESTINATION',
            'ARRIVED'
        )
        AND driver_id=?
        ORDER BY
            CASE
                WHEN status='OFFERED'
                THEN 0
                ELSE 1
            END,
            id DESC
        """,
        (
            d["id"],
        )
    ).fetchall()

    offers = [
        o for o in orders
        if o["status"] == "OFFERED"
    ]

    # driver.html expects ONE active order and ONE next status.
    active = next(
        (
            o for o in orders
            if o["status"] != "OFFERED"
        ),
        None
    )

    next_status = (
        NEXT_STATUS.get(active["status"])
        if active
        else None
    )

    needs_fare = bool(active) and next_status == "COMPLETED" and (
        is_private(active) or is_taxi_company(c, active["company_id"])
    )

    today_count = c.execute(
        """
        SELECT COUNT(*) AS n
        FROM orders
        WHERE driver_id=?
        AND date=?
        """,
        (
            d["id"],
            datetime.now().strftime("%Y-%m-%d")
        )
    ).fetchone()["n"]

    c.close()

    return render_template(
        "driver.html",
        driver=d,
        orders=orders,
        offers=offers,
        active=active,
        today_count=today_count,
        needs_fare=needs_fare,
        next_status=next_status,
        offer_timeout_minutes=OFFER_TIMEOUT_MINUTES
    )


# =========================================================
# DRIVER ACCEPT
# =========================================================

@app.post(
    "/driver/accept/<int:order_id>"
)
@login_required([
    "driver"
])
def driver_accept(
    order_id
):

    c = db()


    d = c.execute(
        """
        SELECT *
        FROM drivers
        WHERE user_id=?
        """,
        (
            session[
                "user_id"
            ],
        )
    ).fetchone()


    o = c.execute(
        """
        SELECT *
        FROM orders
        WHERE id=?
        """,
        (
            order_id,
        )
    ).fetchone()


    if (
        not d
        or not o
        or o["status"] != "OFFERED"
        or o["driver_id"] != d["id"]
        or not capability_ok(
            d["capability"],
            o["transport_type"]
        )
    ):

        c.close()

        abort(403)


    c.execute(
        """
        UPDATE orders
        SET
            driver_id=?,
            status='ACCEPTED',
            accepted_at=?,
            offer_started_at=NULL
        WHERE id=?
        """,
        (
            d["id"],
            datetime.utcnow()
            .isoformat(),
            order_id
        )
    )


    c.execute(
        """
        UPDATE drivers
        SET available=0
        WHERE id=?
        """,
        (
            d["id"],
        )
    )


    c.execute(
        """
        INSERT INTO events(
            order_id,
            status,
            note,
            created_at
        )
        VALUES(?,?,?,?)
        """,
        (
            order_id,
            "ACCEPTED",
            (
                f"Angenommen "
                f"von {d['name']}"
            ),
            datetime.utcnow()
            .isoformat()
        )
    )


    c.commit()


    accepted_order = c.execute(
        """
        SELECT *
        FROM orders
        WHERE id=?
        """,
        (
            order_id,
        )
    ).fetchone()


    c.close()


    if accepted_order:
        notify_family(accepted_order, d["name"])


    return redirect(
        url_for("driver")
    )


# =========================================================
# DRIVER STATUS UPDATE
# =========================================================

def is_taxi_company(c, company_id):
    return bool(c.execute(
        "SELECT id FROM companies WHERE id=? AND kind='taxi'",
        (company_id or 0,)
    ).fetchone())


def parse_fare(text):
    """'45,50' or '45.50 €' -> 4550 cents; None if it is not a fare."""
    text = (text or "").replace("€", "").replace(" ", "").replace(",", ".")
    if not re.fullmatch(r"\d{1,4}(\.\d{1,2})?", text):
        return None
    cents = round(float(text) * 100)
    return cents if cents > 0 else None


def read_fare(order):
    """
    Fare form of the driver and of the taxi page.

    Returns (cents, method, waiting minutes) or None if something is missing.
    A taxi has no fixed price: waiting and detours change it.
    """
    fare = parse_fare(request.form.get("fare"))
    method = request.form.get("pay_method") if is_private(order) else "kasse"
    wait = request.form.get("wait_minutes", "").strip()

    if not fare or method not in ("vor_ort", "rechnung", "kasse"):
        return None
    if wait and not re.fullmatch(r"\d{1,3}", wait):
        return None

    return fare, method, str(int(wait)) if wait and int(wait) else ""


def finish_trip_invoice(order_id):
    """
    Create the invoice from the entered fare. A private one is sent, if an
    address is known; one for a health insurer waits for the billing.
    """
    c = db()
    order = c.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    c.close()

    try:
        inv, error = ready_invoice(order_id)
        if not error and is_private(order) and order["invoice_email"]:
            mail_invoice(order, inv, order["invoice_email"])
    except Exception:
        # The trip is finished either way; the invoice can be opened later.
        app.logger.exception("Invoice failed for order %s", order_id)


def mail_invoice(order, inv, recipient):
    c = db()
    co = c.execute(
        "SELECT name FROM companies WHERE id=?",
        (order["company_id"] or 0,)
    ).fetchone()
    c.close()
    send_invoice(order, inv, recipient, co["name"] if co else "MobiVita")


@app.post(
    "/driver/status/<int:order_id>"
)
@login_required([
    "driver"
])
def driver_status(
    order_id
):

    new_status = (
        request.form.get(
            "status"
        )
        or ""
    ).strip().upper()


    if new_status not in STATUS:

        abort(400)


    c = db()


    d = c.execute(
        """
        SELECT *
        FROM drivers
        WHERE user_id=?
        """,
        (
            session[
                "user_id"
            ],
        )
    ).fetchone()


    order = c.execute(
        """
        SELECT *
        FROM orders
        WHERE id=?
        """,
        (
            order_id,
        )
    ).fetchone()


    if (
        not d
        or not order
        or order["driver_id"] != d["id"]
    ):

        c.close()

        abort(403)


    expected_status = NEXT_STATUS.get(
        order["status"]
    )

    if (
        expected_status is None
        or new_status != expected_status
    ):
        c.close()
        # Tapped twice, or the page was out of date: nothing to change,
        # the driver view shows the current step.
        return redirect(url_for("driver"))

    by_hand = is_private(order) or is_taxi_company(c, order["company_id"])

    if new_status == "COMPLETED" and by_hand:

        entered = read_fare(order)

        if not entered:
            c.close()
            flash("Bitte den Fahrpreis und die Bezahlung angeben.")
            return redirect(url_for("driver"))

        c.execute(
            """
            UPDATE orders SET price_cents=?, pay_method=?, wait_minutes=?
            WHERE id=?
            """,
            (*entered, order_id)
        )


    c.execute(
        """
        UPDATE orders
        SET status=?
        WHERE id=?
        """,
        (
            new_status,
            order_id
        )
    )


    if new_status == "COMPLETED":

        c.execute(
            """
            UPDATE orders
            SET completed_at=?
            WHERE id=?
            """,
            (
                datetime.utcnow()
                .isoformat(),
                order_id
            )
        )

        c.execute(
            """
            UPDATE drivers
            SET available=1
            WHERE id=?
            """,
            (
                d["id"],
            )
        )


    c.execute(
        """
        INSERT INTO events(
            order_id,
            status,
            note,
            created_at,
            lat,
            lng
        )
        VALUES(?,?,?,?,?,?)
        """,
        (
            order_id,
            new_status,
            (
                f"Status geändert von "
                f"{d['name']}"
            ),
            datetime.utcnow()
            .isoformat(),
            d["lat"],
            d["lng"]
        )
    )


    c.commit()

    updated_order = c.execute(
        "SELECT * FROM orders WHERE id=?",
        (order_id,)
    ).fetchone()

    c.close()

    notify_family(updated_order, d["name"])

    if new_status == "COMPLETED" and by_hand:
        finish_trip_invoice(order_id)

    # Back to the driver view: that is where the next step button is.
    return redirect(url_for("driver"))


# =========================================================
# DRIVER AVAILABILITY / SHIFT
# =========================================================

@app.post(
    "/driver/availability"
)
@login_required([
    "driver"
])
def driver_availability():

    val = (
        request.form.get(
            "available"
        )
        or "0"
    ).strip() == "1"

    now = datetime.utcnow().isoformat()

    c = db()

    d = c.execute(
        """
        SELECT *
        FROM drivers
        WHERE user_id=?
        """,
        (
            session["user_id"],
        )
    ).fetchone()

    if not d:

        c.close()

        abort(404)


    if val:

        c.execute(
            """
            UPDATE drivers
            SET
                available=1,
                shift_active=1,
                shift_started_at=?,
                last_seen=?
            WHERE id=?
            """,
            (
                now,
                now,
                d["id"]
            )
        )


        c.execute(
            """
            INSERT INTO shift_logs(
                driver_id,
                started_at,
                created_at
            )
            VALUES(?,?,?)
            """,
            (
                d["id"],
                now,
                now
            )
        )


    else:

        c.execute(
            """
            UPDATE shift_logs
            SET ended_at=?
            WHERE driver_id=?
            AND ended_at IS NULL
            """,
            (
                now,
                d["id"]
            )
        )


        c.execute(
            """
            UPDATE drivers
            SET
                available=0,
                shift_active=0,
                shift_started_at=NULL,
                last_seen=?
            WHERE id=?
            """,
            (
                now,
                d["id"]
            )
        )


    c.commit()
    c.close()


    return redirect(
        url_for("driver")
    )


# =========================================================
# DRIVER PERMISSIONS
# =========================================================

@app.route(
    "/driver/permissions",
    methods=[
        "GET",
        "POST"
    ]
)
@login_required([
    "driver"
])
def driver_permissions():

    if request.method == "GET":

        return redirect(
            url_for("driver")
        )


    c = db()


    c.execute(
        """
        UPDATE drivers
        SET
            notification_enabled=?,
            gps_enabled=?,
            last_seen=?
        WHERE user_id=?
        """,
        (
            1
            if request.form.get(
                "notifications"
            )
            else 0,

            1
            if request.form.get(
                "gps"
            )
            else 0,

            datetime.utcnow()
            .isoformat(),

            session["user_id"]
        )
    )


    c.commit()
    c.close()


    return redirect(
        url_for("driver")
    )


# =========================================================
# SERVICE WORKER
# =========================================================

@app.get(
    "/fahrer-sw.js"
)
def fahrer_service_worker():

    service_worker = """

self.addEventListener(
    "install",
    function(event) {
        self.skipWaiting();
    }
);

self.addEventListener(
    "activate",
    function(event) {
        event.waitUntil(
            self.clients.claim()
        );
    }
);

self.addEventListener(
    "fetch",
    function(event) {
        // Network-first behavior.
    }
);

"""


    return app.response_class(
        service_worker,
        mimetype="application/javascript",
        headers={
            "Cache-Control":
                "no-cache, no-store, "
                "must-revalidate"
        }
    )


# =========================================================
# DRIVER PROBLEM
# =========================================================

@app.post(
    "/driver/problem/<int:order_id>"
)
@login_required([
    "driver"
])
def driver_problem(order_id):

    note = request.form.get(
        "problem",
        "Sonstiges"
    )


    c = db()


    d = c.execute(
        """
        SELECT *
        FROM drivers
        WHERE user_id=?
        """,
        (
            session["user_id"],
        )
    ).fetchone()


    o = c.execute(
        """
        SELECT *
        FROM orders
        WHERE id=?
        AND driver_id=?
        """,
        (
            order_id,
            d["id"]
        )
    ).fetchone()


    if not o:
        abort(404)


    now = datetime.utcnow().isoformat()


    c.execute(
        """
        INSERT INTO events(
            order_id,
            status,
            note,
            created_at
        )
        VALUES(?,?,?,?)
        """,
        (
            order_id,
            "PROBLEM",
            note,
            now
        )
    )


    c.execute(
        """
        UPDATE orders
        SET status='PROBLEM'
        WHERE id=?
        """,
        (
            order_id,
        )
    )


    c.commit()
    c.close()


    return redirect(
        url_for("driver")
    )


# =========================================================
# ALERTS
# =========================================================

@app.get(
    "/api/alerts"
)
@login_required([
    "admin",
    "dispatcher"
])
def alerts():

    c = db()

    _expire_stale_offers(c)
    c.commit()

    rows = c.execute(
        """
        SELECT
            o.id,
            o.order_no,
            o.status,
            o.pickup,
            o.destination,
            o.transport_type
        FROM orders o
        WHERE o.status IN(
            'PROBLEM',
            'NEW'
        )
        ORDER BY o.id DESC
        """
    ).fetchall()


    c.close()


    return jsonify(
        alerts=[
            dict(r)
            for r in rows
        ]
    )


# =========================================================
# GPS
# =========================================================

@app.post(
    "/api/gps"
)
@login_required([
    "driver"
])
def gps():

    payload = request.get_json(
        force=True
    )


    c = db()


    c.execute(
        """
        UPDATE drivers
        SET
            lat=?,
            lng=?,
            last_seen=?
        WHERE user_id=?
        """,
        (
            payload.get(
                "lat"
            ),

            payload.get(
                "lng"
            ),

            datetime.utcnow()
            .isoformat(),

            session["user_id"]
        )
    )


    c.commit()
    c.close()


    return jsonify(
        ok=True
    )


# =========================================================
# REPORTS
# =========================================================

@app.get(
    "/reports"
)
@login_required(["admin", "dispatcher", "hospital", "company", "driver"])
def reports():

    c = db()


    role = current_user()["role"]


    driver_filter = request.args.get(
        "driver_id",
        type=int
    )


    if role == "driver":

        d = c.execute(
            """
            SELECT *
            FROM drivers
            WHERE user_id=?
            """,
            (
                session["user_id"],
            )
        ).fetchone()


        driver_filter = (
            d["id"]
            if d
            else -1
        )


    drivers = c.execute(
        """
        SELECT *
        FROM drivers
        ORDER BY name
        """
    ).fetchall()


    # Working hours of drivers are not shown to facilities.
    if role == "hospital":
        driver_filter = None
        drivers = []

    company_id = None
    if role == "company":
        company_id = current_user()["company_id"]
        drivers = [d for d in drivers if d["company_id"] == company_id]

    logs_sql = (
        "SELECT "
        "sl.*, "
        "d.name driver_name, "
        "d.capability "
        "FROM shift_logs sl "
        "JOIN drivers d "
        "ON d.id=sl.driver_id "
        + ("WHERE 1=0" if role == "hospital" else "WHERE 1=1")
    )


    params = []


    if company_id:
        logs_sql += " AND d.company_id=?"
        params.append(company_id)


    if driver_filter:

        logs_sql += (
            " AND sl.driver_id=?"
        )

        params.append(
            driver_filter
        )


    logs_sql += (
        " ORDER BY sl.started_at DESC "
        "LIMIT 200"
    )


    logs = c.execute(
        logs_sql,
        params
    ).fetchall()


    now = datetime.utcnow()

    rows = []

    total_seconds = 0


    for r in logs:

        try:

            start_dt = datetime.fromisoformat(
                r["started_at"]
            )


            end_dt = (

                datetime.fromisoformat(
                    r["ended_at"]
                )

                if r["ended_at"]

                else now
            )


            seconds = (
                max(
                    0,
                    (
                        end_dt
                        -
                        start_dt
                    ).total_seconds()
                )
                -
                int(
                    r["break_minutes"]
                    or 0
                ) * 60
            )


        except Exception:

            seconds = 0


        total_seconds += seconds


        rows.append(
            {
                "driver_name":
                    r["driver_name"],

                "capability":
                    r["capability"],

                "started_at":
                    r["started_at"],

                "ended_at":
                    r["ended_at"],

                "break_minutes":
                    r["break_minutes"]
                    or 0,

                "hours":
                    round(
                        seconds / 3600,
                        2
                    ),

                "status":
                    (
                        "Offen"
                        if not r["ended_at"]
                        else "Abgeschlossen"
                    )
            }
        )


    scope, p2 = order_scope()
    where = f" WHERE {scope}"

    if driver_filter:
        where += " AND driver_id=?"
        p2 = p2 + [driver_filter]


    order_stats = c.execute(
        f"""
        SELECT
            COUNT(*) total,
            SUM(status='COMPLETED') completed,
            COALESCE(
                SUM(distance_km),
                0
            ) km
        FROM orders
        {where}
        """,
        p2
    ).fetchone()


    c.close()


    return render_template(
        "reports.html",
        drivers=drivers,
        rows=rows,
        total_hours=round(
            total_seconds / 3600,
            2
        ),
        order_stats=order_stats,
        driver_filter=driver_filter,
        role=role
    )


# =========================================================
# TRACK
# =========================================================

# =========================================================
# TAXI: ACCEPT AND REPORT WITH THE LINK FROM THE EMAIL
# =========================================================

# A taxi has no driver app, so it reports only two steps.
TAXI_NEXT = {"ACCEPTED": "PICKED_UP", "PICKED_UP": "COMPLETED"}


@app.after_request
def send_taxi_mails(response):
    """Send queued taxi requests; the offers are committed by now."""
    for token in g.pop("taxi_mails", []):
        c = db()
        row = c.execute(
            """
            SELECT o.*, co.email company_email
            FROM taxi_offers t
            JOIN orders o ON o.id=t.order_id
            JOIN companies co ON co.id=t.company_id
            WHERE t.token=? AND t.status='OPEN'
            """,
            (token,)
        ).fetchone()
        c.close()

        if row:
            send_taxi_request(
                row,
                row["company_email"],
                public_url("taxi_offer", token=token),
                TAXI_MAIL_TIMEOUT_MINUTES,
                lambda error, token=token: taxi_mail_failed(token, error)
            )

    return response


def taxi_mail_failed(token, error):
    """Without the email nobody can accept: back to NEW, with the reason."""
    c = db()
    t = c.execute("SELECT * FROM taxi_offers WHERE token=?", (token,)).fetchone()
    c.execute("UPDATE taxi_offers SET status='FAILED' WHERE token=?", (token,))
    changed = c.execute(
        """
        UPDATE orders
        SET status='NEW', company_id=NULL, offer_started_at=NULL
        WHERE id=? AND status='OFFERED' AND driver_id IS NULL AND company_id=?
        """,
        (t["order_id"], t["company_id"])
    ).rowcount
    if changed:
        c.execute(
            "INSERT INTO events(order_id,status,note,created_at) VALUES(?,?,?,?)",
            (
                t["order_id"], "TAXI_MAIL_FAILED",
                f"E-Mail an das Taxi konnte nicht gesendet werden: {error}",
                _utc_now_iso()
            )
        )
    c.commit()
    c.close()


@app.route("/taxi/<token>", methods=["GET", "POST"])
def taxi_offer(token):
    """
    GET never changes anything: mail programs open links on their own.
    The patient's name is shown only after the taxi has accepted.
    """
    c = db()

    def load():
        return c.execute(
            """
            SELECT o.*, t.id offer_id, t.status offer_status,
                t.company_id offer_company, t.created_at offer_created,
                co.name offer_company_name
            FROM taxi_offers t
            JOIN orders o ON o.id=t.order_id
            JOIN companies co ON co.id=t.company_id
            WHERE t.token=?
            """,
            (token,)
        ).fetchone()

    o = load()

    if not o:
        c.close()
        abort(404)

    sent = _parse_datetime(o["offer_created"])
    fresh = bool(sent) and _utc_now() - sent < timedelta(hours=24)

    # A late answer still helps as long as nobody else has the order.
    can_accept = fresh and o["offer_status"] in ("OPEN", "EXPIRED") and (
        o["status"] == "NEW"
        or (
            o["status"] == "OFFERED"
            and o["driver_id"] is None
            and o["company_id"] == o["offer_company"]
        )
    )
    mine = (
        fresh
        and o["offer_status"] == "ACCEPTED"
        and o["driver_id"] is None
        and o["company_id"] == o["offer_company"]
    )

    if request.method == "POST":

        action = request.form.get("action", "")
        name = o["offer_company_name"]
        steps, mail, redispatch, billed = [], None, False, False

        if action == "accept" and can_accept:
            # The condition is repeated here: only one can win the order.
            if c.execute(
                """
                UPDATE orders
                SET status='ACCEPTED', company_id=?, driver_id=NULL,
                    offer_started_at=NULL
                WHERE id=? AND (
                    status='NEW'
                    OR (status='OFFERED' AND driver_id IS NULL AND company_id=?)
                )
                """,
                (o["offer_company"], o["id"], o["offer_company"])
            ).rowcount:
                close_taxi_offers(c, o["id"])
                c.execute(
                    "UPDATE taxi_offers SET status='ACCEPTED' WHERE id=?",
                    (o["offer_id"],)
                )
                steps = [("ACCEPTED", f"{name} hat die Fahrt übernommen.")]
                mail = "ACCEPTED"

        elif action == "decline" and can_accept:
            c.execute(
                "UPDATE taxi_offers SET status='DECLINED' WHERE id=?",
                (o["offer_id"],)
            )
            if o["status"] == "OFFERED":
                c.execute(
                    """
                    UPDATE orders
                    SET status='NEW', company_id=NULL, offer_started_at=NULL
                    WHERE id=? AND status='OFFERED' AND driver_id IS NULL
                    """,
                    (o["id"],)
                )
                redispatch = True
            steps = [("REJECTED", f"{name} hat abgelehnt.")]

        elif action == "problem" and mine and o["status"] == "ACCEPTED":
            c.execute(
                "UPDATE taxi_offers SET status='CANCELLED' WHERE id=?",
                (o["offer_id"],)
            )
            c.execute("UPDATE orders SET status='PROBLEM' WHERE id=?", (o["id"],))
            steps = [("PROBLEM", f"{name} kann die Fahrt doch nicht übernehmen.")]

        elif mine and action and TAXI_NEXT.get(o["status"]) == action:
            entered = read_fare(o) if action == "COMPLETED" else None

            if action == "COMPLETED" and not entered:
                flash("Bitte den Fahrpreis eintragen. Danach ist die Fahrt beendet.")

            elif c.execute(
                "UPDATE orders SET status=? WHERE id=? AND status=?",
                (action, o["id"], o["status"])
            ).rowcount:
                if action == "COMPLETED":
                    c.execute(
                        """
                        UPDATE orders
                        SET completed_at=?, price_cents=?, pay_method=?,
                            wait_minutes=?
                        WHERE id=?
                        """,
                        (datetime.utcnow().isoformat(), *entered, o["id"])
                    )
                    billed = True
                    steps = [
                        ("ARRIVED", f"Am Ziel angekommen ({name})."),
                        ("COMPLETED", f"Fahrt beendet ({name}).")
                    ]
                    mail = "ARRIVED"
                else:
                    steps = [(action, f"Patient abgeholt ({name}).")]
                    mail = action

        for status, note in steps:
            c.execute(
                "INSERT INTO events(order_id,status,note,created_at) VALUES(?,?,?,?)",
                (o["id"], status, note, _utc_now_iso())
            )

        c.commit()
        c.close()

        if mail:
            notify_family({**dict(o), "status": mail}, name, taxi=True)
        if billed:
            finish_trip_invoice(o["id"])
        if redispatch:
            _dispatch_order(o["id"], by_hand=False)

        return redirect(url_for("taxi_offer", token=token))

    c.close()

    response = app.make_response(
        render_template(
            "taxi.html",
            o=o,
            can_accept=can_accept,
            mine=mine,
            next_step=TAXI_NEXT.get(o["status"]) if mine else None
        )
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex"
    return response


@app.get(
    "/track/<token>"
)
def track(token):

    c = db()


    o = c.execute(
        """
        SELECT
            o.*,
            d.name driver_name,
            d.lat,
            d.lng,
            co.kind company_kind
        FROM orders o
        LEFT JOIN companies co
            ON co.id=o.company_id
        LEFT JOIN drivers d
            ON d.id=o.driver_id
        WHERE o.tracking_token=?
        """,
        (
            token,
        )
    ).fetchone()


    events = (

        c.execute(
            """
            SELECT *
            FROM events
            WHERE order_id=?
            ORDER BY id
            """,
            (
                o["id"],
            )
        ).fetchall()

        if o

        else []
    )


    c.close()


    if not o:
        abort(404)


    return render_template(
        "track.html",
        order=o,
        events=events
    )


# =========================================================
# INVOICE DOWNLOAD
# =========================================================

def ready_invoice(order_id):
    """
    The invoice of an order with its PDF on disk, or an error response.
    Returns (invoice, None) or (None, response).
    """

    c = db()


    o = c.execute(
        """
        SELECT *
        FROM orders
        WHERE id=?
        """,
        (
            order_id,
        )
    ).fetchone()


    c.close()


    if not o:
        abort(404)


    c = db()
    by_hand = is_private(o) or (
        # Taxi trips from before the fare was asked keep their old invoice.
        not o["invoice_no"] and is_taxi_company(c, o["company_id"])
    )
    c.close()

    if by_hand and not (o["pay_method"] and o["price_cents"]):
        return None, (
            render_template(
                "error.html",
                text=(
                    "Für diese Fahrt gibt es noch keine Rechnung. "
                    "Sie entsteht, sobald der Fahrer den Fahrpreis einträgt und "
                    "die Fahrt abschließt."
                )
            ),
            404
        )


    if not o["invoice_no"]:

        make_invoice(
            o
        )


        c = db()


        o = c.execute(
            """
            SELECT *
            FROM orders
            WHERE id=?
            """,
            (
                order_id,
            )
        ).fetchone()


        c.close()


    # ---------------------------------------------------------
    # INVOICE FILE RECOVERY
    # ---------------------------------------------------------
    # Render uses an ephemeral filesystem. After a restart/redeploy,
    # the database record can still contain the old PDF path while
    # the physical PDF file is gone. In that case regenerate it
    # automatically instead of returning HTTP 500.
    # ---------------------------------------------------------

    c = db()


    inv = c.execute(
        """
        SELECT *
        FROM invoices
        WHERE order_id=?
        ORDER BY id DESC
        LIMIT 1
        """,
        (
            order_id,
        )
    ).fetchone()


    c.close()


    pdf_missing = (
        not inv
        or not inv["pdf_path"]
        or not os.path.isfile(inv["pdf_path"])
    )


    if pdf_missing:

        # Reload the current order before rebuilding the PDF.
        c = db()

        current_order = c.execute(
            """
            SELECT *
            FROM orders
            WHERE id=?
            """,
            (
                order_id,
            )
        ).fetchone()

        c.close()


        if not current_order:

            abort(404)


        try:

            make_invoice(
                current_order
            )

        except Exception as exc:

            app.logger.exception(
                "Invoice regeneration failed for order %s",
                order_id
            )

            return None, (
                jsonify(
                    error=(
                        "Rechnung konnte nicht erstellt werden: "
                        f"{exc}"
                    )
                ),
                500
            )


        # Read the newly generated invoice record.
        c = db()

        inv = c.execute(
            """
            SELECT *
            FROM invoices
            WHERE order_id=?
            ORDER BY id DESC
            LIMIT 1
            """,
            (
                order_id,
            )
        ).fetchone()

        c.close()


    if (
        not inv
        or not inv["pdf_path"]
        or not os.path.isfile(inv["pdf_path"])
    ):

        return None, (
            jsonify(
                error=(
                    "Die Rechnungs-PDF konnte nicht "
                    "bereitgestellt werden."
                )
            ),
            500
        )


    if is_private(o) and o["pay_method"] == "vor_ort" and not inv["paid_at"]:
        c = db()
        c.execute(
            "UPDATE invoices SET paid_at=? WHERE id=?",
            (inv["created_at"], inv["id"])
        )
        c.commit()
        inv = c.execute("SELECT * FROM invoices WHERE id=?", (inv["id"],)).fetchone()
        c.close()

    return inv, None


@app.get("/invoice/<int:order_id>")
@login_required(["admin", "dispatcher", "company"])
def invoice(order_id):

    require_order_access(order_id)
    inv, error = ready_invoice(order_id)

    if error:
        return error

    return send_file(
        inv["pdf_path"],
        as_attachment=True,
        download_name=(
            f"{inv['invoice_no']}.pdf"
        )
    )


@app.get("/invoice/<int:order_id>/view")
@login_required(["admin", "dispatcher", "company"])
def invoice_view(order_id):
    """
    The invoice as a page of the app. On a phone with the app on the home
    screen, a bare PDF has no way back.
    """
    require_order_access(order_id)
    inv, error = ready_invoice(order_id)

    if error:
        return error

    with PDF_LOCK:
        pdf = pdfium.PdfDocument(inv["pdf_path"])
        pages = len(pdf)
        pdf.close()

    c = db()
    order = c.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    mails = c.execute(
        """
        SELECT * FROM email_log
        WHERE order_id=? AND status='INVOICE'
        ORDER BY id DESC LIMIT 5
        """,
        (order_id,)
    ).fetchall()
    c.close()

    return render_template(
        "invoice_view.html",
        order_id=order_id,
        inv=inv,
        order=order,
        private=is_private(order),
        mails=mails,
        pages=pages
    )


@app.post("/invoice/<int:order_id>/send")
@login_required(["admin", "dispatcher", "company"])
def invoice_send(order_id):

    require_order_access(order_id)
    inv, error = ready_invoice(order_id)
    if error:
        return error

    c = db()
    order = c.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    recipient = request.form.get("email", "").strip()

    # Health insurers need their own procedure, not an email.
    if not is_private(order) or "@" not in recipient:
        c.close()
        flash("Bitte eine gültige E-Mail-Adresse angeben.")
        return redirect(url_for("invoice_view", order_id=order_id))

    c.execute("UPDATE orders SET invoice_email=? WHERE id=?", (recipient, order_id))
    c.commit()
    c.close()

    mail_invoice(order, inv, recipient)
    flash("Die Rechnung wird gesendet. Das Ergebnis steht gleich hier.")
    return redirect(url_for("invoice_view", order_id=order_id))


@app.post("/invoice/<int:order_id>/paid")
@login_required(["admin", "dispatcher", "company"])
def invoice_paid(order_id):

    require_order_access(order_id)
    c = db()
    c.execute(
        """
        UPDATE invoices SET paid_at=?
        WHERE order_id=? AND paid_at IS NULL
        AND order_id IN (SELECT id FROM orders WHERE pay_type='privat')
        """,
        (_utc_now_iso(), order_id)
    )
    c.commit()
    c.close()
    return redirect(url_for("invoice_view", order_id=order_id))


@app.get("/invoice/<int:order_id>/page/<int:number>.png")
@login_required(["admin", "dispatcher", "company"])
def invoice_page(order_id, number):

    require_order_access(order_id)
    inv, error = ready_invoice(order_id)

    if error:
        return error

    out = io.BytesIO()

    with PDF_LOCK:
        pdf = pdfium.PdfDocument(inv["pdf_path"])
        try:
            if not 1 <= number <= len(pdf):
                abort(404)
            pdf[number - 1].render(scale=2).to_pil().save(out, "PNG")
        finally:
            pdf.close()

    out.seek(0)
    response = send_file(out, mimetype="image/png")
    response.headers["Cache-Control"] = "private, no-store"
    return response


# =========================================================
# DRIVER REJECT
# =========================================================

@app.post("/driver/reject/<int:order_id>")
@login_required(["driver"])
def driver_reject(order_id):

    c = db()

    d = c.execute(
        "SELECT * FROM drivers WHERE user_id=?",
        (session["user_id"],)
    ).fetchone()

    o = c.execute(
        "SELECT * FROM orders WHERE id=?",
        (order_id,)
    ).fetchone()

    if (
        not d
        or not o
        or o["status"] != "OFFERED"
        or o["driver_id"] != d["id"]
    ):
        c.close()
        abort(403)

    now = _utc_now_iso()

    c.execute(
        "INSERT INTO order_rejections(order_id,driver_id,created_at) VALUES(?,?,?)",
        (order_id, d["id"], now)
    )

    c.execute(
        "UPDATE orders SET status='NEW', driver_id=NULL, company_id=NULL, offer_started_at=NULL WHERE id=?",
        (order_id,)
    )

    c.execute(
        "INSERT INTO events(order_id,status,note,created_at) VALUES(?,?,?,?)",
        (order_id, "REJECTED", f"Abgelehnt von {d['name']}", now)
    )

    c.commit()
    c.close()

    # Offer it to the next suitable driver. If there is none, the order
    # stays NEW and shows up in the Alarm Center for the dispatcher.
    _dispatch_order(order_id, by_hand=False)

    return redirect(url_for("driver"))


# =========================================================
# USER MANAGEMENT (ADMIN)
# =========================================================

USER_ROLES = {
    "hospital": "Krankenhaus / Pflegeheim",
    "dispatcher": "Dispatcher",
    "driver": "Fahrer",
    "company": "Fahrdienst / Taxi (Büro)",
    "admin": "Admin",
}

CAPABILITIES = ("sitzend", "rollstuhl", "liege")

COMPANY_KINDS = {
    "transport": "Patiententransport",
    "taxi": "Taxi",
}

ORG_KINDS = ("Krankenhaus", "Pflegeheim", "Praxis", "Sonstige")


def account_error(c, name, username, password):
    """Checks shared by the admin page and the company page."""
    if not name or not username:
        return "Name und Benutzername sind Pflichtfelder."
    if len(password) < 8:
        return "Das Passwort muss mindestens 8 Zeichen haben."
    if c.execute(
        "SELECT id FROM users WHERE LOWER(username)=?",
        (username.lower(),)
    ).fetchone():
        return "Dieser Benutzername existiert bereits."
    return None


def add_driver(c, username, password, name, phone, capability, company):
    c.execute(
        "INSERT INTO users(username,password_hash,role,name,active) VALUES(?,?,'driver',?,1)",
        (username, generate_password_hash(password), name)
    )
    uid = c.execute(
        "SELECT id FROM users WHERE username=?",
        (username,)
    ).fetchone()["id"]
    c.execute(
        """
        INSERT INTO drivers(
            user_id,name,phone,capability,available,lat,lng,last_seen,company_id
        )
        VALUES(?,?,?,?,0,?,?,?,?)
        """,
        (
            uid, name, phone,
            # Taxis carry only seated patients.
            "sitzend" if company["kind"] == "taxi" else capability,
            50.1109, 8.6821, _utc_now_iso(), company["id"]
        )
    )


@app.route("/users", methods=["GET", "POST"])
@login_required(["admin"])
def users():

    c = db()

    if request.method == "POST":

        name = request.form.get("name", "").strip()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        role = request.form.get("role", "")
        capability = request.form.get("capability", "")
        phone = request.form.get("phone", "").strip()
        org = c.execute(
            "SELECT id FROM organizations WHERE id=?",
            (request.form.get("org_id", type=int),)
        ).fetchone()

        company = c.execute(
            "SELECT * FROM companies WHERE id=?",
            (request.form.get("company_id", type=int),)
        ).fetchone()

        error = account_error(c, name, username, password)

        if not error and role not in USER_ROLES:
            error = "Ungültige Rolle."
        elif not error and role == "hospital" and not org:
            error = "Bitte die Einrichtung wählen."
        elif not error and role in ("driver", "company") and not company:
            error = "Bitte die Firma wählen."
        elif (
            not error and role == "driver"
            and company["kind"] != "taxi" and capability not in CAPABILITIES
        ):
            error = "Bitte die Transportart des Fahrers wählen."

        if error:
            flash(error)
        else:
            if role == "driver":
                add_driver(c, username, password, name, phone, capability, company)
            else:
                c.execute(
                    """
                    INSERT INTO users(
                        username,password_hash,role,name,active,org_id,company_id,ward
                    )
                    VALUES(?,?,?,?,1,?,?,?)
                    """,
                    (
                        username, generate_password_hash(password), role, name,
                        org["id"] if role == "hospital" else None,
                        company["id"] if role == "company" else None,
                        request.form.get("ward", "").strip() if role == "hospital" else None
                    )
                )

            c.commit()
            flash(f"Benutzer {username} wurde angelegt.")

        c.close()
        return redirect(url_for("users"))

    rows = c.execute(
        """
        SELECT u.id, u.username, u.name, u.role, u.active, u.org_id, u.ward, d.capability,
            COALESCE(d.company_id, u.company_id) company_id
        FROM users u
        LEFT JOIN drivers d ON d.user_id=u.id
        ORDER BY u.role, u.name
        """
    ).fetchall()

    orgs = c.execute(
        """
        SELECT o.*,
            (SELECT COUNT(*) FROM users u WHERE u.org_id=o.id) user_count,
            (SELECT COUNT(*) FROM orders x WHERE x.org_id=o.id) order_count
        FROM organizations o
        ORDER BY o.name
        """
    ).fetchall()

    companies = c.execute(
        """
        SELECT co.*,
            (SELECT COUNT(*) FROM drivers d WHERE d.company_id=co.id) driver_count,
            (SELECT COUNT(*) FROM orders x WHERE x.company_id=co.id) order_count
        FROM companies co
        ORDER BY co.kind DESC, co.name
        """
    ).fetchall()

    c.close()

    return render_template(
        "users.html",
        users=rows,
        orgs=orgs,
        companies=companies,
        company_kinds=COMPANY_KINDS,
        org_kinds=ORG_KINDS,
        roles=USER_ROLES,
        capabilities=CAPABILITIES
    )


@app.post("/organizations")
@login_required(["admin"])
def organization_create():

    name = request.form.get("name", "").strip()
    kind = request.form.get("kind", "")
    address = request.form.get("address", "").strip()

    c = db()

    if not name or kind not in ORG_KINDS:
        flash("Bitte Name und Art der Einrichtung angeben.")
    elif c.execute(
        "SELECT id FROM organizations WHERE LOWER(name)=?",
        (name.lower(),)
    ).fetchone():
        flash("Diese Einrichtung gibt es bereits.")
    else:
        c.execute(
            "INSERT INTO organizations(name,kind,address,created_at) VALUES(?,?,?,?)",
            (name, kind, address, _utc_now_iso())
        )
        c.commit()
        flash(f"Einrichtung {name} wurde angelegt.")

    c.close()
    return redirect(url_for("users"))


@app.post("/organizations/<int:org_id>/address")
@login_required(["admin"])
def organization_address(org_id):
    c = db()
    c.execute(
        "UPDATE organizations SET address=? WHERE id=?",
        (request.form.get("address", "").strip(), org_id)
    )
    c.commit()
    c.close()
    flash("Adresse gespeichert. Sie wird ab jetzt als Abholort vorgeschlagen.")
    return redirect(url_for("users"))


@app.post("/users/<int:user_id>/organization")
@login_required(["admin"])
def user_organization(user_id):

    c = db()

    u = c.execute(
        "SELECT * FROM users WHERE id=? AND role='hospital'",
        (user_id,)
    ).fetchone()

    org = c.execute(
        "SELECT * FROM organizations WHERE id=?",
        (request.form.get("org_id", type=int),)
    ).fetchone()

    if not u or not org:
        c.close()
        abort(404)

    c.execute(
        "UPDATE users SET org_id=?, ward=? WHERE id=?",
        (org["id"], request.form.get("ward", "").strip(), user_id)
    )

    # Orders of a former facility stay there. Orders entered while the user
    # had no facility move along, otherwise nobody there could see them.
    c.execute(
        "UPDATE orders SET org_id=? WHERE org_id IS NULL AND created_by=?",
        (org["id"], user_id)
    )

    c.commit()
    c.close()

    flash(f"{u['username']} ({org['name']}) wurde gespeichert.")
    return redirect(url_for("users"))


@app.post("/companies")
@app.post("/companies/<int:company_id>")
@login_required(["admin"])
def company_save(company_id=None):

    f = {
        k: request.form.get(k, "").strip()
        for k in ("name", "kind", "ik", "address", "phone", "email", "bank", "tax_no", "vat_rate")
    }
    active = 1 if request.form.get("active", "1") == "1" else 0

    c = db()

    if not f["name"] or f["kind"] not in COMPANY_KINDS:
        flash("Bitte Name und Art der Firma angeben.")
    elif f["ik"] and f["ik"] != "DEMO" and not (f["ik"].isdigit() and len(f["ik"]) == 9):
        flash("Das IK besteht aus genau 9 Ziffern.")
    elif c.execute(
        "SELECT id FROM companies WHERE LOWER(name)=? AND id<>?",
        (f["name"].lower(), company_id or 0)
    ).fetchone():
        flash("Diese Firma gibt es bereits.")
    elif company_id:
        c.execute(
            """
            UPDATE companies
            SET name=?, kind=?, ik=?, address=?, phone=?, email=?,
                bank=?, tax_no=?, vat_rate=?, active=?
            WHERE id=?
            """,
            (*f.values(), active, company_id)
        )
        c.commit()
        flash(f"{f['name']} wurde gespeichert.")
    else:
        c.execute(
            """
            INSERT INTO companies(
                name,kind,ik,address,phone,email,bank,tax_no,vat_rate,created_at
            )
            VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (*f.values(), _utc_now_iso())
        )
        c.commit()
        flash(f"Firma {f['name']} wurde angelegt.")

    c.close()
    return redirect(url_for("users"))


@app.post("/users/<int:user_id>/company")
@login_required(["admin"])
def user_company(user_id):

    c = db()

    u = c.execute(
        "SELECT * FROM users WHERE id=? AND role IN ('driver','company')",
        (user_id,)
    ).fetchone()

    company = c.execute(
        "SELECT * FROM companies WHERE id=?",
        (request.form.get("company_id", type=int),)
    ).fetchone()

    if not u or not company:
        c.close()
        abort(404)

    if u["role"] == "driver":
        # Orders already driven stay with the company that drove them.
        c.execute(
            "UPDATE drivers SET company_id=? WHERE user_id=?",
            (company["id"], user_id)
        )
    else:
        c.execute(
            "UPDATE users SET company_id=? WHERE id=?",
            (company["id"], user_id)
        )

    c.commit()
    c.close()

    flash(f"{u['username']} gehört jetzt zu {company['name']}.")
    return redirect(url_for("users"))


# =========================================================
# TEAM: A COMPANY MANAGES ITS OWN DRIVERS
# =========================================================

@app.route("/team", methods=["GET", "POST"])
@login_required(["company"])
def team():

    c = db()

    company = c.execute(
        "SELECT * FROM companies WHERE id=?",
        (current_user()["company_id"],)
    ).fetchone()

    if not company:
        c.close()
        abort(403)

    if request.method == "POST":

        name = request.form.get("name", "").strip()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        capability = request.form.get("capability", "")

        error = account_error(c, name, username, password)

        if not error and company["kind"] != "taxi" and capability not in CAPABILITIES:
            error = "Bitte die Transportart wählen."

        if error:
            flash(error)
        else:
            add_driver(
                c, username, password, name,
                request.form.get("phone", "").strip(), capability, company
            )
            c.commit()
            flash(f"Fahrer {name} wurde angelegt.")

        c.close()
        return redirect(url_for("team"))

    drivers = c.execute(
        """
        SELECT d.*, u.username, u.active
        FROM drivers d
        JOIN users u ON u.id=d.user_id
        WHERE d.company_id=?
        ORDER BY d.name
        """,
        (company["id"],)
    ).fetchall()

    c.close()

    return render_template(
        "team.html",
        company=company,
        drivers=drivers,
        capabilities=CAPABILITIES
    )


@app.post("/team/<int:driver_id>/toggle")
@login_required(["company"])
def team_toggle(driver_id):

    c = db()

    d = c.execute(
        """
        SELECT d.id, d.name, u.id user_id, u.active
        FROM drivers d
        JOIN users u ON u.id=d.user_id
        WHERE d.id=? AND d.company_id=?
        """,
        (driver_id, current_user()["company_id"])
    ).fetchone()

    if not d:
        c.close()
        abort(404)

    active = 0 if d["active"] else 1

    c.execute("UPDATE users SET active=? WHERE id=?", (active, d["user_id"]))

    if not active:
        c.execute(
            "UPDATE drivers SET available=0, shift_active=0 WHERE id=?",
            (driver_id,)
        )

    c.commit()
    c.close()

    flash(f"{d['name']} ist jetzt {'aktiv' if active else 'deaktiviert'}.")
    return redirect(url_for("team"))


@app.post("/users/<int:user_id>/toggle")
@login_required(["admin"])
def user_toggle(user_id):

    if user_id == session["user_id"]:
        flash("Das eigene Konto kann nicht deaktiviert werden.")
        return redirect(url_for("users"))

    c = db()

    u = c.execute(
        "SELECT * FROM users WHERE id=?",
        (user_id,)
    ).fetchone()

    if not u:
        c.close()
        abort(404)

    active = 0 if u["active"] else 1

    c.execute("UPDATE users SET active=? WHERE id=?", (active, user_id))

    if not active:
        # A deactivated driver must not receive offers any more.
        c.execute(
            "UPDATE drivers SET available=0, shift_active=0 WHERE user_id=?",
            (user_id,)
        )

    c.commit()
    c.close()

    flash(f"{u['username']} ist jetzt {'aktiv' if active else 'deaktiviert'}.")

    return redirect(url_for("users"))


# =========================================================
# CSV EXPORTS
# =========================================================

def _csv_cell(value):
    """Text starting with = + - @ would run as a formula in Excel."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _csv_response(filename, header, rows):
    out = io.StringIO()
    out.write("\ufeff")
    w = csv.writer(out, delimiter=";")
    w.writerow(header)
    for row in rows:
        w.writerow([_csv_cell(v) for v in row])
    return app.response_class(
        out.getvalue(),
        mimetype="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        }
    )


def _euro(cents):
    return f"{(cents or 0) / 100:.2f}".replace(".", ",")


@app.get("/reports/invoices.csv")
@login_required(["admin", "dispatcher", "company"])
def invoices_csv():
    scope, params = order_scope("o")
    c = db()
    rows = c.execute(
        f"""
        SELECT i.invoice_no, i.created_at, i.payer, i.amount_cents, i.paid_at,
               o.order_no, o.date, o.pickup, o.destination,
               o.transport_type, o.distance_km, co.name company_name
        FROM invoices i
        JOIN orders o ON o.id=i.order_id
        LEFT JOIN companies co ON co.id=o.company_id
        WHERE {scope}
        ORDER BY i.id DESC
        """,
        params
    ).fetchall()
    c.close()
    return _csv_response(
        "MobiVita-Rechnungen.csv",
        ["Rechnung", "Erstellt", "Kostenträger", "Betrag EUR", "Auftrag",
         "Datum", "Abholung", "Ziel", "Transportart", "Kilometer", "Firma", "Bezahlt am"],
        [
            [r["invoice_no"], (r["created_at"] or "")[:10], r["payer"],
             _euro(r["amount_cents"]), r["order_no"], r["date"], r["pickup"],
             r["destination"], r["transport_type"],
             str(r["distance_km"] or 0).replace(".", ","),
             r["company_name"], (r["paid_at"] or "")[:10]]
            for r in rows
        ]
    )


@app.get("/reports/trips.csv")
@login_required(["admin", "dispatcher", "company"])
def trips_csv():
    driver_id = request.args.get("driver_id", type=int)
    c = db()
    sql = """
        SELECT o.*, d.name driver_name, org.name org_name, co.name company_name
        FROM orders o
        JOIN drivers d ON d.id=o.driver_id
        LEFT JOIN organizations org ON org.id=o.org_id
        LEFT JOIN companies co ON co.id=o.company_id
    """
    scope, params = order_scope("o")
    sql += f" WHERE {scope}"
    if driver_id:
        sql += " AND o.driver_id=?"
        params = params + [driver_id]
    rows = c.execute(sql + " ORDER BY o.id DESC", params).fetchall()
    c.close()
    return _csv_response(
        "MobiVita-Fahrten.csv",
        ["Fahrer", "Auftrag", "Datum", "Uhrzeit", "Abholung", "Ziel",
         "Transportart", "Kilometer", "Status", "Einrichtung", "Firma"],
        [
            [r["driver_name"], r["order_no"], r["date"], r["pickup_time"],
             r["pickup"], r["destination"], r["transport_type"],
             str(r["distance_km"] or 0).replace(".", ","), r["status"],
             r["org_name"], r["company_name"]]
            for r in rows
        ]
    )


# =========================================================
# API ORDERS
# =========================================================

@app.get(
    "/api/orders"
)
@login_required()
def api_orders():

    c = db()

    scope, scope_params = order_scope()


    rows = c.execute(
        f"""
        SELECT
            order_no,
            status,
            transport_type,
            pickup,
            destination,
            date,
            pickup_time,
            driver_id
        FROM orders
        WHERE {scope}
        ORDER BY id DESC
        LIMIT 100
        """,
        scope_params
    ).fetchall()


    c.close()


    return jsonify(
        [
            dict(x)
            for x in rows
        ]
    )


# =========================================================
# HEALTH
# =========================================================

@app.get(
    "/health"
)
def health():

    return {
        "status": "ok",
        "app": "MobiVita"
    }


# =========================================================
# DATABASE STARTUP INITIALIZATION / MIGRATIONS
# =========================================================
# Run migrations when Gunicorn imports app.py. This is required
# for existing PostgreSQL databases created before newer columns
# (e.g. family_email) were added.
try:
    init_db()
except Exception as exc:
    print(f"DATABASE INITIALIZATION FAILED: {exc}")
    raise
