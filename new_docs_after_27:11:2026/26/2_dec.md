# CloudHeal — Post-Restructure Architecture Plan

## 1. Purpose

After completing the current Python monorepo restructuring, review and update CloudHeal's architecture to make Kubernetes (K3s) the authoritative infrastructure and workload orchestration layer.

The project originally followed a Node Agent-centric approach. Its direction has since evolved towards Kubernetes-centric workload management.

Do not interrupt the current restructuring to implement these architectural changes. Complete the existing restructuring first.

## 2. Architectural Direction

CloudHeal will use four major components:

### A. Node Agent — Host-Level Monitoring

The Node Agent remains part of CloudHeal.

Responsibilities:
- Host identity and registration.
- Heartbeats and connectivity.
- Physical host-level telemetry.
- Agent health and diagnostics.
- Additional host information that Kubernetes does not expose.

The Node Agent should not independently become the authority for Kubernetes workload state.

### B. Kubernetes / K3s — Infrastructure Authority

Kubernetes becomes the authoritative source for Kubernetes infrastructure and workload state.

CloudHeal should retrieve:
- Kubernetes node health and Ready conditions.
- Node CPU and memory capacity.
- Node allocatable CPU and memory.
- Pod placement and status.
- Deployment and ReplicaSet status.
- Container states and restart information.
- Pod resource requests and limits.
- Kubernetes events.

Important resource calculations:

- Capacity: resources Kubernetes sees on a node.
- Allocatable: resources available to Kubernetes workloads after system reservations.
- Remaining scheduling capacity: allocatable resources minus resources already requested by scheduled/running pods.

Do not calculate Kubernetes scheduling capacity from the entire physical laptop's CPU and memory.

For example, if a Windows laptop runs an Ubuntu VM that joins the K3s cluster, Kubernetes scheduling decisions must use the resources exposed by that Ubuntu VM as a K3s node.

### C. Control Plane — Integration and Execution

Responsibilities:
- API and database.
- Node Agent communication and registration.
- Kubernetes API integration.
- Fetching node, pod and Deployment information.
- Translating external infrastructure data into validated inputs for the Engine.
- Coordinating Engine decisions.
- Executing approved Kubernetes operations.
- Persisting results and events.

The Control Plane remains responsible for communicating with real infrastructure.

### D. CloudHeal Engine — Decisions and Business Logic

Responsibilities:
- Incident detection and classification.
- Resource analysis.
- Scheduling decisions where CloudHeal-owned scheduling is required.
- Deterministic recovery policies.
- Recovery coordination and execution decisions.
- Independent verification of recovery outcomes.

The Engine must not directly import Control Plane modules or communicate directly with Kubernetes or Node Agents.

It should receive infrastructure information through defined ports, protocols or injected dependencies.

## 3. Important Architecture Distinction

There are two different sources of infrastructure information:

| Source | Information |
|---|---|
| Node Agent | Physical host identity, host telemetry, agent health and heartbeat |
| Kubernetes API | K3s node resources, node readiness, pod state, Deployment state and workload placement |

These sources complement each other but must not be treated as interchangeable.

Kubernetes is authoritative for Kubernetes workloads.

Node Agent information provides additional host-level visibility.

## 4. Existing Code Areas to Audit

After the restructure, inspect these areas before making changes:

### Legacy workload implementation
- `control-plane/src/cloudheal_control_plane/workloads/models.py`
- `control-plane/src/cloudheal_control_plane/workloads/registry.py`
- `control-plane/src/cloudheal_control_plane/workloads/scheduler.py`
- `control-plane/src/cloudheal_control_plane/workloads/service.py`
- `control-plane/src/cloudheal_control_plane/workloads/reconciler.py`

The existing scheduler and reconciler contain Docker-oriented behavior, including Node Agent HTTP execution.

Do not blindly extract this implementation into the Engine or treat it as the final Kubernetes scheduler.

### Kubernetes integration
Audit:
- `infrastructure/kubernetes-rbac/`
- `control-plane/src/cloudheal_control_plane/infrastructure/kubernetes_adapter.py`
- `control-plane/src/cloudheal_control_plane/infrastructure/kubernetes_deployments.py`
- `control-plane/src/cloudheal_control_plane/infrastructure/kubernetes_discovery.py`
- `control-plane/src/cloudheal_control_plane/infrastructure/kubernetes_discovery_client.py`
- `control-plane/src/cloudheal_control_plane/infrastructure/kubernetes_inventory.py`
- Other Kubernetes discovery and cluster integration modules.

Identify existing capabilities before creating duplicate implementations.

### Node Agent
Audit `infrastructure/node-agent/` and retain its useful host-level capabilities.

## 5. Required Changes After Restructuring

1. Identify active Docker-oriented workload code and its callers.
2. Identify the existing Kubernetes workload execution and monitoring paths.
3. Separate legacy Docker orchestration from Kubernetes orchestration.
4. Establish Kubernetes node and pod information as the authoritative input for Kubernetes workload decisions.
5. Implement or improve resource-capacity analysis using Kubernetes allocatable resources and pod resource requests.
6. Keep infrastructure fetching and execution in Control Plane adapters.
7. Put reusable deterministic decision logic in CloudHeal Engine.
8. Update affected models, API integrations and tests.
9. Preserve Node Agent functionality for host-level monitoring.
10. Remove legacy functionality only after verifying that it has no required callers and that replacement functionality is tested.

## 6. Scheduling Principles

For Kubernetes workloads:

- Obtain node and pod information from the Kubernetes API.
- Exclude unhealthy or unsuitable nodes.
- Use allocatable resources rather than physical laptop capacity.
- Account for existing pod resource requests.
- Respect Kubernetes scheduling constraints.
- Do not assume that free physical memory equals schedulable Kubernetes memory.

Kubernetes should remain responsible for actual Pod placement through its scheduler unless a clearly justified CloudHeal-owned scheduling requirement is established.

Avoid building a duplicate Kubernetes scheduler unnecessarily.

## 7. Recovery and Safety

Preserve the existing recovery architecture and its safety principles:

- Kubernetes is authoritative for workload state.
- Recovery decisions remain deterministic.
- AI is advisory only and cannot directly execute infrastructure operations.
- Automatic recovery remains disabled by default.
- Recovery actions must respect approval, allowlists, namespace restrictions, cooldowns, retry limits and blast-radius controls.
- Verify outcomes independently using Kubernetes state.
- Never report recovery success merely because an execution request was accepted.

## 8. Execution Order

After completing the current restructure:

1. Audit the completed monorepo and test baseline.
2. Audit Kubernetes integration and current workload execution.
3. Map active Docker and Kubernetes code paths.
4. Finalize component ownership and architecture boundaries.
5. Prepare a file-by-file migration plan.
6. Refactor incrementally.
7. Update tests alongside implementation.
8. Run focused tests after each change.
9. Run the complete test suite.
10. Verify package boundaries and document the final architecture.

## 9. Important Working Rules

- Do not rewrite everything from scratch.
- Preserve working Node Agent functionality.
- Do not duplicate Kubernetes functionality already provided by K3s.
- Do not delete legacy files without checking references and tests.
- Inspect before editing.
- Preserve existing untracked files and unrelated changes.
- Do not modify `docs/` without authorization.
- Do not stage, commit, push, reset or clean unless explicitly requested.
- Do not perform live Kubernetes mutations without explicit approval.

## 10. Expected Final Architecture

**Node Agent:** Host-level visibility.

**Kubernetes/K3s:** Authoritative infrastructure and workload state.

**Control Plane:** Data collection, integration, persistence, API and execution.

**CloudHeal Engine:** Detection, analysis, deterministic decisions and recovery orchestration.

The objective is to make CloudHeal a Kubernetes-centric self-healing platform while retaining Node Agents as an additional host-monitoring layer.

---

**Instruction for the next conversation:** First verify that the current monorepo restructuring is complete and its tests pass. Then use this plan to audit the existing implementation and produce a precise migration plan before editing code.