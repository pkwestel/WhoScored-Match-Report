"""
Restore matchweek 13 data from a Neon restored branch back to production.

Usage:
  python restore_mw13.py

You'll be prompted to paste two connection strings.
"""
import psycopg2
from psycopg2.extras import execute_values
import sys


def main():
    print("=" * 60)
    print("MATCHWEEK 13 DATA RESTORE")
    print("=" * 60)
    print()
    print("You need two connection strings from the Neon dashboard.")
    print("Each looks like: postgresql://user:pass@ep-xxxxx.us-east-2.aws.neon.tech/neondb")
    print()

    old_dsn = input("1) Paste the RESTORED BRANCH connection string: ").strip()
    print()
    new_dsn = input("2) Paste the PRODUCTION branch connection string: ").strip()
    print()

    if not old_dsn or not new_dsn:
        print("ERROR: Both connection strings are required.")
        sys.exit(1)

    # Connect to restored branch (read-only)
    print("Connecting to restored branch...")
    old_conn = psycopg2.connect(old_dsn)
    old_cur = old_conn.cursor()

    # Find the 2026-27 matchweek 13 matches by date range
    old_cur.execute("""
        SELECT match_id, home_team, away_team, match_date
        FROM matches
        WHERE match_date >= '2026-12-01'
          AND match_date <= '2026-12-04'
        ORDER BY match_date
    """)
    matches = old_cur.fetchall()

    if not matches:
        print("No matchweek 13 data found in the restored branch!")
        old_conn.close()
        sys.exit(1)

    print(f"\nFound {len(matches)} matchweek 13 matches:")
    for mid, home, away, date in matches:
        print(f"  {mid}: {home} vs {away} ({date})")

    confirm = input(f"\nRestore these {len(matches)} matches to production? (y/n): ").strip().lower()
    if confirm != 'y':
        print("Cancelled.")
        old_conn.close()
        sys.exit(0)

    match_ids = [m[0] for m in matches]
    placeholders = ','.join(['%s'] * len(match_ids))

    child_tables = [
        "team_match_stats",
        "player_match_stats",
        "shots",
        "passes",
        "touches",
        "carries",
    ]
    tables = ["matches"] + child_tables

    # Read ALL data from restored branch first (before connecting to production)
    print("\nReading data from restored branch...")
    table_data = {}
    for table in tables:
        old_cur.execute(f"SELECT * FROM {table} WHERE match_id IN ({placeholders}) LIMIT 0", match_ids)
        columns = [desc[0] for desc in old_cur.description]

        old_cur.execute(f"SELECT * FROM {table} WHERE match_id IN ({placeholders})", match_ids)
        rows = old_cur.fetchall()
        table_data[table] = (columns, rows)
        print(f"  {table}: read {len(rows)} rows")

    old_conn.close()
    print("Restored branch connection closed.")

    # Connect to production and do fast batch inserts
    print("\nConnecting to production...")
    new_conn = psycopg2.connect(new_dsn)
    new_cur = new_conn.cursor()

    try:
        # Delete child tables first to avoid foreign key violations
        for table in child_tables:
            new_cur.execute(f"DELETE FROM {table} WHERE match_id IN ({placeholders})", match_ids)
            print(f"  {table}: deleted {new_cur.rowcount} old rows")
        new_cur.execute(f"DELETE FROM matches WHERE match_id IN ({placeholders})", match_ids)
        print(f"  matches: deleted {new_cur.rowcount} old rows")

        # Batch insert — matches first (parent), then child tables
        for table in tables:
            columns, rows = table_data[table]
            if rows:
                col_list = ', '.join(columns)
                template = '(' + ', '.join(['%s'] * len(columns)) + ')'
                execute_values(
                    new_cur,
                    f"INSERT INTO {table} ({col_list}) VALUES %s",
                    rows,
                    template=template,
                    page_size=500,
                )
            print(f"  {table}: inserted {len(rows)} restored rows")

        new_conn.commit()
        print("\nDone! Matchweek 13 data has been restored to production.")

    except Exception as e:
        new_conn.rollback()
        print(f"\nERROR: {e}")
        print("Transaction rolled back — production is unchanged.")
        sys.exit(1)

    finally:
        new_conn.close()


if __name__ == "__main__":
    main()
