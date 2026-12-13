# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Uvicorn entry point. Read and validate configuration once at startup."""

import logging
import os
from pathlib import Path

from dotenv import load_dotenv

from .api import create_app
from .catalog import load_catalog
from .config import load_config

load_dotenv(".env")
logging.getLogger("uvicorn.access").disabled = True
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("autollm_router.monitoring")
logger.setLevel(logging.INFO)
logger.addHandler(logging.StreamHandler())
logger.propagate = False

catalog_path = os.environ.get("AUTOLLM_CATALOG")
catalog = load_catalog(Path(catalog_path) if catalog_path else None)
config = load_config(Path(os.environ.get("AUTOLLM_CONFIG", "autollm.yaml")), catalog)
app = create_app(config, catalog)
