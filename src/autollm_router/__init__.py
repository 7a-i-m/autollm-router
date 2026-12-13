# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Route a single OpenAI-compatible model name to configured provider accounts.

Start with `main.app` for deployment or `api.create_app` to supply a configuration
and HTTP transport in tests. For a generation request, follow `api` into
`routing` for model selection and `relay` for the return path.
"""
