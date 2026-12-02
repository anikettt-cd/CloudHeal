CloudHeal + K3s: The Complete Architecture, Explained Simply

Now that we’ve decided to use K3s, we should design CloudHeal around a clear division of responsibilities.

The simplest way to think about it is:

* K3s runs and manages applications.
* CloudHeal Control Plane watches the infrastructure, detects problems, and decides what action to take.
* CloudHeal Node Agent provides information about individual machines and their health.
* CloudHeal Dashboard gives you a place to see everything and manage it.

The key principle is that K3s does the actual Kubernetes orchestration, while CloudHeal adds monitoring, visibility, and intelligent recovery on top of it.

1. The overall architecture

Imagine CloudHeal managing a small private cloud with three Linux machines and one Windows machine.

The architecture would look like this:

                 YOU
                  |
                  v
         +--------------------+
         |  CloudHeal Dashboard|
         |  Inventory, Health  |
         |  Incidents, Recovery|
         +----------+---------+
                    |
                    v
         +--------------------+
         | CloudHeal Control   |
         | Plane               |
         |---------------------|
         | Node Registry       |
         | Incident Detection  |
         | Recovery Coordinator|
         | Recovery Policies   |
         | Database            |
         +----------+---------+
                    |
                    | Kubernetes API
                    v
         +--------------------+
         | K3s Cluster         |
         |---------------------|
         | K3s Server          |
         | Scheduler           |
         | Kubernetes API      |
         | Controllers         |
         +----------+---------+
                    |
          +---------+---------+
          |                   |
          v                   v
   +--------------+    +--------------+
   | Linux Worker |    | Linux Worker |
   |--------------|    |--------------|
   | K3s Agent    |    | K3s Agent    |
   | Node Agent   |    | Node Agent   |
   | Application  |    | Application  |
   | Pods         |    | Pods         |
   +--------------+    +--------------+
        Separate Windows VM
        +--------------------+
        | CloudHeal Node Agent|
        | CPU / Memory / Disk |
        | Heartbeats          |
        +--------------------+

This is a conceptual architecture, not a statement that all these components are already implemented or deployed in your repository.

One important detail: the CloudHeal Node Agent and K3s Agent are different components. They have different responsibilities.

⸻

2. What each component does

A. K3s — the application orchestrator

K3s is a lightweight Kubernetes distribution designed to run Kubernetes clusters with relatively low operational overhead.

Suppose you want to run an application called payment-api.

You tell Kubernetes:

Keep three replicas of payment-api running.

K3s uses the Kubernetes control plane to maintain that desired state.

If one application Pod crashes, Kubernetes can create a replacement.

If a worker node becomes unavailable, Kubernetes can eventually reschedule eligible workloads onto healthy nodes, subject to resource availability, storage constraints, scheduling rules, and other conditions.

K3s is responsible for:

* Scheduling workloads.
* Managing Pods and Deployments.
* Maintaining the desired number of replicas.
* Restarting failed containers through Kubernetes’ workload management.
* Managing cluster membership and node status.
* Exposing the Kubernetes API.

CloudHeal should not recreate these Kubernetes capabilities unnecessarily.

Instead, it should use the Kubernetes API to understand what is happening and decide when additional intervention is appropriate.

B. CloudHeal Control Plane — the brain

Your existing CloudHeal Control Plane already contains concepts such as:

* Node registry.
* Heartbeat health tracking.
* Incident detection.
* Recovery coordination.
* Recovery policies.
* Recovery execution.
* Persistent event and incident records.

We should extend these capabilities to integrate properly with K3s.

For example, the control plane could observe that a Kubernetes Deployment has fewer ready replicas than expected.

It would investigate the state, record an incident, and determine whether the issue is already being handled by Kubernetes.

If Kubernetes is already recovering successfully, CloudHeal might simply monitor progress.

If the problem persists, CloudHeal could apply an approved recovery policy.

Possible actions include:

* Requesting a restart of a workload through the Kubernetes API.
* Scaling a Deployment, if policy permits.
* Cordon or drain a worker node under carefully defined conditions.
* Escalating an incident that requires human intervention.

These are potential capabilities, not claims that every action is currently implemented.

The control plane decides what should happen; Kubernetes performs the Kubernetes operations.

C. CloudHeal Node Agent — the machine-level observer

Your existing Node Agent is a separate Python service.

It currently provides:

* Node identity.
* System information.
* CPU, memory, and disk metrics.
* Docker runtime discovery.
* Registration with the CloudHeal Control Plane.
* Periodic heartbeats.

We can retain this agent for machine-level visibility.

For a Linux K3s worker, CloudHeal would have two sources of information:

1. Kubernetes information: Is the node Ready? Are its Pods healthy? Are workloads progressing?
2. Node Agent information: What are the machine’s CPU, memory, disk, and agent health conditions?

These sources complement each other.

For example, Kubernetes might report that a node is NotReady, while the Node Agent’s heartbeat is also missing.

Together, those observations help CloudHeal distinguish a machine-level connectivity problem from an application-level failure.

However, the Node Agent should not automatically restart containers independently of Kubernetes when those containers are Kubernetes-managed. Otherwise, two systems could compete to control the same workload.

What about Windows?

We can initially run the Node Agent on a Windows VM for host monitoring.

That Windows VM can report its system metrics and heartbeat to CloudHeal without being a Kubernetes worker.

If we later decide to support Windows workloads inside the K3s cluster, that is a separate compatibility decision. We should not assume that a Windows machine can join the cluster merely because the Node Agent runs on it.

⸻

3. How everything works together

Let’s walk through an example.

Suppose CloudHeal manages an application called web-api, deployed with three replicas.

Scenario A: An application Pod crashes

Step 1 — A failure occurs

One web-api Pod crashes.

Step 2 — Kubernetes notices

Kubernetes observes that the Pod is no longer functioning as expected.

Step 3 — Kubernetes attempts recovery

Kubernetes and its controllers work to restore the desired state. Depending on the failure, this could involve restarting a container or creating a replacement Pod.

Step 4 — CloudHeal observes the situation

CloudHeal reads the relevant Pod and Deployment state through the Kubernetes API.

If the application returns to normal, CloudHeal can record the incident and recovery outcome without performing a duplicate restart.

Step 5 — CloudHeal escalates if necessary

If the Deployment remains unhealthy, CloudHeal can investigate further and apply an approved policy.

The intended outcome is that Kubernetes handles routine orchestration while CloudHeal handles higher-level detection, analysis, and policy-driven intervention.

Scenario B: A worker machine goes offline

Suppose a Linux worker loses power.

Step 1: The Kubernetes control plane stops receiving normal node status updates.

Step 2: The CloudHeal Node Agent also stops sending heartbeats.

Step 3: CloudHeal receives or detects the corresponding health changes.

Step 4: The incident detector correlates the available information.

For example:

Node: linux-worker-02
Kubernetes status: NotReady
CloudHeal heartbeat: Missing
Affected workloads: 2
Incident: Worker node unavailable

Step 5: CloudHeal evaluates the recovery policy.

It should not blindly attempt to restart the machine or reschedule every workload itself.

Kubernetes already has mechanisms for responding to unavailable nodes, although recovery may be delayed by node-monitoring timers, Pod tolerations, storage constraints, and other conditions.

CloudHeal can monitor the outcome and take additional action only when appropriate.

Step 6: When the worker returns, Kubernetes updates its view of the node and CloudHeal’s Node Agent resumes reporting.

CloudHeal can then record the recovery and close the incident according to its lifecycle rules.

A missing heartbeat alone does not prove a machine has failed; network interruptions can produce the same symptom. The recovery policy must account for that uncertainty.

⸻

4. Where does the Kubernetes API fit?

This is the most important architectural addition.

Your current Node Agent discovers Docker by running commands such as:

docker info

That is useful for runtime discovery, but it does not provide a complete view of K3s.

In a Kubernetes-managed environment, CloudHeal should primarily use the Kubernetes API for cluster-level information.

For example:

Information	Primary source
Kubernetes node readiness	Kubernetes API
Pod status	Kubernetes API
Deployment replica counts	Kubernetes API
Desired versus available replicas	Kubernetes API
Node CPU and memory capacity	Kubernetes API
CloudHeal agent heartbeat	Node Agent → Control Plane
Additional host-level metrics	Node Agent
Incident history	CloudHeal database
Recovery policy and audit history	CloudHeal Control Plane

This prevents the system from treating Docker’s local view as the authoritative view of the whole cluster.

Does the Node Agent need to control K3s?

Not necessarily.

I recommend that the first version of the Node Agent remain focused on host monitoring, identity, and heartbeats.

The CloudHeal Control Plane should access the Kubernetes API through a dedicated integration.

That gives us a clear boundary:

Node Agent ──────────> CloudHeal Control Plane
   Host health                 |
                               |
                               v
                         Kubernetes API
                               |
                               v
                              K3s

This is simpler to reason about and reduces the risk of having multiple components independently managing the same workloads.

⸻

5. What happens to your existing code?

We do not need to throw away what you have already built.

Existing component	Proposed role with K3s
registry.py	Maintain CloudHeal node inventory and heartbeat health
api.py	Expose CloudHeal’s node, incident, and workload APIs
incident_detector.py	Detect and classify incidents using appropriate signals
recovery_coordinator.py	Decide whether recovery should be attempted
recovery_executor.py	Execute approved recovery actions
recovery_policy.py	Define permitted recovery behavior
recovery_reconciler.py	Continue its existing reconciliation responsibilities
Node Agent	Continue host identity, metrics, runtime discovery, and heartbeat reporting
SQLite database	Retain appropriate node, incident, recovery, and event records

The precise integration points need to be verified against the existing code before we change anything.

In particular, the current recovery executor may have actions designed around direct Docker operations. We should review those actions before using them against Kubernetes-managed workloads.

A Docker-based recovery action should not automatically be applied to a Kubernetes-managed container. The Kubernetes API should be the normal interface for recovering Kubernetes workloads.

⸻

6. What the final architecture should look like

I would organize CloudHeal into four logical layers.

Layer 1: Infrastructure

The physical or virtual machines:

* Linux servers.
* Linux K3s workers.
* A K3s server or servers.
* Optional Windows VMs for host monitoring.
* Tailscale for private connectivity where appropriate.

Layer 2: Workload orchestration

K3s manages:

* Cluster membership.
* Pods.
* Deployments.
* Services.
* Workload scheduling.
* Routine container recovery.

Layer 3: CloudHeal intelligence

CloudHeal provides:

* Unified node inventory.
* Host and Kubernetes health monitoring.
* Incident detection.
* Incident history.
* Recovery policy evaluation.
* Recovery coordination.
* Auditing and recovery outcomes.

Layer 4: User interface

The dashboard displays:

* Registered machines and their operating systems.
* Kubernetes cluster and node health.
* Workload health.
* Active incidents.
* Recovery status.
* Historical events.
* Manual intervention options.

The dashboard is the user-facing view of CloudHeal, not the component responsible for executing Kubernetes operations.

⸻

7. The implementation order I recommend

We should build this incrementally rather than changing several subsystems at once.

Phase 1 — Establish K3s integration

1. Identify the K3s cluster and its control-plane endpoint.
2. Connect the CloudHeal Control Plane to the Kubernetes API.
3. Read nodes, Pods, and Deployments.
4. Display Kubernetes state in CloudHeal without triggering recovery actions.

Phase 2 — Integrate incident detection

1. Compare observed workload state with desired state.
2. Generate meaningful incidents.
3. Avoid duplicating recovery already being performed by Kubernetes.
4. Record incidents and outcomes.

Phase 3 — Add policy-driven recovery

1. Define which recovery actions are permitted.
2. Use Kubernetes API operations for Kubernetes-managed workloads.
3. Preserve audit history and verification.
4. Test against disposable workloads with automatic recovery disabled outside explicit test windows.

Phase 4 — Complete Windows host integration

1. Run the existing Node Agent on a disposable Windows VM.
2. Validate identity, registration, heartbeat, and system metrics.
3. Verify connectivity loss and recovery.
4. Display the Windows machine in the same CloudHeal inventory as Linux machines.
5. Keep it separate from Kubernetes membership unless Windows worker support is explicitly pursued.

Phase 5 — Build the unified dashboard

Present host health, Kubernetes health, incidents, and recovery outcomes together.

⸻

The most important architectural decision

I would make this the guiding rule for CloudHeal:

K3s owns workload orchestration. CloudHeal owns cross-layer monitoring, incident intelligence, recovery policy, and auditing. The Node Agent owns host-level telemetry.

This prevents overlapping responsibilities and lets CloudHeal grow beyond a single container runtime.

One final distinction: K3s is a Kubernetes distribution, not a replacement for CloudHeal. It provides the orchestration engine that CloudHeal will monitor and interact with.

That gives us a coherent end state: a private-cloud management platform where CloudHeal can monitor Linux and Windows hosts, observe Kubernetes workloads through K3s, and coordinate safe recovery through one control plane.