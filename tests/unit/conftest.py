"""The unit tests need neither a PBX nor root: python3 -m pytest tests/unit"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for folder in ("Ansible/files/callcontrol", "Ansible/files/alerting", "tests/unit"):
    sys.path.insert(0, str(ROOT / folder))
