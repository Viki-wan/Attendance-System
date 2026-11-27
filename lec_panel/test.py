import sqlite3

db_path = r"C:\Users\HP\.vscode\attendance system\attendance.db"
conn = sqlite3.connect(db_path)
cursor = conn.cursor()

query = """
    SELECT 
        SUBSTR(timestamp, 1, 7) AS month, 
        COUNT(*), 
        MIN(SUBSTR(timestamp, 12, 5)) AS min_time, 
        MAX(SUBSTR(timestamp, 12, 5)) AS max_time 
    FROM activity_log 
    WHERE activity_type IN ('dashboard_view', 'statistics_view') 
    GROUP BY 1 
    ORDER BY 1
"""

try:
    results = cursor.execute(query).fetchall()
    print("\n--- TIMESTAMP ANALYSIS ---")
    for row in results:
        print(f"Month: {row[0]} | Logs: {row[1]} | Earliest Time: {row[2]} | Latest Time: {row[3]}")
except Exception as e:
    print(f"Error executing query: {e}")
finally:
    conn.close()
