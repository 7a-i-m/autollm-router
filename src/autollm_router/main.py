# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Build the FastAPI application that Uvicorn imports as `autollm_router.main:app`.

Loading settings here makes startup fail before the server accepts traffic.
Importing the other modules independently requires no deployment credentials.
"""

import logging
import os
from pathlib import Path

from dotenv import load_dotenv

from .api import create_app
from .catalog import load_catalog
from .config import load_config

# Keep environment variables supplied by the deployment ahead of local defaults.
load_dotenv(".env")

# Access logs can include remote file IDs and query strings. Emit the fields
# selected by Trace.finish once, without a second copy from the root logger.
logging.getLogger("uvicorn.access").disabled = True
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("autollm_router.monitoring")
logger.setLevel(logging.INFO)
logger.addHandler(logging.StreamHandler())
logger.propagate = False

# Config validation needs the catalog to check each known model's fixed effort.
catalog_path = os.environ.get("AUTOLLM_CATALOG")
catalog = load_catalog(Path(catalog_path) if catalog_path else None)
config = load_config(Path(os.environ.get("AUTOLLM_CONFIG", "autollm.yaml")), catalog)
app = create_app(config, catalog)
