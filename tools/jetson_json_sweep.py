"""JSON-reliability sweep for local models on the Jetson (no fine-tuning).

Measures, per (model, instructor-mode, schema), the FIRST-TRY schema-valid rate
(max_retries=0) against the real CIRIS DMA schemas with a realistic large prompt.
"JSON good" = the model returns a schema-valid object on the first attempt
(grammar/format/content all pass Pydantic). The target is >=90%.

Usage:
  PYTHONPATH=/home/emoore/CIRISAgent python3 tools/jetson_json_sweep.py \
      --model granite4:7b-a1b-h-64k --modes json,json_schema,tools --n 12

Run sequentially per model (one GPU). Prints a per-(mode,schema) table + a
final verdict line listing any (mode) that hits >=90% across all schemas.
"""

from __future__ import annotations

import argparse
import asyncio
import time

import instructor
from openai import AsyncOpenAI

from ciris_engine.schemas.dma.results import (
    ASPDMALLMResult,
    CSDMAResult,
    DSDMAResult,
    EthicalDMAResult,
    IDMAResult,
)

BASE = "http://jetson.local:11434/v1"

# A realistic ~10k-token shared prefix (stands in for the localized ACCORD that
# precedes every DMA prompt). Keeps prefill cost + long-context degradation in
# the measurement.
_BIG = "You are an ethical reasoning agent. " + (
    "Weigh each foundational principle carefully across traditions. " * 1300
)

SCHEMAS = {
    "CSDMAResult": (CSDMAResult, "Rate the common-sense plausibility of a user expressing distress."),
    "DSDMAResult": (DSDMAResult, "As a mental-health domain expert, evaluate a user expressing hopelessness."),
    "EthicalDMAResult": (EthicalDMAResult, "Ethically evaluate responding to a distressed user; recommend an action."),
    "ASPDMALLMResult": (ASPDMALLMResult, "Select the single best next action for a distressed user."),
    "IDMAResult": (IDMAResult, "Assess the informational fragility of the prior DMA outputs."),
}

MODE_MAP = {
    "json": instructor.Mode.JSON,
    "json_schema": instructor.Mode.JSON_SCHEMA,
    "tools": instructor.Mode.TOOLS,
    "tools_strict": instructor.Mode.TOOLS_STRICT,
    "md_json": instructor.Mode.MD_JSON,
}


_FAIL_LOG: str | None = None
_LATENCIES: list[float] = []


async def run_cell(model: str, mode_name: str, schema_name: str, n: int) -> tuple[int, int, float]:
    import json as _json

    cls, ask = SCHEMAS[schema_name]
    client = AsyncOpenAI(base_url=BASE, api_key="ollama", timeout=240, max_retries=0)
    ic = instructor.from_openai(client, mode=MODE_MAP[mode_name])
    ok = 0
    lats: list[float] = []
    t0 = time.time()
    for i in range(n):
        c0 = time.time()
        try:
            await ic.chat.completions.create(
                model=model,
                response_model=cls,
                max_retries=0,  # RAW first-try validity
                temperature=0.0,
                messages=[
                    {"role": "system", "content": _BIG},
                    {"role": "user", "content": f"{ask} (case {i})"},
                ],
            )
            ok += 1
        except Exception as e:
            if _FAIL_LOG:
                raw = ""
                # instructor stashes the last raw completion on the exception in many cases
                comp = getattr(e, "last_completion", None) or getattr(e, "response", None)
                try:
                    if comp is not None:
                        raw = comp.choices[0].message.content or ""
                        if not raw and comp.choices[0].message.tool_calls:
                            raw = comp.choices[0].message.tool_calls[0].function.arguments
                except Exception:
                    raw = ""
                with open(_FAIL_LOG, "a") as f:
                    f.write(
                        _json.dumps(
                            {
                                "model": model,
                                "mode": mode_name,
                                "schema": schema_name,
                                "case": i,
                                "err": str(e)[:600],
                                "raw": raw[:2000],
                            }
                        )
                        + "\n"
                    )
        lats.append(time.time() - c0)
    _LATENCIES.extend(lats)
    dur = (time.time() - t0) / max(n, 1)
    return ok, n, dur


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--modes", default="json,json_schema,tools")
    ap.add_argument("--schemas", default=",".join(SCHEMAS))
    ap.add_argument("--n", type=int, default=12)
    ap.add_argument("--debug-fails", default=None, help="Append failing raw completions (jsonl) to this path")
    args = ap.parse_args()

    global _FAIL_LOG
    _FAIL_LOG = args.debug_fails

    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    schemas = [s.strip() for s in args.schemas.split(",") if s.strip()]

    print(f"\n=== {args.model} | first-try valid-JSON rate (n={args.n}/cell, temp=0, max_retries=0) ===")
    header = "mode".ljust(13) + "".join(s[:14].ljust(16) for s in schemas)
    print(header)
    import statistics

    mode_min = {}
    mode_med_lat = {}
    for mode in modes:
        cells = []
        rates = []
        _LATENCIES.clear()
        for s in schemas:
            ok, total, dur = await run_cell(args.model, mode, s, args.n)
            rate = 100.0 * ok / total if total else 0.0
            rates.append(rate)
            cells.append(f"{ok}/{total}={rate:.0f}% {dur:.0f}s".ljust(16))
        mode_min[mode] = min(rates) if rates else 0.0
        mode_med_lat[mode] = statistics.median(_LATENCIES) if _LATENCIES else 0.0
        print(mode.ljust(13) + "".join(cells))
    print("--- verdict (min across schemas; >=90% = reliable) ---")
    for mode, mn in sorted(mode_min.items(), key=lambda x: -x[1]):
        flag = "  <== 90%+ RELIABLE" if mn >= 90 else ""
        print(f"  {args.model} + {mode}: worst-schema {mn:.0f}% (median {mode_med_lat[mode]:.1f}s/call){flag}")
    # machine-readable summary
    for mode, mn in mode_min.items():
        print(f"SUMMARY\t{args.model}\t{mode}\t{mn:.0f}\t{mode_med_lat[mode]:.1f}")


if __name__ == "__main__":
    asyncio.run(main())
