# SPDX-License-Identifier: Apache-2.0
"""The worker that runs jobs with SiPath over its MCP server (Phase A, PR A3)."""

from pilot.workers.sipath.worker import SettingsError, SiPathWorker

__all__ = ["SettingsError", "SiPathWorker"]
