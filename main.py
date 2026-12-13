from app.api import create_app
from app.config import BASE_DIR, settings

app = create_app()

__all__ = ["BASE_DIR", "app", "settings"]
