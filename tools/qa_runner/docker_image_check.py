"""The agent's Docker image, run the way a hosted agent runs: started, claimed from another machine, stopped, started again.

    python3 -m tools.qa_runner.docker_image_check --image ghcr.io/cirisai/ciris-agent:3.1.2-stable

Until 3.1.2 the image was built and pushed and never started before somebody deployed it. This starts it on a network
without internet and with the mock model, so no key is needed and nothing leaves the machine. The other machine is a
second container of the same image: its `ciris-server claim` is what CIRISManager runs.

Standard library only. Exit 0 when every check passed; each check is printed, and `--report` writes them as JSON.
"""

import argparse
import json
import subprocess
import sys
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

#: What a node tells its own machine and its owner, and nobody else.
OWNERS = ("/v1/auth/me", "/v1/node/state", "/v1/node/telemetry/logs", "/v1/federation/peers", "/v1/agent/status")
PRIVATE = (
    "/v1/node/state",
    "/v1/node/telemetry/logs",
    "/v1/federation/peers",
    "/v1/federation/metrics",
    "/v1/setup/owned-nodes",
    "/v1/setup/add-device",
    "/v1/auth/oauth/handoff?app_nonce=0",  # the sign-in routes go through a passage of their own (auth_proxy)
)

_ASK = """
import json,sys,urllib.error,urllib.request
who={"Authorization":"Bearer "+sys.argv[2]} if sys.argv[2] else {}
for path in sys.argv[3:]:
    try:
        with urllib.request.urlopen(urllib.request.Request(sys.argv[1]+path,headers=who),timeout=15) as r: print(json.dumps([path,r.status,r.read(4000).decode('utf-8','replace')]))
    except urllib.error.HTTPError as e: print(json.dumps([path,e.code,e.read(4000).decode('utf-8','replace')]))
    except Exception as e: print(json.dumps([path,0,repr(e)[:200]]))
"""

_CLAIM = """set -eu
mkdir -p /tmp/owner
ciris-server identity create --backend software --home /tmp/owner >/dev/null
CODE=$(python -c "import json,urllib.request; print(json.load(urllib.request.urlopen('$1/v1/federation/node-code'))['code'])")
printf %s "$2" > /tmp/pin
ciris-server claim --home /tmp/owner --node-code "$CODE" --claim-pin-file /tmp/pin --target-url "$1"
"""


def docker(*args: str, check: bool = True, timeout: int = 120) -> str:
    got = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    if check and got.returncode != 0:
        raise RuntimeError(f"docker {args[0]}: {(got.stderr or got.stdout).strip()[-600:]}")
    return got.stdout.strip()


class Hosted:
    """One hosted agent, and a stranger on its network."""

    def __init__(self, image: str, memory: str) -> None:
        self.image, self.memory = image, memory
        tag = uuid.uuid4().hex[:8]
        self.agent, self.network, self.volume = f"agent-{tag}", f"hosted-{tag}", f"hosted-{tag}"
        self.url = f"http://{self.agent}:8080"

    def up(self) -> None:
        docker("network", "create", "--internal", self.network)
        for part in ("data", "identity"):
            docker("volume", "create", f"{self.volume}-{part}")
        env = {
            "CIRIS_API_HOST": "0.0.0.0",  # nosec B104 - what a hosted agent sets; the network here is internal
            "CIRIS_MANAGED": "true",
            "CIRIS_TEMPLATE": "datum",
            "CIRIS_MOCK_LLM": "true",
            "CIRIS_ADAPTER": "api",
            "CIRIS_NODE_IDENTITY_TTL_S": "86400",
            "CIRIS_TRACE_RUN_KIND": "qa",
        }
        docker(
            *("run", "-d", "--name", self.agent, "--network", self.network, "--memory", self.memory, "--cpus", "2"),
            *(a for part in ("data", "identity") for a in ("-v", f"{self.volume}-{part}:/app/{part}")),
            *(a for name, value in env.items() for a in ("-e", f"{name}={value}")),
            self.image,
        )

    def ask(self, *paths: str, token: str = "") -> Dict[str, Tuple[int, str]]:
        """What somebody on another machine is told: a stranger, or whoever has this session."""
        out = docker(
            "run",
            "--rm",
            "--network",
            self.network,
            "--entrypoint",
            "python",
            self.image,
            "-c",
            _ASK,
            self.url,
            token,
            *paths,
        )
        return {path: (status, body) for path, status, body in map(json.loads, out.splitlines())}

    def health(self) -> Dict[str, Any]:
        status, body = self.ask("/v1/system/health")["/v1/system/health"]
        got = json.loads(body) if status == 200 else {}
        return dict(got.get("data", got))

    def until(self, what: Callable[[Dict[str, Any]], bool], seconds: int) -> Tuple[Optional[Dict[str, Any]], int]:
        began = time.monotonic()
        while time.monotonic() - began < seconds:
            health = self.health()
            if health and what(health):
                return health, round(time.monotonic() - began)
            time.sleep(3)
        return None, seconds

    def claim(self, right_pin: bool) -> Dict[str, Any]:
        """The owner's claim from another machine; what it was answered, {} for a refusal."""
        pin = docker("exec", self.agent, "cat", "/app/claim_pin") if right_pin else "000000"
        out = docker(
            *(
                "run",
                "--rm",
                "--network",
                self.network,
                "--entrypoint",
                "sh",
                self.image,
                "-c",
                _CLAIM,
                "claim",
                self.url,
                pin,
            ),
            check=right_pin,
        )
        return dict(json.loads(out[out.index("{") :])) if "{" in out else {}

    def down(self) -> None:
        docker("rm", "-f", self.agent, check=False)
        docker("network", "rm", self.network, check=False)
        docker("volume", "rm", "-f", f"{self.volume}-data", f"{self.volume}-identity", check=False)


def _unclaimed(health: Dict[str, Any]) -> bool:
    return "node_unclaimed" in json.dumps(health)


def _works(health: Dict[str, Any]) -> bool:
    return str(health.get("cognitive_state", "")).upper() == "WORK" and not _unclaimed(health)


def run(agent: Hosted) -> List[Dict[str, Any]]:
    checks: List[Dict[str, Any]] = []

    def check(name: str, passed: bool, why: str) -> bool:
        checks.append({"name": name, "status": "pass" if passed else "fail", "why": why})
        print(f"{'PASS' if passed else 'FAIL'} {name}: {why}", flush=True)
        return passed

    def closed(when: str) -> None:
        answers = {path: status for path, (status, _) in agent.ask(*PRIVATE).items()}
        check(
            f"private_{when}",
            all(s in (401, 403) for s in answers.values()),
            f"a stranger without a session gets {answers}",
        )
        _, state = agent.ask("/v1/auth/signin-state")["/v1/auth/signin-state"]
        check(
            f"a_stranger_is_one_{when}",
            json.loads(state).get("caller_is_loopback") is False,
            "what the node takes a caller from another machine for",
        )

    agent.up()
    health, took = agent.until(_unclaimed, 180)
    if not check("starts_and_holds", health is not None, f"up after {took} s, waiting for its owner"):
        return checks
    for _ in range(60):
        if agent.ask("/v1/federation/node-code")["/v1/federation/node-code"][0] == 200:
            break
        time.sleep(2)
    closed("unclaimed")
    refused = agent.claim(right_pin=False)
    check(
        "a_wrong_pin_claims_nothing",
        not refused.get("access_token") and _unclaimed(agent.health()),
        f"answered {str(refused.get('reason_id') or refused.get('error') or refused)[:120]!r}, still waiting for its owner",
    )
    claimed = agent.claim(right_pin=True)
    if not check("claimed_from_another_machine", bool(claimed.get("access_token")), f"role {claimed.get('role')}"):
        return checks
    health, took = agent.until(_works, 180)
    check("works_without_a_restart", health is not None, f"in WORK {took} s after the claim")
    closed("claimed")
    owned = {path: status for path, (status, _) in agent.ask(*OWNERS, token=claimed["access_token"]).items()}
    check("the_owner_gets_in", set(owned.values()) == {200}, f"the owner on another machine, signed in, gets {owned}")
    began = time.monotonic()
    docker("stop", "-t", "60", agent.agent)
    code = docker("inspect", "-f", "{{.State.ExitCode}}", agent.agent)
    check("stops_when_told", code == "0", f"exit code {code} after {round(time.monotonic() - began)} s")
    docker("start", agent.agent)
    health, took = agent.until(_works, 180)
    check("comes_back_owned", health is not None, f"owned and in WORK {took} s after the second start")
    memory = docker("stats", "--no-stream", "--format", "{{.MemUsage}}", agent.agent)
    check("measured", True, f"memory {memory} on 2 processors")
    return checks


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--image", required=True)
    parser.add_argument("--memory", default="4g", help="the host's memory, as a hosted agent has it")
    parser.add_argument("--report")
    args = parser.parse_args()
    agent = Hosted(args.image, args.memory)
    checks: List[Dict[str, Any]] = []
    try:
        checks = run(agent)
    except Exception as e:  # noqa: BLE001 - a check that could not be made is a failed one
        checks.append({"name": "could_not_be_checked", "status": "fail", "why": str(e)[-800:]})
        print(f"FAIL could_not_be_checked: {e}", flush=True)
    finally:
        if not checks or any(c["status"] == "fail" for c in checks):
            print(docker("logs", "--tail", "60", agent.agent, check=False)[-6000:])
        agent.down()
    if args.report:
        with open(args.report, "w", encoding="utf-8") as report:
            json.dump({"tests": checks}, report, indent=1)
    return 0 if checks and all(c["status"] == "pass" for c in checks) else 1


if __name__ == "__main__":
    sys.exit(main())
