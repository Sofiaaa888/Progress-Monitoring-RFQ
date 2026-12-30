import os
import re
import random
import mysql.connector
from mysql.connector import Error
from dotenv import load_dotenv
import uuid
import smtplib
import ssl
import socket
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr
from datetime import datetime, timedelta, time as dtime
from functools import wraps
from flask import (Flask, render_template, render_template_string, request, redirect, url_for,
                    session, flash, jsonify, g, send_from_directory,
                    has_request_context, abort)
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, '.env'))
MYSQL_HOST = os.getenv("MYSQL_HOST", "127.0.0.1")
MYSQL_PORT = int(os.getenv("MYSQL_PORT", "3306"))
MYSQL_USER = os.getenv("MYSQL_USER", "root")
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "")
MYSQL_DATABASE = os.getenv("MYSQL_DATABASE", "monitoring progress RFQ")
UPLOAD_FOLDER = os.path.join(BASE_DIR, "uploads")
app = Flask(__name__)
_secret_key = os.getenv("SECRET_KEY", "").strip()
app.secret_key = _secret_key
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024

SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SMTP_FROM", "") or SMTP_USER
SMTP_STARTTLS = os.getenv("SMTP_STARTTLS", "true").lower() == "true"
EMAIL_NOTIFICATIONS_ENABLED = os.getenv("EMAIL_NOTIFICATIONS_ENABLED", "true").lower() == "true"
NOTIFY_MANAGEMENT_CC = os.getenv("NOTIFY_MANAGEMENT_CC", "true").lower() == "true"
ENGINEERING_CC_EMAIL = os.getenv("EMAIL_ENGINEER", "").strip() or "engineering@sanoh.co.id"
WORK_START = dtime(7, 0)
WORK_END = dtime(16, 0)
FRIDAY_END = dtime(16, 30)
HOLIDAYS = {d.strip() for d in os.getenv("HOLIDAYS", "").split(",") if d.strip()}
app.jinja_env.globals["holidays"] = sorted(HOLIDAYS)
GROUP_LABELS = {
    "Marketing": "Marketing",
    "Engineer": "Engineering",
    "Purchasing": "Purchasing",
    "Management": "Management",
    "Admin": "Admin",
}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _set_email_error(reason):
    """Simpan alasan gagal kirim email agar ikut tampil di pesan flash."""
    print(f"[EMAIL] {reason}")
    if has_request_context():
        g.email_error = reason


def _explain_smtp_error(exc):
    host, port = SMTP_HOST, SMTP_PORT
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return f"login ke {host} ditolak untuk akun {SMTP_USER}. Cek SMTP_USER dan SMTP_PASSWORD di .env."
    if isinstance(exc, ssl.SSLCertVerificationError):
        return f"sertifikat SSL {host} tidak valid ({exc.verify_message}). Laporkan ke IT."
    if isinstance(exc, socket.gaierror):
        return f"host SMTP '{host}' tidak ditemukan. Cek SMTP_HOST di .env."
    if isinstance(exc, (socket.timeout, TimeoutError, ConnectionRefusedError, OSError)) and not isinstance(exc, smtplib.SMTPException):
        return f"tidak bisa terhubung ke {host}:{port} ({exc}). Cek host, port, dan koneksi internet."
    if isinstance(exc, smtplib.SMTPSenderRefused):
        return f"pengirim {SMTP_FROM} ditolak server. SMTP_FROM harus sama dengan akun yang login."
    return f"{type(exc).__name__}: {str(exc)[:200]}"


_orig_flash = flash


def flash(message, category="message"):
    """Sama seperti flask.flash, tetapi pesan 'GAGAL terkirim' ditambah penyebabnya."""
    reason = getattr(g, "email_error", "") if has_request_context() else ""
    if reason and "GAGAL terkirim" in message:
        message = f"{message} Penyebab: {reason}"
    return _orig_flash(message, category)


def get_group_member_emails(division):
    """Alamat grup dari .env. Jika kosong, pakai email tiap user di divisi itu."""
    group_email = os.getenv(f"EMAIL_{division.upper()}", "").strip()
    if group_email:
        return [group_email]
    db = get_db()
    rows = db.execute(
        "SELECT email FROM users WHERE divisi=? AND COALESCE(email,'') <> ''",
        (division,),
    ).fetchall()
    emails = []
    for r in rows:
        addr = (r["email"] or "").strip()
        if addr and addr.lower() not in [e.lower() for e in emails]:
            emails.append(addr)
    return emails


def send_email_notification(subject, body, recipient_divisions, attachment_path=None, cc_management=True):
    """Kirim email notifikasi ke user di divisi tujuan.
    Pengirim selalu satu akun sistem (SMTP_*); tulisan "From" memakai nama divisi si pengirim.
    Penerima = email masing-masing user di divisi tujuan.
    CC: (1) ENGINEERING_CC_EMAIL bila Engineering termasuk tujuan, dan
    (2) user Management (NOTIFY_MANAGEMENT_CC). Alamat yang sudah ada di To tidak diulang."""
    if has_request_context():
        g.email_error = ""
    if not EMAIL_NOTIFICATIONS_ENABLED:
        _set_email_error("EMAIL_NOTIFICATIONS_ENABLED bernilai false di .env.")
        return False
    actor_group = session.get("divisi") if has_request_context() else None
    if not SMTP_HOST or not SMTP_FROM:
        _set_email_error("SMTP akun sistem belum lengkap (host atau alamat pengirim kosong) di .env.")
        return False
    recipients = []
    empty_groups = []
    for division in (recipient_divisions or []):
        addresses = get_group_member_emails(division)
        if not addresses:
            empty_groups.append(GROUP_LABELS.get(division, division))
        for address in addresses:
            if address.lower() not in [r.lower() for r in recipients]:
                recipients.append(address)
    cc_engineering = "Engineer" in (recipient_divisions or [])
    if not recipients and cc_engineering:
        recipients.append(ENGINEERING_CC_EMAIL)
    if not recipients:
        _set_email_error(
            f"belum ada user {', '.join(empty_groups) or 'tujuan'} yang emailnya terisi "
            "(minta Admin mengisi email user di menu Users)."
        )
        return False
    cc_candidates = [ENGINEERING_CC_EMAIL] if cc_engineering else []
    if NOTIFY_MANAGEMENT_CC and cc_management:
        cc_candidates += get_group_member_emails("Management")
    taken = [r.lower() for r in recipients]
    cc = []
    for address in cc_candidates:
        
        if address.lower() not in taken:
            cc.append(address)
            taken.append(address.lower())

    sender_name = (
        GROUP_LABELS.get(actor_group, actor_group)
        if actor_group in DIVISIONS else "Monitoring Progress RFQ"
    )
    msg = EmailMessage()
    msg["Subject"] = subject    
    msg["From"] = formataddr((sender_name, SMTP_FROM))
    msg["To"] = ", ".join(recipients)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg.set_content(body)
    if attachment_path and os.path.isfile(attachment_path):
        try:
            with open(attachment_path, "rb") as f:
                file_data = f.read()
            filename = os.path.basename(attachment_path)
            import mimetypes
            mime_type, _ = mimetypes.guess_type(filename)
            maintype, subtype = (mime_type or "application/octet-stream").split("/", 1)
            msg.add_attachment(
                file_data,
                maintype=maintype,
                subtype=subtype,
                filename=filename,
            )
        except OSError as exc:
            _set_email_error(f"gagal membaca lampiran: {exc}")
            return False
    try:
        context = ssl.create_default_context()
        if SMTP_PORT == 465:
            smtp_connection = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=15, context=context)
        else:
            smtp_connection = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15)

        with smtp_connection as smtp:
            if SMTP_PORT != 465 and SMTP_STARTTLS:
                smtp.starttls(context=context)
            if SMTP_USER and SMTP_PASSWORD:
                smtp.login(SMTP_USER, SMTP_PASSWORD)
            smtp.send_message(msg, to_addrs=recipients + cc)
        print(f"[EMAIL] Sent: {subject} -> To: {recipients} Cc: {cc}")
        return True
    except Exception as exc:
        _set_email_error(_explain_smtp_error(exc))
        return False

MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]

CATEGORIES = ["Chassis", "Nylon", "Brazing"]
DIVISIONS = ["Marketing", "Engineer", "Purchasing", "Management"]
ADMIN_ROLE = "Admin"
ROLES = DIVISIONS + [ADMIN_ROLE]
DOC_GROUPS = {
    "Finish Good": "Redraw", "Komponen": "Redraw",
    "Drawing Tooling": "Redraw", "Drawing Pipa": "Redraw",
    "Drawing Review": "Drawing Review", "Partlist": "Partlist",
}
DOC_GROUP_ORDER = {"Redraw": 0, "Drawing Review": 1, "Partlist": 2}
JENIS_ORDER = {"Finish Good": 0, "Komponen": 1, "Drawing Tooling": 2, "Drawing Pipa": 3,
               "Drawing Review": 4, "Partlist": 5}
ALLOWED_EXTENSIONS = {"zip", "rar", "7z", "pdf", "doc", "docx",
                      "xls", "xlsx", "dwg", "jpg", "jpeg", "png"}

RFQ_INPUT_ITEMS = [
    "Drawing 2D Customer (Note pada Drawing, Appearance check, Material, Surface treatment dll)",
    "Drawing 3D Customer",
    "Drawing Screenshoot",
    "Technical Standard Customer",
    "Volume / Year",
    "Special Characteristic (Jika ada)",
    "Customer current",
    "Customer New",
    "Current Process",
    "New Process",
    "Sample Produk",
]

RFQ_CONDITION_SCHEDULE = {
    "A": {
        "items": frozenset({
            "Drawing 2D Customer (Note pada Drawing, Appearance check, Material, Surface treatment dll)",
            "Drawing 3D Customer",
            "Technical Standard Customer",
            "Volume / Year",
            "Special Characteristic (Jika ada)",
            "Current Process",
            "Customer current",
        }),
        "hours": 22,
    },
    "B": {
        "items": frozenset({
            "Drawing 2D Customer (Note pada Drawing, Appearance check, Material, Surface treatment dll)",
            "Technical Standard Customer",
            "Volume / Year",
            "Special Characteristic (Jika ada)",
            "Current Process",
            "Customer current",
        }),
        "hours": 22,
    },
    "C": {
        "items": frozenset({
            "Drawing 3D Customer",
            "Technical Standard Customer",
            "Volume / Year",
            "Current Process",
            "Customer current",
        }),
        "hours": 35,
    },
    "D": {
        "items": frozenset({
            "Drawing 3D Customer",
            "Volume / Year",
            "Current Process",
            "Customer current",
        }),
        "hours": 47,
    },
    "E": {
        "items": frozenset({
            "Drawing 3D Customer",
            "Volume / Year",
            "Current Process",
            "Customer New",
        }),
        "hours": 56,
    },
    "F": {
        "items": frozenset({
            "Sample Produk",
            "Volume / Year",
            "Current Process",
        }),
        "hours": None,
    },
    "G": {
        "items": frozenset({
            "New Process",
            "Volume / Year",
            "Customer New",
        }),
        "hours": None,
    },
}

def determine_rfq_condition(selected_items):
    OPTIONAL_ITEMS = {"Special Characteristic (Jika ada)"}
    selected = frozenset(item for item in selected_items if item not in OPTIONAL_ITEMS)

    for condition, schedule in RFQ_CONDITION_SCHEDULE.items():
        standard_items = frozenset(item for item in schedule["items"] if item not in OPTIONAL_ITEMS)
        if selected == standard_items:
            return condition, schedule["hours"]

    return None, None 
def calculate_due_date_from_hours(start_dt, hours):
    """Due date dihitung hanya dari jam kerja (Senin-Kamis 07:00-16:00, Jumat 07:00-16:30)."""
    if hours is None:
        return ""
    remaining = timedelta(hours=hours)
    current = start_dt
    while True:
        day = current.date()
        if is_workday(day):
            start = datetime.combine(day, WORK_START)
            end = datetime.combine(day, FRIDAY_END if day.weekday() == 4 else WORK_END)
            current = max(current, start)
            if current < end:
                if remaining <= end - current:
                    return day.isoformat()
                remaining -= end - current
        current = datetime.combine(day + timedelta(days=1), WORK_START)


def is_workday(day):
    return day.weekday() < 5 and day.isoformat() not in HOLIDAYS


def workdays_until(today, due):
    """Jumlah hari kerja setelah hari ini sampai due date."""
    days = 0
    while today < due:
        today += timedelta(days=1)
        if is_workday(today):
            days += 1
    return days


def send_due_reminders():
    """Kirim reminder H-2 dan H-1 (hari kerja) ke Engineering, sekali per part per due date."""
    now = datetime.now()
    today = now.date()
    if not is_workday(today) or now.time() < WORK_START:
        return
    db = get_db()
    db.execute("""CREATE TABLE IF NOT EXISTS due_reminders (
        part_id INTEGER NOT NULL, due_date VARCHAR(10) NOT NULL, days_left INTEGER NOT NULL,
        PRIMARY KEY (part_id, due_date, days_left))""")
    rows = db.execute(
        """SELECT DISTINCT p.id, p.model_name, p.part_no, p.due_date FROM parts p
           LEFT JOIN model_partlists mp
             ON mp.customer_id=p.customer_id AND mp.model_name=p.model_name
            AND mp.category=p.category AND mp.year=p.year
           WHERE COALESCE(p.due_date, '') <> '' AND p.due_date > ?
             AND (p.redraw_status <> 'Close' OR p.review_status <> 'Close'
                  OR COALESCE(mp.partlist_status,'Open') <> 'Close')""",
        (today.isoformat(),),
    ).fetchall()
    for part in rows:
        try:
            due = datetime.strptime(str(part["due_date"]), "%Y-%m-%d").date()
        except ValueError:
            continue
        days_left = workdays_until(today, due)
        if days_left not in (1, 2):
            continue
        key = (part["id"], due.isoformat(), days_left)
        # Dicatat dulu supaya tidak terkirim dobel
        claimed = db.execute(
            "INSERT IGNORE INTO due_reminders (part_id, due_date, days_left) VALUES (?,?,?)", key
        ).rowcount
        db.commit()
        if not claimed:
            continue
        sent = send_email_notification(
            f"[Monitoring RFQ] Reminder H-{days_left} - {part['model_name']} {part['part_no']}",
            f"Pekerjaan berikut belum Close dan mendekati due date.\n\n"
            f"Model : {part['model_name']}\nPartnumber : {part['part_no']}\n"
            f"Due Date : {due.isoformat()} ({days_left} hari kerja lagi)\n",
            ["Engineer"], cc_management=False,
        )
        if not sent:
            db.execute("DELETE FROM due_reminders WHERE part_id=? AND due_date=? AND days_left=?", key)
            db.commit()


def reminder_loop():
    while True:
        try:
            with app.app_context():
                send_due_reminders()
        except Exception as exc:
            print(f"[REMINDER] Gagal: {exc}")
        time.sleep(600)


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


MAX_FILE_SIZE = {
    ".zip": 20 * 1024 * 1024,
    ".rar": 2 * 1024 * 1024,
    ".7z": 2 * 1024 * 1024,
    ".pdf": 2 * 1024 * 1024,
    ".doc": 2 * 1024 * 1024,
    ".docx": 2 * 1024 * 1024,
    ".xls": 2 * 1024 * 1024,
    ".xlsx": 2 * 1024 * 1024,
    ".dwg": 2 * 1024 * 1024,
    ".jpg": 2 * 1024 * 1024,
    ".jpeg": 2 * 1024 * 1024,
    ".png": 2 * 1024 * 1024,
}

def validate_file_size(file):
    filename = secure_filename(file.filename or "")
    extension = os.path.splitext(filename)[1].lower()
    max_size = MAX_FILE_SIZE.get(extension)
    if max_size is None:
        return False, "Batas ukuran untuk tipe file ini belum dikonfigurasi."
    try:
        file.stream.seek(0, os.SEEK_END)
        file_size = file.stream.tell()
        file.stream.seek(0)
    except (AttributeError, OSError):
        return False, "Ukuran file tidak dapat diperiksa."
    if file_size > max_size:
        max_mb = max_size / (1024 * 1024)
        return False, f"Ukuran file terlalu besar. Maksimal {max_mb:g} MB untuk {extension}."
    return True, None

@app.errorhandler(413)
def request_entity_too_large(error):
    flash("Ukuran upload terlalu besar. ZIP maksimal 20 MB; file lainnya maksimal 2 MB.", "error")
    return redirect(request.referrer or url_for("progress"))
class MySQLCursorAdapter:
    def __init__(self, cursor):
        self.cursor = cursor
    def execute(self, sql, params=()):
        self.cursor.execute(sql.replace("?", "%s"), params or ())
        return self
    def executemany(self, sql, seq_params):
        self.cursor.executemany(sql.replace("?", "%s"), seq_params)
        return self 
    def fetchone (self):
        return self.cursor.fetchone()
    def fetchall(self):
        return self.cursor.fetchall()
    @property
    def lastrowid(self):
        return self.cursor.lastrowid
    @property
    def rowcount(self):
        return self.cursor.rowcount
    def close(self):
        self.cursor.close()
class MySQLDB:
    def __init__(self, connection):
        self.connection = connection
    def execute(self, sql, params=()):
        cursor = self.connection.cursor(dictionary=True)
        cursor.execute(sql.replace("?", "%s"), params or ())
        return MySQLCursorAdapter(cursor)
    def cursor(self): 
        return MySQLCursorAdapter(self.connection.cursor())
    def executescript(self, script):
        for statement in script.split(";"):
            statement = statement.strip()
            if statement:
                self.execute(statement)
    def commit(self):
        self.connection.commit()
    def rollback(self):
        self.connection.rollback()
    def close(self):
        self.connection.close()
class DatabaseUnavailable(RuntimeError):
    """Database tidak bisa dihubungi (mati / salah konfigurasi)."""


def get_db():
    if "db" not in g:
        try:
            conn = mysql.connector.connect(
                host=MYSQL_HOST,
                port=MYSQL_PORT,
                user=MYSQL_USER,
                password=MYSQL_PASSWORD,
                database=MYSQL_DATABASE,
            )
            g.db = MySQLDB(conn)
        except Error as exc:
            raise DatabaseUnavailable(
                f"Tidak dapat terhubung ke MySQL '{MYSQL_DATABASE}'. "
                f"Pastikan MySQL XAMPP aktif dan database sudah dibuat. Detail: {exc}"
            ) from exc
    return g.db

@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


@app.after_request
def no_cache_for_pages(response):
    """Halaman HTML jangan di-cache browser, supaya tombol Kembali selalu menampilkan data terbaru
    (status, daftar file) dan tidak perlu refresh manual. File download dan static tidak terpengaruh."""
    if (request.headers.get("X-Requested-With") == "XMLHttpRequest"
            and 300 <= response.status_code < 400 and response.headers.get("Location")):
        return jsonify({"redirect": response.headers["Location"]})
    if response.mimetype == "text/html":
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response
def _is_xhr():
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


def _drain_request_body():
    """Baca habis isi upload sebelum membalas error. Tanpa ini browser kadang melihat koneksi
    'terputus' (server menutup koneksi saat file masih dikirim), padahal servernya sudah membalas."""
    try:
        stream = request.stream
        while stream.read(65536):
            pass
    except Exception:
        pass


_ERROR_PAGE = """<!doctype html>
<html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ title }}</title>
<style>
body{font-family:Segoe UI,Arial,sans-serif;background:#f4f6fb;margin:0;display:flex;min-height:100vh;align-items:center;justify-content:center}
.box{background:#fff;border-radius:14px;box-shadow:0 6px 24px rgba(0,0,0,.08);padding:32px 36px;max-width:480px;text-align:center}
h1{font-size:22px;margin:0 0 10px;color:#b71c1c}p{color:#444;line-height:1.5;margin:0 0 18px}
a{display:inline-block;background:#1e4fd8;color:#fff;text-decoration:none;padding:10px 20px;border-radius:8px;font-weight:600}
</style></head><body><div class="box"><h1>{{ title }}</h1><p>{{ message }}</p>
<a href="javascript:location.reload()">Coba Lagi</a></div></body></html>"""


@app.errorhandler(DatabaseUnavailable)
def handle_database_unavailable(exc):
    app.logger.error("Database tidak dapat dihubungi: %s", exc)
    _drain_request_body()
    message = ("Database sedang tidak dapat dihubungi, sehingga data belum tersimpan. "
               "Silakan coba lagi beberapa saat lagi. Jika masih gagal, hubungi Admin.")
    if _is_xhr():
        return jsonify({"error": message}), 503
    return render_template_string(_ERROR_PAGE, title="Server Sedang Bermasalah", message=message), 503


@app.errorhandler(500)
def handle_internal_error(exc):
    _drain_request_body()
    message = ("Terjadi kesalahan pada server, sehingga permintaan belum berhasil. "
               "Silakan coba lagi. Jika masih gagal, hubungi Admin.")
    if _is_xhr():
        return jsonify({"error": message}), 500
    return render_template_string(_ERROR_PAGE, title="Terjadi Kesalahan", message=message), 500


def init_db():
    db = get_db()
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTO_INCREMENT,
            username VARCHAR(100) NOT NULL,
            password VARCHAR(255) NOT NULL,
            divisi VARCHAR(50) NOT NULL,
            email VARCHAR(255) DEFAULT '',
            UNIQUE(username, divisi)
        );

        CREATE TABLE IF NOT EXISTS customers (
            id INTEGER PRIMARY KEY AUTO_INCREMENT,
            name VARCHAR(255) NOT NULL UNIQUE
        );

        CREATE TABLE IF NOT EXISTS parts (
            id INTEGER PRIMARY KEY AUTO_INCREMENT,
            customer_id INTEGER NOT NULL REFERENCES customers(id),
            model_name VARCHAR(255) NOT NULL,
            category VARCHAR(50) NOT NULL,
            year INT NOT NULL,
            month VARCHAR(20) NOT NULL,
            part_no VARCHAR(100) NOT NULL,
            due_date VARCHAR(10) DEFAULT '',

            redraw_status VARCHAR(30) NOT NULL DEFAULT 'Open',
            redraw_done INTEGER NOT NULL DEFAULT 0,
            redraw_total INTEGER NOT NULL DEFAULT 1,
            finish_good VARCHAR(50) DEFAULT '',
            komponen VARCHAR(50) DEFAULT '',
            drawing_tooling VARCHAR(50) DEFAULT '',
            drawing_pipa VARCHAR(50) DEFAULT '',
            redraw_note TEXT,
           
            review_status VARCHAR(30) NOT NULL DEFAULT 'Open',
            review_done INTEGER NOT NULL DEFAULT 0,
            review_total INTEGER NOT NULL DEFAULT 0,
            review_saved INTEGER NOT NULL DEFAULT 0,
            
            partlist_status VARCHAR(30) NOT NULL DEFAULT 'Open',
            partlist_done INTEGER NOT NULL DEFAULT 0,
            partlist_total INTEGER NOT NULL DEFAULT 1,
            partlist_note TEXT,
            quick_note TEXT
        );

        CREATE TABLE IF NOT EXISTS notes (
            id INTEGER PRIMARY KEY AUTO_INCREMENT,
            part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
            divisi VARCHAR(50) NOT NULL,
            author VARCHAR(100) NOT NULL,
            text TEXT,
            created_at VARCHAR(30) NOT NULL
        );
        CREATE TABLE IF NOT EXISTS rfq_notes (
            id INTEGER PRIMARY KEY AUTO_INCREMENT,
            divisi VARCHAR(50) NOT NULL,
            author VARCHAR(100) NOT NULL,
            customer VARCHAR(255) DEFAULT '',
            model_name VARCHAR(255) DEFAULT '',
            partnumber VARCHAR(100) DEFAULT '',
            category VARCHAR(50) DEFAULT '',
            text TEXT NOT NULL,
            recipient_divisions VARCHAR(255) DEFAULT '',
            email_sent TINYINT DEFAULT 0,
            created_at VARCHAR(30) NOT NULL
        );
        CREATE TABLE IF NOT EXISTS redraw_files (
            id INTEGER PRIMARY KEY AUTO_INCREMENT,
            part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
            original_filename VARCHAR(255) NOT NULL,
            stored_filename VARCHAR(255) NOT NULL,
            approval_status VARCHAR(30) NOT NULL DEFAULT 'Belum Approval',
            uploaded_by VARCHAR(100) NOT NULL,
            divisi VARCHAR(50) NOT NULL,
            created_at VARCHAR(30) NOT NULL,
            progress_type VARCHAR(50) NOT NULL DEFAULT 'Finish Good',
            display_filename VARCHAR(255) NOT NULL DEFAULT 'Finish Good'
        );
        CREATE TABLE IF NOT EXISTS model_partlists (
            id INTEGER PRIMARY KEY AUTO_INCREMENT,
            customer_id INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
            model_name VARCHAR(255) NOT NULL,
            category VARCHAR(50) NOT NULL,
            year INT NOT NULL,
            partlist_status VARCHAR(30) NOT NULL DEFAULT 'Open',
            partlist_done INTEGER NOT NULL DEFAULT 0,
            partlist_total INTEGER NOT NULL DEFAULT 0,
            partlist_saved INTEGER NOT NULL DEFAULT 0,
            partlist_note TEXT,
            created_at VARCHAR(30) NOT NULL DEFAULT '',
            UNIQUE(customer_id, model_name, category, year)
        );
        CREATE TABLE IF NOT EXISTS model_partlist_files (
            id INTEGER PRIMARY KEY AUTO_INCREMENT,
            model_partlist_id INTEGER NOT NULL REFERENCES model_partlists(id) ON DELETE CASCADE,
            original_filename VARCHAR(255) NOT NULL,
            stored_filename VARCHAR(255) NOT NULL,
            approval_status VARCHAR(30) NOT NULL DEFAULT 'Belum Approval',
            uploaded_by VARCHAR(100) NOT NULL,
            divisi VARCHAR(50) NOT NULL,
            created_at VARCHAR(30) NOT NULL
        );
        CREATE TABLE IF NOT EXISTS submissions (
            id INTEGER PRIMARY KEY AUTO_INCREMENT,
            original_filename VARCHAR(255) NOT NULL,
            stored_filename VARCHAR(255) NOT NULL,
            description TEXT,
            customer VARCHAR(255) DEFAULT '',
            model_name VARCHAR(255) DEFAULT '',
            partnumber VARCHAR(100) DEFAULT '',
            category VARCHAR(50) DEFAULT 'Chassis',
            year INT,
            kondisi VARCHAR(20) DEFAULT '',
            due_date VARCHAR(10) DEFAULT '',
            part_id INTEGER REFERENCES parts(id) ON DELETE SET NULL,
            item_name VARCHAR(255) DEFAULT '',
            included_items TEXT,
            marketing_note TEXT DEFAULT '',
            note_target_divisions TEXT DEFAULT '',
            uploaded_by VARCHAR(100) NOT NULL,
            divisi VARCHAR(50) NOT NULL,
            created_at VARCHAR(30) NOT NULL
        );
        """
    )
    db.commit()
    user_count = db.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
    fresh = int(user_count or 0) == 0
    migrate(db)
    if fresh:
        seed(db)
        migrate(db)
    db.execute(
        "INSERT IGNORE INTO users (username, password, divisi, email) VALUES (?,?,?,?)",
        ("management1", generate_password_hash("management123"), "Management", ""),
    )
    db.commit()
    hash_legacy_passwords(db)
    ensure_admin(db)
    db.execute("UPDATE parts SET due_date='' WHERE kondisi IN ('F','G') AND COALESCE(go_decision,'')=''")
    backfill_demo_due_dates(db)

    db.execute("UPDATE parts SET review_total=1 WHERE review_saved=1 AND (review_total IS NULL OR review_total < 0)")
    db.execute("UPDATE parts SET review_done=review_total WHERE review_done > review_total")
    db.execute("UPDATE parts SET review_status='Close' WHERE review_done >= review_total AND review_done > 0")
    db.execute("""
        UPDATE parts
        SET partlist_total=1,
            partlist_done=CASE WHEN partlist_done > 0 THEN 1 ELSE 0 END,
            partlist_status=CASE WHEN partlist_done > 0 THEN 'Close' ELSE 'Open' END
    """)
    db.execute("UPDATE model_partlists SET partlist_total=1 WHERE partlist_saved=1 AND (partlist_total IS NULL OR partlist_total > 1 OR partlist_total < 0)")
    db.execute("""
        UPDATE model_partlists
        SET partlist_done=CASE WHEN partlist_done > 0 THEN 1 ELSE 0 END,
            partlist_status=CASE WHEN partlist_done > 0 THEN 'Close' ELSE 'Open' END
        WHERE partlist_total=1
    """)
    db.execute("UPDATE model_partlists SET partlist_done=0, partlist_status='Close' WHERE partlist_total=0 AND partlist_saved=1")
    close_nogo_model_partlists(db)
    db.commit()
    os.makedirs(UPLOAD_FOLDER, exist_ok=True)

def is_hashed(stored):
    return bool(stored) and stored.startswith(("scrypt:", "pbkdf2:"))


def hash_legacy_passwords(db):
    """Ubah semua password plain text lama di tabel users menjadi hash."""
    rows = db.execute("SELECT id, password FROM users").fetchall()
    changed = 0
    for r in rows:
        if r["password"] and not is_hashed(r["password"]):
            db.execute("UPDATE users SET password=? WHERE id=?",
                       (generate_password_hash(r["password"]), r["id"]))
            changed += 1
    if changed:
        db.commit()
        print(f"[AUTH] {changed} password plain text diubah menjadi hash.")


def ensure_admin(db):
    """Pastikan minimal ada satu akun Admin. Password awal diambil dari ADMIN_PASSWORD di .env.
    Jika kosong, dibuat password acak dan ditampilkan SEKALI di console/log server.
    Segera ganti lewat halaman Kelola User setelah login pertama."""
    exists = db.execute("SELECT 1 FROM users WHERE divisi=?", (ADMIN_ROLE,)).fetchone()
    if exists:
        return
    username = os.getenv("ADMIN_USERNAME", "admin").strip() or "admin"
    password = os.getenv("ADMIN_PASSWORD", "")
    generated = False
    if not password:
        import secrets as _secrets
        password = _secrets.token_urlsafe(12)
        generated = True
    db.execute("INSERT IGNORE INTO users (username, password, divisi, email) VALUES (?,?,?,?)",
               (username, generate_password_hash(password), ADMIN_ROLE, ""))
    db.commit()
    print(f"[AUTH] Akun Admin dibuat: username '{username}'. Segera ganti passwordnya.")
    if generated:
        print(f"[AUTH] Password awal (acak, hanya tampil sekali): {password}")


def migrate(db):
    extra_columns = [
        ("users", "email", "VARCHAR(255) DEFAULT ''"),
        ("parts", "redraw_note", "TEXT DEFAULT ''"),
        ("parts", "redraw_saved", "INTEGER NOT NULL DEFAULT 0"),
        ("parts", "drawing_pipa", "TEXT DEFAULT ''"),
        ("parts", "partlist_note", "TEXT DEFAULT ''"),
        ("parts", "due_date", "TEXT DEFAULT ''"),
        ("parts", "kondisi", "VARCHAR(20) DEFAULT ''"),
        ("parts", "go_decision", "VARCHAR(10) DEFAULT ''"),
        ("parts", "year", "INT"),
        ("redraw_files", "progress_type", "TEXT NOT NULL DEFAULT 'Finish Good'"),
        ("redraw_files", "display_filename", "TEXT NOT NULL DEFAULT 'Finish Good'"),
        ("submissions", "description", "TEXT DEFAULT ''"),
        ("submissions", "customer", "TEXT DEFAULT ''"),
        ("submissions", "model_name", "TEXT DEFAULT ''"),
        ("submissions", "partnumber", "TEXT DEFAULT ''"),
        ("submissions", "category", "TEXT DEFAULT 'Chassis'"),
        ("submissions", "kondisi", "TEXT DEFAULT ''"),
        ("submissions", "due_date", "TEXT DEFAULT ''"),
        ("submissions", "year", "INT"),
        ("submissions", "part_id", "INTEGER REFERENCES parts(id) ON DELETE SET NULL"),
        ("submissions", "item_name", "TEXT DEFAULT ''"),
        ("submissions", "included_items", "TEXT DEFAULT ''"),
        ("submissions", "marketing_note", "TEXT DEFAULT ''"),
        ("submissions", "note_target_divisions", "TEXT DEFAULT ''"),
        ("notes", "attachment_filename", "VARCHAR(255) DEFAULT ''"),
        ("notes", "attachment_stored_filename", "VARCHAR(255) DEFAULT ''"),
        ("notes", "recipient_divisions", "TEXT DEFAULT ''"),
        ("model_partlists", "year", "INT"),
        ("parts", "review_saved", "INTEGER NOT NULL DEFAULT 0"),
        ("model_partlists", "partlist_saved", "INTEGER NOT NULL DEFAULT 0"),
    ]

    def _has_col(table, col):
        try:
            db.execute(f"SELECT {col} FROM {table} LIMIT 1").fetchall()
            return True
        except Error:
            return False
    review_saved_is_new = not _has_col("parts", "review_saved")
    partlist_saved_is_new = not _has_col("model_partlists", "partlist_saved")

    for table, col, coltype in extra_columns:
        try:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {coltype}")
        except Error as exc:
            if getattr(exc, "errno", None) != 1060:  
                print(f"[DB] GAGAL menambah kolom {table}.{col}: {exc}")
    if review_saved_is_new:
        try:
            db.execute("""UPDATE parts SET review_saved=1
                          WHERE review_status<>'Open' OR review_done>0 OR COALESCE(review_total,1)<>1
                             OR EXISTS (SELECT 1 FROM redraw_files rf
                                        WHERE rf.part_id=parts.id AND rf.progress_type='Drawing Review')""")
            db.execute("UPDATE parts SET review_total=0, review_done=0, review_status='Open' WHERE review_saved=0")
        except Error:
            pass
    if partlist_saved_is_new:
        try:
            db.execute("""UPDATE model_partlists SET partlist_saved=1
                          WHERE partlist_status<>'Open' OR partlist_done>0 OR COALESCE(partlist_total,1)<>1
                             OR EXISTS (SELECT 1 FROM model_partlist_files f
                                        WHERE f.model_partlist_id=model_partlists.id)""")
            db.execute("UPDATE model_partlists SET partlist_total=0, partlist_done=0, partlist_status='Open' WHERE partlist_saved=0")
        except Error:
            pass
    db.commit()
    try:
        db.execute(
            """UPDATE parts SET kondisi=COALESCE((SELECT s.kondisi FROM submissions s
                                                  WHERE s.part_id=parts.id ORDER BY s.id DESC LIMIT 1), '')
               WHERE COALESCE(kondisi, '')='' """)
    except Error:
        pass
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS model_partlists (
            id INTEGER PRIMARY KEY AUTO_INCREMENT,
            customer_id INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
            model_name VARCHAR(255) NOT NULL,
            category VARCHAR(50) NOT NULL,
            year INT NOT NULL,
            partlist_status VARCHAR(30) NOT NULL DEFAULT 'Open',
            partlist_done INTEGER NOT NULL DEFAULT 0,
            partlist_total INTEGER NOT NULL DEFAULT 0,
            partlist_saved INTEGER NOT NULL DEFAULT 0,
            partlist_note TEXT,
            created_at VARCHAR(30) NOT NULL DEFAULT '',
            UNIQUE(customer_id, model_name, category)
        );
        CREATE TABLE IF NOT EXISTS model_partlist_files (
            id INTEGER PRIMARY KEY AUTO_INCREMENT,
            model_partlist_id INTEGER NOT NULL REFERENCES model_partlists(id) ON DELETE CASCADE,
            original_filename VARCHAR(255) NOT NULL,
            stored_filename VARCHAR(255) NOT NULL,
            approval_status VARCHAR(30) NOT NULL DEFAULT 'Belum Approval',
            uploaded_by VARCHAR(100) NOT NULL,
            divisi VARCHAR(50) NOT NULL,
            created_at VARCHAR(30) NOT NULL
        );
        """
    )
   
    for _tbl in ("model_partlists", "parts", "submissions", "rfq_notes"):
        try:
            db.execute(f"UPDATE IGNORE {_tbl} SET category='Chassis' WHERE category='Chasis'")
        except Error:
            pass
    db.execute(
        """INSERT IGNORE INTO model_partlists
           (customer_id, model_name, category, year, partlist_status, partlist_done, partlist_total, partlist_note, created_at)
           SELECT customer_id, model_name, category, year,
                  'Open', 0, 0, '', ''
           FROM parts
           GROUP BY customer_id, model_name, category"""
    )
    db.commit()
def get_or_create_model_partlist(db, customer_id, model_name, category, year=None):
    if year is None:
        year = datetime.now().year
    row = db.execute(
        "SELECT * FROM model_partlists WHERE customer_id=? AND model_name=? AND category=? AND year=?",
        (customer_id, model_name, category, year),
    ).fetchone()
    if row:
        return row
    new_id = db.execute(
        """INSERT INTO model_partlists
           (customer_id, model_name, category, year, partlist_status, partlist_done, partlist_total, created_at)
           VALUES (?,?,?,?,'Open',0,0,?)""",
        (customer_id, model_name, category, year, datetime.now().strftime('%d-%m-%Y %H:%M')),
    ).lastrowid
    return db.execute("SELECT * FROM model_partlists WHERE id=?", (new_id,)).fetchone()
def sync_model_partlist(db, model_partlist_id):
    row = db.execute("SELECT * FROM model_partlists WHERE id=?", (model_partlist_id,)).fetchone()
    if not row:
        return
    saved = int(row['partlist_saved'] or 0)
    uploaded = db.execute(
        "SELECT COUNT(*) c FROM model_partlist_files WHERE model_partlist_id=?",
        (model_partlist_id,),
    ).fetchone()['c']
    if not saved and uploaded == 0:
        db.execute(
            "UPDATE model_partlists SET partlist_done=0, partlist_status='Open', partlist_total=0 WHERE id=?",
            (model_partlist_id,),
        )
        return
    if not saved:
        total = 1
        db.execute("UPDATE model_partlists SET partlist_saved=1 WHERE id=?", (model_partlist_id,))
    else:
        total = 0 if (row['partlist_total'] is not None and int(row['partlist_total']) == 0) else 1
    approved = db.execute(
        "SELECT COUNT(*) c FROM model_partlist_files WHERE model_partlist_id=? AND approval_status='Sudah Approval'",
        (model_partlist_id,),
    ).fetchone()['c']
    if total == 0:
        done, status = 0, 'Close'
    else:
        done = min(approved, total)
        status = 'Close' if done >= total else ('Pending' if approved > 0 else 'Open')
    db.execute(
        "UPDATE model_partlists SET partlist_done=?, partlist_status=?, partlist_total=? WHERE id=?",
        (done, status, total, model_partlist_id),
    )
def sync_redraw_progress(db, part_id):
    part = db.execute("SELECT * FROM parts WHERE id=?", (part_id,)).fetchone()
    if not part:
        return
    fields = {
        "Finish Good": "finish_good",
        "Komponen": "komponen",
        "Drawing Tooling": "drawing_tooling",
        "Drawing Pipa": "drawing_pipa",
    }
    total = 0
    done = 0
    for ptype, field in fields.items():
        value = str(part[field] or "0").strip()
        qty = int(value) if value.isdigit() else 0
        total += qty
        approved = db.execute(
            "SELECT COUNT(*) c FROM redraw_files WHERE part_id=? AND progress_type=? AND approval_status='Sudah Approval'",
            (part_id, ptype),
        ).fetchone()["c"]
        done += min(approved, qty)
    if total > 0 and done >= total:
        status = "Close"
        done = total
    elif total > 0:
        status = "Pending"
    elif int(part["redraw_saved"] or 0):
        status = "Close"
    else:
        status = "Open"
    db.execute("UPDATE parts SET redraw_status=?, redraw_done=?, redraw_total=? WHERE id=?",
               (status, done, total, part_id))
def sync_review_progress(db, part_id):
    """Hitung ulang progress Drawing Review: kebutuhan = review_total (boleh 0 = tidak diperlukan -> Close),
    selesai = jumlah file Drawing Review yang sudah di-approve (maksimal sebesar kebutuhan)."""
    part = db.execute("SELECT review_total, review_saved FROM parts WHERE id=?", (part_id,)).fetchone()
    if not part:
        return
    saved = int(part["review_saved"] or 0)
    approved = db.execute(
        "SELECT COUNT(*) c FROM redraw_files WHERE part_id=? AND progress_type='Drawing Review' AND approval_status='Sudah Approval'",
        (part_id,),
    ).fetchone()["c"]
    uploaded = db.execute(
        "SELECT COUNT(*) c FROM redraw_files WHERE part_id=? AND progress_type='Drawing Review'",
        (part_id,),
    ).fetchone()["c"]
    if not saved and uploaded == 0:
        db.execute("UPDATE parts SET review_status='Open', review_done=0, review_total=0 WHERE id=?", (part_id,))
        return
    if not saved:
        total = 1
    else:
        total = 1 if part["review_total"] is None else max(int(part["review_total"]), 0)
    done = min(int(approved), total)
    if total == 0 or done >= total:
        status = "Close"
    elif uploaded > 0:
        status = "Pending"
    else:
        status = "Open"
    db.execute("UPDATE parts SET review_status=?, review_done=?, review_total=?, review_saved=1 WHERE id=?",
               (status, done, total, part_id))
def overall_progress(row):
    total = int(row["total_parts"] or 0)
    done = int(row["completed_parts"] or 0)
    if total and done >= total:
        return "Close"
    return f"{done}/{total}" if total else "0/0"
def fmt_status(status, done, total):
    if status == "Close":
        return "Close"
    return f"{int(done or 0)}/{int(total or 0)}"
def close_nogo_model_partlists(db):
    """Partlist dihitung per model. Jika semua part dalam satu model sudah No Go,
    partlist model itu otomatis Close (tidak ada yang perlu dikerjakan)."""
    db.execute(
        """UPDATE model_partlists mp
           SET partlist_status='Close', partlist_done=1, partlist_total=1
           WHERE EXISTS (SELECT 1 FROM parts p
                         WHERE p.customer_id=mp.customer_id AND p.model_name=mp.model_name
                           AND p.category=mp.category AND p.year=mp.year AND p.go_decision='No Go')
             AND NOT EXISTS (SELECT 1 FROM parts p
                         WHERE p.customer_id=mp.customer_id AND p.model_name=mp.model_name
                           AND p.category=mp.category AND p.year=mp.year
                           AND COALESCE(p.go_decision,'')<>'No Go')""")
def backfill_demo_due_dates(db):
    month_num = {name: i for i, name in enumerate(MONTHS, start=1)}
    rows = db.execute(
        """SELECT id, month, year FROM parts
           WHERE COALESCE(due_date, '')='' AND COALESCE(kondisi, '') NOT IN ('F','G')
             AND NOT EXISTS (SELECT 1 FROM submissions s WHERE s.part_id=parts.id)""").fetchall()
    for r in rows:
        m = month_num.get(r["month"], 1)
        day = (int(r["id"]) % 25) + 1
        year = int(r["year"] or datetime.now().year)
        db.execute("UPDATE parts SET due_date=? WHERE id=?", (f"{year}-{m:02d}-{day:02d}", r["id"]))
    if rows:
        db.commit()
def seed(db):
    random.seed(42)
    cur = db.cursor()
    users = [
        ("marketing1", generate_password_hash("marketing123"), "Marketing", ""),
        ("engineer1", generate_password_hash("engineer123"), "Engineer", ""),
        ("purchasing1", generate_password_hash("purchasing123"), "Purchasing", ""),
    ]
    cur.executemany("INSERT INTO users (username, password, divisi, email) VALUES (?,?,?,?)", users)
    customer_names = ["PT A", "PT B", "PT C", "PT D"]
    for name in customer_names:
        cur.execute("INSERT INTO customers (name) VALUES (?)", (name,))
    db.commit()
    cur.execute("SELECT id FROM customers")
    customer_ids = [r[0] for r in cur.fetchall()]

    qty_per_month = {
        "January": 1, "February": 3, "March": 50, "April": 6, "May": 5,
        "June": 7, "July": 6, "August": 5, "September": 43, "October": 3,
        "November": 4, "December": 5,
    }
    statuses_weighted = ["Open", "Pending", "Pending", "Close"]

    for month, qty in qty_per_month.items():
        for i in range(qty):
            customer_id = random.choice(customer_ids)
            model_name = f"Model {random.choice('ABCDEFGH')}{random.randint(1,9)}"
            category = random.choice(CATEGORIES)
            n_parts = random.randint(1, 3)
            for p in range(1, n_parts + 1):
                def rand_progress():
                    status = random.choice(statuses_weighted)
                    total = random.randint(1, 5)
                    done = total if status == "Close" else random.randint(0, total - 1)
                    if status != "Close" and done == total:
                        status = "Close"
                    return status, done, total

                r_status, r_done, r_total = rand_progress()
                rv_done = 1 if random.choice(statuses_weighted) == "Close" else 0
                rv_total = 1
                rv_status = "Close" if rv_done else "Open"
                pl_done = 1 if random.choice(statuses_weighted) == "Close" else 0
                pl_total = 1
                pl_status = "Close" if pl_done else "Open"

                cur.execute(
                    """INSERT INTO parts (
                        customer_id, model_name, category, year, month, part_no, due_date,
                        redraw_status, redraw_done, redraw_total,
                        finish_good, komponen, drawing_tooling,
                        review_status, review_done, review_total,
                        partlist_status, partlist_done, partlist_total,
                        quick_note
                    ) VALUES (?,?,?,?,?,?,?, ?,?,?, ?,?,?, ?,?,?, ?,?,?, ?)""",
                    (
                        customer_id, model_name, category, 2026, month, str(p),
                        f"2026-{MONTHS.index(month)+1:02d}-{(i % 25)+1:02d}",
                        r_status, r_done, r_total,
                        "Cek", "Cek", "Cek",
                        rv_status, rv_done, rv_total,
                        pl_status, pl_done, pl_total,
                        "",
                    ),
                )
    db.commit()

def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "username" not in session:
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped
def current_divisi():
    return session.get("divisi")


ADMIN_ENDPOINTS = {"admin_users", "admin_user_create", "admin_user_edit",
                   "admin_user_delete", "logout", "login", "static"}


@app.before_request
def enforce_session_and_roles():
    """1) Sesi harus cocok dengan data user terbaru (user dihapus / role diubah Admin
    langsung berlaku). 2) Akun Admin hanya boleh membuka halaman kelola user."""
    endpoint = request.endpoint
    if endpoint in (None, "static", "login"):
        return None
    if "username" in session:
        user = None
        if session.get("user_id"):
            user = get_db().execute(
                "SELECT id, username, divisi FROM users WHERE id=?", (session["user_id"],)
            ).fetchone()
        if not user:
            session.clear()
            flash("Sesi berakhir. Silakan login kembali.", "error")
            return redirect(url_for("login"))
        session["username"] = user["username"]
        session["divisi"] = user["divisi"]
        if user["divisi"] == ADMIN_ROLE and endpoint not in ADMIN_ENDPOINTS:
            return redirect(url_for("admin_users"))
    return None


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "username" not in session:
            return redirect(url_for("login", next=request.path))
        if current_divisi() != ADMIN_ROLE:
            flash("Halaman ini hanya untuk Admin.", "error")
            return redirect(url_for("dashboard"))
        return view(*args, **kwargs)
    return wrapped


def can_download_approval(approval_status):
    """Aturan download dokumen progress (Redraw, Drawing Review, Partlist):
    Engineer & Marketing -> semua file (sudah/belum approval);
    Purchasing (dan Management) -> hanya file yang sudah di-approve Engineering."""
    divisi = current_divisi()
    if divisi in ("Engineer", "Marketing"):
        return True
    if divisi in ("Purchasing", "Management"):
        return approval_status == "Sudah Approval"
    return False

def can_edit(field):
    divisi = current_divisi()
    if field in ("review", "redraw", "partlist"):
        return divisi == "Engineer"
    return False
def can_upload():
    return current_divisi() == "Engineer"
app.jinja_env.globals.update(can_edit=can_edit, fmt_status=fmt_status, can_download_approval=can_download_approval)

def other_divisions(actor_division):
    return [d for d in ("Marketing", "Engineer", "Purchasing") if d != actor_division]
def progress_recipients(approved):
    """Aturan penerima notifikasi dokumen progress (Redraw, Drawing Review, Partlist):
    Marketing selalu dapat notif (baik sudah maupun belum approval);
    Purchasing hanya dapat notif jika dokumen sudah approval."""
    return ["Marketing", "Purchasing"] if approved else ["Marketing"]


def recipient_label(approved):
    return "Marketing & Purchasing" if approved else "Marketing"


def notify_new_rfq(part, filename, marketing_note='', recipients=None):
    actor = current_divisi()
    recipients = recipients or ["Engineer"]
    return send_email_notification(
        f"[Monitoring RFQ] Dokumen RFQ (Request For Quotation) baru - Model {part['model_name']} dengan Partnumber {part['part_no']}",
        f"""Dokumen RFQ baru telah dikirim.

Customer : {get_customer_name(part['customer_id'])}
Model    : {part['model_name']}
Partnumber : {part['part_no']}
Kategori : {part['category']}
Due Date : {part['due_date'] or '-'}
File     : {filename}
PIC: {session.get('username', '-')} ({actor})
Catatan:
{marketing_note or '-'}

Informasi selengkapnya silakan cek pada menu progress RFQ pada Monitoring RFQ.
""",
        recipients,
    )

def notify_redraw_requirement(part, progress_text, jenis="Redraw"):
    if current_divisi() != "Engineer":
        return False
    return send_email_notification(
        f"[Monitoring RFQ] {jenis} diperbarui - Model {part['model_name']} dengan Partnumber {part['part_no']}",
        f"""Engineering telah memperbarui kebutuhan {jenis}.

Customer : {get_customer_name(part['customer_id'])}
Model    : {part['model_name']}
Partnumber : {part['part_no']}
Kategori : {part['category']}

Drawing Require:
{progress_text}

PIC : {session.get('username', '-')} (Engineer)

informasi selengkapnya silakan cek menu Progress Redraw untuk melihat detail.
""",
        progress_recipients(False),
    )

def notify_progress_approval(part, progress_type, filename, approved):
    actor = current_divisi()
    recipients = progress_recipients(approved)
    status = "Sudah Approval" if approved else "Belum Approval"
    return send_email_notification(
        f"[Monitoring RFQ] {progress_type} - {status} - Model {part['model_name']} dengan Partnumber {part['part_no']}",
        f"""Status approval progress telah diperbarui.

Customer : {get_customer_name(part['customer_id'])}
Model    : {part['model_name']}
Partnumber : {part['part_no']}
Progress : {progress_type}
File     : {filename}
Status   : {status}
PIC : {session.get('username', '-')} ({actor})

Informasi selengkapnya silakan cek menu Progress RFQ untuk melihat status terbaru.
""",
        recipients,
    )

def notify_file_submission(part, progress_type, filename, approved=False):
    actor = current_divisi()
    status = "Sudah Approval" if approved else "Belum Approval"
    return send_email_notification(
        f"[Monitoring RFQ] {progress_type} - File baru disubmit - Model {part['model_name']} dengan Partnumber {part['part_no']}",
        f"""File {progress_type} baru telah disubmit.

Customer : {get_customer_name(part['customer_id'])}
Model    : {part['model_name']}
Partnumber : {part['part_no']}
Progress : {progress_type}
File     : {filename}
Status   : {status}
PIC : {session.get('username', '-')} ({actor})

Informasi selengkapnya silakan cek menu Progress untuk melihat detail.
""",
        progress_recipients(approved),
    )

def parse_note_targets(actor_division, always_include=None):
    """Ambil tujuan note dari form (checkbox `note_targets`). Hanya grup lain
    yang valid; urutan mengikuti DIVISIONS."""
    chosen = set(request.form.getlist("note_targets"))
    if always_include:
        chosen.add(always_include)
    return [d for d in DIVISIONS if d in chosen and d != actor_division]


def notify_note(part, note_text):
    actor = current_divisi()
    recipients = other_divisions(actor)
    send_email_notification(
        f"[Monitoring RFQ] Note baru - Model {part['model_name']} dengan Partnumber {part['part_no']}",
        f"""Ada Note baru pada Monitoring RFQ.

Customer : {get_customer_name(part['customer_id'])}
Model    : {part['model_name']}
Partnumber : {part['part_no']}
Divisi : {actor}
Penulis : {session.get('username', '-')}

Note:
{note_text}
""",
        recipients,
    )

def get_customer_name(customer_id):
    db = get_db()
    row = db.execute("SELECT name FROM customers WHERE id=?", (customer_id,)).fetchone()
    return row["name"] if row else "-"


def verify_password(stored, given):
    """Mendukung hash baru dan password lama (plain text) dari data awal."""
    if not stored:
        return False
    if stored.startswith(("scrypt:", "pbkdf2:")):
        return check_password_hash(stored, given)
    return stored == given


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        db = get_db()
        user = db.execute(
            "SELECT * FROM users WHERE username=?",
            (username,),
        ).fetchone()
        if not user and "@" in username:  
            user = db.execute(
                "SELECT * FROM users WHERE LOWER(email)=LOWER(?)",
                (username,),
            ).fetchone()
        if user and verify_password(user["password"], password):
            if not user["password"].startswith(("scrypt:", "pbkdf2:")):
                db.execute("UPDATE users SET password=? WHERE id=?",
                           (generate_password_hash(password), user["id"]))
                db.commit()
            session.clear()
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["divisi"] = user["divisi"]
            if user["divisi"] == ADMIN_ROLE:
                return redirect(url_for("admin_users"))
            nxt = request.args.get("next") or ""
            if not nxt.startswith("/") or nxt.startswith("//"):
                nxt = url_for("dashboard")
            return redirect(nxt)
        flash("Username atau password salah.", "error")
    return render_template("login.html", divisions=ROLES, group_labels=GROUP_LABELS)


def validate_user_form(db, username, email, divisi, password, user_id=None, password_required=True):
    """Validasi form tambah/ubah user. Mengembalikan pesan error atau None."""
    if not username:
        return "Username wajib diisi."
    if len(username) > 100 or any(ch.isspace() for ch in username):
        return "Username maksimal 100 karakter dan tidak boleh mengandung spasi."
    if divisi not in ROLES:
        return "Pilih role / grup user yang valid."
    if divisi != ADMIN_ROLE and not email:
        return "Email wajib diisi untuk user grup (dipakai untuk login)."
    if email and not EMAIL_RE.match(email):
        return "Format email tidak valid."
    if password_required or password:
        if len(password) < 6:
            return "Password minimal 6 karakter."
    dup_id = user_id if user_id is not None else 0
    if db.execute("SELECT 1 FROM users WHERE username=? AND id<>?", (username, dup_id)).fetchone():
        return "Username sudah dipakai."
    if email and db.execute("SELECT 1 FROM users WHERE LOWER(email)=LOWER(?) AND id<>?",
                            (email, dup_id)).fetchone():
        return "Email sudah terdaftar."
    return None


def count_admins(db, exclude_id=0):
    return db.execute("SELECT COUNT(*) AS c FROM users WHERE divisi=? AND id<>?",
                      (ADMIN_ROLE, exclude_id)).fetchone()["c"]


@app.route("/admin/users")
@admin_required
def admin_users():
    db = get_db()
    users = db.execute("SELECT id, username, divisi, email FROM users").fetchall()
    order = {d: i for i, d in enumerate(ROLES)}
    users = sorted(users, key=lambda u: (order.get(u["divisi"], 99), u["username"].lower()))
    counts = {r: 0 for r in ROLES}
    for u in users:
        counts[u["divisi"]] = counts.get(u["divisi"], 0) + 1
    form = {"username": request.args.get("username", ""), "email": request.args.get("email", ""),
            "divisi": request.args.get("divisi", "")}
    return render_template("admin_users.html", users=users, roles=ROLES, counts=counts,
                           group_labels=GROUP_LABELS, form=form, me=session.get("user_id"))


@app.route("/admin/users/create", methods=["POST"])
@admin_required
def admin_user_create():
    db = get_db()
    username = request.form.get("username", "").strip()
    email = request.form.get("email", "").strip()
    divisi = request.form.get("divisi", "")
    password = request.form.get("password", "")
    error = validate_user_form(db, username, email, divisi, password)
    if error:
        flash(error, "error")
        return redirect(url_for("admin_users", username=username, email=email, divisi=divisi))
    db.execute("INSERT INTO users (username, password, divisi, email) VALUES (?,?,?,?)",
               (username, generate_password_hash(password), divisi, email))
    db.commit()
    flash(f"User '{username}' berhasil dibuat di grup {GROUP_LABELS.get(divisi, divisi)}.", "success")
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<int:user_id>", methods=["GET", "POST"])
@admin_required
def admin_user_edit(user_id):
    db = get_db()
    user = db.execute("SELECT id, username, divisi, email FROM users WHERE id=?", (user_id,)).fetchone()
    if not user:
        flash("User tidak ditemukan.", "error")
        return redirect(url_for("admin_users"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip()
        divisi = request.form.get("divisi", "")
        password = request.form.get("password", "")
        error = validate_user_form(db, username, email, divisi, password,
                                   user_id=user_id, password_required=False)
        if not error and user["divisi"] == ADMIN_ROLE and divisi != ADMIN_ROLE \
                and count_admins(db, exclude_id=user_id) == 0:
            error = "Tidak bisa mengubah role: ini satu-satunya akun Admin."
        if error:
            flash(error, "error")
            user = dict(user, username=username, email=email, divisi=divisi)
        else:
            db.execute("UPDATE users SET username=?, email=?, divisi=? WHERE id=?",
                       (username, email, divisi, user_id))
            if password:
                db.execute("UPDATE users SET password=? WHERE id=?",
                           (generate_password_hash(password), user_id))
            db.commit()
            flash(f"User '{username}' berhasil diperbarui."
                  + (" Password diganti." if password else ""), "success")
            return redirect(url_for("admin_users"))
    return render_template("admin_user_edit.html", user=user, roles=ROLES, group_labels=GROUP_LABELS)


@app.route("/admin/users/<int:user_id>/delete", methods=["POST"])
@admin_required
def admin_user_delete(user_id):
    db = get_db()
    user = db.execute("SELECT id, username, divisi FROM users WHERE id=?", (user_id,)).fetchone()
    if not user:
        flash("User tidak ditemukan.", "error")
    elif user["id"] == session.get("user_id"):
        flash("Anda tidak bisa menghapus akun Anda sendiri.", "error")
    elif user["divisi"] == ADMIN_ROLE and count_admins(db, exclude_id=user_id) == 0:
        flash("Tidak bisa menghapus satu-satunya akun Admin.", "error")
    else:
        db.execute("DELETE FROM users WHERE id=?", (user_id,))
        db.commit()
        flash(f"User '{user['username']}' dihapus. Email-nya tidak menerima notifikasi grup lagi.", "success")
    return redirect(url_for("admin_users"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))



def overdue_months(db, year):
    """Bulan (nama) yang punya pekerjaan belum Close dengan due date hari ini
    atau sudah lewat. Pending yang due date-nya masih ke depan tidak dihitung."""
    today = datetime.now().date().isoformat()
    rows = db.execute(
        """SELECT DISTINCT p.month
           FROM parts p
           LEFT JOIN model_partlists mp
             ON mp.customer_id=p.customer_id
            AND mp.model_name=p.model_name
            AND mp.category=p.category
            AND mp.year=p.year
           WHERE p.year=?
             AND COALESCE(p.due_date, '') <> ''
             AND date(p.due_date) <= date(?)
             AND (p.redraw_status <> 'Close'
                  OR p.review_status <> 'Close'
                  OR COALESCE(mp.partlist_status,'Open') <> 'Close')""",
        (year, today),
    ).fetchall()
    return {r["month"] for r in rows}


def category_overdue_map(db, month, year=None):
    today = datetime.now().date().isoformat()
    if year is None:
        year = datetime.now().year
    rows = db.execute(
        """SELECT p.category,
                  MAX(CASE WHEN COALESCE(p.due_date, '') <> ''
                                AND date(p.due_date) <= date(?)
                                AND (p.redraw_status != 'Close'
                                     OR p.review_status != 'Close'
                                     OR COALESCE(mp.partlist_status,'Open') != 'Close')
                           THEN 1 ELSE 0 END) AS overdue
           FROM parts p
           LEFT JOIN model_partlists mp
             ON mp.customer_id=p.customer_id
            AND mp.model_name=p.model_name
            AND mp.category=p.category
            AND mp.year=p.year
           WHERE p.month=? AND p.year=?
           GROUP BY p.category""",
        (today, month, year),
    ).fetchall()
    return {r["category"]: bool(r["overdue"]) for r in rows}


@app.route("/")
@login_required
def dashboard():
    db = get_db()
    current_year = datetime.now().year
    year_rows = db.execute("SELECT DISTINCT year FROM parts ORDER BY year DESC").fetchall()
    year_options = sorted(
        {current_year, current_year + 1, current_year + 2}
        | {int(r["year"]) for r in year_rows if r["year"] is not None},
        reverse=True,
    )
    selected_year = request.args.get("year", str(current_year), type=str)
    try:
        selected_year = int(selected_year)
    except (TypeError, ValueError):
        selected_year = current_year
    if selected_year not in year_options:
        year_options.append(selected_year)
        year_options.sort(reverse=True)

    total_rfq = db.execute(
        """SELECT COUNT(*) AS c
           FROM (
             SELECT customer_id, model_name
             FROM parts
             WHERE year=?
             GROUP BY customer_id, model_name
           ) x""",
        (selected_year,),
    ).fetchone()["c"]

    status_rows = db.execute(
        """SELECT
             p.customer_id,
             p.model_name,
             p.year,
             SUM(CASE
                   WHEN p.redraw_status='Close'
                    AND p.review_status='Close'
                    AND COALESCE(mp.partlist_status,'Open')='Close'
                   THEN 1 ELSE 0
                 END) AS completed_parts,
             COUNT(*) AS total_parts
           FROM parts p
           LEFT JOIN model_partlists mp
             ON mp.customer_id=p.customer_id
            AND mp.model_name=p.model_name
            AND mp.category=p.category
            AND mp.year=p.year
           WHERE p.year=?
           GROUP BY p.customer_id, p.model_name, p.year""",
        (selected_year,),
    ).fetchall()

    total_rfq_selesai = sum(
        1 for r in status_rows
        if int(r["total_parts"] or 0) > 0
        and int(r["completed_parts"] or 0) >= int(r["total_parts"] or 0)
    )
    total_rfq_pending = max(0, int(total_rfq) - total_rfq_selesai)

    qty_rows = db.execute(
        """SELECT month, COUNT(*) AS qty
           FROM (
             SELECT month, customer_id, model_name
             FROM parts
             WHERE year=?
             GROUP BY month, customer_id, model_name
           ) x
           GROUP BY month""",
        (selected_year,),
    ).fetchall()
    qty_by_month = {r["month"]: int(r["qty"]) for r in qty_rows}

    pending_rows = db.execute(
        """SELECT DISTINCT p.month
           FROM parts p
           LEFT JOIN model_partlists mp
             ON mp.customer_id=p.customer_id
            AND mp.model_name=p.model_name
            AND mp.category=p.category
            AND mp.year=p.year
           WHERE p.year=?
             AND (p.redraw_status <> 'Close'
                  OR p.review_status <> 'Close'
                  OR COALESCE(mp.partlist_status,'Open') <> 'Close')""",
        (selected_year,),
    ).fetchall()
    months_with_pending = {r["month"] for r in pending_rows}

    months_overdue = overdue_months(db, selected_year)
    month_table = []
    for m in MONTHS:
        qty = qty_by_month.get(m, 0)
        if qty == 0:
            status = "empty"
        elif m in months_with_pending:
            status = "overdue" if m in months_overdue else "pending"
        else:
            status = "done"
        month_table.append((m, qty, status))

    selected_month = request.args.get("month", "May")
    if selected_month not in MONTHS:
        selected_month = MONTHS[0]

    def category_progress_summary(month):
        rows = db.execute(
            """SELECT
                 m.category,
                 COUNT(*) AS total_models,
                 SUM(CASE WHEN m.parts_complete=1 AND m.partlist_status='Close'
                          THEN 1 ELSE 0 END) AS completed_models
               FROM (
                 SELECT
                   p.customer_id, p.model_name, p.category,
                   CASE WHEN SUM(
                          CASE WHEN p.redraw_status='Close'
                                AND p.review_status='Close'
                               THEN 1 ELSE 0 END
                        ) = COUNT(*)
                        THEN 1 ELSE 0 END AS parts_complete,
                   COALESCE(mp.partlist_status,'Open') AS partlist_status
                 FROM parts p
                 LEFT JOIN model_partlists mp
                   ON mp.customer_id=p.customer_id
                  AND mp.model_name=p.model_name
                  AND mp.category=p.category
                  AND mp.year=p.year
                 WHERE p.year=? AND p.month=?
                 GROUP BY p.customer_id,p.model_name,p.category,mp.partlist_status
               ) m
               GROUP BY m.category""",
            (selected_year, month),
        ).fetchall()
        row_map = {r["category"]: r for r in rows}
        overdue_map = category_overdue_map(db, month, selected_year)
        summary, close_values, open_values = [], [], []
        for cat in CATEGORIES:
            r = row_map.get(cat)
            total = int(r["total_models"] or 0) if r else 0
            done = int(r["completed_models"] or 0) if r else 0
            summary.append({
                "name": cat,
                "count": total,
                "status": "Close" if total and done >= total else (f"{done}/{total}" if total else "-"),
                "overdue": overdue_map.get(cat, False),
            })
            close_values.append(done)
            open_values.append(max(0, total-done))
        return summary, close_values, open_values

    category_summary, close_chart_values, open_chart_values = category_progress_summary(selected_month)

    redraw_pending = db.execute(
        "SELECT COUNT(*) AS c FROM parts WHERE year=? AND redraw_status <> 'Close'",
        (selected_year,),
    ).fetchone()["c"]
    review_pending = db.execute(
        "SELECT COUNT(*) AS c FROM parts WHERE year=? AND review_status <> 'Close'",
        (selected_year,),
    ).fetchone()["c"]
    partlist_pending = db.execute(
        """SELECT COUNT(*) AS c
           FROM (
             SELECT p.customer_id,p.model_name,p.category
             FROM parts p
             LEFT JOIN model_partlists mp
               ON mp.customer_id=p.customer_id
              AND mp.model_name=p.model_name
              AND mp.category=p.category
              AND mp.year=p.year
             WHERE p.year=? AND COALESCE(mp.partlist_status,'Open') <> 'Close'
             GROUP BY p.customer_id,p.model_name,p.category
           ) x""",
        (selected_year,),
    ).fetchone()["c"]

    pending_months = db.execute(
        """SELECT DISTINCT p.month
           FROM parts p
           LEFT JOIN model_partlists mp
             ON mp.customer_id=p.customer_id
            AND mp.model_name=p.model_name
            AND mp.category=p.category
            AND mp.year=p.year
           WHERE p.year=?
             AND (p.redraw_status <> 'Close'
                  OR p.review_status <> 'Close'
                  OR COALESCE(mp.partlist_status,'Open') <> 'Close')""",
        (selected_year,),
    ).fetchall()
    pending_months_sorted = [m for m in MONTHS if m in {r["month"] for r in pending_months}]

    return render_template(
        "rfq.html",
        month_table=month_table,
        total_rfq=total_rfq,
        total_rfq_selesai=total_rfq_selesai,
        total_rfq_pending=total_rfq_pending,
        selected_year=selected_year,
        year_options=year_options,
        selected_month=selected_month,
        category_summary=category_summary,
        close_chart_values=close_chart_values,
        open_chart_values=open_chart_values,
        redraw_pending=redraw_pending,
        review_pending=review_pending,
        partlist_pending=partlist_pending,
        pending_months=pending_months_sorted,
    )


@app.route("/dashboard/rfqs/<status>")
@login_required
def dashboard_rfqs(status):
    if status not in ("close", "pending"):
        return redirect(url_for("dashboard"))

    db = get_db()
    year = request.args.get("year", datetime.now().year, type=int)
    rows = db.execute(
        """SELECT
             p.customer_id, c.name AS customer, p.model_name, p.year,
             COUNT(*) AS total_parts,
             SUM(CASE
                   WHEN p.redraw_status='Close'
                    AND p.review_status='Close'
                    AND COALESCE(mp.partlist_status,'Open')='Close'
                   THEN 1 ELSE 0 END) AS completed_parts,
             GROUP_CONCAT(DISTINCT p.category ORDER BY p.category SEPARATOR ', ') AS categories
           FROM parts p
           JOIN customers c ON c.id=p.customer_id
           LEFT JOIN model_partlists mp
             ON mp.customer_id=p.customer_id
            AND mp.model_name=p.model_name
            AND mp.category=p.category
            AND mp.year=p.year
           WHERE p.year=?
           GROUP BY p.customer_id,c.name,p.model_name,p.year
           ORDER BY c.name,p.model_name""",
        (year,),
    ).fetchall()

    rfqs = []
    for r in rows:
        is_close = int(r["total_parts"] or 0) > 0 and int(r["completed_parts"] or 0) >= int(r["total_parts"] or 0)
        if (status == "close" and is_close) or (status == "pending" and not is_close):
            rfqs.append(r)

    return render_template(
        "dashboard_rfqs.html",
        rfqs=rfqs,
        status=status,
        year=year,
    )


@app.route("/dashboard/rfqs/<int:customer_id>/<path:model_name>/<int:year>")
@login_required
def dashboard_rfq_model_detail(customer_id, model_name, year):
    db = get_db()
    customer = db.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone()
    if not customer:
        flash("Customer tidak ditemukan.", "error")
        return redirect(url_for("dashboard"))

    status = request.args.get("status", "close")

    raw_parts = db.execute(
        """SELECT p.*, mp.id AS model_partlist_id,
                 COALESCE(mp.partlist_status, 'Open') AS model_partlist_status,
                 COALESCE(mp.partlist_done, 0) AS model_partlist_done,
                 COALESCE(mp.partlist_total, 0) AS model_partlist_total,
                 mpf.original_filename AS partlist_file_name,
                 mpf.stored_filename AS partlist_file_stored,
                 mpf.approval_status AS partlist_file_status
           FROM parts p
           LEFT JOIN model_partlists mp
             ON mp.customer_id=p.customer_id
            AND mp.model_name=p.model_name
            AND mp.category=p.category
            AND mp.year=p.year
           LEFT JOIN model_partlist_files mpf
             ON mpf.id = (SELECT MAX(x.id) FROM model_partlist_files x WHERE x.model_partlist_id=mp.id)
           WHERE p.customer_id=? AND p.model_name=? AND p.year=?
           ORDER BY p.category, p.part_no""",
        (customer_id, model_name, year),
    ).fetchall()

    if not raw_parts:
        flash("Data RFQ untuk model ini tidak ditemukan.", "error")
        return redirect(url_for("dashboard_rfqs", status=status, year=year))

    model_counts = {}
    for r in raw_parts:
        key = (r["model_name"], r["category"])
        model_counts[key] = model_counts.get(key, 0) + 1
    seen = set()
    parts = []
    for r in raw_parts:
        item = dict(r)
        key = (r["model_name"], r["category"])
        item["show_partlist"] = key not in seen
        item["model_span"] = model_counts[key]
        seen.add(key)
        parts.append(item)

    return render_template(
        "dashboard_rfq_model_detail.html",
        customer=customer,
        model_name=model_name,
        year=year,
        status=status,
        parts=parts,
    )


@app.route("/months/<month>")
@login_required
def months_fragment(month):
    db = get_db()
    year = request.args.get("year", datetime.now().year, type=int)
    rows = db.execute(
        """SELECT m.category,
                  COUNT(*) AS total_models,
                  SUM(CASE WHEN m.parts_complete=1 AND m.partlist_status='Close'
                           THEN 1 ELSE 0 END) AS completed_models
           FROM (
               SELECT p.customer_id, p.model_name, p.category,
                      CASE WHEN SUM(CASE WHEN p.redraw_status='Close'
                                              AND p.review_status='Close'
                                         THEN 1 ELSE 0 END)=COUNT(*)
                           THEN 1 ELSE 0 END AS parts_complete,
                      COALESCE(mp.partlist_status, 'Open') AS partlist_status
               FROM parts p
               LEFT JOIN model_partlists mp
                 ON mp.customer_id=p.customer_id
                AND mp.model_name=p.model_name
                AND mp.category=p.category
               WHERE p.month=? AND p.year=?
               GROUP BY p.customer_id, p.model_name, p.category, mp.partlist_status
           ) m
           GROUP BY m.category""",
        (month, year),
    ).fetchall()
    row_map = {r["category"]: r for r in rows}
    overdue_map = category_overdue_map(db, month, year)
    category_summary = []
    for cat in CATEGORIES:
        r = row_map.get(cat)
        count = int(r["total_models"] or 0) if r else 0
        done = int(r["completed_models"] or 0) if r else 0
        status_label = "Close" if count and done >= count else (f"{done}/{count}" if count else "-")
        category_summary.append({
            "name": cat,
            "count": count,
            "status": status_label,
            "overdue": overdue_map.get(cat, False),
        })
    return render_template("months.html", category_summary=category_summary, month=month, selected_year=year, selected_month=month)


@app.route("/months-chart/<month>")
@login_required
def months_chart(month):
    if month not in MONTHS:
        month = MONTHS[0]
    db = get_db()
    year = request.args.get("year", datetime.now().year, type=int)
    rows = db.execute(
        """SELECT m.category,
                  COUNT(*) AS total_models,
                  SUM(CASE WHEN m.parts_complete=1 AND m.partlist_status='Close'
                           THEN 1 ELSE 0 END) AS completed_models
           FROM (
               SELECT p.customer_id, p.model_name, p.category,
                      CASE WHEN SUM(CASE WHEN p.redraw_status='Close'
                                              AND p.review_status='Close'
                                         THEN 1 ELSE 0 END)=COUNT(*)
                           THEN 1 ELSE 0 END AS parts_complete,
                      COALESCE(mp.partlist_status, 'Open') AS partlist_status
               FROM parts p
               LEFT JOIN model_partlists mp
                 ON mp.customer_id=p.customer_id
                AND mp.model_name=p.model_name
                AND mp.category=p.category
               WHERE p.month=? AND p.year=?
               GROUP BY p.customer_id, p.model_name, p.category, mp.partlist_status
           ) m
           GROUP BY m.category""",
        (month, year),
    ).fetchall()
    row_map = {r["category"]: r for r in rows}
    close_values, open_values = [], []
    for cat in CATEGORIES:
        r = row_map.get(cat)
        total = int(r["total_models"] or 0) if r else 0
        done = int(r["completed_models"] or 0) if r else 0
        close_values.append(done)
        open_values.append(max(0, total-done))
    return jsonify({
        "month": month,
        "labels": CATEGORIES,
        "close": close_values,
        "open": open_values,
    })


@app.route("/progress")
@login_required
def progress():
    db = get_db()
    category = request.args.get("category", "Chassis")
    selected_month = request.args.get("month", "")
    selected_year = request.args.get("year", "", type=int)
    if category not in CATEGORIES:
        category = "Chassis"
    if selected_month and selected_month not in MONTHS:
        selected_month = ""

    where = "WHERE p.category=?"
    params = [category]
    if selected_year:
        where += " AND p.year=?"
        params.append(selected_year)
    if selected_month:
        where += " AND p.month=?"
        params.append(selected_month)

    rows = db.execute(
        f"""SELECT p.customer_id, c.name customer, COUNT(p.id) total_parts,
                  SUM(CASE WHEN p.redraw_status='Close' AND p.review_status='Close'
                           AND COALESCE(mp.partlist_status, 'Open')='Close'
                           THEN 1 ELSE 0 END) completed_parts
           FROM parts p
           JOIN customers c ON c.id=p.customer_id
           LEFT JOIN model_partlists mp
             ON mp.customer_id=p.customer_id AND mp.model_name=p.model_name AND mp.category=p.category AND mp.year=p.year
           {where}
           GROUP BY p.customer_id, c.name
           HAVING SUM(CASE WHEN p.redraw_status='Close' AND p.review_status='Close'
                           AND COALESCE(mp.partlist_status, 'Open')='Close'
                           THEN 1 ELSE 0 END) < COUNT(p.id)
           ORDER BY c.name""",
        params,
    ).fetchall()
    models = [{
        "customer_id": r["customer_id"], "customer": r["customer"],
        "partnumber": r["total_parts"], "progres": overall_progress(r)
    } for r in rows]
    return render_template("progress.html", category=category, categories=CATEGORIES,
                           models=models, selected_month=selected_month, selected_year=selected_year)


def _part_sort_key(part_no):
    s = str(part_no or "")
    return (0, int(s), "") if s.isdigit() else (1, 0, s)


def render_progress_documents(db, category, customer, selected_month, selected_year, where, params, selected_part_id=None):
    """Tampilan Marketing / Purchasing / Management: hanya tabel dokumen progress
    (Redraw, Drawing Review, Partlist) tanpa form upload."""
    part_rows = db.execute(
        f"SELECT p.id, p.model_name, p.part_no, p.due_date, p.year, p.finish_good, p.komponen, p.drawing_tooling, p.drawing_pipa, p.review_total, p.customer_id, p.category FROM parts p {where}", params
    ).fetchall()
    part_map = {r["id"]: r for r in part_rows}
    model_keys = {(r["model_name"], r["year"]) for r in part_rows}
    docs = []

    note_counts = {}
    first_part_of_model = {}
    for r in part_rows:
        first_part_of_model.setdefault((r["model_name"], r["year"]), r["id"])
    if part_map:
        marks0 = ",".join(["?"] * len(part_map))
        for r in db.execute(f"SELECT part_id, COUNT(*) AS c FROM notes WHERE part_id IN ({marks0}) GROUP BY part_id",
                            list(part_map)).fetchall():
            note_counts[r["part_id"]] = r["c"]

    def add(doc_src, model, part_no, due_date, jenis, url_endpoint, feedback_part_id):
        approved = doc_src["approval_status"] == "Sudah Approval"
        docs.append({
            "model": model, "part_no": part_no, "due_date": due_date or "-",
            "group": DOC_GROUPS.get(jenis, jenis), "jenis": jenis,
            "filename": doc_src["original_filename"],
            "approved": approved,
            "uploaded_by": doc_src["uploaded_by"], "created_at": doc_src["created_at"],
            "can_download": can_download_approval(doc_src["approval_status"]),
            "url": url_for(url_endpoint, stored_filename=doc_src["stored_filename"]),
            "feedback_part_id": feedback_part_id,
            "note_count": note_counts.get(feedback_part_id, 0),
            "placeholder": False,
        })

    if part_map:
        ids = list(part_map)
        marks = ",".join(["?"] * len(ids))
        for f in db.execute(
            f"SELECT * FROM redraw_files WHERE part_id IN ({marks}) ORDER BY id", ids
        ).fetchall():
            p = part_map[f["part_id"]]
            add(f, p["model_name"], p["part_no"], p["due_date"], f["progress_type"],
                "download_redraw_file", p["id"])
        for f in db.execute(
            """SELECT f.*, mp.model_name AS mp_model, mp.year AS mp_year
               FROM model_partlist_files f
               JOIN model_partlists mp ON mp.id=f.model_partlist_id
               WHERE mp.customer_id=? AND mp.category=? ORDER BY f.id""",
            (customer["id"], category),
        ).fetchall():
            if (f["mp_model"], f["mp_year"]) in model_keys:
                add(f, f["mp_model"], "Semua P/N", "", "Partlist", "download_model_partlist_file",
                    first_part_of_model[(f["mp_model"], f["mp_year"])])

    redraw_cols = {"Finish Good": "finish_good", "Komponen": "komponen",
                   "Drawing Tooling": "drawing_tooling", "Drawing Pipa": "drawing_pipa"}
    uploaded = {}
    for d in docs:
        uploaded[(d["feedback_part_id"], d["jenis"])] = uploaded.get((d["feedback_part_id"], d["jenis"]), 0) + 1
    for r in part_rows:
        for jenis, col in redraw_cols.items():
            raw_qty = str(r[col] or "")
            need = int(raw_qty) if raw_qty.isdigit() else 0
            have = uploaded.get((r["id"], jenis), 0)
            if need > have:
                docs.append({
                    "model": r["model_name"], "part_no": r["part_no"], "due_date": r["due_date"] or "-",
                    "group": "Redraw", "jenis": jenis,
                    "filename": f"Belum ada file ({have}/{need})", "approved": False,
                    "uploaded_by": "", "created_at": "", "can_download": False, "url": "",
                    "feedback_part_id": r["id"], "note_count": 0, "placeholder": True,
                })
    partlist_models = {d["model"] for d in docs if d["jenis"] == "Partlist"}
    for r in part_rows:
        need_rv = 1 if r["review_total"] is None else max(int(r["review_total"]), 0)
        have_rv = uploaded.get((r["id"], "Drawing Review"), 0)
        if need_rv > 0 and have_rv < need_rv:
            docs.append({
                "model": r["model_name"], "part_no": r["part_no"], "due_date": r["due_date"] or "-",
                "group": "Drawing Review", "jenis": "Drawing Review",
                "filename": f"Belum ada file ({have_rv}/{need_rv})", "approved": False,
                "uploaded_by": "", "created_at": "", "can_download": False, "url": "",
                "feedback_part_id": r["id"], "note_count": 0, "placeholder": True,
            })
    zero_partlist = {(z["customer_id"], z["model_name"], z["category"], z["year"]) for z in db.execute(
        "SELECT customer_id, model_name, category, year FROM model_partlists WHERE partlist_total=0").fetchall()}
    for (model_name, _year), first_id in first_part_of_model.items():
        fp = part_map.get(first_id)
        if fp is not None and (fp["customer_id"], model_name, fp["category"], _year) in zero_partlist:
            continue 
        if model_name not in partlist_models:
            docs.append({
                "model": model_name, "part_no": "Semua P/N", "due_date": "-",
                "group": "Partlist", "jenis": "Partlist",
                "filename": "Belum ada file (0/1)", "approved": False,
                "uploaded_by": "", "created_at": "", "can_download": False, "url": "",
                "feedback_part_id": first_id, "note_count": 0, "placeholder": True,
            })
    docs.sort(key=lambda d: (d["model"], _part_sort_key(d["part_no"]),
                             DOC_GROUP_ORDER.get(d["group"], 9),
                             JENIS_ORDER.get(d["jenis"], 9), d["placeholder"], d["created_at"]))
    with_docs = {d["feedback_part_id"] for d in docs if d["part_no"] != "Semua P/N"}
    empty_parts = [{"part_id": r["id"], "model": r["model_name"], "part_no": r["part_no"],
                    "due_date": r["due_date"] or "-", "note_count": note_counts.get(r["id"], 0)}
                   for r in sorted(part_rows, key=lambda r: (r["model_name"], _part_sort_key(r["part_no"])))
                   if r["id"] not in with_docs]
    ordered_parts = sorted(part_rows, key=lambda r: (r["model_name"], _part_sort_key(r["part_no"])))
    if selected_part_id not in part_map:
        selected_part_id = ordered_parts[0]["id"] if ordered_parts else None
    sel_part = db.execute("SELECT * FROM parts WHERE id=?", (selected_part_id,)).fetchone() if selected_part_id else None
    notes_by_divisi = {d: [] for d in DIVISIONS}
    if sel_part:
        for n in db.execute("SELECT * FROM notes WHERE part_id=? ORDER BY id DESC", (selected_part_id,)).fetchall():
            notes_by_divisi.setdefault(n["divisi"], []).append(n)
    return render_template("progress_documents.html", category=category, categories=CATEGORIES,
                           customer=customer, docs=docs, empty_parts=empty_parts,
                           part=sel_part, selected_part_id=selected_part_id,
                           notes_by_divisi=notes_by_divisi, divisions=DIVISIONS, selected_month=selected_month,
                           selected_year=selected_year)


def render_progress_viewer(db, category, customer, selected_month, selected_year, where, params):
    """Tampilan Marketing / Purchasing / Management: tabel P/N dengan kolom Redraw, Drawing Review, Partlist.
    Ketiganya membuka halaman tabel file (status + download) beserta kolom feedback per part."""
    raw_parts = db.execute(
        f"""SELECT p.*, mp.id AS model_partlist_id,
                  COALESCE(mp.partlist_status, 'Open') AS model_partlist_status,
                  COALESCE(mp.partlist_done, 0) AS model_partlist_done,
                  COALESCE(mp.partlist_total, 0) AS model_partlist_total
           FROM parts p
           LEFT JOIN model_partlists mp
             ON mp.customer_id=p.customer_id AND mp.model_name=p.model_name AND mp.category=p.category AND mp.year=p.year
           {where}
           ORDER BY p.model_name, p.part_no""",
        params,
    ).fetchall()
    parts = [dict(r) for r in raw_parts]
    return render_template("progress_viewer.html", category=category, categories=CATEGORIES,
                           customer=customer, parts=parts,
                           selected_month=selected_month, selected_year=selected_year)


@app.route("/progress/<category>/<int:customer_id>")
@login_required
def progress_model(category, customer_id):
    db = get_db()
    if category not in CATEGORIES:
        return redirect(url_for("progress"))
    customer = db.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone()
    if not customer:
        return redirect(url_for("progress", category=category))

    selected_month = request.args.get("month", "")
    selected_year = request.args.get("year", "", type=int)
    if selected_month and selected_month not in MONTHS:
        selected_month = ""

    where = "WHERE p.category=? AND p.customer_id=?"
    params = [category, customer_id]
    if selected_year:
        where += " AND p.year=?"
        params.append(selected_year)
    if selected_month:
        where += " AND p.month=?"
        params.append(selected_month)

    if current_divisi() in ("Marketing", "Purchasing", "Management"):
        return render_progress_viewer(db, category, customer, selected_month,
                                      selected_year, where, params)
    if current_divisi() != "Engineer":
        return render_progress_documents(db, category, customer, selected_month,
                                         selected_year, where, params,
                                         selected_part_id=request.args.get("part", type=int))

    raw_parts = db.execute(
        f"""SELECT p.*, mp.id AS model_partlist_id,
                  COALESCE(mp.partlist_status, 'Open') AS model_partlist_status,
                  COALESCE(mp.partlist_done, 0) AS model_partlist_done,
                  COALESCE(mp.partlist_total, 0) AS model_partlist_total
           FROM parts p
           LEFT JOIN model_partlists mp
             ON mp.customer_id=p.customer_id AND mp.model_name=p.model_name AND mp.category=p.category AND mp.year=p.year
           {where}
           ORDER BY p.model_name, p.part_no""",
        params,
    ).fetchall()

    parts = []
    model_counts = {}
    for r in raw_parts:
        model_counts[r['model_name']] = model_counts.get(r['model_name'], 0) + 1
    seen = set()
    for r in raw_parts:
        item = dict(r)
        key = r['model_name']
        item['show_partlist'] = key not in seen
        item['model_span'] = model_counts[key]
        seen.add(key)
        parts.append(item)

    return render_template("progress.html", category=category, categories=CATEGORIES,
                           customer=customer, parts=parts, drill=True,
                           selected_month=selected_month, selected_year=selected_year)


@app.route("/model-partlist/<int:model_partlist_id>", methods=["GET", "POST"])
@login_required
def model_partlist_detail(model_partlist_id):
    db = get_db()
    mp = db.execute("SELECT * FROM model_partlists WHERE id=?", (model_partlist_id,)).fetchone()
    if not mp:
        flash("Partlist model tidak ditemukan.", "error")
        return redirect(url_for("progress"))
    customer = db.execute("SELECT * FROM customers WHERE id=?", (mp['customer_id'],)).fetchone()
    if current_divisi() != "Engineer":
        return redirect(url_for("progress_model", category=mp["category"], customer_id=mp["customer_id"]))

    if request.method == "POST":
        action = request.form.get("action")
        if not can_edit("partlist"):
            flash("Anda tidak memiliki akses untuk mengubah Partlist.", "error")
        elif action == "save_partlist":
            raw_need = request.form.get("partlist_total", type=int)
            need = 1 if raw_need is None else (1 if raw_need >= 1 else 0)
            db.execute("UPDATE model_partlists SET partlist_total=?, partlist_saved=1, partlist_note=? WHERE id=?",
                       (need, request.form.get("partlist_note", ""), model_partlist_id))
            sync_model_partlist(db, model_partlist_id)
            db.commit()
            flash("Kebutuhan Partlist berhasil disimpan." + (" Partlist tidak diperlukan, status otomatis Close." if need == 0 else ""), "success")
            return redirect(url_for("model_partlist_detail", model_partlist_id=model_partlist_id, month=request.args.get("month", "")))
        elif action == "upload":
            file = request.files.get("file")
            if not file or not file.filename:
                flash("Pilih file terlebih dahulu.", "error")
            elif not allowed_file(file.filename):
                flash("Tipe file tidak didukung.", "error")
            elif (size_error := validate_file_size(file)[1]) is not None:
                flash(size_error, "error")
            else:
                existing = db.execute(
                    "SELECT id FROM model_partlist_files WHERE model_partlist_id=? LIMIT 1",
                    (model_partlist_id,)
                ).fetchone()
                if existing:
                    flash("Partlist untuk model ini sudah ada. Hapus file lama terlebih dahulu jika ingin menggantinya.", "error")
                    return redirect(url_for("model_partlist_detail", model_partlist_id=model_partlist_id))
                original_name = secure_filename(file.filename)
                stored_name = f"{uuid.uuid4().hex}_{original_name}"
                os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
                file.save(os.path.join(app.config["UPLOAD_FOLDER"], stored_name))
                db.execute(
                    """INSERT INTO model_partlist_files
                       (model_partlist_id, original_filename, stored_filename, approval_status, uploaded_by, divisi, created_at)
                       VALUES (?,?,?,?,?,?,?)""",
                    (model_partlist_id, original_name, stored_name, "Belum Approval",
                     session['username'], current_divisi(), datetime.now().strftime("%d-%m-%Y %H:%M")),
                )
                email_sent = send_email_notification(
                    f"[Monitoring RFQ] Partlist - File baru disubmit - {mp['model_name']}",
                    f"""File Partlist baru telah disubmit.

Customer : {customer['name']}
Model    : {mp['model_name']}
Kategori : {mp['category']}
Progress : Partlist
File     : {original_name}
PIC : {session.get('username', '-')} ({current_divisi()})

Status   : Belum Approval

Silakan cek menu Progress untuk melihat detail.
""",
                    progress_recipients(False),
                )
                db.commit()
                if email_sent:
                    flash("File Partlist berhasil diupload. Notifikasi email terkirim ke Marketing.", "success")
                else:
                    flash("File Partlist berhasil diupload, tetapi email notifikasi GAGAL terkirim. Cek email user di menu Users dan konfigurasi SMTP.", "warning")
                return redirect(url_for("model_partlist_detail", model_partlist_id=model_partlist_id, month=request.args.get("month", "")))

        elif action in ("approve", "unapprove", "delete"):
            file_id = request.form.get("file_id", type=int)
            row = db.execute("SELECT * FROM model_partlist_files WHERE id=? AND model_partlist_id=?",
                             (file_id, model_partlist_id)).fetchone()
            if not row:
                flash("File tidak ditemukan.", "error")
            elif action == "approve":
                db.execute("UPDATE model_partlist_files SET approval_status='Sudah Approval' WHERE id=?", (file_id,))
                sync_model_partlist(db, model_partlist_id)
                db.commit()
                email_sent = send_email_notification(
                    f"[Monitoring RFQ] Partlist - Sudah Approval - {mp['model_name']}",
                    f"""Status approval progress berubah.

Customer : {customer['name']}
Model    : {mp['model_name']}
Kategori : {mp['category']}
Progress : Partlist
File     : {row['original_filename']}
Status   : Sudah Approval
Diubah oleh : {session.get('username', '-')} ({current_divisi()})

Silakan cek menu Progress untuk melihat status terbaru.
""",
                    progress_recipients(True),
                )
                flash(
                    "Status diubah ke Sudah Approval. Notifikasi email terkirim ke Marketing & Purchasing."
                    if email_sent else
                    "Status diubah ke Sudah Approval, tetapi email notifikasi GAGAL terkirim. Cek email user di menu Users dan konfigurasi SMTP.",
                    "success" if email_sent else "warning",
                )
            elif action == "unapprove":
                db.execute("UPDATE model_partlist_files SET approval_status='Belum Approval' WHERE id=?", (file_id,))
                sync_model_partlist(db, model_partlist_id)
                db.commit()
                email_sent = send_email_notification(
                    f"[Monitoring RFQ] Partlist - Approval dibatalkan - {mp['model_name']}",
                    f"""Status approval progress berubah.

Customer : {customer['name']}
Model    : {mp['model_name']}
Kategori : {mp['category']}
Progress : Partlist
File     : {row['original_filename']}
Status   : Belum Approval
Diubah oleh : {session.get('username', '-')} ({current_divisi()})

Silakan cek menu Progress untuk melihat status terbaru.
""",
                    progress_recipients(False),
                )
                flash(
                    "Status diubah ke Belum Approval. Notifikasi email terkirim ke Marketing."
                    if email_sent else
                    "Status diubah ke Belum Approval, tetapi email notifikasi GAGAL terkirim. Cek email user di menu Users dan konfigurasi SMTP.",
                    "success" if email_sent else "warning",
                )
            else:
                try:
                    os.remove(os.path.join(app.config["UPLOAD_FOLDER"], row['stored_filename']))
                except OSError:
                    pass
                db.execute("DELETE FROM model_partlist_files WHERE id=?", (file_id,))
                sync_model_partlist(db, model_partlist_id)
                db.commit()

        return redirect(url_for("model_partlist_detail", model_partlist_id=model_partlist_id, month=request.args.get("month", "")))

    mp = db.execute("SELECT * FROM model_partlists WHERE id=?", (model_partlist_id,)).fetchone()
    files = db.execute("SELECT * FROM model_partlist_files WHERE model_partlist_id=? ORDER BY id DESC",
                       (model_partlist_id,)).fetchall()
    return render_template("model_partlist_detail.html", mp=mp, customer=customer, files=files)


@app.route("/model-partlist-files/<path:stored_filename>")
@login_required
def download_model_partlist_file(stored_filename):
    db = get_db()
    row = db.execute("SELECT original_filename, approval_status FROM model_partlist_files WHERE stored_filename=?", (stored_filename,)).fetchone()
    if not row:
        abort(404)
    if not can_download_approval(row["approval_status"]):
        flash("File ini belum di-approve Engineering, belum bisa didownload.", "error")
        return redirect(request.referrer or url_for("progress"))
    return send_from_directory(app.config["UPLOAD_FOLDER"], stored_filename,
                               as_attachment=True, download_name=row['original_filename'])


@app.route("/redraw/<int:part_id>", methods=["GET", "POST"])
@login_required
def redraw_detail(part_id):
    db = get_db()
    part = db.execute("SELECT * FROM parts WHERE id=?", (part_id,)).fetchone()
    if not part:
        flash("Data tidak ditemukan.", "error")
        return redirect(url_for("progress"))
    if current_divisi() != "Engineer":
        if current_divisi() not in DIVISIONS or (
                request.method == "POST" and request.form.get("action") not in ("add_note", "remove_note")):
            return redirect(url_for("progress_model", category=part["category"], customer_id=part["customer_id"]))

    if request.method == "POST":
        action = request.form.get("action")

        if action == "save_redraw" and can_edit("redraw"):
            db.execute(
                "UPDATE parts SET finish_good=?, komponen=?, drawing_tooling=?, drawing_pipa=?, redraw_note=?, redraw_saved=1 WHERE id=?",
                (request.form.get("finish_good", "0"), request.form.get("komponen", "0"),
                 request.form.get("drawing_tooling", "0"), request.form.get("drawing_pipa", "0"),
                 request.form.get("redraw_note", ""), part_id),
            )
            sync_redraw_progress(db, part_id)
            db.commit()
            updated_part = db.execute("SELECT * FROM parts WHERE id=?", (part_id,)).fetchone()
            email_sent = notify_redraw_requirement(
                updated_part,
                f"Finish Good: {updated_part['finish_good'] or 0}\n"
                f"Komponen: {updated_part['komponen'] or 0}\n"
                f"Drawing Tooling: {updated_part['drawing_tooling'] or 0}\n"
                f"Drawing Pipa: {updated_part['drawing_pipa'] or 0}"
            )
            if email_sent:
                flash("Kebutuhan Redraw berhasil disimpan. Notifikasi email terkirim ke Marketing.", "success")
            elif email_sent is False and current_divisi() == "Engineer":
                flash("Kebutuhan Redraw berhasil disimpan, tetapi email notifikasi GAGAL terkirim. Cek email user di menu Users dan konfigurasi SMTP.", "warning")
            else:
                flash("Kebutuhan Redraw berhasil disimpan.", "success")
        elif action == "save_review" and can_edit("review"):
            raw_total = request.form.get("review_total", type=int)
            new_total = 1 if raw_total is None else max(raw_total, 0)
            db.execute("UPDATE parts SET review_total=?, review_saved=1 WHERE id=?", (new_total, part_id))
            sync_review_progress(db, part_id)
            db.commit()
            updated_part = db.execute("SELECT * FROM parts WHERE id=?", (part_id,)).fetchone()
            email_sent = notify_redraw_requirement(updated_part, f"Drawing Review: {updated_part['review_total']}", "Drawing Review")
            if email_sent:
                flash("Kebutuhan Drawing Review berhasil disimpan. Notifikasi email terkirim ke Marketing.", "success")
            elif email_sent is False and current_divisi() == "Engineer":
                flash("Kebutuhan Drawing Review berhasil disimpan, tetapi email notifikasi GAGAL terkirim. Cek email user di menu Users dan konfigurasi SMTP.", "warning")
            else:
                flash("Kebutuhan Drawing Review berhasil disimpan.", "success")
        elif action == "save_partlist" and can_edit("partlist"):
            mp_row = get_or_create_model_partlist(db, part["customer_id"], part["model_name"], part["category"], part["year"])
            raw_need = request.form.get("partlist_total", type=int)
            need = 1 if raw_need is None else (1 if raw_need >= 1 else 0)
            db.execute("UPDATE model_partlists SET partlist_total=?, partlist_saved=1, partlist_note=? WHERE id=?",
                       (need, request.form.get("partlist_note", ""), mp_row["id"]))
            sync_model_partlist(db, mp_row["id"])
            db.commit()
            email_sent = notify_redraw_requirement(part, f"Partlist: {need}", "Partlist")
            if email_sent:
                flash("Kebutuhan Partlist berhasil disimpan. Notifikasi email terkirim ke Marketing.", "success")
            elif email_sent is False and current_divisi() == "Engineer":
                flash("Kebutuhan Partlist berhasil disimpan, tetapi email notifikasi GAGAL terkirim. Cek email user di menu Users dan konfigurasi SMTP.", "warning")
            else:
                flash("Kebutuhan Partlist berhasil disimpan.", "success")
        elif action == "save_quick_note":
            db.execute("UPDATE parts SET quick_note=? WHERE id=?",
                       (request.form.get("quick_note", ""), part_id))
            db.commit()
        elif action == "upload_progress_file":
            progress_type = request.form.get("progress_type", "").strip()
            permission_field = "review" if progress_type == "Drawing Review" else ("partlist" if progress_type == "Partlist" else "redraw")
            if not can_edit(permission_field):
                flash("Anda tidak memiliki akses untuk upload file pada progress ini.", "error")
            else:
                approval_status = request.form.get("approval_status", "Belum Approval")
                if approval_status not in ("Belum Approval", "Sudah Approval"):
                    approval_status = "Belum Approval"
                file = request.files.get("file")
                if not file or file.filename == "":
                    flash("Pilih file terlebih dahulu.", "error")
                elif not allowed_file(file.filename):
                    flash("Tipe file tidak didukung. Gunakan zip, pdf, doc(x), xls(x), dwg, rar, atau gambar.", "error")
                elif (size_error := validate_file_size(file)[1]) is not None:
                    flash(size_error, "error")
                elif progress_type not in ("Finish Good", "Komponen", "Drawing Tooling", "Drawing Pipa", "Drawing Review", "Partlist"):
                    flash("Jenis progress file tidak valid.", "error")
                else:
                    original_name = secure_filename(file.filename)
                    extension = original_name.rsplit(".", 1)[1].lower() if "." in original_name else ""
                    display_name = progress_type
                    stored_name = f"{uuid.uuid4().hex}_{original_name}"
                    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
                    file.save(os.path.join(app.config["UPLOAD_FOLDER"], stored_name))
                    db.execute(
                        """INSERT INTO redraw_files
                           (part_id, original_filename, stored_filename, approval_status,
                            uploaded_by, divisi, created_at, progress_type, display_filename)
                           VALUES (?,?,?,?,?,?,?,?,?)""",
                        (
                            part_id, original_name, stored_name, approval_status,
                            session["username"], current_divisi(),
                            datetime.now().strftime("%d-%m-%Y %H:%M"), progress_type, display_name,
                        ),
                    )
                    if progress_type in ("Finish Good", "Komponen", "Drawing Tooling", "Drawing Pipa"):
                        sync_redraw_progress(db, part_id)
                    elif progress_type == "Drawing Review":
                        sync_review_progress(db, part_id)
                    db.commit()
                    email_sent = None
                    if current_divisi() == "Engineer" and progress_type in ("Finish Good", "Komponen", "Drawing Tooling", "Drawing Pipa", "Drawing Review", "Partlist"):
                        email_sent = notify_file_submission(part, progress_type, original_name, approval_status == "Sudah Approval")
                    target_label = recipient_label(approval_status == "Sudah Approval")
                    if email_sent is False:
                        flash(f"File '{original_name}' berhasil diupload ke {progress_type} ({approval_status}), tetapi email notifikasi GAGAL terkirim ke {target_label}. Cek email user di menu Users dan konfigurasi SMTP.", "warning")
                    elif email_sent is True:
                        flash(f"File '{original_name}' berhasil diupload ke {progress_type} ({approval_status}). Notifikasi email terkirim ke {target_label}.", "success")
                    else:
                        flash(f"File '{original_name}' berhasil diupload ke {progress_type} ({approval_status}).", "success")
                    return redirect(url_for("redraw_upload_page", part_id=part_id, progress_type=progress_type, month=request.args.get("month", "")))
        elif action in ("approve_progress_file", "unapprove_progress_file", "delete_progress_file"):
            file_id = request.form.get("file_id", type=int)
            row = db.execute(
                "SELECT * FROM redraw_files WHERE id=? AND part_id=?", (file_id, part_id)
            ).fetchone()
            if not row:
                flash("File tidak ditemukan.", "error")
            else:
                permission_field = "review" if row["progress_type"] == "Drawing Review" else ("partlist" if row["progress_type"] == "Partlist" else "redraw")
                if not can_edit(permission_field):
                    flash("Anda tidak memiliki akses untuk mengubah file ini.", "error")
                elif action == "approve_progress_file":
                    db.execute("UPDATE redraw_files SET approval_status='Sudah Approval' WHERE id=? AND part_id=?", (file_id, part_id))
                    if row["progress_type"] in ("Finish Good", "Komponen", "Drawing Tooling", "Drawing Pipa"):
                        sync_redraw_progress(db, part_id)
                    elif row["progress_type"] == "Drawing Review":
                        sync_review_progress(db, part_id)
                    db.commit()
                    email_sent = notify_progress_approval(part, row["progress_type"], row["original_filename"], True)
                    flash(
                        "File dipindahkan ke Sudah Approval. Notifikasi email terkirim ke Marketing & Purchasing."
                        if email_sent else
                        "File dipindahkan ke Sudah Approval, tetapi email notifikasi GAGAL terkirim. Cek email user di menu Users dan konfigurasi SMTP.",
                        "success" if email_sent else "warning",
                    )
                elif action == "unapprove_progress_file":
                    db.execute("UPDATE redraw_files SET approval_status='Belum Approval' WHERE id=? AND part_id=?", (file_id, part_id))
                    if row["progress_type"] in ("Finish Good", "Komponen", "Drawing Tooling", "Drawing Pipa"):
                        sync_redraw_progress(db, part_id)
                    elif row["progress_type"] == "Drawing Review":
                        sync_review_progress(db, part_id)
                    db.commit()
                    email_sent = notify_progress_approval(part, row["progress_type"], row["original_filename"], False)
                    flash(
                        "File dipindahkan ke Belum Approval. Notifikasi email terkirim ke Marketing."
                        if email_sent else
                        "File dipindahkan ke Belum Approval, tetapi email notifikasi GAGAL terkirim. Cek email user di menu Users dan konfigurasi SMTP.",
                        "success" if email_sent else "warning",
                    )
                else:
                    try:
                        os.remove(os.path.join(app.config["UPLOAD_FOLDER"], row["stored_filename"]))
                    except OSError:
                        pass
                    db.execute("DELETE FROM redraw_files WHERE id=?", (file_id,))
                    if row["progress_type"] in ("Finish Good", "Komponen", "Drawing Tooling", "Drawing Pipa"):
                        sync_redraw_progress(db, part_id)
                    elif row["progress_type"] == "Drawing Review":
                        sync_review_progress(db, part_id)
                    db.commit()
                    flash("File dihapus.", "success")
        elif action == "add_note":
            divisi = current_divisi()
            text = request.form.get("text", "").strip()
            recipient_divisions = [
                d for d in request.form.getlist("recipient_divisions")
                if d in DIVISIONS and d != divisi
            ]
            feedback_file = request.files.get("feedback_file")

            if divisi not in DIVISIONS:
                flash("Divisi tidak valid untuk Note.", "error")
            elif not text and (not feedback_file or not feedback_file.filename):
                flash("Isi catatan atau pilih file feedback terlebih dahulu.", "error")
            elif not recipient_divisions:
                flash("Pilih minimal satu divisi tujuan.", "error")
            else:
                attachment_filename = ""
                attachment_stored_filename = ""
                attachment_path = None

                if feedback_file and feedback_file.filename:
                    if not allowed_file(feedback_file.filename):
                        flash("Tipe file feedback tidak didukung. Gunakan zip, rar, pdf, doc(x), xls(x), dwg, atau gambar.", "error")
                        return redirect(url_for(
                            "redraw_detail",
                            part_id=part_id,
                            tab=request.args.get("tab", "redraw"),
                            month=request.args.get("month", ""),
                        ))

                    size_ok, size_error = validate_file_size(feedback_file)
                    if not size_ok:
                        flash(size_error, "error")
                        return redirect(url_for(
                            "redraw_detail",
                            part_id=part_id,
                            tab=request.args.get("tab", "redraw"),
                            month=request.args.get("month", ""),
                        ))

                    attachment_filename = secure_filename(feedback_file.filename)
                    attachment_stored_filename = f"note_{uuid.uuid4().hex}_{attachment_filename}"
                    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
                    attachment_path = os.path.join(
                        app.config["UPLOAD_FOLDER"], attachment_stored_filename
                    )
                    feedback_file.save(attachment_path)

                recipient_text = ", ".join(recipient_divisions)
                db.execute(
                    "INSERT INTO notes "
                    "(part_id, divisi, author, text, created_at, attachment_filename, "
                    "attachment_stored_filename, recipient_divisions) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (
                        part_id,
                        divisi,
                        session["username"],
                        text,
                        datetime.now().strftime("%d-%m-%Y %H:%M"),
                        attachment_filename,
                        attachment_stored_filename,
                        recipient_text,
                    ),
                )
                db.commit()

                email_body = f"""Feedback baru pada Monitoring RFQ.

Customer : {get_customer_name(part['customer_id'])}
Model    : {part['model_name']}
P/N      : {part['part_no']}
Kategori : {part['category']}
Dari     : {session['username']} ({divisi})

Note:
{text or '(Tidak ada teks, lihat lampiran.)'}

Lampiran:
{attachment_filename or 'Tidak ada'}
"""
                email_sent = send_email_notification(
                    f"[Monitoring RFQ] Feedback dari {divisi} - {part['model_name']} / P/N {part['part_no']}",
                    email_body,
                    recipient_divisions,
                    attachment_path=attachment_path,
                )

                if email_sent:
                    flash(f"Feedback berhasil disimpan dan email dikirim ke: {recipient_text}.", "success")
                else:
                    flash(f"Feedback berhasil disimpan, tetapi email belum berhasil dikirim ke: {recipient_text}. Cek konfigurasi SMTP.", "warning")
        elif action == "remove_note":
            note_id = request.form.get("note_id", type=int)
            note = db.execute(
                "SELECT divisi, attachment_stored_filename FROM notes WHERE id=? AND part_id=?",
                (note_id, part_id),
            ).fetchone()
            if note and note["divisi"] == current_divisi():
                if note["attachment_stored_filename"]:
                    try:
                        os.remove(os.path.join(
                            app.config["UPLOAD_FOLDER"],
                            note["attachment_stored_filename"]
                        ))
                    except OSError:
                        pass
                db.execute("DELETE FROM notes WHERE id=? AND part_id=?", (note_id, part_id))
                db.commit()
                flash("Note dihapus.", "success")
            else:
                flash("Anda tidak memiliki akses untuk menghapus Note ini.", "error")
        else:
            flash("Anda tidak memiliki akses untuk mengubah data ini.", "error")
        return redirect(url_for("redraw_detail", part_id=part_id, tab=request.form.get("tab", request.args.get("tab", "redraw")), month=request.args.get("month", "")))
    part = db.execute("SELECT * FROM parts WHERE id=?", (part_id,)).fetchone()
    notes = db.execute(
        "SELECT * FROM notes WHERE part_id=? ORDER BY id DESC", (part_id,)
    ).fetchall()
    notes_by_divisi = {d: [n for n in notes if n["divisi"] == d] for d in DIVISIONS}
    customer = db.execute("SELECT * FROM customers WHERE id=?", (part["customer_id"],)).fetchone()
    progress_files = db.execute(
        "SELECT * FROM redraw_files WHERE part_id=? ORDER BY id DESC", (part_id,)
    ).fetchall()
    progress_file_groups = {}
    for progress_type in ("Finish Good", "Komponen", "Drawing Tooling", "Drawing Pipa", "Drawing Review", "Partlist"):
        progress_file_groups[progress_type] = {
            "belum": [f for f in progress_files if f["progress_type"] == progress_type and f["approval_status"] != "Sudah Approval"],
            "sudah": [f for f in progress_files if f["progress_type"] == progress_type and f["approval_status"] == "Sudah Approval"],
        }
    model_pl = db.execute("SELECT * FROM model_partlists WHERE customer_id=? AND model_name=? AND category=? AND year=?",
                          (part["customer_id"], part["model_name"], part["category"], part["year"])).fetchone()
    initial_tab = request.args.get("tab", "redraw")
    if initial_tab not in ("redraw", "review", "partlist"):
        initial_tab = "redraw"
    if current_divisi() in ("Marketing", "Purchasing", "Management"):
        month_arg = request.args.get("month", "")
        redraw_types = ("Finish Good", "Komponen", "Drawing Tooling", "Drawing Pipa")
        wanted = redraw_types if initial_tab == "redraw" else ("Drawing Review",)
        view_files = [f for t in wanted for f in reversed(progress_files) if f["progress_type"] == t]
        need_summary = []
        if initial_tab == "partlist":
            view_files = db.execute(
                """SELECT f.* FROM model_partlist_files f
                   JOIN model_partlists mp ON mp.id=f.model_partlist_id
                   WHERE mp.customer_id=? AND mp.model_name=? AND mp.category=? AND mp.year=?
                   ORDER BY f.id""",
                (part["customer_id"], part["model_name"], part["category"], part["year"]),
            ).fetchall()
            need_summary.append(("Partlist", len(view_files), int(model_pl["partlist_total"] or 0) if model_pl else 0))
        elif initial_tab == "redraw":
            for jenis, col in (("Finish Good", "finish_good"), ("Komponen", "komponen"),
                               ("Drawing Tooling", "drawing_tooling"), ("Drawing Pipa", "drawing_pipa")):
                raw_qty = str(part[col] or "")
                need = int(raw_qty) if raw_qty.isdigit() else 0
                have = len([f for f in progress_files if f["progress_type"] == jenis])
                if need or have:
                    need_summary.append((jenis, have, need))
        else:
            have = len([f for f in progress_files if f["progress_type"] == "Drawing Review"])
            need_summary.append(("Drawing Review", have, 1 if part["review_total"] is None else max(int(part["review_total"]), 0)))
        return render_template(
            "part_files.html", part=part, customer=customer, tab=initial_tab, model_pl=model_pl,
            files=view_files, need_summary=need_summary, notes_by_divisi=notes_by_divisi,
            divisions=DIVISIONS, selected_month=month_arg,
        )
    if current_divisi() != "Engineer":
        return redirect(url_for("progress_model", category=part["category"],
                                customer_id=part["customer_id"], part=part_id))
    return render_template(
        "reason_detail.html", part=part, notes_by_divisi=notes_by_divisi,
        divisions=DIVISIONS, customer=customer, initial_tab=initial_tab,
        progress_file_groups=progress_file_groups, model_pl=model_pl,
    )

@app.route("/notes/download/<path:stored_filename>")
@login_required
def download_note_attachment(stored_filename):
    if current_divisi() not in DIVISIONS:
        abort(403)
    if not get_db().execute("SELECT 1 FROM notes WHERE attachment_stored_filename=?",
                            (stored_filename,)).fetchone():
        abort(404)
    return send_from_directory(
        app.config["UPLOAD_FOLDER"],
        stored_filename,
        as_attachment=True,
    )


@app.route("/redraw/<int:part_id>/upload/<path:progress_type>", methods=["GET", "POST"])
@login_required
def redraw_upload_page(part_id, progress_type):
    allowed_types = ("Finish Good", "Komponen", "Drawing Tooling", "Drawing Pipa", "Drawing Review", "Partlist")
    if progress_type not in allowed_types:
        return redirect(url_for("redraw_detail", part_id=part_id, tab="redraw"))

    permission_field = "review" if progress_type == "Drawing Review" else ("partlist" if progress_type == "Partlist" else "redraw")
    tab_name = "review" if progress_type == "Drawing Review" else ("partlist" if progress_type == "Partlist" else "redraw")

    if not can_edit(permission_field):
        flash("Upload file hanya tersedia untuk Engineering.", "error")
        return redirect(url_for("redraw_detail", part_id=part_id, tab=tab_name))

    db = get_db()

    if progress_type == "Partlist":
        part_row = db.execute("SELECT customer_id, model_name, category, year FROM parts WHERE id=?", (part_id,)).fetchone()
        if part_row:
            mp_row = db.execute(
                "SELECT id FROM model_partlists WHERE customer_id=? AND model_name=? AND category=? AND year=?",
                (part_row["customer_id"], part_row["model_name"], part_row["category"], part_row["year"])
            ).fetchone()
            if mp_row:
                return redirect(url_for("model_partlist_detail", model_partlist_id=mp_row["id"], month=request.args.get("month", "")))
    part = db.execute("SELECT * FROM parts WHERE id=?", (part_id,)).fetchone()
    if not part:
        flash("Data tidak ditemukan.", "error")
        return redirect(url_for("progress"))
    customer = db.execute("SELECT * FROM customers WHERE id=?", (part["customer_id"],)).fetchone()

    if request.method == "POST":
        action = request.form.get("action")
        if action in ("approve", "unapprove", "delete"):
            file_id = request.form.get("file_id", type=int)
            row = db.execute(
                "SELECT * FROM redraw_files WHERE id=? AND part_id=? AND progress_type=?",
                (file_id, part_id, progress_type),
            ).fetchone()
            if not row:
                flash("File tidak ditemukan.", "error")
            elif action == "approve":
                db.execute("UPDATE redraw_files SET approval_status='Sudah Approval' WHERE id=?", (file_id,))
                if progress_type in ("Finish Good", "Komponen", "Drawing Tooling", "Drawing Pipa"):
                    sync_redraw_progress(db, part_id)
                elif progress_type == "Drawing Review":
                    sync_review_progress(db, part_id)
                elif progress_type == "Partlist":
                    total = 1
                    done = db.execute(
                        "SELECT COUNT(*) c FROM redraw_files WHERE part_id=? AND progress_type=? AND approval_status='Sudah Approval'",
                        (part_id, progress_type),
                    ).fetchone()["c"]
                    done = min(done, total) if total > 0 else done
                    db.execute("UPDATE parts SET partlist_done=?, partlist_status=? WHERE id=?",
                               (done, "Close" if total > 0 and done >= total else "Pending", part_id))
                db.commit()
                email_sent = notify_progress_approval(part, progress_type, row["original_filename"], True)
                if email_sent:
                    flash("File berhasil di-approve. Notifikasi email terkirim ke Marketing & Purchasing.", "success")
                else:
                    flash("File berhasil di-approve, tetapi email notifikasi GAGAL terkirim. Cek email user di menu Users dan konfigurasi SMTP.", "warning")
            elif action == "unapprove":
                db.execute("UPDATE redraw_files SET approval_status='Belum Approval' WHERE id=?", (file_id,))
                if progress_type in ("Finish Good", "Komponen", "Drawing Tooling", "Drawing Pipa"):
                    sync_redraw_progress(db, part_id)
                elif progress_type == "Drawing Review":
                    sync_review_progress(db, part_id)
                elif progress_type == "Partlist":
                    approved = db.execute(
                        "SELECT COUNT(*) c FROM redraw_files WHERE part_id=? AND progress_type=? AND approval_status='Sudah Approval'",
                        (part_id, progress_type),
                    ).fetchone()["c"]
                    field_done = "partlist_done"
                    field_status = "partlist_status"
                    total = 1
                    done = min(approved, total) if total > 0 else approved
                    db.execute(f"UPDATE parts SET {field_done}=?, {field_status}=? WHERE id=?",
                               (done, "Close" if total > 0 and done >= total else "Pending", part_id))
                db.commit()
                email_sent = notify_progress_approval(part, progress_type, row["original_filename"], False)
                if email_sent:
                    flash("Approval file dibatalkan. Notifikasi email terkirim ke Marketing.", "success")
                else:
                    flash("Approval file dibatalkan, tetapi email notifikasi GAGAL terkirim. Cek email user di menu Users dan konfigurasi SMTP.", "warning")
            else:
                try:
                    os.remove(os.path.join(app.config["UPLOAD_FOLDER"], row["stored_filename"]))
                except OSError:
                    pass
                db.execute("DELETE FROM redraw_files WHERE id=?", (file_id,))
                if progress_type in ("Finish Good", "Komponen", "Drawing Tooling", "Drawing Pipa"):
                    sync_redraw_progress(db, part_id)
                elif progress_type == "Drawing Review":
                    sync_review_progress(db, part_id)
                elif progress_type == "Partlist":
                    approved = db.execute(
                        "SELECT COUNT(*) c FROM redraw_files WHERE part_id=? AND progress_type=? AND approval_status='Sudah Approval'",
                        (part_id, progress_type),
                    ).fetchone()["c"]
                    field_done = "partlist_done"
                    field_status = "partlist_status"
                    total = 1
                    done = min(approved, total) if total > 0 else approved
                    db.execute(f"UPDATE parts SET {field_done}=?, {field_status}=? WHERE id=?",
                               (done, "Close" if total > 0 and done >= total else "Pending", part_id))
                db.commit()
                flash("File dihapus.", "success")
            return redirect(url_for("redraw_upload_page", part_id=part_id, progress_type=progress_type, month=request.args.get("month", "")))

        file = request.files.get("file")
        if not file or not file.filename:
            flash("Pilih file terlebih dahulu.", "error")
        elif not allowed_file(file.filename):
            flash("Tipe file tidak didukung.", "error")
        elif (size_error := validate_file_size(file)[1]) is not None:
            flash(size_error, "error")
        else:
            original_name = secure_filename(file.filename)
            stored_name = f"{uuid.uuid4().hex}_{original_name}"
            os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
            file.save(os.path.join(app.config["UPLOAD_FOLDER"], stored_name))
            db.execute(
                """INSERT INTO redraw_files
                   (part_id, original_filename, stored_filename, approval_status, uploaded_by, divisi, created_at, progress_type, display_filename)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (part_id, original_name, stored_name, "Belum Approval", session["username"], current_divisi(),
                 datetime.now().strftime("%d-%m-%Y %H:%M"), progress_type, progress_type),
            )
            if progress_type == "Drawing Review":
                sync_review_progress(db, part_id)
            db.commit()
            email_sent = None
            if current_divisi() == "Engineer" and progress_type in ("Finish Good", "Komponen", "Drawing Tooling", "Drawing Pipa", "Drawing Review", "Partlist"):
                email_sent = notify_file_submission(part, progress_type, original_name, False)
            if email_sent is True:
                flash(f"File {progress_type} berhasil diupload. Notifikasi email terkirim ke Marketing.", "success")
            elif email_sent is False:
                flash(f"File {progress_type} berhasil diupload, tetapi email notifikasi GAGAL terkirim ke Marketing. Cek email user di menu Users dan konfigurasi SMTP.", "warning")
            else:
                flash(f"File {progress_type} berhasil diupload.", "success")
            return redirect(url_for("redraw_upload_page", part_id=part_id, progress_type=progress_type, month=request.args.get("month", "")))

    files = db.execute(
        "SELECT * FROM redraw_files WHERE part_id=? AND progress_type=? ORDER BY id DESC",
        (part_id, progress_type),
    ).fetchall()

    if progress_type in ("Finish Good", "Komponen", "Drawing Tooling", "Drawing Pipa"):
        field = {"Finish Good":"finish_good", "Komponen":"komponen", "Drawing Tooling":"drawing_tooling", "Drawing Pipa":"drawing_pipa"}[progress_type]
        required_qty = int(part[field] or 0) if str(part[field] or "").isdigit() else 0
    elif progress_type == "Drawing Review":
        required_qty = 1 if part["review_total"] is None else max(int(part["review_total"]), 0)
    else:
        required_qty = 1

    approved_qty = db.execute(
        "SELECT COUNT(*) c FROM redraw_files WHERE part_id=? AND progress_type=? AND approval_status='Sudah Approval'",
        (part_id, progress_type),
    ).fetchone()["c"]
    if required_qty > 0:
        approved_qty = min(approved_qty, required_qty)

    return render_template(
        "redraw_upload.html", part=part, customer=customer, progress_type=progress_type,
        files=files, required_qty=required_qty, approved_qty=approved_qty, tab_name=tab_name,
    )


@app.route("/redraw-files/<path:stored_filename>")
@login_required
def download_redraw_file(stored_filename):
    db = get_db()
    row = db.execute(
        "SELECT original_filename, approval_status FROM redraw_files WHERE stored_filename=?", (stored_filename,)
    ).fetchone()
    if not row:
        abort(404)
    if not can_download_approval(row["approval_status"]):
        flash("File ini belum di-approve Engineering, belum bisa didownload.", "error")
        return redirect(request.referrer or url_for("progress"))
    return send_from_directory(app.config["UPLOAD_FOLDER"], stored_filename,
                               as_attachment=True, download_name=row["original_filename"])


@app.route("/part/<int:part_id>/decision", methods=["POST"])
@login_required
def part_decision(part_id):
    """Kondisi F/G: due date ditentukan setelah diskusi dengan Management.
    Go  -> Marketing mengisi / mengubah due date.
    No Go -> proses RFQ selesai di sini (final)."""
    db = get_db()
    part = db.execute("SELECT * FROM parts WHERE id=?", (part_id,)).fetchone()
    if not part:
        abort(404)
    back = url_for("progress_model", category=part["category"], customer_id=part["customer_id"],
                   month=request.form.get("back_month", ""))
    if request.form.get("back_to") == "details":
        back = url_for("details")
    if current_divisi() != "Marketing":
        flash("Hanya Marketing yang dapat mengisi due date / keputusan Go - No Go.", "error")
        return redirect(back)
    if (part["kondisi"] or "") not in ("F", "G"):
        flash("Due date hanya dapat diubah manual untuk RFQ kondisi F dan G.", "error")
        return redirect(back)
    if (part["go_decision"] or "") == "No Go":
        flash("Part ini sudah diputuskan No Go, proses selesai.", "error")
        return redirect(back)

    action = request.form.get("action", "")
    label = f"{part['model_name']} / {part['part_no']}"
    if action == "nogo":
        if (part["go_decision"] or "") == "Go":
            flash("Part ini sudah diputuskan Go, tidak bisa diubah menjadi No Go.", "error")
            return redirect(back)
        db.execute(
            "UPDATE parts SET go_decision='No Go', due_date='', redraw_status='Close', review_status='Close' WHERE id=?",
            (part_id,))
        close_nogo_model_partlists(db)
        db.commit()
        email_sent = send_email_notification(
            f"[Monitoring RFQ] No Go - Model {part['model_name']} dengan Partnumber {part['part_no']}",
            f"Hasil diskusi dengan Management: NO GO.\n\nModel : {part['model_name']}\nPartnumber : {part['part_no']}\nKondisi : {part['kondisi']}\nPIC : {session.get('username', '-')} (Marketing)\n\nProses RFQ untuk part ini selesai, tidak dilanjutkan ke Redraw, Drawing Review, dan Partlist.\n",
            ["Engineer", "Purchasing", "Management"])
        if email_sent:
            flash(f"{label}: No Go berhasil disimpan, proses selesai. Notifikasi email terkirim ke Engineering, Purchasing, dan Management.", "success")
        else:
            flash(f"{label}: No Go berhasil disimpan, tetapi email notifikasi GAGAL terkirim ke Engineering, Purchasing, dan Management. Cek email user di menu Users dan konfigurasi SMTP.", "warning")
        return redirect(back)

    if action == "go":
        due_raw = request.form.get("due_date", "").strip()
        try:
            due_dt = datetime.strptime(due_raw, "%Y-%m-%d")
        except ValueError:
            flash("Isi due date yang valid.", "error")
            return redirect(back)
        due_date = due_dt.date().isoformat()
        month = due_dt.strftime("%B")
        year = due_dt.year
        if year != part["year"]:
            db.execute("UPDATE model_partlists SET year=? WHERE customer_id=? AND model_name=? AND category=?",
                       (year, part["customer_id"], part["model_name"], part["category"]))
        db.execute("UPDATE parts SET go_decision='Go', due_date=?, month=?, year=? WHERE id=?",
                   (due_date, month, year, part_id))
        db.commit()
        email_sent = send_email_notification(
            f"[Monitoring RFQ] Go - Due date {due_date} - Model {part['model_name']} dengan Partnumber {part['part_no']}",
            f"Hasil diskusi dengan Management: GO.\n\nModel : {part['model_name']}\nPartnumber : {part['part_no']}\nKondisi : {part['kondisi']}\nDue Date : {due_date}\nPIC : {session.get('username', '-')} (Marketing)\n\nSilakan lanjutkan proses Redraw, Drawing Review, dan Partlist sesuai due date.\n",
            ["Engineer", "Purchasing", "Management"])
        if email_sent:
            flash(f"{label}: Go, due date {due_date} berhasil disimpan. Notifikasi email terkirim ke Engineering, Purchasing, dan Management.", "success")
        else:
            flash(f"{label}: Go, due date {due_date} berhasil disimpan, tetapi email notifikasi GAGAL terkirim ke Engineering, Purchasing, dan Management. Cek email user di menu Users dan konfigurasi SMTP.", "warning")
        return redirect(back)

    flash("Aksi tidak dikenali.", "error")
    return redirect(back)


@app.route("/customers", methods=["GET", "POST"])
@login_required
def companies():
    db = get_db()
    if request.method == "POST":
        if current_divisi() != "Marketing":
            flash("Hanya Marketing yang dapat menambah customer.", "error")
            return redirect(url_for("companies"))
        name = request.form.get("name", "").strip()
        if name:
            try:
                db.execute("INSERT INTO customers (name) VALUES (?)", (name,))
                db.commit()
                flash(f"Customer '{name}' ditambahkan.", "success")
            except Error:
                flash("Customer sudah ada.", "error")
        return redirect(url_for("companies"))

    base_rows = db.execute(
        """SELECT c.id, c.name,
           SUM(CASE WHEN p.redraw_status != 'Close' THEN 1 ELSE 0 END) redraw_pending,
           SUM(CASE WHEN p.review_status != 'Close' THEN 1 ELSE 0 END) review_pending,
           COUNT(p.id) total_parts
           FROM customers c
           LEFT JOIN parts p ON p.customer_id = c.id
           GROUP BY c.id, c.name ORDER BY c.name"""
    ).fetchall()
    partlist_rows = db.execute(
        """SELECT x.customer_id, COUNT(*) AS c
           FROM (
             SELECT p.customer_id, p.model_name, p.category, p.year
             FROM parts p
             LEFT JOIN model_partlists mp
               ON mp.customer_id = p.customer_id
              AND mp.model_name = p.model_name
              AND mp.category = p.category
              AND mp.year = p.year
             WHERE COALESCE(mp.partlist_status, 'Open') <> 'Close'
             GROUP BY p.customer_id, p.model_name, p.category, p.year
           ) x
           GROUP BY x.customer_id"""
    ).fetchall()
    partlist_map = {r["customer_id"]: int(r["c"] or 0) for r in partlist_rows}
    rows = [{
        "id": r["id"],
        "name": r["name"],
        "total_parts": int(r["total_parts"] or 0),
        "redraw_pending": int(r["redraw_pending"] or 0),
        "review_pending": int(r["review_pending"] or 0),
        "partlist_pending": partlist_map.get(r["id"], 0),
    } for r in base_rows]
    return render_template("companies.html", customers=rows, can_add_customer=(current_divisi() == "Marketing"))


@app.route("/details", methods=["GET", "POST"])
@login_required
def details():
    db = get_db()

    if request.method == "POST":
        if current_divisi() != "Marketing":
            flash("Hanya divisi Marketing yang dapat mengirim file.", "error")
            return redirect(url_for("details"))

        file = request.files.get("file")
        if not file or file.filename == "":
            flash("Pilih file terlebih dahulu.", "error")
            return redirect(url_for("details"))
        if "." not in file.filename or file.filename.rsplit(".", 1)[1].lower() != "zip":
            flash("RFQ Document hanya dapat diupload dalam format ZIP.", "error")
            return redirect(url_for("details"))

        size_ok, size_error = validate_file_size(file)
        if not size_ok:
            flash(size_error, "error")
            return redirect(url_for("details"))

        stored_name = None
        try:
            original_name = secure_filename(file.filename)
            stored_name = f"{uuid.uuid4().hex}_{original_name}"
            os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
            file.save(os.path.join(app.config["UPLOAD_FOLDER"], stored_name))

            selected_items = request.form.getlist("items")
            customer_name = request.form.get("customer", "").strip()
            model_name = request.form.get("model_name", "").strip()
            partnumber = request.form.get("partnumber", "").strip()
            category = request.form.get("category", "Chassis").strip()
            marketing_note = request.form.get("marketing_note", "").strip()
            note_targets = parse_note_targets("Marketing", always_include="Engineer")
            note_target_text = ", ".join(note_targets)

            kondisi, standard_hours = determine_rfq_condition(selected_items)
            due_date = calculate_due_date_from_hours(datetime.now(), standard_hours)
            if category not in CATEGORIES:
                category = "Chassis"
            if not kondisi:
                flash("Kombinasi checklist belum sesuai standar kondisi A-G pada jadwal RFQ. Silakan cek kembali dokumen yang dikirim.", "error")
                try: os.remove(os.path.join(app.config["UPLOAD_FOLDER"], stored_name))
                except OSError: pass
                return redirect(url_for("details"))
            if not customer_name or not model_name or not partnumber:
                flash("Customer, Model, dan Partnumber wajib diisi.", "error")
                try: os.remove(os.path.join(app.config["UPLOAD_FOLDER"], stored_name))
                except OSError: pass
                return redirect(url_for("details"))
            customer_row = db.execute("SELECT id FROM customers WHERE name=?", (customer_name,)).fetchone()
            if customer_row:
                customer_id = customer_row["id"]
            else:
                customer_id = db.execute("INSERT INTO customers (name) VALUES (?)", (customer_name,)).lastrowid
            year = datetime.now().year
            month = datetime.now().strftime("%B")
            if due_date:
                try:
                    due_dt = datetime.strptime(due_date, "%Y-%m-%d")
                    year = due_dt.year
                    month = due_dt.strftime("%B")
                except ValueError:
                    pass

            part_row = db.execute(
                "SELECT id FROM parts WHERE customer_id=? AND model_name=? AND part_no=? AND category=? AND year=?",
                (customer_id, model_name, partnumber, category, year)).fetchone()
            if part_row:
                part_id = part_row["id"]
            else:
                part_id = db.execute(
                    """INSERT INTO parts (customer_id, model_name, category, year, month, part_no, due_date,
                       redraw_status, redraw_done, redraw_total, review_status, review_done, review_total,
                       partlist_status, partlist_done, partlist_total)
                       VALUES (?,?,?,?,?,?,?, 'Open',0,0, 'Open',0,0, 'Open',0,1)""",
                    (customer_id, model_name, category, year, month, partnumber, due_date)
                ).lastrowid

            db.execute("UPDATE parts SET kondisi=? WHERE id=?", (kondisi, part_id))
            if due_date:
                db.execute(
                    "UPDATE parts SET due_date=?, month=?, year=? WHERE customer_id=? AND model_name=? AND category=? AND year=?",
                    (due_date, month, year, customer_id, model_name, category, year),
                )
            get_or_create_model_partlist(db, customer_id, model_name, category, year)

            db.execute(
                """INSERT INTO submissions
                   (original_filename, stored_filename, description, customer, model_name, partnumber, category,
                    kondisi, due_date, year, part_id, uploaded_by, divisi, created_at, included_items, marketing_note,
                    note_target_divisions)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (original_name, stored_name, "", customer_name, model_name, partnumber, category, kondisi, due_date, year,
                 part_id, session["username"], current_divisi(), datetime.now().strftime("%d-%m-%Y %H:%M"),
                 "; ".join(selected_items), marketing_note, note_target_text))

            db.commit()
            new_part = db.execute("SELECT * FROM parts WHERE id=?", (part_id,)).fetchone()
            try:
                email_sent = notify_new_rfq(new_part, original_name, marketing_note, note_targets)
            except Exception as exc:
                app.logger.exception("Email notifikasi RFQ gagal: %s", exc)
                email_sent = False
            if email_sent:
                flash(f"File '{original_name}' berhasil dikirim. Notifikasi email terkirim ke {note_target_text}.", "success")
            else:
                flash(f"File '{original_name}' berhasil dikirim, tetapi email notifikasi ke {note_target_text} GAGAL terkirim. Cek konfigurasi SMTP dan email anggota grup.", "warning")
            return redirect(url_for("details"))
        except Exception as exc:
            app.logger.exception("Upload RFQ Document gagal: %s", exc)
            try:
                db.rollback()
            except Exception:
                pass
            if stored_name:
                try: os.remove(os.path.join(app.config["UPLOAD_FOLDER"], stored_name))
                except OSError: pass
            flash("Upload gagal karena terjadi kesalahan pada server. Data tidak tersimpan, silakan coba kirim ulang. Jika masih gagal, hubungi Admin.", "error")
            return redirect(url_for("details"))

    submissions = db.execute(
        """SELECT s.*, p.go_decision AS go_decision, p.due_date AS part_due_date
           FROM submissions s LEFT JOIN parts p ON p.id=s.part_id
           ORDER BY s.id DESC LIMIT 200""").fetchall()
    customers = db.execute("SELECT name FROM customers ORDER BY name").fetchall()

    return render_template(
        "details.html",
        submissions=submissions,
        group_labels=GROUP_LABELS,
        customers=customers,
        can_submit=(current_divisi() == "Marketing"),
        divisions=DIVISIONS,
        rfq_input_items=RFQ_INPUT_ITEMS,
        rfq_condition_schedule=[
            {"condition": k, "items": list(v["items"]), "hours": v["hours"]}
            for k, v in RFQ_CONDITION_SCHEDULE.items()
        ],
    )


@app.route("/details/delete/<int:submission_id>", methods=["POST"])
@login_required
def delete_submission(submission_id):
    db = get_db()
    row = db.execute("SELECT * FROM submissions WHERE id=?", (submission_id,)).fetchone()
    if not row:
        return redirect(url_for("details"))
    if current_divisi() != "Marketing":
        flash("Hanya divisi Marketing yang dapat menghapus file.", "error")
        return redirect(url_for("details"))
    try:
        os.remove(os.path.join(app.config["UPLOAD_FOLDER"], row["stored_filename"]))
    except OSError:
        pass
    part_id = row["part_id"] if "part_id" in row.keys() else None
    db.execute("DELETE FROM submissions WHERE id=?", (submission_id,))
    if part_id:
        linked = db.execute("SELECT COUNT(*) c FROM submissions WHERE part_id=?", (part_id,)).fetchone()["c"]
        if linked == 0:
            db.execute("DELETE FROM parts WHERE id=?", (part_id,))
    db.commit()
    flash("File dihapus.", "success")
    return redirect(url_for("details"))


@app.route("/uploads/<path:stored_filename>")
@login_required
def download_submission(stored_filename):
    db = get_db()
    row = db.execute(
        "SELECT original_filename FROM submissions WHERE stored_filename=?", (stored_filename,)
    ).fetchone()
    if not row:
        abort(404)
    return send_from_directory(app.config["UPLOAD_FOLDER"], stored_filename,
                               as_attachment=True, download_name=row["original_filename"])


@app.route("/reason/<kind>")
@login_required
def reason(kind):
    field_map = {
        "redraw": ("redraw_status", "Redraw Pending"),
        "review": ("review_status", "Drawing Review Pending"),
        "partlist": ("partlist_status", "Partlist Pending"),
    }
    if kind not in field_map:
        return redirect(url_for("dashboard"))
    col, title = field_map[kind]

    db = get_db()
    year = request.args.get("year", datetime.now().year, type=int)
    rows = db.execute(
        f"""SELECT p.id, p.month, p.model_name, p.{col} status, c.name customer
            FROM parts p JOIN customers c ON c.id = p.customer_id
            WHERE p.year=? AND p.{col} != 'Close' ORDER BY
            CASE p.month {' '.join(f"WHEN '{m}' THEN {i}" for i, m in enumerate(MONTHS))} END""",
        (year,)
    ).fetchall()

    label_map = {"Pending": "On going", "Open": "On Process"}
    items = [{
        "id": r["id"], "month": r["month"],
        "marketing": label_map.get(r["status"], r["status"]),
        "customer": r["customer"], "model": r["model_name"],
    } for r in rows]

    return render_template("reason.html", kind=kind, title=title, items=items, year=year)


def run_startup_migrations():
    """Buat tabel & tambah kolom baru otomatis setiap aplikasi start (juga di production
    yang memakai gunicorn/waitress/WSGI, bukan hanya `python app.py`).
    Matikan dengan AUTO_MIGRATE=0 di .env bila migrasi dijalankan lewat migrate.py."""
    if os.getenv("AUTO_MIGRATE", "1") != "1":
        return
    try:
        with app.app_context():
            init_db()
        print("[DB] Migrasi otomatis selesai.")
    except Exception as exc:
        print(f"[DB] Migrasi otomatis gagal: {exc}")


run_startup_migrations()
threading.Thread(target=reminder_loop, daemon=True).start()


if __name__ == "__main__":
    app.run(
        debug=os.getenv("FLASK_DEBUG", "0") == "1",
        host=os.getenv("FLASK_HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "5000")),
    )