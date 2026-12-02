Yes — CloudHeal is using Kubernetes now, but there’s an important distinction between the control plane and the Node Agent.

CloudHeal’s current architecture

* Kubernetes: Manages containerized workloads, Deployments, Pods, scaling, and workload recovery.
* CloudHeal Control Plane: Monitors Kubernetes workloads, records incidents, and coordinates recovery actions.
* CloudHeal Node Agent: Registers individual machines, reports system health, sends heartbeats, and exposes container-management endpoints.

Why we’re checking the Node Agent

Your roadmap calls for Windows node integration, not necessarily Windows Kubernetes worker support.

There are two possible approaches:

Approach	What it means
Windows host monitoring	Run the CloudHeal Agent on a Windows VM to report CPU, memory, disk, identity, and heartbeat. Kubernetes continues managing workloads separately.
Windows Kubernetes worker	Join a Windows Server machine to a Kubernetes cluster so it can run compatible Windows container workloads. This requires additional Kubernetes and container-runtime configuration.

These are different capabilities. A Windows VM can be monitored by CloudHeal without being a Kubernetes worker.

What I recommend we clarify

Given that CloudHeal already uses Kubernetes, should our immediate goal be:

A. Add Windows VMs to CloudHeal’s node inventory for monitoring and health reporting.

B. Add Windows Server machines as Kubernetes worker nodes.

C. Both, starting with Windows host monitoring.

I’d lean toward C, in that order, because it establishes Windows node visibility before introducing the additional complexity of Windows workloads in Kubernetes.