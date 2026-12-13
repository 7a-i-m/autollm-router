<!-- SPDX-FileCopyrightText: 2026 AutoLLM Router contributors -->
<!-- SPDX-License-Identifier: GPL-3.0-only -->

# Routing and ownership decisions

Accepted 2026-12-13 for the single-process MVP.

* [Decisions](https://developers.openai.com/api/reference/resources/decisions/methods/create) supports 2–255 choices. A live synthetic request to Luna returned a string choice, confidence, a list of value/probability pairs and token usage. Use one question and separate bounded text evidence. A sole eligible candidate bypasses the decision.
* Use an explicit API allowlist. Files, Containers and their content routes follow the [Files](https://developers.openai.com/api/reference/typescript/resources/files) and [Containers](https://developers.openai.com/api/reference/typescript/resources/containers) contracts. Retrieve, cancel and delete stored Responses by observed ID. No global listing. Inline RAG remains ordinary generation input.
* Provider names identify credentials within one immutable configuration. One service key scopes the whole process. Record the provider for each remote ID and additionally the configuration for tool loops and opaque state. Require a matching parent for container files. Unknown, conflicting and evicted IDs fail closed. Restarting loses ownership, so replicas with independent caches cannot safely share traffic.
* Stream original decoded bytes and observe bounded copies of SSE events before forwarding. One admission slot covers queue exit through the final send. Retry only a connection failure before sending or a rate-limit refusal, once, within the eligible fallback set. Ambiguous errors and side effects preclude retrying.
* The project uses GPL-3.0-only as requested by its maintainer. The provisional licensing suggestion in the original specification is superseded.
