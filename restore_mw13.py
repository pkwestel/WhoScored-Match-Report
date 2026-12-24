"""
Restore matchweek 13 data from a Neon restored branch back to production.

Usage:
  python restore_mw13.py

You'll be prompted to paste two connection strings.
"""
import psycopg2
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

    # Tables to restore — delete child tables first (foreign keys reference
    # matches), then matches.  Insert in reverse order: matches first, then
    # child tables.
    child_tables = [
        "team_match_stats",
        "player_match_stats",
        "shots",
        "passes",
        "touches",
        "carries",
    ]
    tables = ["matches"] + child_tables

    # Connect to production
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

        # Insert matches first (parent), then child tables
        for table in tables:
            # Get column names from restored branch
            old_cur.execute(f"SELECT * FROM {table} WHERE match_id IN ({placeholders}) LIMIT 0", match_ids)
            columns = [desc[0] for desc in old_cur.description]
            col_list = ', '.join(columns)
            col_placeholders = ', '.join(['%s'] * len(columns))

            # Read rows from restored branch
            old_cur.execute(f"SELECT {col_list} FROM {table} WHERE match_id IN ({placeholders})", match_ids)
            rows = old_cur.fetchall()

            # Insert restored rows
            if rows:
                for row in rows:
                    new_cur.execute(f"INSERT INTO {table} ({col_list}) VALUES ({col_placeholders})", row)

            print(f"  {table}: inserted {len(rows)} restored rows")

        new_conn.commit()
        print("\nDone! Matchweek 13 data has been restored to production.")

    except Exception as e:
        new_conn.rollback()
        print(f"\nERROR: {e}")
        print("Transaction rolled back — production is unchanged.")
        sys.exit(1)

    finally:
        old_conn.close()
        new_conn.close()


if __name__ == "__main__":
    main()
