"""Entrypoint for Condense / containers:  python main.py

Env: PORT (default 8080), SOURCE (http | kafka | sim), BASE_PATH (optional, see app/prefix.py), plus the KAFKA_*,
DATABASE_URL and CORS_ORIGINS variables (see .env.example).
"""
import os

import uvicorn

from app.main import app as fleet_app
from app.prefix import StripPrefix

app = StripPrefix(fleet_app, os.getenv("BASE_PATH", ""))

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8080")))
