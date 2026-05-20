#!/bin/bash
# Launcher for scheduled runs (Windows Task Scheduler / cron). Passes any
# arguments straight through, e.g. `run.sh scan` or `run.sh upcoming`.
cd "$(dirname "$0")" && uv run sub_tracker.py "$@"
