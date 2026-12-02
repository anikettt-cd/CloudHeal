# **CloudHeal — Restructuring Progress Context**

As of 30 November 2026 · Commit 8a83094

We have completed the first major extraction from the Control Plane into the new **CloudHeal Engine** package: Recovery Policy and Recovery Coordinator.

The Recovery Coordinator work is implemented, tested, verified, and committed. We can now continue with the remaining architectural restructuring.

## **1. Overall architectural direction**

The goal is to separate CloudHeal into clear responsibilities without prematurely turning it into microservices.

| Component        | Responsibility                                                                |
| ---------------- | ----------------------------------------------------------------------------- |
| Control Plane    | API, registry, persistence, infrastructure adapters, composition              |
| CloudHeal Engine | Detection, incident decisions, deterministic policies, recovery orchestration |
| Node Agent       | Host telemetry, identity, registration, heartbeats                            |
| AI layer         | Diagnosis and recovery proposals; never directly executes recovery            |

Important architectural rules:

- Kubernetes remains authoritative for Kubernetes workload state.
- Engine must not import Control Plane modules.
- Control Plane owns database implementations.
- Engine owns business logic and defines interfaces (ports) for external dependencies.
- AI remains advisory; deterministic policies control execution.

## **2. What we have completed**

Completed and committed

**A. Recovery Policy extraction**

Moved:

```
control-plane/src/cloudheal_control_plane/self_healing/recovery_policy.py
```

To:

```
cloudheal-engine/src/cloudheal_engine/policies/recovery_policy.py
```

The policy logic was preserved.

**B. Recovery Coordinator extraction**

Moved:

```
control-plane/src/cloudheal_control_plane/self_healing/recovery_coordinator.py
```

To:

```
cloudheal-engine/src/cloudheal_engine/recovery/coordinator.py
```

The Engine now owns recovery coordination and orchestration decisions.

**C. Persistence boundary**

Created:

```
cloudheal-engine/src/cloudheal_engine/recovery/ports.py
```

This defines the `RecoveryAttemptStore` Protocol.

The Control Plane implements that interface through:

```
control-plane/src/cloudheal_control_plane/persistence/recovery_attempts.py
```

The implementation is `SqliteRecoveryAttemptStore`.

The existing SQLite implementation in `database.py` was not modified.

**D. Control Plane integration**

Updated:

- `api.py`
- `infrastructure/incident_monitor.py`
- `self_healing/recovery_executor.py`

The Control Plane injects the persistence adapter into the Engine coordination flow.

The Recovery Executor remains in the Control Plane and handles actual recovery execution.

**E. Packaging**

Created a separate `cloudheal-engine` Python package and integrated it into the root uv workspace.

Updated:

- `pyproject.toml`
- `control-plane/pyproject.toml`
- `uv.lock`

## **3. Verification results**

| Verification                           | Result     |
| -------------------------------------- | ---------- |
| Full Control Plane suite               | 178 passed |
| Node Agent suite                       | 25 passed  |
| Recovery integration tests             | 26 passed  |
| Recovery Coordinator tests             | 7 passed   |
| Persistence adapter tests              | 2 passed   |
| Engine → Control Plane import boundary | Passed     |
| SQLite implementation unchanged        | Confirmed  |
| Recovery policy logic                  | Preserved  |
| `git diff --check`                     | Clean      |

One existing Starlette/httpx deprecation warning remains. No test failures.

## **4. Git commit**

Committed

**8a83094**

```
refactor: extract recovery coordination into engine
```

Commit summary:

```
21 files changed
246 insertions(+)
52 deletions(-)
```

No push was performed.

## **5. Files intentionally left untouched**

There are still unrelated changes in the working tree.

**Deleted documentation files**

Several files under `docs/` remain deleted. We deliberately did not stage or commit these.

**Untracked files**

```
control-plane/tests/28_kubernates_node_agent_decision.md
control-plane/tests/plan_for_all_parts_of_project.md
infrastructure/node-agent/tests/test_registration.py
infrastructure/node-agent/tests/test_runtime_info.py
new_docs_after_27:11:2026/
test-apps/
```

The two Node Agent test files were specifically preserved because they were untracked and unrelated to this commit.

Do not delete, stage, or modify these as part of unrelated restructuring without authorization.

## **6. Remaining restructuring sequence**

The earlier agreed sequence was:

1. **Recovery Policy**

   Done
2. **Recovery Coordinator**

   Done
3. **Detector extraction**

   Move detection/business logic into Engine while keeping infrastructure-specific interactions outside it.
4. **Persistence ports**

   Identify the remaining Engine dependencies on external persistence and define appropriate interfaces.
5. **Recovery Executor / Reconciler**

   Review their boundaries and extract only the business logic that belongs in Engine. Keep actual infrastructure execution in Control Plane.
6. **Monitoring**

   Separate monitoring decisions and incident evaluation from infrastructure-specific monitoring integrations.

Kubernetes end-to-end validation should be tracked separately from these code restructuring tasks.

## **7. How we will continue**

We agreed to speed up the remaining restructuring rather than spend excessive time reviewing every file.

For each module:

1. Inspect its current implementation and imports.
2. Identify Engine versus Control Plane responsibilities.
3. Make the smallest appropriate extraction.
4. Run focused tests and relevant integration tests.
5. Verify import boundaries and unintended changes.
6. Commit only the related files after reviewing the staged changes.

**Important working rules:**

- One terminal command per step; wait for output.
- Read-only inspection before editing.
- Do not inspect or modify `docs/` unless authorized.
- Preserve unrelated and untracked changes.
- No automatic Git staging, commits, pushes, resets, or cleanup.
- No live Kubernetes mutations without explicit approval.

## **Current position**

# **2 / 6**

**Restructuring milestones completed**

Policy and Coordinator are complete. Four remaining areas are on the agreed sequence.

**Next task: Detector extraction.**

We should start by inspecting the existing detector implementation and its dependencies, then decide exactly what belongs in Engine. No need to revisit the Recovery Coordinator implementation or its commit.


Yes. **This is the target architecture we are working toward for CloudHeal.** It represents the intended final monorepo structure, not the exact structure currently present in Git.

There are a few important distinctions.

## **1. Target structure vs current implementation**

Target architecture

Your proposed structure is the architectural destination:

| Package             | Ownership                                                                                       |
| ------------------- | ----------------------------------------------------------------------------------------------- |
| `control-plane/`    | API, authentication, registry, persistence, infrastructure adapters and application composition |
| `cloudheal-engine/` | Monitoring, detection, incident lifecycle, policies, recovery and verification                  |
| `cloudheal-ai/`     | AI diagnosis, agents, planning, LLM integration and orchestration                               |
| `node-agent/`       | Independent host-level telemetry and registration                                               |
| `frontend/`         | React dashboard                                                                                 |
| `infrastructure/`   | Kubernetes manifests, deployment and operational scripts                                        |
| `test-apps/`        | Workloads used to test CloudHeal                                                                |

## **2. Where we currently stand**

Our actual repository is still transitioning.

| Area             | Current state                                      |
| ---------------- | -------------------------------------------------- |
| Control Plane    | Existing package being reorganized                 |
| CloudHeal Engine | Created; Recovery Policy and Coordinator extracted |
| CloudHeal AI     | Not yet extracted as a separate package            |
| Node Agent       | Currently under `infrastructure/node-agent/`       |
| Frontend         | Existing project; future structure to be aligned   |
| Infrastructure   | Existing infrastructure files                      |
| Test apps        | Present                                            |

One important detail: the Node Agent currently lives under `infrastructure/node-agent/`. Your proposed final structure places it at the repository root. That is a future structural move, not something we've already completed.

## **3. Architectural boundaries we must preserve**

```
                 FRONTEND
                    |
                    v
              CONTROL PLANE
                    |
          ---------------------
          |                   |
          v                   v
     CLOUDHEAL ENGINE     PERSISTENCE
          |
     ---------------
     |             |
     v             v
  POLICIES      DETECTION
     |
     v
  RECOVERY
     |
     v
  CONTROL PLANE
  INFRASTRUCTURE ADAPTERS

       CLOUDHEAL AI
       (Advisory only)
             |
             v
       ENGINE DECISION GATE

       NODE AGENT
       (Host telemetry)
```

The diagram describes responsibilities, not a requirement that every interaction follows one synchronous call path.

**Three critical rules:**

1. Engine must remain independent of Control Plane infrastructure and database implementations.
2. AI can diagnose and propose recovery actions, but cannot bypass deterministic Engine policies.
3. Control Plane owns infrastructure interactions and persistence implementations.

## **4. Our next restructuring work**

We should use your proposed tree as the target when evaluating every remaining module.

- Complete Engine extraction: detection, monitoring, incidents, verification and remaining recovery logic.
- Establish clean Engine ports and Control Plane adapters.
- Extract AI functionality into `cloudheal-ai/`.
- Align Node Agent location and packaging.
- Align Control Plane package structure.
- Verify root workspace, dependencies, tests and deployment compatibility.

**My recommendation:** Keep this exact tree as our target architecture. Don't create empty directories just to make the repository look like the diagram. Move code when its ownership is clear and its dependencies can be preserved.

We have completed the Recovery Policy and Recovery Coordinator extractions. The next step is to inspect the current detection implementation against this target.


restructure so far on date = 2 / 12 / 26

Your current repository is a **partial implementation of the target architecture**, not yet the target structure. The important distinction is that we've completed a focused extraction of Kubernetes provider code and deterministic recovery logic, but we haven't completed the broader Control Plane and Engine reorganizations.

The target structure you pasted should remain the architectural destination. We should migrate toward it incrementally rather than create all those directories now.

## **1. Current state versus target**

| Component          | Current state                                                        | Assessment                                                                  |
| ------------------ | -------------------------------------------------------------------- | --------------------------------------------------------------------------- |
| `control-plane`    | API, infrastructure, self-healing, workloads, persistence, providers | Functional, but several responsibilities still need organizing              |
| `cloudheal-engine` | Detection, policies, recovery, workloads                             | Initial extraction complete; several target domains are not implemented yet |
| `cloudheal-ai`     | Absent                                                               | Correct to defer until deterministic Engine boundaries are stable           |
| `node-agent`       | Under `infrastructure/node-agent`                                    | Functional and independently packaged; target location differs              |
| `frontend`         | Absent                                                               | Future phase                                                                |
| `infrastructure`   | Node Agent, Kubernetes RBAC                                          | Deployment layout still needs future organization                           |
| `test-apps`        | Present                                                              | Appropriate                                                                 |

## **2. What we have already achieved**

These are meaningful architectural improvements:

- **Engine extraction:** detection, recovery policy, coordination, execution, reconciliation, and workload models now live in `cloudheal-engine`.
- **Provider extraction:** Kubernetes client setup, validation, discovery, deployment operations, and adapter code now live under `control_plane/providers/kubernetes`.
- **Persistence separation:** recovery-attempt persistence has its own Control Plane package.
- **Dependency boundary:** Engine has only Pydantic as a runtime dependency and no direct imports of FastAPI, Kubernetes, Control Plane, or LLM frameworks.
- **Regression coverage:** 67 Engine tests and 178 Control Plane tests pass.

## **3. What we should not do yet**

I recommend these decisions:

1. Don't move `infrastructure/node-agent` to root `node-agent` yet. It is a structural relocation with potential import, packaging, workspace, and deployment-path consequences.
2. Don't create empty Engine folders just to match the target tree. `monitoring`, `incidents`, `domain`, and `verification` should appear when their actual responsibilities are extracted.
3. Don't move all of `self_healing` into Engine. Its infrastructure-facing adapters belong in Control Plane.
4. Don't move the legacy workload scheduler and reconciler wholesale into Engine. They have infrastructure and persistence dependencies.
5. Don't introduce `shared/`, `common/`, or `utils/`.
6. Don't create `cloudheal-ai` until the deterministic Engine interfaces are stable.

Also, the `__pycache__` entries in your tree are Python-generated artifacts, not architectural source modules. We don't need to reorganize them.

## **4. Recommended migration sequence**

1. **Complete the current extraction**

   Verify the new Engine and provider files, their imports, and the compatibility wrappers. Preserve existing untracked files and documentation deletions.
2. **Organize the Control Plane**

   Gradually separate API, authentication, application composition, registry, persistence, and provider responsibilities. Keep `main.py` as the entry point.
3. **Expand the Engine**

   Extract monitoring, incident lifecycle logic, domain models, and independent verification logic where the boundaries are justified.
4. **Make Node Agent a root-level package**

   Do this as a dedicated migration with workspace, installation, deployment, and import compatibility checks.
5. **Build the AI component**

   Introduce diagnosis, planning, LLM integration, agents, and orchestration behind deterministic Engine and Control Plane interfaces.
6. **Add frontend and deployment structure**

   Keep frontend independently buildable and organize Kubernetes and deployment assets under infrastructure.

## **5. My recommendation for the next step**

Current extraction validated

I would mark the current work as **Engine and Kubernetes provider extraction — functionally validated**, with the broader restructuring still in progress.

Before moving any more files, the next task should be a read-only architecture audit of the current Control Plane: identify which modules own API, application orchestration, persistence, registry, provider adapters, and legacy compatibility. Then we can design the next migration around actual dependencies rather than folder names.

**The guiding principle:** migrate responsibilities, not files. A clean-looking directory tree is not worth breaking working boundaries or introducing unnecessary abstractions.