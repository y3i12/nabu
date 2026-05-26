"""
TUI subsystem: shared frame-cache primitives for tree-style views.
"""
from nabu.tui.viewable_frame import ViewableFrame, hydrate_frame_from_kuzu
from nabu.tui.frame_cache import FrameCache

__all__ = ['ViewableFrame', 'hydrate_frame_from_kuzu', 'FrameCache']
