"""
One-off: move activity_log rows that were stored in Nairobi time back to UTC.

Why: routes/lecturer/dashboard.py (dashboard_view, statistics_view, statistics_export,
alerts_view, export_summary) and middleware/activity_logger.py wrote datetime.now()
(Nairobi, UTC+3) while every other writer stores UTC. The Activity Log page converts
UTC to local time, so those rows showed 3 hours late. Both writers now store UTC; this
script fixes the rows written before that.

Run it ONCE. It shows a dry run unless you pass --apply. Every --apply first writes a
backup copy of the database next to it (<db>.before_<shift>_<time>.bak) and stops if the
backup cannot be made.

To reverse a run (for example if it was applied to the wrong rows): add --undo, with the
same --max-id and --types, and --apply to carry it out. That adds the 3 hours back.
Note: the shift keeps milliseconds, so microseconds (the last 3 digits) are not restored.

Procedure:
  1. Stop the app and any Celery worker.
  2. Copy the database file somewhere safe (a backup).
  3. Replace dashboard.py and activity_logger.py with the fixed versions.
  4. Dry run (note the "highest id" line; ids up to it were written by the OLD code):
         python fix_activity_timestamps.py --db <path to .db>
  5. Apply, using that id:
         python fix_activity_timestamps.py --db <path to .db> --max-id <id> --apply
  6. Start the app.

Only rows with id <= --max-id AND an activity_type in --types are shifted, so rows
written by the fixed code (and rows from UTC writers) are never touched.
"""
import argparse
import os
import shutil
import sqlite3
import sys
import time

DEFAULT_TYPES = [
    # routes/lecturer/dashboard.py decorator
    'dashboard_view', 'statistics_view', 'statistics_export', 'alerts_view', 'export_summary',
]
SHIFT = '-3 hours'
UNDO_SHIFT = '+3 hours'
MARKER_SUFFIX = '.activity_timestamps_fixed'


def summarise(conn, max_id, types):
    marks = ','.join('?' * len(types))
    rows = conn.execute(
        f"SELECT activity_type, COUNT(*), MIN(timestamp), MAX(timestamp) FROM activity_log "
        f"WHERE id <= ? AND activity_type IN ({marks}) GROUP BY activity_type ORDER BY activity_type",
        [max_id, *types]).fetchall()
    return rows


def backup(db_path, label):
    """Copy the database with SQLite's own backup API (safe while the file is idle)."""
    dest = f"{db_path}.before_{label}_{time.strftime('%Y%m%d_%H%M%S')}.bak"
    src = sqlite3.connect(db_path)
    dst = sqlite3.connect(dest)
    try:
        src.backup(dst)
    finally:
        dst.close(); src.close()
    return dest


def run(db_path, max_id, types, apply, out=print, undo=False):
    marker = db_path + MARKER_SUFFIX
    shift = UNDO_SHIFT if undo else SHIFT
    conn = sqlite3.connect(db_path)
    try:
        top = conn.execute("SELECT MAX(id) FROM activity_log").fetchone()[0]
        out(f"Database: {db_path}")
        out(f"Highest activity_log id right now: {top}")
        all_types = conn.execute(
            "SELECT activity_type, COUNT(*) FROM activity_log GROUP BY activity_type ORDER BY 2 DESC").fetchall()
        out("All activity types in the table (for your information):")
        for t, n in all_types:
            out(f"   {t:28s} {n:6d}{'   <- will be shifted' if t in types else ''}")
        if max_id is None:
            out("\nDry run only: give --max-id (the highest id above, taken while the app is stopped).")
            return 0
        rows = summarise(conn, max_id, types)
        total = sum(r[1] for r in rows)
        out(f"\nRows to shift by {shift} (id <= {max_id}): {total}")
        for t, n, lo, hi in rows:
            out(f"   {t:28s} {n:6d}   {lo}  ..  {hi}")
        sample = conn.execute(
            f"SELECT id, activity_type, timestamp, strftime('%Y-%m-%d %H:%M:%f', timestamp, ?) "
            f"FROM activity_log WHERE id <= ? AND activity_type IN ({','.join('?' * len(types))}) "
            f"ORDER BY id DESC LIMIT 5", [shift, max_id, *types]).fetchall()
        out("Sample (newest first): id, type, before -> after")
        for r in sample:
            out(f"   {r[0]}  {r[1]:20s} {r[2]}  ->  {r[3]}")
        if not apply:
            out("\nDry run: nothing changed. Add --apply to make the change.")
            return 0
        if undo:
            if not os.path.exists(marker):
                out(f"\nREFUSED: {marker} does not exist, so there is nothing to undo.")
                return 2
        elif os.path.exists(marker):
            out(f"\nREFUSED: {marker} exists, so this was already applied. Running twice would shift rows twice."
                "\nTo reverse the earlier run, use --undo.")
            return 2
        try:
            saved = backup(db_path, 'undo' if undo else 'fix')
        except Exception as exc:
            out(f"\nREFUSED: could not make a backup first ({exc}). Nothing changed.")
            return 4
        out(f"\nBackup written: {saved}")
        marks = ','.join('?' * len(types))
        cur = conn.execute(
            f"UPDATE activity_log SET timestamp = strftime('%Y-%m-%d %H:%M:%f', timestamp, ?) "
            f"WHERE id <= ? AND activity_type IN ({marks})", [shift, max_id, *types])
        if cur.rowcount != total:
            conn.rollback()
            out(f"\nABORTED: updated {cur.rowcount} rows but expected {total}. Nothing changed.")
            return 3
        conn.commit()
        if undo:
            os.remove(marker)
            out(f"\nDone: {total} rows shifted by {shift}. Marker removed, so the fix can be run again if needed.")
        else:
            with open(marker, 'w') as fh:
                fh.write(f"shifted {total} rows by {shift}, id <= {max_id}\n")
            out(f"\nDone: {total} rows shifted. Marker written: {marker}")
        return 0
    finally:
        conn.close()


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--db', required=True, help='path to the SQLite database file')
    p.add_argument('--max-id', type=int, help='highest activity_log id written by the old code')
    p.add_argument('--types', nargs='+', default=DEFAULT_TYPES, help='activity types to shift')
    p.add_argument('--apply', action='store_true', help='make the change (default is a dry run)')
    p.add_argument('--undo', action='store_true', help='reverse an earlier run (adds the 3 hours back)')
    a = p.parse_args(argv)
    if not os.path.isfile(a.db):
        print(f"No such file: {a.db}"); return 1
    if a.apply and a.max_id is None:
        print("--apply needs --max-id"); return 1
    return run(a.db, a.max_id, a.types, a.apply, undo=a.undo)


if __name__ == '__main__':
    sys.exit(main())