"""Fill-driven counterfactual hedge shadow (never places live orders)."""

from .engine import ShadowEngine
from .report import shadow_status_lines
from .store import ShadowStore

__all__ = ["ShadowEngine", "ShadowStore", "shadow_status_lines"]
