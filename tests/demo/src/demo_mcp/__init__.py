from .client import DemoClient, Settings
from .operations import server

__all__ = ["DemoClient", "Settings", "client_var", "main", "mcp"]

mcp = server.build()
client_var = server.client_var
main = server.main
