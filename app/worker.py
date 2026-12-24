"""Compatibility entrypoint for the worker command.

Forwards to worker_agent.py (HTTP worker agent, no database access).
"""
from worker_agent import main

if __name__ == "__main__":
    main()
