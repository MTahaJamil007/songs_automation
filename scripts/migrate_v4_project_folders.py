import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = PROJECT_ROOT / "backend"
sys.path.insert(0, str(BACKEND_DIR))

import database


if __name__ == "__main__":
    database.init_db()
    database.migrate_existing_project_folders()
    print("V4 project folder migration complete.")
