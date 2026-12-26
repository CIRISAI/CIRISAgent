"""Write the description of the agent's interface to a file, for the release: write_openapi.py <file>.

Run with the Python the wheel is installed in, so that it says what that wheel serves. What the node serves under
/v1 beside it (chat, contacts, sign-in) is described by CIRISServer's own releases.
"""

import json
import sys
from pathlib import Path


def main(target: str) -> int:
    from ciris_engine.constants import CIRIS_VERSION
    from ciris_engine.logic.adapters.api.app import create_app

    description = create_app().openapi()
    if description["info"]["version"] != CIRIS_VERSION:
        print(f"it says version {description['info']['version']}, the package is {CIRIS_VERSION}")
        return 1
    Path(target).write_text(json.dumps(description, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"{len(description['paths'])} paths of {CIRIS_VERSION} in {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
