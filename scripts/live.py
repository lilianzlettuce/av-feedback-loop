"""Live runner: webcam -> loop -> fullscreen OpenCV window.

    uv run python scripts/live.py                       # simulated room, played on the speakers
    uv run python scripts/live.py --mute                # simulated room, silent
    uv run python scripts/live.py --physical            # real speaker + mic
    uv run python scripts/live.py --list-devices
    uv run python scripts/live.py --codec fm --blend motion --fullscreen
    uv run python scripts/live.py --physical --color --blend motion --codec ofdm  # RGB through color_codecs

Keys:  q/Esc quit | 1-5 codec (1-4 with --color) | b cycle blend | +/- feedback | c CRT | f fullscreen
"""
import argparse
import time

import cv2
import numpy as np

from loopdsp import LoopConfig, blend, color_codecs, img_codecs
from loopdsp.channel import PhysicalRoom, SimulatedRoom
from loopdsp.loop import make_state, step

WIN = "av-feedback-loop"


class SpeakerMonitor:
    """Plays the loop's audio on the speakers when the room is simulated.

    An OutputStream callback (PortAudio's thread) drains a play queue; play() appends a frame, then
    waits until at most `lead` samples are still queued. That lets the sound card's
    clock pace the loop (as PhysicalRoom does): the queue never runs dry (gaps) or
    grows (latency creeping up), which time.sleep alone can't guarantee.

    Parameters
    ----------
    fs : sample rate, Hz
    lead : samples kept queued ahead of the speaker (one frame = 1 frame of latency)
    device : sounddevice output device index (None = system default)
    """

    def __init__(self, fs: int, lead: int, device=None):
        import threading

        import sounddevice as sd  # imported here so --mute runs without PortAudio

        self.lead = lead
        self._queue = np.zeros(0, dtype=np.float32)
        self._cv = threading.Condition()
        self.stream = sd.OutputStream(samplerate=fs, channels=1, dtype="float32",
                                      device=device, callback=self._callback)
        self.stream.start()

    def _callback(self, outdata, frames, time, status):
        with self._cv:
            n = min(frames, len(self._queue))
            outdata[:n, 0] = self._queue[:n]
            outdata[n:, 0] = 0.0          # ran dry: play silence
            self._queue = self._queue[n:]
            self._cv.notify()

    def play(self, audio: np.ndarray):
        with self._cv:
            self._queue = np.concatenate([self._queue, audio.astype(np.float32)])
            self._cv.wait_for(lambda: len(self._queue) <= self.lead, timeout=1.0)

    def close(self):
        self.stream.stop()
        self.stream.close()

# Try one camera index with the macOS AVFoundation backend
def open_camera(index):
    cap = cv2.VideoCapture(index, cv2.CAP_AVFOUNDATION)
    if cap.isOpened() and cap.read()[0]:
        return cap
    cap.release()
    return None


# List the cameras OpenCV can open right now, with their frame size
def list_cameras(max_index=6):
    for index in range(max_index):
        cap = open_camera(index)
        if cap is not None:
            width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            print(f"  camera {index}: {width}x{height}")
            cap.release()

# Convert webcam frame to grayscale float32 in [0, 1] and downsample to loop shape
def camera_to_gray(frame_bgr, shape):
    gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
    # INTER_AREA averages blocks of pixels = proper anti-aliased downsampling
    small = cv2.resize(gray, (shape[1], shape[0]), interpolation=cv2.INTER_AREA)
    return small.astype(np.float32) / 255.0

# Same for color: OpenCV frames are BGR, the codecs expect RGB in [0, 1], shape (H, W, 3)
def camera_to_rgb(frame_bgr, shape):
    rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
    small = cv2.resize(rgb, (shape[1], shape[0]), interpolation=cv2.INTER_AREA)
    return small.astype(np.float32) / 255.0

# CRT effect: Bicubic upscale + phosphor glow + scanlines + vignette
# Grayscale gets a green phosphor tint; color (H, W, 3) keeps its own colors
def crt(img, out_w, out_h):
    big = cv2.resize(img, (out_w, out_h), interpolation=cv2.INTER_CUBIC)
    line_px = out_h / img.shape[0]
    glow = cv2.GaussianBlur(big, (0, 0), line_px * 0.8)
    big = np.clip(0.75 * big + 0.45 * glow, 0, 1)
    rows = np.arange(out_h)
    scanlines = (0.75 + 0.25 * np.cos(np.pi * rows / line_px) ** 2)[:, None]
    yy, xx = np.mgrid[-1:1:out_h * 1j, -1:1:out_w * 1j]
    vignette = np.clip(1.1 - 0.35 * (xx ** 2 + yy ** 2), 0, 1)
    if big.ndim == 3:   # extra channel axis so the (H, W) masks broadcast over R, G, B
        scanlines, vignette = scanlines[..., None], vignette[..., None]
    big = big * scanlines * vignette
    if big.ndim == 3:
        return (big[..., ::-1] * 255).astype(np.uint8)                     # RGB -> BGR
    return (np.dstack([big * 0.8, big, big * 0.85]) * 255).astype(np.uint8)  # BGR

# Plain blocky upscale (CRT off), as a BGR uint8 frame for imshow
def plain(img, out_w, out_h):
    big = (cv2.resize(img, (out_w, out_h), interpolation=cv2.INTER_NEAREST) * 255).astype(np.uint8)
    return cv2.cvtColor(big, cv2.COLOR_RGB2BGR if big.ndim == 3 else cv2.COLOR_GRAY2BGR)


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--codec", default="raster", choices=list(img_codecs.CODECS))
    p.add_argument("--blend", default="crossfade", choices=list(blend.BLENDS))
    p.add_argument("--color", action="store_true", help="RGB loop (color_codecs)")
    p.add_argument("--camera", type=int, default=1) # set this to webcam index
    p.add_argument("--physical", action="store_true", help="real speaker + mic")
    p.add_argument("--mute", action="store_true", help="simulated room: don't play the audio")

    p.add_argument("--list-devices", action="store_true") # use to find the right device index
    p.add_argument("--device", type=int, help="sounddevice device index (input and output)")
    p.add_argument("--mic", type=int, help="mic index (overrides --device for input)")
    p.add_argument("--speaker", type=int, help="speaker index (overrides --device for output)")

    p.add_argument("--fullscreen", action="store_true")
    p.add_argument("--list-cameras", action="store_true")  # find the right --camera index
    a = p.parse_args()

    if a.list_cameras:
        list_cameras()
        return
    if a.list_devices:
        import sounddevice as sd
        print(sd.query_devices())
        return
    if a.color and a.codec not in color_codecs.COLOR_CODECS:
        p.error(f"--codec {a.codec} has no color version; "
                f"choose from {list(color_codecs.COLOR_CODECS)}")

    # Set up stream devices (mic input, speaker output)
    # None for either side -> use system default
    mic = a.mic if a.mic is not None else a.device
    speaker = a.speaker if a.speaker is not None else a.device
    device_pair = (mic, speaker)

    # Initialize loop's configuration and state, and the room (simulated or physical)
    cfg = LoopConfig(codec=a.codec, blend=a.blend, color=a.color)
    room = PhysicalRoom(cfg.fs, device_pair) if a.physical else SimulatedRoom(cfg.fs)
    monitor = None if a.physical or a.mute else SpeakerMonitor(cfg.fs, cfg.frame_len, speaker) # simulation output
    state = make_state(cfg, room) # holds loop's state between generations

    # Open camera and create fullscreen window for live view
    cap = open_camera(a.camera)
    if cap is None:
        # Indices shift when Continuity Camera / USB cams come and go: fall back to camera 0
        print(f"camera {a.camera} not available, falling back to camera 0 "
              f"(run --list-cameras to see what's connected)")
        cap = open_camera(0)
    if cap is None:
        raise SystemExit("could not open any camera")
    cv2.namedWindow(WIN, cv2.WINDOW_NORMAL)
    if a.fullscreen:
        cv2.setWindowProperty(WIN, cv2.WND_PROP_FULLSCREEN, cv2.WINDOW_FULLSCREEN)

    codec_names, blend_names = list(cfg.codecs), list(blend.BLENDS)
    camera_to_image = camera_to_rgb if cfg.color else camera_to_gray
    use_crt, frame_dt = True, 1.0 / cfg.fps
    print(f"{cfg.shape[1]}x{cfg.shape[0]} @ {cfg.fps} fps, {cfg.frame_len} samples/frame")

    # Main loop: read camera, run one generation, show result
    try:
        while True:
            # Read from camera and process
            t0 = time.perf_counter() # measure how long generation took (to pace loop when muted)
            ok, frame = cap.read()
            if ok and state.generation == 0: # first frame -> print the camera's native resolution
                frame_h, frame_w = frame.shape[:2]
                print(f"Default frame dimensions: {frame_w}x{frame_h}") # 1280x720

            # Convert camera frame to color/grayscale and loop img shape 
            live = camera_to_image(frame, cfg.shape) if ok else None

            # Run one generation of loop
            audio_out, _, state = step(state, live)

            # Simulation output: play audio 
            if monitor is not None:
                monitor.play(audio_out)                # blocks ~1 frame: the sound card sets the pace

            # Display the result
            show = state.last_mixed
            display_w, display_h = 960, 720 # 1280, 700 # upscale to display res
            view = crt(show, display_w, display_h) if use_crt else plain(show, cfg.shape[1], cfg.shape[0])
            mode = "color" if cfg.color else "gray"
            cv2.putText(view, f"{cfg.codec} ({mode}) | {cfg.blend} | fb {cfg.feedback:.2f}",
                        (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (200, 255, 200), 1)
            cv2.imshow(WIN, view)

            # Handle keypresses: quit, codec, blend, feedback, CRT, fullscreen
            key = cv2.waitKey(1) & 0xFF
            if key in (ord("q"), 27):
                break
            if ord("1") <= key < ord("1") + len(codec_names):
                # Switch codec (1-5 for grayscale, 1-4 for color)
                cfg.codec = codec_names[key - ord("1")]
            elif key == ord("b"):
                # Cycle through blend functions
                cfg.blend = blend_names[(blend_names.index(cfg.blend) + 1) % len(blend_names)]
            elif key in (ord("+"), ord("=")):
                # Increase feedback (loop contribution) by 0.05, up to 1.0
                cfg.feedback = min(1.0, cfg.feedback + 0.05)
            elif key == ord("-"):
                # Decrease feedback
                cfg.feedback = max(0.0, cfg.feedback - 0.05)
            elif key == ord("c"):
                # Toggle CRT effect
                use_crt = not use_crt
            elif key == ord("f"):
                # Toggle fullscreen
                full = cv2.getWindowProperty(WIN, cv2.WND_PROP_FULLSCREEN)
                cv2.setWindowProperty(WIN, cv2.WND_PROP_FULLSCREEN,
                                      cv2.WINDOW_NORMAL if full else cv2.WINDOW_FULLSCREEN)

            if not a.physical and monitor is None:   # muted simulation has no clock of its own
                time.sleep(max(0.0, frame_dt - (time.perf_counter() - t0)))
    finally:
        # Clean up: close room, monitor, camera, and OpenCV window
        if a.physical:
            room.close()
        if monitor is not None:
            monitor.close()
        cap.release()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
