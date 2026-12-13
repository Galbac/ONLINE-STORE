"""Run from the repository root: poetry run python -m scripts.run_one_c_bridge."""

import uvicorn

from source.api.one_c_bridge import create_one_c_bridge_app


if __name__ == "__main__":
    uvicorn.run(create_one_c_bridge_app(), host="127.0.0.1", port=8010)
