"""What a host behind a gateway does: `file_host.py DIRECTORY PORT`."""

import sys
from pathlib import Path

import uvicorn
from demo_mcp import mcp

from mcp_plinth import FileLinks, report_crashes, use_files


def main() -> None:
    report_crashes()
    directory, port = sys.argv[1:]
    files = FileLinks(Path(directory), f"http://127.0.0.1:{port}")
    use_files(files)
    app = mcp.streamable_http_app(stateless_http=True)
    files.serve_in(app)
    uvicorn.run(app, port=int(port), log_level="warning")


main()
