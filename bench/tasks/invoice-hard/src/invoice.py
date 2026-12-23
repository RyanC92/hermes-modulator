"""invoice.py — invoice engine (starter, partially broken).

Modules:
  money: cents rounding helpers
  tax:   regional tax tables
  lines: invoice line items + totals
  store: in-memory invoice repository
  api:   public facade used by tests / grader
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
