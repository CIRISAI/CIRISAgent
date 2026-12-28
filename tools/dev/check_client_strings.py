#!/usr/bin/env python3
"""Every string the pinned ciris-client asks for must be in the agent's bundle.

The app does not load strings from the client library. It reads
``ciris_engine/data/localized/{lang}.json`` and its apps/ mirrors, so a key the
client adds renders raw until it is merged here. check_localization_sync.py
can't see that: its reference check scans commonMain Kotlin, which moved to
CIRISClient. 2.19.0 and 2.19.1 shipped 417 raw keys on every platform, including
every device-claim screen ("nav.surface.owned_agents", "mobile.owned_agents_claim").

This reads the client's published ``ciris-client-<pin>-localization.zip``, the
same pin requirements.txt holds (CIRIS_CLIENT_VERSION / CIRIS_CLIENT_RELEASE_TAG
override it, as in tools/fetch_client_artifacts.py).

    python tools/dev/check_client_strings.py                  # check: exit 1 on a missing key or another English text
    python tools/dev/check_client_strings.py --since 0.7.0    # a new pin: add what's missing, take what was reworded
    python tools/dev/check_client_strings.py --merge          # add what's missing only, every locale

``--since`` names the release the new pin replaces. It takes a text the client
reworded since then, and in every locale a key whose English differs: up to
3.1.0 only additions were taken, so the setup went on saying "Leave blank to use
the provider's default" for a model name it no longer accepts blank.
``prompts.*`` is skipped: the prompts are the agent's own, not the client's.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Dict, List, Set

ROOT = Path(__file__).resolve().parents[2]
BUNDLE = ROOT / "ciris_engine" / "data" / "localized"
MIRRORS = [
    ROOT / "apps" / "android" / "src" / "main" / "assets" / "localization",
    ROOT / "apps" / "ios" / "iosApp" / "localization",
    ROOT / "apps" / "ios" / "Resources" / "app" / "localization",
]
REPO = "CIRISAI/CIRISClient"
#: Top-level sections the agent owns outright.
AGENT_OWNED = ("prompts", "_meta")
#: Engine strings the agent retired. The client's zip mirrors an older agent bundle whole, so it still lists them;
#: no client source reads them (CIRISClient 254a4795, 2026-12-04: no reference in Kotlin, Swift or Python), and the
#: engine no longer does. Exact keys only: a key the client really asks for must still fail this check. Drop an
#: entry once a client release no longer carries it.
AGENT_RETIRED = frozenset(
    {
        "conscience.ponder_concern_forget_scope",
        "conscience.ponder_concern_high_stakes",
        "conscience.ponder_concern_memorize_scope",
        "conscience.ponder_concern_speak_confidence",
        "conscience.ponder_concern_speak_harm",
        "conscience.ponder_concern_tool_confidence",
        "conscience.ponder_concern_tool_requires_wa",
        "conscience.retry_alternatives_header",
        "conscience.retry_uncertainties_label",
        "handlers.idma_fragility_warning",
        "handlers.idma_label_effective_source_count",
        "handlers.idma_label_raw_source_count",
        "handlers.idma_label_reasoning_state",
        "handlers.idma_label_recommended_recovery",
        "handlers.idma_label_safety_margin",
        "handlers.idma_label_shared_bottlenecks",
        "handlers.idma_label_source_overlap",
        "handlers.idma_label_source_types",
        "handlers.idma_label_sources",
        "handlers.idma_label_state_confidence",
        "handlers.idma_label_top_overlap_drivers",
        "handlers.idma_label_unknown",
        "handlers.idma_scientific_mapping",
        "handlers.idma_summary_header",
        # The wallet adapter's tool strings, read only by its tool service (get_string). The adapter is removed
        # for now; at CIRISClient v0.6.9 no Kotlin, Swift or Python source reads any `adapters.wallet.*` key. The
        # client's own wallet screen strings (`mobile.wallet_*`, `nav.surface.wallet`) need no entry here: the
        # pinned client (0.7.1) no longer defines or reads them, so nothing adds them back.
        "adapters.wallet.currency_etb",
        "adapters.wallet.currency_kes",
        "adapters.wallet.currency_mapping",
        "adapters.wallet.currency_ngn",
        "adapters.wallet.currency_usdc",
        "adapters.wallet.dma_ethical",
        "adapters.wallet.dma_when_not",
        "adapters.wallet.error_invalid_address",
        "adapters.wallet.error_invalid_amount",
        "adapters.wallet.error_missing_params",
        "adapters.wallet.error_no_provider",
        "adapters.wallet.error_no_signing",
        "adapters.wallet.error_unsupported_currency",
        "adapters.wallet.error_wallet_not_init",
        "adapters.wallet.gotcha_attestation",
        "adapters.wallet.gotcha_irreversible",
        "adapters.wallet.gotcha_verify",
        "adapters.wallet.recipient_crypto",
        "adapters.wallet.recipient_ethiopian",
        "adapters.wallet.recipient_kenyan",
        "adapters.wallet.request_crypto_note",
        "adapters.wallet.request_detail",
        "adapters.wallet.request_dma",
        "adapters.wallet.request_fiat_note",
        "adapters.wallet.request_gotcha",
        "adapters.wallet.request_quick_start",
        "adapters.wallet.request_returns",
        "adapters.wallet.request_use_cases",
        "adapters.wallet.send_detail",
        "adapters.wallet.send_quick_start",
        "adapters.wallet.spending_attestation",
        "adapters.wallet.spending_daily",
        "adapters.wallet.spending_per_tx",
        "adapters.wallet.spending_session",
        "adapters.wallet.statement_balance",
        "adapters.wallet.statement_detail",
        "adapters.wallet.statement_dma",
        "adapters.wallet.statement_history",
        "adapters.wallet.statement_privacy",
        "adapters.wallet.statement_provider_select",
        "adapters.wallet.statement_quick_start",
        "adapters.wallet.tool_request_desc",
        "adapters.wallet.tool_send_desc",
        "adapters.wallet.tool_statement_desc",
        "adapters.wallet.tx_flow",
    }
)


def flatten(tree: Dict[str, object], prefix: str = "") -> Dict[str, object]:
    out: Dict[str, object] = {}
    for key, value in tree.items():
        name = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            out.update(flatten(value, name))
        else:
            out[name] = value
    return out


def missing_keys(client: Dict[str, object], bundle: Dict[str, object]) -> List[str]:
    """Keys the client defines and the bundle doesn't, agent-owned sections aside."""
    have = flatten(bundle)
    return sorted(
        k for k in flatten(client) if k not in have and k.split(".")[0] not in AGENT_OWNED and k not in AGENT_RETIRED
    )


def merge_missing(client: Dict[str, object], bundle: Dict[str, object]) -> int:
    """Add the client's missing keys to `bundle` in place. Returns how many were added."""
    added = 0

    def walk(src: Dict[str, object], dst: Dict[str, object], prefix: str) -> None:
        nonlocal added
        for key, value in src.items():
            name = f"{prefix}.{key}" if prefix else key
            if (not prefix and key in AGENT_OWNED) or name in AGENT_RETIRED:
                continue
            if key not in dst:
                if isinstance(value, dict):
                    kept = {k: v for k, v in flatten(value, name).items() if k not in AGENT_RETIRED}
                    if len(kept) != len(flatten(value, name)):
                        dst[key] = {}
                        walk(value, dst[key], name)  # type: ignore[arg-type]
                        continue
                dst[key] = value
                added += len(flatten(value)) if isinstance(value, dict) else 1
            elif isinstance(value, dict) and isinstance(dst[key], dict):
                walk(value, dst[key], name)  # type: ignore[arg-type]

    walk(client, bundle, "")
    return added


#: With --overwrite, the client's text wins for every key it defines, except these: sections and keys the agent's own
#: code reads (get_string), whose text the client's zip only mirrors from an older agent bundle.
AGENT_READ_SECTIONS = ("conscience", "handlers")
AGENT_READ_KEYS = frozenset({"agent.completed_without_reply", "agent.restarted_stale_task"})


def agent_reads(name: str) -> bool:
    top = name.split(".")[0]
    return top in AGENT_OWNED or top in AGENT_READ_SECTIONS or name in AGENT_READ_KEYS


def put(dst: Dict[str, object], name: str, value: object) -> None:
    """Set the dotted key `name` in the nested `dst`."""
    parts = name.split(".")
    for part in parts[:-1]:
        nxt = dst.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            dst[part] = nxt
        dst = nxt
    dst[parts[-1]] = value


def worded_differently(client: Dict[str, object], bundle: Dict[str, object]) -> Dict[str, object]:
    """The client's text for every key both have and word differently, the agent's own and retired keys aside."""
    have = flatten(bundle)
    return {
        k: v
        for k, v in flatten(client).items()
        if k in have and have[k] != v and not agent_reads(k) and k not in AGENT_RETIRED
    }


def take_reworded(
    client: Dict[str, object], before: Dict[str, object], bundle: Dict[str, object], english: Set[str]
) -> int:
    """Take the client's text where it differs from `before` (the same locale in the release the new pin replaces) and
    for every key in `english` (worded differently in English, so its translation says the old thing). In place; returns
    how many. A translation that differs only because two lanes wrote it stays as it is."""
    old = flatten(before)
    taken = {k: v for k, v in worded_differently(client, bundle).items() if k in english or old.get(k) != v}
    for name, value in taken.items():
        put(bundle, name, value)
    return len(taken)


def overwrite_from_client(client: Dict[str, object], bundle: Dict[str, object]) -> Dict[str, int]:
    """Take the client's text for every key it defines, agent-read keys and retired keys aside. In place.

    Returns counts: added, overwritten, kept_agent (agent-read keys whose client text differs), unchanged.
    """
    counts = {"added": 0, "overwritten": 0, "kept_agent": 0, "unchanged": 0}
    have = flatten(bundle)
    for name, value in flatten(client).items():
        if name in AGENT_RETIRED:
            continue
        if agent_reads(name):
            if name in have and have[name] != value:
                counts["kept_agent"] += 1
            continue
        if name not in have:
            counts["added"] += 1
        elif have[name] != value:
            counts["overwritten"] += 1
        else:
            counts["unchanged"] += 1
            continue
        put(bundle, name, value)
    return counts


def copies_that_differ(names: List[str]) -> List[str]:
    """The files in apps/ that aren't the bundle's, byte for byte. A phone reads its own copy: a key that only the
    bundle has renders raw there, in whichever language it is missing (12-27: a test app with the texts of 0.8.0)."""
    return [
        str((mirror / name).relative_to(ROOT))
        for mirror in MIRRORS
        for name in names
        if not (mirror / name).is_file() or (mirror / name).read_bytes() != (BUNDLE / name).read_bytes()
    ]


def client_version() -> str:
    override = os.environ.get("CIRIS_CLIENT_VERSION", "").strip()
    if override:
        return override
    found = re.search(
        r"^ciris-client==([0-9.]+)", (ROOT / "requirements.txt").read_text(encoding="utf-8"), re.MULTILINE
    )
    if not found:
        raise SystemExit("no ciris-client pin in requirements.txt")
    return found.group(1)


def fetch_client_bundle(version: str, into: Path, tag: str = "") -> Path:
    tag = tag or os.environ.get("CIRIS_CLIENT_RELEASE_TAG", "").strip() or f"v{version}"
    subprocess.run(
        ["gh", "release", "download", tag, "--repo", REPO, "--pattern", "*-localization.zip", "--dir", str(into)],
        check=True,
    )
    with zipfile.ZipFile(next(into.glob("*-localization.zip"))) as archive:
        archive.extractall(into / "x")
    return into / "x" / "localization"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--merge", action="store_true", help="add missing keys to every locale and mirror")
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="the client's text wins for every key it defines (agent-read keys aside); implies --merge",
    )
    parser.add_argument(
        "--since",
        metavar="VERSION",
        default="",
        help="the client release the new pin replaces: also take what was reworded since; implies --merge",
    )
    args = parser.parse_args()
    if args.overwrite or args.since:
        args.merge = True

    version = client_version()
    with tempfile.TemporaryDirectory() as tmp:
        client_dir = fetch_client_bundle(version, Path(tmp))
        locales = sorted(p for p in client_dir.glob("*.json") if p.name != "manifest.json")
        total = reworded = 0
        tally: Dict[str, int] = {}
        before_dir = fetch_client_bundle(args.since, Path(tmp) / "before", f"v{args.since}") if args.since else None
        english = worded_differently(
            json.loads((client_dir / "en.json").read_text(encoding="utf-8")),
            json.loads((BUNDLE / "en.json").read_text(encoding="utf-8")),
        )
        for path in locales:
            client = json.loads(path.read_text(encoding="utf-8"))
            target = BUNDLE / path.name
            bundle = json.loads(target.read_text(encoding="utf-8"))
            if args.overwrite:
                counts = overwrite_from_client(client, bundle)
                if counts["added"] or counts["overwritten"]:
                    target.write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                for k, v in counts.items():
                    tally[k] = tally.get(k, 0) + v
                total += counts["added"] + counts["overwritten"]
                print(f"  {path.name}: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
            elif args.merge:
                added, taken = merge_missing(client, bundle), 0
                if before_dir is not None:
                    before = json.loads((before_dir / path.name).read_text(encoding="utf-8"))
                    taken = take_reworded(client, before, bundle, set(english))
                if added or taken:
                    target.write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                total += added
                reworded += taken
            else:
                total += len(missing_keys(client, bundle))
                if path.name == "en.json":
                    for key in missing_keys(client, bundle)[:20]:
                        print(f"  missing from en.json: {key}")
        if args.merge:
            for mirror in MIRRORS:
                for path in locales:
                    shutil.copyfile(BUNDLE / path.name, mirror / path.name)
            print(
                f"merged {total} key(s) from ciris-client {version} across {len(locales)} locale(s) and {len(MIRRORS)} mirror(s)"
            )
            if args.since:
                print(f"took {reworded} text(s) the client reworded since {args.since}")
            if tally:
                print("totals: " + ", ".join(f"{k} {v}" for k, v in tally.items()))
            return 0

    if total:
        print(
            f"FAIL: {total} key(s) in ciris-client {version} are missing from {BUNDLE.relative_to(ROOT)} "
            "(they render raw in the app). Fix: python tools/dev/check_client_strings.py --merge"
        )
    if english:
        for key, text in sorted(english.items()):
            print(f"  worded differently in en.json: {key}; the client says: {str(text)[:160]}")
        print(
            f"FAIL: {len(english)} English text(s) are not ciris-client {version}'s own, so the app says something its "
            "screens no longer do. Fix: python tools/dev/check_client_strings.py --since <the release this pin replaces>"
        )
    copies = copies_that_differ([path.name for path in locales])
    for name in copies[:20]:
        print(f"  not the bundle's own text: {name}")
    if copies:
        print(
            f"FAIL: {len(copies)} copy(ies) in apps/ differ from {BUNDLE.relative_to(ROOT)}: the phones read these, in every "
            "language. Fix: python tools/dev/check_client_strings.py --merge"
        )
    if total or english or copies:
        return 1
    print(f"OK: every ciris-client {version} string is in the bundle ({len(locales)} locales)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
