<div align="center">

# ☁️ CloudHeal

### When Kubernetes breaks, CloudHeal investigates, recommends, and *proves* the fix worked.

**AI-assisted diagnosis · Deterministic safety · Verified recovery**

CloudHeal detects failing Kubernetes workloads, gathers evidence, lets AI agents diagnose the cause and plan a fix, then hands every proposal to **deterministic safety controls and a human** before anything runs. Afterwards it checks the real cluster state to confirm recovery.

<br/>

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=for-the-badge&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-Control%20Plane-009688?style=for-the-badge&logo=fastapi&logoColor=white)
![Kubernetes](https://img.shields.io/badge/Kubernetes-K3s-326CE5?style=for-the-badge&logo=kubernetes&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?style=for-the-badge&logo=docker&logoColor=white)
![Gemini](https://img.shields.io/badge/Gemini-LLM-8E75B2?style=for-the-badge&logo=googlegemini&logoColor=white)
![Groq](https://img.shields.io/badge/Groq-LLM-F55036?style=for-the-badge)
![Status](https://img.shields.io/badge/status-active%20development-orange?style=for-the-badge)

</div>

---

## 💡 The Core Idea

> **AI reasons. Deterministic code decides. Humans approve. Verification proves it.**

Letting an LLM touch production infrastructure is risky. CloudHeal's answer is to split the job cleanly:

| Layer | Job | Can it change the cluster? |
|---|---|---|
| 🧠 **AI agents** | Diagnose the incident, propose a remediation | ❌ Never |
| 🛡️ **Safety controls** | Validate the target, enforce policy and approval | ✅ Only through the recovery system |
| 👤 **Human** | Approve the proposed action | ✅ Decision only |
| ⚙️ **Recovery executor** | Run the approved action, track attempts | ✅ Bounded and audited |
| ✔️ **Verifier** | Check real Kubernetes state afterwards | ❌ Read-only |

---

## 🔄 How It Works

```mermaid
flowchart TD
    A[Monitor configured workloads] --> B{Unhealthy?}
    B -- no --> A
    B -- yes --> C[Create incident + collect evidence]
    C --> D[Diagnosis Agent: likely root cause]
    D --> E[Recovery Planning Agent: proposal or no action]
    E --> F{Deterministic safety validation}
    F -- rejected --> G[Logged, no action]
    F -- valid --> H{Human approval}
    H -- declined --> G
    H -- approved --> I[Recovery executor]
    I --> J[Verify real Kubernetes rollout state]
    J -- healthy --> K[Incident resolved]
    J -- not healthy --> L[Failure recorded]
```

If evidence is **incomplete, contradictory or insufficient**, CloudHeal fails safely: it recommends *no action* rather than guessing.

---

## ✨ Features

### 🔭 Kubernetes Monitoring
- Watches configured workloads and collects Deployment, ReplicaSet, Pod and event data
- Detects unavailable replicas, unhealthy Pods and crash loops
- Opens, updates and resolves incidents with persisted history

### 🧠 Two Specialised AI Agents
- **Diagnosis Agent:** reads incident context and evidence, returns a structured root-cause diagnosis with confidence and supporting evidence
- **Recovery Planning Agent:** proposes a supported action (currently a Deployment restart) or explicitly recommends **no action**, with rationale, safety considerations and evidence references
- Provider-neutral design with **Groq** and **Google Gemini** adapters, so no local GPU is needed

### 🛡️ Safety That Doesn't Depend on the Model
- Every proposal is validated against policy, target and execution constraints
- Approval requirements are enforced in code, not in a prompt
- Unsupported or unsafe actions are rejected
- **Automatic recovery is disabled by default**

### 🔁 Recovery You Can Trust
- Persists execution *intent* before acting
- Tracks each attempt, and never blindly repeats an ambiguous operation
- Verifies the actual rollout and Pod health instead of assuming success
- Keeps a full recovery history

### 🖥️ Lightweight Node Agents
Separately deployable agents report machine identity, heartbeats and system information to the Control Plane, with no need to run the Control Plane everywhere.

---

## 🏗️ Architecture

```mermaid
flowchart LR
    Admin["Operator"]
    Agents["Node Agents"]
    CP["Control Plane - FastAPI"]
    Engine["CloudHeal Engine"]
    AI["CloudHeal AI - Diagnosis + Planning agents"]
    Safety["Safety and recovery layer"]
    DB[("SQLite")]
    K8s["Kubernetes / K3s"]
    LLM["Groq / Gemini"]

    Admin -->|"authenticated API"| CP
    Agents -->|"identity, heartbeat"| CP
    CP --> Engine
    CP --> AI
    AI --> LLM
    AI -->|"advisory proposals only"| Safety
    Engine --> Safety
    Safety -->|"approved actions"| K8s
    Engine -->|"read health state"| K8s
    CP --> DB
```

| Component | Responsibility |
|---|---|
| **Control Plane** | FastAPI service: platform APIs, node coordination, incident and recovery state, Kubernetes access, AI coordination, authentication and authorization |
| **CloudHeal Engine** | Deterministic core: monitors workloads, detects failures, evaluates recovery policy, coordinates and verifies recovery |
| **CloudHeal AI** | Advisory reasoning layer with the Diagnosis and Recovery Planning agents. Performs no Kubernetes operations |
| **Safety and Recovery layer** | Validates proposals, applies policy and approval, drives the existing recovery executor |
| **Node Agent** | Small independent service on connected machines |
| **Database** | SQLite for incidents, nodes and recovery records (`CLOUDHEAL_DB_PATH`) |

---

## 🔐 Security & Reliability

- 🔑 Role-based API authentication and authorization
- 🪪 Separate, per-node Node Agent tokens
- 📏 Request body size limits and authentication throttling
- 🔒 Secure transport enforcement and trusted reverse-proxy validation for remote access
- 🗝️ **Separate Kubernetes credentials** for discovery, recovery and administration
- 👁️ Read-only discovery permissions
- 🧾 Evidence-aware AI diagnosis and planning
- ⏱️ Bounded operations and timeouts
- 🙋 Human approval requirements
- 🚫 AI agents get **no** Kubernetes access and can't execute operations

---

## 🧰 Tech Stack

| Category | Technologies |
|---|---|
| Language | Python 3.11+ |
| Backend | FastAPI, Uvicorn |
| Validation | Pydantic |
| AI | Groq, Google Gemini (Diagnosis Agent, Recovery Planning Agent) |
| Infrastructure | Kubernetes, K3s, Kubernetes Python client |
| Database | SQLite |
| Packaging | uv workspace |
| Containers | Docker, Docker Compose |
| Testing | pytest |

---

## 📦 Project Structure

```text
CloudHeal/
├── cloudheal-ai/            # AI agents: diagnosis, planning, LLM providers
├── cloudheal-engine/        # Deterministic detection, policy, recovery
├── control-plane/           # FastAPI service, security, persistence, K8s providers
├── infrastructure/
│   ├── node-agent/          # Independently deployable host agent
│   └── kubernetes-rbac/     # Read-only discovery RBAC manifests
├── Dockerfile
├── compose.yaml
└── pyproject.toml
```

---

## ⚙️ Configuration

| Variable | Purpose |
|---|---|
| `CLOUDHEAL_API_TOKENS` | Control Plane API authentication |
| `CLOUDHEAL_NODE_TOKENS` | Node Agent authentication |
| `CLOUDHEAL_DB_PATH` | SQLite database location |
| `CLOUDHEAL_AI_ENABLED` | Turn the AI advisory on or off |
| `CLOUDHEAL_AUTO_RECOVERY_ENABLED` | Keep off unless you mean it |
| `CLOUDHEAL_DISCOVERY_KUBECONFIG` | Read-only Kubernetes discovery credentials |
| `GROQ_API_KEY` / `GEMINI_API_KEY` | LLM provider keys |

> ⚠️ **Never commit API keys, tokens or kubeconfigs.** Supply secrets through environment variables or a secret manager.

---

## 🚀 Getting Started

**Prerequisites:** Python 3.11+, [uv](https://docs.astral.sh/uv/), a Kubernetes or K3s environment, discovery credentials, and API keys for any AI provider you enable.

```bash
git clone https://github.com/anikettt-cd/CloudHeal.git
cd CloudHeal
uv sync --frozen

# start the Control Plane (after setting your environment variables)
uv run --package cloudheal-control-plane cloudheal-control-plane

# run the tests
uv run --package cloudheal-control-plane pytest control-plane/tests/
```

The AI package and the Engine have their own test suites.

### 🐳 Docker

An initial Docker setup is included:

- Multi-stage build with locked **uv** dependency installation
- Non-root runtime user
- Persistent SQLite volume
- Readiness health check
- Docker Compose configuration

The Node Agent stays independently deployable and is not bundled in this image.

> Container runtime validation and production deployment are still in progress.

---

## 📍 Status

| Component | Status |
|---|---|
| Control Plane API | ✅ Implemented |
| Node Agent registration and heartbeat | ✅ Implemented |
| Kubernetes workload monitoring | ✅ Implemented |
| Incident detection and persistence | ✅ Implemented |
| Recovery orchestration and verification | ✅ Implemented |
| AI diagnosis and remediation planning | ✅ Implemented |
| Groq and Gemini providers | ✅ Implemented |
| Evidence-aware AI advisory API | ✅ Integrated, manually tested |
| Deterministic safety controls | ✅ Implemented |
| Backend Docker configuration | 🟡 Committed, runtime validation pending |
| React dashboard | 🚧 Planned |
| Permanent cloud deployment | 🚧 Planned |
| Full end-to-end validation | 🚧 Pending |

Development has included unit, integration and manual Kubernetes testing.

---

## 🗺️ Roadmap

1. 🐳 Finish backend containerization and runtime validation
2. 🖥️ Build the React monitoring dashboard
3. 🔗 Connect the dashboard to the Control Plane APIs
4. ☁️ Provision permanent cloud infrastructure
5. 🔒 Deploy with secure networking and persistent storage
6. 🧪 Run comprehensive end-to-end tests
7. 🎬 Finalize documentation and a demo

---

## 🧭 Design Philosophy

- **AI assists. Deterministic systems control.**
- **Evidence before recommendations.**
- **Human approval for controlled recovery.**
- **Verify recovery. Never assume it.**
- **Least-privilege infrastructure access.**
- **Modular, independently deployable components.**

The goal isn't to automate Kubernetes operations blindly. It's to build infrastructure that can *reason* about failures while keeping recovery safe, controlled and verifiable.

---

## 👨‍💻 Author

**Aniket Saini**: IT Engineering student · Backend & Applied AI Engineering

[![GitHub](https://img.shields.io/badge/GitHub-anikettt--cd-181717?style=flat-square&logo=github)](https://github.com/anikettt-cd)

---

<div align="center">

**CloudHeal: Intelligent Monitoring. Evidence-Based Diagnosis. Safe Recovery.**

</div>
