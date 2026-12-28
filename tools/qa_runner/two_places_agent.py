"""The agent as its `main.py` starts it, with a node that listens at one address and dials the ones it is told.

The agent passes neither to its node (``logic/runtime/node_fold.py``): a node without them listens everywhere, so its
code carries no address, and dials the production canonicals. For ``two_places.py`` only.

    PLACE_LISTEN=10.77.0.2:4242 PLACE_DIALS=10.77.0.1:4242 python two_places_agent.py PATH/TO/main.py --adapter api
"""

import functools
import os
import runpy
import sys
from pathlib import Path

import ciris_server  # type: ignore[import-not-found, import-untyped, unused-ignore]


def main() -> None:
    dials = [a for a in os.environ["PLACE_DIALS"].split(",") if a]
    ciris_server.serve_with_python_adapter = functools.partial(
        ciris_server.serve_with_python_adapter, listen=os.environ["PLACE_LISTEN"], bootstrap=dials
    )
    del sys.argv[0]
    main_py = Path(sys.argv[0]).resolve()
    sys.path[0] = str(main_py.parent)  # as `python main.py` has it
    runpy.run_path(str(main_py), run_name="__main__")


if __name__ == "__main__":
    main()
