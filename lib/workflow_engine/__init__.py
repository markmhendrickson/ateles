"""Workflow step readers for ateles#956.

``engine.open_steps`` is the earlier declaration and hydration slice. It can
raise a checkpoint through a guarded non-production writer.

``claimable.open_claimable_work`` projects the next claimable steps and owners
from an existing ``workflow_definition`` record and a task's gate status.
``claimable.read_claimable_work`` adapts a complete record query page to that
pure projection. Neither claimable entry point writes a record or changes
the live dispatcher. Lease claims, verdict reads, and batch state remain
later work.
"""

from __future__ import annotations
