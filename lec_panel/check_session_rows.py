"""
Show the attendance rows of one session, read-only.

Run from the lec_panel folder:
    python check_session_rows.py 5151
Optional second argument: the path of the database file
(default: ..\\attendance.db, i.e. the one next to the lec_panel folder).
"""
import os
import sqlite3
import sys

session_id = int(sys.argv[1]) if len(sys.argv) > 1 else None
db_path = sys.argv[2] if len(sys.argv) > 2 else os.path.join('..', 'attendance.db')
if session_id is None or not os.path.exists(db_path):
    print(__doc__)
    sys.exit(1)

con = sqlite3.connect(f'file:{os.path.abspath(db_path)}?mode=ro', uri=True)
tables = [r[0] for r in con.execute("select name from sqlite_master where type='table'")]
table = None
for name in tables:
    cols = [r[1] for r in con.execute(f'pragma table_info("{name}")')]
    if {'session_id', 'student_id', 'status'} <= set(cols):
        table = name
        break
if not table:
    print('No attendance table found. Tables:', tables)
    sys.exit(1)

cols = [r[1] for r in con.execute(f'pragma table_info("{table}")')]
wanted = [c for c in ('student_id', 'status', 'method', 'confidence_score', 'marked_by', 'timestamp', 'notes') if c in cols]
rows = con.execute(f'select {", ".join(wanted)} from "{table}" where session_id = ? order by student_id', (session_id,)).fetchall()
print(f'Table "{table}", session {session_id}: {len(rows)} rows')
print(' | '.join(wanted))
for r in rows:
    print(' | '.join('' if v is None else str(v) for v in r))
counts = {}
for r in rows:
    counts[r[wanted.index('status')]] = counts.get(r[wanted.index('status')], 0) + 1
print('Status counts:', counts)