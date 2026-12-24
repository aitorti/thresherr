"""Legacy DB-backed worker loop retired in Phase 2.

Use worker_agent.py (HTTP worker agent, no database access).
"""
from worker_agent import main

if __name__ == "__main__":
    main()
