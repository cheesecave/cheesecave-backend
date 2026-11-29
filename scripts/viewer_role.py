"""Print the SQL that makes the database viewer's read-only role (CC-SEC-03). Run it once per database, as a
superuser, then set CHEESE_CAVE_DATABASE_VIEWER_URL to a URL of that role.

    CHEESE_CAVE_DATABASE_URL=postgresql://... python scripts/viewer_role.py --role kohaku_viewer > viewer_role.sql
    psql "$CHEESE_CAVE_DATABASE_URL" -v ON_ERROR_STOP=1 -f viewer_role.sql

The password is not in the output: set it with ``ALTER ROLE <role> PASSWORD '...'`` after the script ran.
Re-running the script refreshes the grants (for example after a migration added a column).
"""

import argparse
import os
import sys

import psycopg2

from kohakuhub.api.admin.utils.viewer_policy import viewer_role_sql


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--role", default="kohaku_viewer")
    args = parser.parse_args()
    url = os.environ.get("CHEESE_CAVE_DATABASE_URL") or os.environ.get("KOHAKU_HUB_DATABASE_URL")
    if not url or not url.startswith("postgresql"):
        print("set CHEESE_CAVE_DATABASE_URL to a PostgreSQL URL", file=sys.stderr)
        return 2
    conn = psycopg2.connect(url)
    try:
        cursor = conn.cursor()
        print(f'DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = \'{args.role}\') THEN '
              f'CREATE ROLE "{args.role}" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS; END IF; END $$;')
        print(viewer_role_sql(args.role, cursor))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
