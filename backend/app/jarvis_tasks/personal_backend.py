"""Gracefully stop the personal API/pool when the owning host requests it."""
import asyncio
from copy import deepcopy
import sys
from pathlib import Path
import uvicorn
from uvicorn.config import LOGGING_CONFIG


def log_config() -> dict:
    """Uvicorn's own lines get a timestamp too, so the debug tools can place every line in time."""
    config = deepcopy(LOGGING_CONFIG)
    config["formatters"]["default"]["fmt"] = "%(asctime)s %(levelprefix)s %(message)s"
    config["formatters"]["access"]["fmt"] = '%(asctime)s %(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s'
    return config


async def run():
    stop_file = Path(sys.argv[1])
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 8000  # a test instance runs on its own port
    server = uvicorn.Server(uvicorn.Config("app.main:app", host="127.0.0.1", port=port, log_level="info",
                                           log_config=log_config()))

    async def watch():
        while not server.should_exit:
            if stop_file.exists():
                server.should_exit = True
                return
            await asyncio.sleep(.2)

    watcher = asyncio.create_task(watch())
    try:
        await server.serve()
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(run())
