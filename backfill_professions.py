import os

import mysql.connector
from dotenv import load_dotenv

load_dotenv()


def db_config():
    return {
        "host": os.environ.get("MYSQL_HOST", "localhost"),
        "user": os.environ.get("MYSQL_USER", "root"),
        "password": os.environ.get("MYSQL_PASSWORD", ""),
        "database": os.environ.get("MYSQL_DATABASE", "nestlink"),
    }


def main():
    db = mysql.connector.connect(**db_config())
    cur = db.cursor()
    try:
        cur.execute(
            """
            UPDATE profiles
            SET profession = ELT(1 + FLOOR(RAND() * 8),
              'Doctor','Engineer','Designer','Teacher',
              'Lawyer','Analyst','Nurse','Developer')
            WHERE profession IS NULL OR TRIM(COALESCE(profession, '')) = ''
            """
        )
        db.commit()
        print(f"Backfilled profession for {cur.rowcount} profile rows.")
    finally:
        cur.close()
        db.close()


if __name__ == "__main__":
    main()
