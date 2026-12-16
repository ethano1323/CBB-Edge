"""Fail fast with a clear message if a file didn't upload."""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NEED = ["index.html", "requirements.txt", "scripts/common.py", "scripts/sources.py", "scripts/ratings.py",
        "scripts/model.py", "scripts/history.py", "scripts/fit_model.py", "scripts/build_data.py",
        ".github/workflows/update-data.yml"]
missing = [f for f in NEED if not os.path.exists(os.path.join(ROOT, f))]
if missing:
    print("Missing files (upload them keeping the folders):", ", ".join(missing))
    sys.exit(1)
os.makedirs(os.path.join(ROOT, "data", "hist"), exist_ok=True)
print("Layout OK")
