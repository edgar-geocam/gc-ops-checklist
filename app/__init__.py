"""GeoCam BPMN app — server-side modules.

Path constants live here so every other module can import them without a
circular dependency through server.py."""

from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
DB_PATH = APP_DIR / "bpmn.db"
STATIC_DIR = APP_DIR
TEMPLATES_DIR = APP_DIR / "templates"
PROJECTS_DIR = APP_DIR / "projects"
UPLOADS_DIR = APP_DIR / "uploads"
