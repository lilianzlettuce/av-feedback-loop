"""Live runner: webcam -> loop -> fullscreen OpenCV window.

    uv run python scripts/live.py                       # simulated room
    uv run python scripts/live.py --physical            # real speaker + mic
    uv run python scripts/live.py --list-devices
    uv run python scripts/live.py --codec fm --blend motion --fullscreen

Keys:  q/Esc quit | 1-4 codec | b cycle blend | +/- feedback | c CRT | f fullscreen
"""
import argparse
import time

import cv2
import numpy as np

from loopdsp import LoopConfig, blend, codecs
from loopdsp.channel import PhysicalRoom, SimulatedRoom
from loopdsp.loop import make_state, step

WIN = "av-feedback-loop"

# Convert webcam frame to grayscale float32 in [0, 1] and downsample to loop shape
def camera_to_gray(frame_bgr, shape):
    gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
    # INTER_AREA averages blocks of pixels = proper anti-aliased downsampling
    small = cv2.resize(gray, (shape[1], shape[0]), interpolation=cv2.INTER_AREA)
    return small.astype(np.float32) / 255.0

# CRT effect: Bicubic upscale + phosphor glow + scanlines + vignette + green tint
def crt(img, out_w, out_h):
    big = cv2.resize(img, (out_w, out_h), interpolation=cv2.INTER_CUBIC)
    line_px = out_h / img.shape[0]
    glow = cv2.GaussianBlur(big, (0, 0), line_px * 0.8)
    big = np.clip(0.75 * big + 0.45 * glow, 0, 1)
    rows = np.arange(out_h)
    big *= (0.75 + 0.25 * np.cos(np.pi * rows / line_px) ** 2)[:, None]
    yy, xx = np.mgrid[-1:1:out_h * 1j, -1:1:out_w * 1j]
    big *= np.clip(1.1 - 0.35 * (xx ** 2 + yy ** 2), 0, 1)
    return (np.dstack([big * 0.8, big, big * 0.85]) * 255).astype(np.uint8)  # BGR


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--codec", default="raster", choices=list(codecs.CODECS))
    p.add_argument("--blend", default="crossfade", choices=list(blend.BLENDS))
    p.add_argument("--camera", type=int, default=2) # set this to webcam index
    p.add_argument("--physical", action="store_true", help="real speaker + mic")
    p.add_argument("--device", type=int, help="sounddevice device index")
    p.add_argument("--list-devices", action="store_true") # use to find the right device index
    p.add_argument("--fullscreen", action="store_true")
    a = p.parse_args()

    if a.list_devices:
        import sounddevice as sd
        print(sd.query_devices())
        return

    cfg = LoopConfig(codec=a.codec, blend=a.blend)
    room = PhysicalRoom(cfg.fs, a.device) if a.physical else SimulatedRoom(cfg.fs)
    state = make_state(cfg, room)

    cap = cv2.VideoCapture(a.camera)
    if not cap.isOpened():
        raise SystemExit(f"could not open camera {a.camera}")
    cv2.namedWindow(WIN, cv2.WINDOW_NORMAL)
    if a.fullscreen:
        cv2.setWindowProperty(WIN, cv2.WND_PROP_FULLSCREEN, cv2.WINDOW_FULLSCREEN)

    codec_names, blend_names = list(codecs.CODECS), list(blend.BLENDS)
    use_crt, frame_dt = True, 1.0 / cfg.fps
    print(f"{cfg.shape[1]}x{cfg.shape[0]} @ {cfg.fps} fps, {cfg.frame_len} samples/frame")

    try:
        while True:
            t0 = time.perf_counter()
            ok, frame = cap.read()
            live = camera_to_gray(frame, cfg.shape) if ok else None
            _, decoded, state = step(state, live)    # PhysicalRoom blocks ~1 frame: sets the pace

            show = state.last_mixed
            view = crt(show, 960, 720) if use_crt else cv2.cvtColor(
                (cv2.resize(show, (960, 720), interpolation=cv2.INTER_NEAREST) * 255
                 ).astype(np.uint8), cv2.COLOR_GRAY2BGR)
            cv2.putText(view, f"{cfg.codec} | {cfg.blend} | fb {cfg.feedback:.2f}",
                        (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (200, 255, 200), 1)
            cv2.imshow(WIN, view)

            key = cv2.waitKey(1) & 0xFF
            if key in (ord("q"), 27):
                break
            if ord("1") <= key < ord("1") + len(codec_names):
                cfg.codec = codec_names[key - ord("1")]
            elif key == ord("b"):
                cfg.blend = blend_names[(blend_names.index(cfg.blend) + 1) % len(blend_names)]
            elif key in (ord("+"), ord("=")):
                cfg.feedback = min(1.0, cfg.feedback + 0.05)
            elif key == ord("-"):
                cfg.feedback = max(0.0, cfg.feedback - 0.05)
            elif key == ord("c"):
                use_crt = not use_crt
            elif key == ord("f"):
                full = cv2.getWindowProperty(WIN, cv2.WND_PROP_FULLSCREEN)
                cv2.setWindowProperty(WIN, cv2.WND_PROP_FULLSCREEN,
                                      cv2.WINDOW_NORMAL if full else cv2.WINDOW_FULLSCREEN)

            if not a.physical:   # the simulation has no clock of its own
                time.sleep(max(0.0, frame_dt - (time.perf_counter() - t0)))
    finally:
        if a.physical:
            room.close()
        cap.release()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
