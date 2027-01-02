<div align="center">

[![License](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](LICENSE)
[![Status](https://img.shields.io/badge/Status-STABLE-green.svg)](CHANGELOG.md)
[![DeepWiki](https://img.shields.io/badge/DeepWiki-CIRIS_Codebase-blue?logo=readthedocs)](https://deepwiki.com/CIRISAI/CIRISAgent)
[![Coherence Ratchet](https://img.shields.io/badge/Paper-Coherence_Ratchet-orange?logo=arxiv)](https://doi.org/10.5281/zenodo.18142668)
[![Constitution](https://img.shields.io/badge/Constitution-CIRISAI%2FCIRISConstitution-purple)](https://github.com/CIRISAI/CIRISConstitution)
[![Constitution PDF](https://img.shields.io/badge/Constitution-PDF-purple)](https://ciris.ai/ciris_constitution.pdf)

# CIRIS

### A safer, more ethical AI assistant — one you can actually check.

[![Download on the App Store](https://img.shields.io/badge/Download-App%20Store-0D96F6?style=for-the-badge&logo=apple&logoColor=white)](https://apps.apple.com/us/app/cirisagent/id6758524415)
&nbsp;&nbsp;
[![Get it on Google Play](https://img.shields.io/badge/Get%20it%20on-Google%20Play-48B563?style=for-the-badge&logo=googleplay&logoColor=white)](https://play.google.com/store/apps/details?id=ai.ciris.mobile)

</div>

CIRIS replaces apps like ChatGPT and Grok everywhere you need AI. It's the
same chat you already expect — but it shows its reasoning, escalates to a
human when it's unsure, keeps your data private, works in 29 languages, and
runs on your own device. Open source, free, no ads, no growth-at-all-costs
pressure.

**Desktop & self-host:** `pip install ciris-agent` — see [Run it yourself](#run-it-yourself).
Sign in with Google for the free hosted CIRIS model, or bring your own key
(OpenAI, Anthropic, Groq, Together.ai, or a local model).

## Why CIRIS

- **It shows its work.** Every answer passes ethical, common-sense, domain,
  and reasoning-fragility checks — and you can see *why* it said yes or no,
  not just the answer.
- **It defers to you.** When a decision is uncertain, CIRIS escalates to a
  designated human ("Wise Authority") instead of guessing.
- **Private by design.** Runs on your device. The hosted CIRIS proxy stores
  nothing — your prompts are not logged and never train a model.
- **Speaks your language.** The *entire* ethical-reasoning system — not just
  the buttons — operates in 29 languages.
- **Auditable and open.** AGPL-3.0, cryptographically signed decisions, a
  tamper-evident audit trail, and a public ethical framework anyone can
  review: [the Constitution](https://github.com/CIRISAI/CIRISConstitution) (the Accord folded into it; [PDF](https://ciris.ai/ciris_constitution.pdf)).

*Not a replacement for humans — a tool that knows its limits.*

## How it works

CIRIS wraps every AI response in a reasoning pipeline: multiple evaluation
passes for ethics, common sense, domain knowledge, and reasoning fragility
(it flags answers that lean on a single weak source). Uncertain calls defer
to designated humans. Every decision is written to a hash-chained audit
trail. Today CIRIS powers Discord community moderation in production at
[agents.ciris.ai](https://agents.ciris.ai); the architecture is built to
scale to settings like education and healthcare.

The design is described in the [Coherence
Ratchet](https://doi.org/10.5281/zenodo.18142668) paper.

## Run it yourself

```bash
pipx install ciris-agent          # or: pip install ciris-agent
ciris-agent                       # desktop app + local API server
ciris-agent --adapter discord     # or run it as a Discord bot
```

`pipx` (or `uv tool install ciris-agent`) keeps CIRIS in one environment of its
own, so it is never split across two Pythons.

**To upgrade, run `ciris-agent upgrade`**, not `pip install -U`. It closes CIRIS
first (Windows can't replace files that are in use) and upgrades the Python
that CIRIS actually runs from. With more than one Python installed, a bare
`pip install -U` can upgrade a different copy and leave the one you start
unchanged. Signed in, `GET /v1/system/health` reports the Python CIRIS runs
from and the exact upgrade command for it (`install.upgrade_command`).

Server install (agent + web UI) — download, optionally inspect, then run:

```bash
curl -fsSLO https://ciris.ai/install.sh
# (optional) read install.sh to see what it does, then:
bash install.sh
```

> Security note: piping `curl ... | bash` runs unreviewed code straight from
> the network. Downloading first lets you inspect the script before executing it.

## For developers

Under the consumer app, CIRIS is a type-safe, auditable AI agent framework —
22 core services on a 6-bus message architecture, 200+ API endpoints, 4 GB
RAM target, 10,000+ tests. Extend it with adapters, run it headless, or
embed it.

- **[Documentation Hub](docs/README.md)** — everything, organized
- **[Architecture](docs/ARCHITECTURE.md)** · **[API Reference](docs/API_SPEC.md)** · **[Quick Start](docs/QUICKSTART.md)**
- **[Contributing](CONTRIBUTING.md)** · **[Security](SECURITY.md)** · **[For AI assistants](llms.txt)**

## Honest read

CIRIS is real and running in production, but young — version 2.x, under
active development. It proves an AI is *accountable*, not that it is
*correct*: the reasoning is made visible so you can judge it yourself. It
does not give medical advice or substitute for professional care. It is not
magic — it is an ordinary chat assistant, plus the accountability machinery
that closed apps don't give you.

## License and ethical use

CIRISAgent is licensed under the **GNU AGPL-3.0** (see `LICENSE`). This project is intended
for **ethical use cases only**, as understood by the
[CIRIS Constitution](https://github.com/CIRISAI/CIRISConstitution). We state precisely how
that intention binds, because pretending a copyright license can carry it would be false:

- **The code license is pure AGPL-3.0, with no added restrictions.** The AGPL grants its
  freedoms without discrimination by field of use, and its terms (§7, §10) do not permit
  bolting an ethics clause onto it; a license modified to do so would no longer be the AGPL
  and would be incompatible with the ecosystem this project belongs to. The AGPL's network
  copyleft is itself the structural safeguard we rely on most: anyone operating a modified
  CIRISAgent as a service must offer its source to that service's users.
- **The name is where the ethics gate is enforceable.** "CIRISAgent" and the CIRIS marks
  (CIRIS is a trademark of CIRIS L3C) may be used only by deployments consistent with the
  CIRIS Constitution. Forks are welcome under the AGPL; calling an unethical deployment by
  this project's name is not.
- **The community is governed by the Constitution.** Contribution, maintainer support,
  and partnership are extended only to Constitution-aligned uses, at the maintainers'
  discretion.

The AGPL-3.0 is the only license this code is offered under. There is no commercial or
other dual license, for anyone.

## Code signing policy

Windows installers are signed with Azure Artifact Signing, and the publisher they show is
CIRIS L3C. 3.1.5 is the first signed release. An installer without a signature was
released before it.

- **What is signed:** `CIRIS-Setup-<version>-x64.exe`, built by GitHub Actions from a
  release tag of this repository and attached to its
  [releases](https://github.com/CIRISAI/CIRISAgent/releases), and since the release after
  3.1.5 its uninstaller too. The third-party Python and Java files inside it keep their
  own signatures, or none.
- **Committers and reviewers:** [Eric Moore](https://github.com/emooreatx)
- **Approvers:** [Eric Moore](https://github.com/emooreatx), who decides on every release
- **Review:** a change proposed by anyone else is reviewed by a committer before it is
  merged. An installer is signed only in the run of a release tag, and only if the tagged
  commit is on the main branch. Only an administrator of this repository can set such a
  tag.
- **Privacy policy:** <https://ciris.ai/privacy/>
- **Uninstalling:** Windows Settings > Apps > CIRIS > Uninstall. Your own data stays in
  your CIRIS home folder until you delete it.

To report a problem with a signed file, write to info@ciris.ai.

---

**CIRIS** — Core Identity, Integrity, Resilience, Incompleteness, and Signalling Gratitude
Copyright © 2025 Eric Moore and CIRIS L3C · AGPL-3.0 · [Release Notes](CHANGELOG.md) · [Issues](https://github.com/CIRISAI/CIRISAgent/issues)
