"""Run the server: `uv run python -m blenku` (see ../run.sh)."""
import uvicorn

from .app import Config, create_app

config = Config.from_env()
# proxy headers: behind Railway's edge the scheme is https and the client IP is forwarded
uvicorn.run(create_app(config), host=config.host, port=config.port, log_level="info",
            proxy_headers=True, forwarded_allow_ips="*")
