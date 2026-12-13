# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Closed-loop workload for the local simulator launched by tests.load.run."""

import os
from uuid import uuid4

from locust import HttpUser, task

from tests.load.workload import generation, verify


class StreamClient(HttpUser):
    @task
    def generate(self):
        marker = uuid4()
        account = "alpha" if marker.int & 1 else "beta"
        key = f"{account}-{marker.hex}"
        chat = bool(marker.int & 2)
        path, body = generation(chat, key)
        # A buffered Locust client includes the last byte in the latency measurement.
        # The separate burst test reads incrementally and checks that progress is observable.
        with self.client.post(
            path,
            headers={"Authorization": f"Bearer {os.environ['AUTOLLM_API_KEY']}"},
            json=body,
            catch_response=True,
        ) as response:
            if response.status_code != 200:
                response.failure(f"HTTP {response.status_code}")
                return
            try:
                events = [s[6:] for s in response.text.splitlines() if s.startswith("data: ")]
                verify(events, chat, key)
            except (AssertionError, ValueError, IndexError, TypeError, KeyError):
                response.failure("Missing or mixed stream events")
