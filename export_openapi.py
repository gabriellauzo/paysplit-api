"""Writes openapi.json. Run: python export_openapi.py (needs JWT_SECRET in .env)"""
import json
from main import app

with open("openapi.json", "w") as f:
    json.dump(app.openapi(), f, indent=2)
print("openapi.json written")