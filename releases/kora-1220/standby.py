"""Temporary scheduler. Defer maintenance and label scans until the final owner."""
import sys, os
from pathlib import Path
from build import HERE

sys.path[:0]=[os.getcwd(),str(HERE.parent/'context-budget-20261126')]
from app import live_reply_worker as worker, business_labels
import worker_bootstrap

# Inbound processing, scheduling, lock acquisition, shutdown and heartbeat are
# unchanged. Do not start new long BI/label jobs during this short handoff.
worker.reporting_tick=lambda standalone=False: None
worker.maintenance_tick=lambda *args: None
business_labels.tick=lambda factory: None
business_labels.process_sync=lambda factory: None
worker_bootstrap.main()

