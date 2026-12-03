""" DSP core for image <-> audio feedback loop

Modules
-------
img_codecs   pure functions: image -> audio (encode) and audio -> image (decode)
color_codecs color space conversion functions
channel  what happens between speaker and mic, plus sync pulse that marks where each frame starts
blend    combine decoded image with live camera frame
loop     one full generation of the loop
"""

from . import blend, channel, color_codecs, img_codecs, loop
from .loop import LoopConfig, LoopState, step

__all__ = ["img_codecs", "color_codecs", "channel", "blend", "loop", "LoopConfig", "LoopState", "step"]
