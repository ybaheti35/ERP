import os
import psycopg

conn = psycopg.connect(os.environ["SUPABASE_DB_URL"])
cur = conn.cursor()
cur.execute("SELECT COUNT(*) FROM inventory_master;")
print(cur.fetchone())
cur.close()
conn.close()