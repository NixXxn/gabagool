"""STATUS / report helpers for the shadow engine."""

from __future__ import annotations

from typing import Any, Dict, List, Optional


def shadow_status_lines(summary: Optional[Dict[str, Any]]) -> List[str]:
    if not summary or not summary.get("enabled"):
        return []
    lines = [
        f"  Shadow: {summary.get('open_positions', 0)} open | "
        f"strategies {','.join(summary.get('strategies') or [])}"
    ]
    pnls = summary.get("pnl_by_strategy") or {}
    if pnls:
        parts = [f"{name} ${float(pnl):+.2f}" for name, pnl in sorted(pnls.items())]
        lines.append("  Shadow PnL: " + " | ".join(parts))
    return lines
