"""Regenerate ciris_adapters/ciris_accord_metrics/schemas/trace_format_v4_1_0.json from the enforced egress schema.

The current label is 4.1.0 (where a model call went, and keyed digests of written text below full_traces). Frozen are 4.0.0 (agent 3.0's trace schema version 4: the two evaluators' members, RATCHET crc-v1e section 1); 3.3.0 (the three conscience shards' verdicts in CONSCIENCE_RESULT), 3.2.0 (the action chain and the amendment commitment in ``authz``; vendored by persist v62.0.2) and 3.1.1 (2.23.2: the context_manifest's ``facts``). Every definition is closed, so a member an
earlier file lacks needs a new label: an admitter selects the pinned schema by it (CC 3.1.5). Shipped files are
frozen: trace_format_v3_1_0.json is the v2.23.0 bytes, trace_format_v3_1_1.json the v2.24.2 bytes and trace_format_v3_2_0.json the bytes persist v62.0.2 vendors, each pinned by sha256 and never regenerated.

The LlmCallData and ContextManifest definitions (and every event's egress_alterations member) come from
egress_schema.json_schema_for, so the published trace format is what egress enforces. The envelope comes from the
2.7.0 file, corrected against the 3.0.0-era wire (FSD/TRACE_WIRE_FORMAT.md §0). The test
test_context_manifest_trace.py compares the committed file to this generator.

    python3 tools/dev/gen_trace_format_schema.py          # write
    python3 tools/dev/gen_trace_format_schema.py --check  # exit 1 if the committed file differs
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

SCHEMAS = ROOT / "ciris_adapters" / "ciris_accord_metrics" / "schemas"
SOURCE = SCHEMAS / "trace_format_v2_7_0.json"
TARGET = SCHEMAS / "trace_format_v4_1_0.json"


def build() -> dict:
    from ciris_adapters.ciris_accord_metrics import egress_schema as e
    from ciris_adapters.ciris_accord_metrics.services import AccordMetricsService

    d = json.loads(SOURCE.read_text(encoding="utf-8"))
    d["$id"] = "https://ciris.ai/schemas/trace_format_v4.1.0.json"
    d["title"] = "CIRIS Reasoning Trace v4.1.0"
    d["description"] = (
        "Complete reasoning trace from the CIRIS H3ERE pipeline (FSD/TRACE_WIRE_FORMAT.md). 3.1.0 adds the "
        "LLM_CALL context_manifest member (§5.10.1); 3.1.1 adds its `facts`; 3.2.0 adds the action chain (stage digests, effect references, parameter sources, the boot record) and the amendment commitment in `authz`; 3.3.0 adds the three conscience shards' verdicts (IRIS-V, IRIS-G, IRIS-F) in CONSCIENCE_RESULT; 4.0.0 (agent 3.0, two evaluators) replaces DMA_RESULTS and IDMA_RESULT with PDMA's and IDMA's flat members, drops csdma, dsdma and the k_eff family, and adds iris_v_failed, iris_g_failed and iris_f_failed, iris_f.draft_declines, and ACTION_RESULT's requester_kind (owner | other | none), requester_id (the per-agent pseudonym of the verified requester), benefit_exchanged, and policy_version with the four context-manifest facts taken over the thought's model calls, all at generic; agent_version, verify_version and ASPDMA evaluation_time_ms are at generic. RATCHET crc-v1e section 8 adds, inside 4.0.0: a context-manifest segment's output_of (the call_ids whose model output a dma_output, draft or conscience_feedback segment holds); ACTION_RESULT's manifest_digest_alg, call_manifest_digests and thought_manifests_digest, and on a thought that ended its task task_thought_ids, task_thought_manifests, task_policy_digests and task_manifests_digest; CONSCIENCE_RESULT's verdict_read_stages and verdict_read_calls; the last nine at generic. The RATCHET review of CIRISAgent#1464 adds, inside 4.0.0: VERB_SECOND_PASS_RESULT.verb_specific_data's conversion_reason at generic (closed set: empty_content), on the code-only SPEAK second pass that turns a SPEAK with no reply text into a PONDER before review (verb speak, original_action speak, final_action ponder). RATCHET crc-v1e section 10 adds, inside 4.0.0: ACTION_RESULT's accord_manifest_sha256, template_manifest_sha256 and reasoning_manifest_sha256 at generic (the sha256 of each manifest the agent loaded, emitted by agent 3.0 without a check; the reasoning manifest is unsigned until CIRISAgent#1410), the context manifest's reasoning_manifest_sha256, and ACTION_RESULT's profile_in_force_sha256 at generic (the identity profile in force when the thought's context was gathered; absent when none was) and profile_in_force_status at generic, required (verified | contested | unanchored | mismatch | not_loaded: that thought's profile check, so an absent digest is always explained). 4.1.0 adds LLM_CALL.model_location at generic, required (this_device | own_network | hosted: where the address the agent called is, not what stands behind it), and ACTION_RESULT.digest_key at full_traces. Below full_traces a member marked x-ciris-keyed-below-full is made under a key, and its value begins with hmac: (always; unless_published: a segment's digests are plain when its text is published; unless_test_run: channel_id is as it is when run_kind is qa, battery or mock); at full_traces it is plain. A digest there is hmac: and the 64 lowercase hex characters of HMAC-SHA256(task key, plain digest as its 64 lowercase hex characters); a call id (call_id, output_of, verdict_read_calls) is hmac: and the first 32 hex characters of HMAC-SHA256(task key, call| and the plain call id). The task key is 32 bytes, one per agent and task, and digest_key is it in hex. channel_id is hmac: and 32 hex characters under a secret of the agent. Published text: a segment without derived_from whose kind is stage_instruction (but not segment_id instr:wa_approval or instr:action_under_review), schema_instruction, accord, identity_base, amendment, guidance or pipeline_position, or rule with provenance amendment. Below full_traces a plain digest on any other segment is a fault; a keyed one is never a fault. prompt_hash, a stub's digest and an alteration's sha256 are at full_traces only. The names in parameter_sources are the action's fields and the parameters the tool declares; others are parameters.undeclared_<n>. CC 3.1.5. Stamped by lens-core at seal time from server 0.6 / persist "
        "v62.0; the LlmCallData and ContextManifest definitions are generated from the egress schema "
        "(tools/dev/gen_trace_format_schema.py) and compared to it by test."
    )
    d["properties"]["trace_schema_version"] = {
        "type": "string",
        "const": AccordMetricsService.TRACE_FORMAT_VERSION,
        "description": "Stamped by lens-core at seal time",
    }
    # The format declares itself (CC 3.1.5): an admitter selects this pinned file by the signed
    # deployment_profile.trace_format_version and validates the whole trace against it. run_kind is NOT a member
    # here: it is in every component's signed data (agreed with CIRISPersist, 2026-12-01).
    d["properties"]["deployment_profile"] = {"$ref": "#/definitions/DeploymentProfile"}
    if "deployment_profile" not in d["required"]:
        d["required"].append("deployment_profile")
    d["definitions"]["DeploymentProfile"] = {
        "type": "object",
        "description": (
            "The agent-supplied deployment_profile block of the signed envelope (FSD §3.2) plus "
            "trace_format_version, which names this contract on the wire."
        ),
        "additionalProperties": False,
        "required": [*AccordMetricsService.DEPLOYMENT_PROFILE_MEMBERS, "trace_format_version"],
        "properties": {
            "agent_role": {"type": "string"},
            "agent_template": {"type": "string"},
            "deployment_domain": {"type": "string"},
            "deployment_type": {"type": "string", "description": "The operator's declared value (free-form)"},
            "deployment_region": {"type": ["string", "null"]},
            "deployment_trust_mode": {"type": "string"},
            "trace_format_version": {"type": "string", "const": AccordMetricsService.TRACE_FORMAT_VERSION},
        },
    }
    # The sealed trace carries no signature members: the row statement that holds it is the signature, and an
    # admitter refuses a trace that carries one (server 0.6 / persist v62). The 2.7.0 envelope listed two.
    signature_members = ["signature", "signature_key_id", "signature_ml_dsa_65", "pubkey_ml_dsa_65", "pqc_key_id"]
    for member in signature_members:
        d["properties"].pop(member, None)
    d["not"] = {"anyOf": [{"required": [member]} for member in signature_members]}
    components = d["properties"]["components"]
    components.pop("maxItems", None)
    components["description"] = "Ordered reasoning components (one per captured event; LLM_CALL repeats per provider call)"
    d["properties"]["trace_id"] = {
        "type": "string",
        "minLength": 1,
        "description": "Trace identifier, assigned by the substrate at seal time",
    }
    tc = d["definitions"]["TraceComponent"]["properties"]
    tc["event_type"]["enum"] = [k for k in AccordMetricsService.EVENT_TO_COMPONENT if not k.startswith("ReasoningEvent.")]
    tc["component_type"]["enum"] = sorted(set(AccordMetricsService.EVENT_TO_COMPONENT.values()))
    tc["agent_id_hash"] = {
        "type": "string",
        "description": "sha256(signer pubkey)[:16], denormalized from the envelope; MUST equal the trace's",
    }
    # Every event's data definition is generated from the enforced egress schema (closed: additionalProperties
    # false), so each carries run_kind and egress_alterations and nothing egress would not ship. The 2.7.0
    # hand-written definitions are replaced, not kept beside them.
    for stale in [k for k in d["definitions"] if k.endswith("Data") or k.endswith("Result")]:
        del d["definitions"][stale]
    run_kind_ref = {"$ref": "#/definitions/RunKind", "x-ciris-min-level": "generic"}
    d["definitions"]["RunKind"] = {
        "type": "string",
        "enum": list(e.RUN_KIND_VALUES),
        "description": "CC 3.1.5 run_kind, in every component's signed data; mock is refused at federation admission",
    }
    d["definitions"]["EgressAlterations"] = e.json_schema_for({"egress_alterations": e.ALTERATIONS_SPEC})["properties"][
        "egress_alterations"
    ]
    branches = []
    for event_type in sorted(e.EVENT_SCHEMAS):
        name = "".join(part.capitalize() for part in event_type.split("_")) + "Data"
        data = e.json_schema_for(e.EVENT_SCHEMAS[event_type])
        if "context_manifest" in data["properties"]:
            cm = data["properties"].pop("context_manifest")
            cm_def = {k: v for k, v in cm.items() if k not in ("type", "x-ciris-min-level")}
            cm_def["type"] = "object"
            d["definitions"]["ContextManifest"] = cm_def
            data["properties"]["context_manifest"] = {
                "$ref": "#/definitions/ContextManifest",
                "x-ciris-min-level": "detailed",
            }
        data["properties"]["run_kind"] = run_kind_ref
        data["properties"]["egress_alterations"] = {
            "$ref": "#/definitions/EgressAlterations",
            "x-ciris-min-level": "generic",
        }
        # Assigned by the substrate at seal time (lens-core since 2.7.9), not by the emitter, so it is not in the
        # egress schema: which attempt of this event type the component is, within its thought.
        data["properties"]["attempt_index"] = {
            "type": "integer",
            "minimum": 0,
            "description": "Substrate-assigned at seal: the component's attempt number for its event type",
            "x-ciris-min-level": "generic",
        }
        data["required"] = ["run_kind", *sorted(k for k, spec in e.EVENT_SCHEMAS[event_type].items() if spec.required)]
        d["definitions"][name] = data
        branches.append(
            {
                "if": {"properties": {"event_type": {"const": event_type}}, "required": ["event_type"]},
                "then": {"properties": {"data": {"$ref": f"#/definitions/{name}"}}},
            }
        )
    d["definitions"]["TraceComponent"]["allOf"] = branches
    d["definitions"]["TraceComponent"]["properties"]["data"]["description"] = (
        "Component data, by event_type (the <Event>Data definitions); signed (FSD §8)"
    )
    return d


def render() -> str:
    return json.dumps(build(), indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    text = render()
    if "--check" in sys.argv:
        current = TARGET.read_text(encoding="utf-8") if TARGET.exists() else ""
        if current != text:
            print(f"{TARGET.relative_to(ROOT)} is stale: run python3 tools/dev/gen_trace_format_schema.py")
            return 1
        return 0
    TARGET.write_text(text, encoding="utf-8")
    print(f"wrote {TARGET.relative_to(ROOT)} ({len(text)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
