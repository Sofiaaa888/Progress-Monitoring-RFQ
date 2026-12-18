import os
import sys
import mysql.connector
from dotenv import load_dotenv
from mysql.connector import Error

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MIGRATIONS_DIR = os.path.join(BASE_DIR, "migrations")
SKIPPABLE_ERRNO = {1060, 1061} 


def connect():
    load_dotenv(os.path.join(BASE_DIR, ".env"))
    return mysql.connector.connect(
        host=os.getenv("MYSQL_HOST", "127.0.0.1"),
        port=int(os.getenv("MYSQL_PORT", "3306")),
        user=os.getenv("MYSQL_USER", "root"),
        password=os.getenv("MYSQL_PASSWORD", ""),
        database=os.getenv("MYSQL_DATABASE", "monitoring progress RFQ"),
    )


def split_statements(sql_text):
    lines = [ln for ln in sql_text.splitlines() if not ln.strip().startswith("--")]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]


def main():
    status_only = "--status" in sys.argv
    conn = connect()
    cur = conn.cursor()
    cur.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "version VARCHAR(150) NOT NULL PRIMARY KEY, "
        "applied_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    cur.execute("SELECT version FROM schema_migrations")
    applied = {row[0] for row in cur.fetchall()}
    files = sorted(f for f in os.listdir(MIGRATIONS_DIR) if f.endswith(".sql"))

    pending = [f for f in files if f not in applied]
    for f in files:
        print(f"[{'x' if f in applied else ' '}] {f}")
    if status_only:
        print(f"\n{len(pending)} migration belum diterapkan.")
        return 0
    if not pending:
        print("\nTidak ada migration baru. Database sudah up to date.")
        return 0

    for f in pending:
        print(f"\n>> Menerapkan {f}")
        with open(os.path.join(MIGRATIONS_DIR, f), encoding="utf-8") as fh:
            statements = split_statements(fh.read())
        for stmt in statements:
            try:
                cur.execute(stmt)
                print(f"   OK      : {stmt.splitlines()[0][:90]}")
            except Error as exc:
                if getattr(exc, "errno", None) in SKIPPABLE_ERRNO:
                    print(f"   DILEWATI (sudah ada): {stmt.splitlines()[0][:70]}")
                    continue
                print(f"   GAGAL   : {stmt.splitlines()[0][:90]}\n   {exc}")
                print(f"\nMigration {f} dihentikan dan TIDAK dicatat. Perbaiki lalu jalankan ulang.")
                return 1
        cur.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (f,))
        conn.commit()
        print(f"   selesai: {f}")
    print("\nSemua migration berhasil diterapkan.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Error as exc:
        print(f"Tidak dapat terhubung / menjalankan query: {exc}")
        sys.exit(1)
