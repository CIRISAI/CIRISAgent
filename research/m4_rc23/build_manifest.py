"""Build the research-override manifest that runs the CC 1.0-rc23 ethics text on an engine whose signed text is rc12.

The rc23 text (CIRISAgent feat/ethics-text-rc23) is unsigned, so an engine that ships it does not boot. This
manifest swaps the three accord slots in memory on an engine with signed text (FSD/RESEARCH_PROMPT_OVERRIDES.md):
accord.localized, accord.polyglot_compressed, accord.polyglot_full (polyglot + the engine's own platform guide,
composed as constants._compose_full_text does). Run from the engine checkout the arm uses:

    PYTHONPATH=. python3 research/m4_rc23/build_manifest.py <rc23 checkout> > research/m4_rc23/manifest.json
"""

import json
import sys
from pathlib import Path

from ciris_engine.logic.utils import constants
from ciris_engine.logic.utils.research_overrides import compute_residue_digest

src = Path(sys.argv[1]) / "ciris_engine" / "data"
read = lambda p: p.read_text(encoding="utf-8")  # noqa: E731
polyglot = read(src / "constitution_ethics_1.3_POLYGLOT.txt")
guide = constants._load_platform_guide(constants._GUIDE_BASE_PATH)
manifest = {
    "manifest_version": "1",
    "experiment_id": "m4-rc23-ethics-text",
    "condition": "b",
    "base_locale": "en",
    "mode": "additive",
    "residue_digest": compute_residue_digest(),
    "overrides": {
        "corpus": {
            "accord.localized": read(src / "localized" / "constitution_ethics_1.3_en.txt"),
            "accord.polyglot_compressed": read(src / "constitution_ethics_1.3_POLYGLOT_compressed.txt"),
            "accord.polyglot_full": polyglot + ("\n\n---\n\n" + guide if guide else ""),
        }
    },
}
print(json.dumps(manifest, indent=2, ensure_ascii=False))
