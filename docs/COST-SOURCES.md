# LiveKit Cloud pricing (sources for the cost model)

Read 2026-11-22 from https://livekit.com/pricing (livekit.io/pricing redirects there) and
https://docs.livekit.io/home/cloud/quotas-and-limits/. Re-check before quoting outside the team.

| | Build | Ship | Scale | Enterprise |
| --- | --- | --- | --- | --- |
| Base | $0 | from $50/mo | from $500/mo | custom |
| WebRTC (participant connection) minutes | 5,000 (hard cap) | 150,000, then $0.0005/min | 1.5M, then $0.0004/min | custom |
| Concurrent connections ("end users and agents") | 100 | 1,000 | 5,000 | custom |
| Downstream data transfer | 50 GB | 250 GB, then $0.12/GB | 3 TB, then $0.10/GB | custom |
| Agent session minutes (agents **deployed on** LiveKit Cloud only) | 1,000 | 5,000, then $0.01/min | 50,000, then $0.01/min | custom |
| Concurrent agent sessions (Cloud-deployed agents only) | 5 | 20 | starts at 50, more on request (up to 600) | custom |

Quotes that decide which meters apply to us:
- Agent session minutes: "Active time that an agent deployed to LiveKit Cloud is connected to a WebRTC or Telephony
  session." Concurrent agent sessions: "across all agents deployed on LiveKit Cloud".
- Concurrent connections: "Number of end users and agents connected to our network" (agents count).
- WebRTC minutes: "Time that a single user is connected to LiveKit Cloud via a LiveKit SDK."
- Build plan: "the included allowance acts as a hard cap ... new requests fail rather than incurring overage".

**How it maps to the three services (inference, confirm with LiveKit sales):**
- Self-hosted workers (our k8s) joining a LiveKit Cloud room: no agent-session meter; each of nva, bridge and recorder
  is a connection: **3 connections per call**, so ~3 WebRTC minutes per call-minute, and concurrent calls are capped at
  connections / 3 (Ship ~333, Scale ~1,666).
- If the three workers were deployed *on* LiveKit Cloud instead: $0.01/min **per agent** (~$0.03 per call-minute) and
  the concurrent-agent-session cap (Ship 20 sessions = ~6 calls).
- No egress charge: the recorder records itself (LiveKit Egress not used). Data transfer: each call subscribes about
  four Opus audio tracks plus nva's data streams; order of 1 MB per call-minute.
- The single service uses no LiveKit for custom websocket and Vapi agents. For LiveKit agents under test, both systems
  join the **customer's** LiveKit project, so that cost is not ours in either design.
