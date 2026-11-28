"""Entrypoint for Condense / containers:  python main.py

Env: PORT (default 8080), SOURCE (http | kafka | sim), plus the KAFKA_*, DATABASE_URL, CORS_ORIGINS variables
(see .env.example).
"""
import os

import uvicorn

from app.main import app

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8080")))
