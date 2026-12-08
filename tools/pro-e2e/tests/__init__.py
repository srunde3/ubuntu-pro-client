import os
from pathlib import Path

# The MCP server refuses to load without a checkout to serve, and test
# modules import it. Serve this repository's checkout; a test that needs
# another serves it with the serve_checkout fixture.
os.environ["UBUNTU_PRO_CLIENT_REPO"] = str(Path(__file__).resolve().parents[3])
