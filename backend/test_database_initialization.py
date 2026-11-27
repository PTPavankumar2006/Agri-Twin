import tempfile
import unittest
from pathlib import Path

import database.db as db


class DatabaseInitializationTest(unittest.TestCase):
    def test_initialization_does_not_seed_demo_account_or_farm(self):
        original_dir = db.DB_DIR
        original_path = db.DB_PATH

        with tempfile.TemporaryDirectory() as temp_dir:
            db.DB_DIR = Path(temp_dir)
            db.DB_PATH = db.DB_DIR / "agritwin.db"
            try:
                db.init_db()
                conn = db.get_db_connection()
                try:
                    farmer_count = conn.execute(
                        "SELECT COUNT(*) AS count FROM farmers"
                    ).fetchone()["count"]
                    farm_count = conn.execute(
                        "SELECT COUNT(*) AS count FROM farms"
                    ).fetchone()["count"]
                finally:
                    conn.close()

                self.assertEqual(farmer_count, 0)
                self.assertEqual(farm_count, 0)
            finally:
                db.DB_DIR = original_dir
                db.DB_PATH = original_path


if __name__ == "__main__":
    unittest.main()
