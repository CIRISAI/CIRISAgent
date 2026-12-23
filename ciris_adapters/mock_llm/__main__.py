"""``python -m ciris_adapters.mock_llm``: the mock LLM server by itself, for an agent started as a black box.

It prints its base URL and serves until it is stopped. Give the agent that URL as an OpenAI-compatible provider, or
start the agent with ``--mock-llm`` and ``MOCK_LLM_URL``. The other settings come from the environment (README.md).
"""

import argparse
import logging

from .schemas import MockLLMConfig
from .server import MockLLMServer


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m ciris_adapters.mock_llm", description="Run the mock LLM server.")
    parser.add_argument("--port", type=int, default=0, help="port on 127.0.0.1 (default: any free one)")
    port = parser.parse_args().port

    logging.basicConfig(level=logging.WARNING)
    server = MockLLMServer(MockLLMConfig.from_env(), port=port)
    print(server.base_url, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()


if __name__ == "__main__":
    main()
