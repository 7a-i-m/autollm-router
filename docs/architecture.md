<!-- SPDX-FileCopyrightText: 2026 AutoLLM Router contributors -->
<!-- SPDX-License-Identifier: GPL-3.0-only -->

# Routing decisions

- **Filter first.** [Routing](../src/autollm_router/routing.py) checks capabilities
  and ownership before sending evidence to Decisions. If no candidate qualifies,
  the router returns HTTP 400. A single match skips the decision call.
- **Keep state with its owner.** [Affinity](../src/autollm_router/affinity.py)
  ties files to accounts and tool calls to model configurations. Unknown or
  conflicting IDs fail closed. Independent replicas cannot share this cache.
- **Observe before forwarding.** The [relay](../src/autollm_router/relay.py)
  records citations before clients see them so downloads can start mid-stream.
  Each request holds its slot through the last write to bound slow clients.
- **Estimate costs on request.** With `response_costs` enabled, the
  [cost calculator](../src/autollm_router/costs.py) combines earlier attempts
  from the request trace with the terminal generation report. The relay uses
  the same SSE parser for observation and editing and buffers at most one
  event for editing. Usage accounting still runs once after delivery.
- **Restrict resource access.** Only [listed operations](../src/autollm_router/resources.py)
  reach providers. This prevents arbitrary forwarding and account-wide listings.
