import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# Read at import time by agent.py / ledger.py. No sidecar is contacted: the tests never
# start the app's lifespan, and they replace the three calls that would reach Dapr.
os.environ["AI_SRE_ENGINE"] = "dapr"
os.environ["GITHUB_REPO"] = "acme/checkout"
os.environ["LEDGER_PATH"] = str(Path(tempfile.mkdtemp(prefix="ai-sre-test-")) / "ledger.db")
