"""Color (RGB) versions of the grayscale image <-> audio codecs.

-------- Idea --------
Don't send R, G, B as three equal channels. Convert to YCoCg instead:
    Y  = luma (brightness), in [0, 1]      -> sent at full resolution
    Co = orange-blue difference, [-0.5, 0.5] -> sent at reduced resolution
    Cg = green-magenta difference, [-0.5, 0.5]
Why:
- The eye resolves color far less sharply than brightness, so chroma can be
  downsampled 2x per axis (4:2:0, like JPEG/MPEG). Color then costs only
  1.5x the data of grayscale instead of 3x.
- Chroma is centered on 0 (gray = 0), which suits audio (no DC). A gain error
  on a chroma channel only changes *saturation*, not hue, so a quieter room
  makes colors fade toward gray instead of turning the image green.
- Luma errors (noise, reverb) stay colorless.

-------- Conventions --------
rgb: float32 array, shape (H, W, 3), values in [0, 1]
Every color codec has:
- encode(rgb, n)          -> audio of n samples
- decode(audio, shape)    -> rgb image of shape (H, W, 3)
"""
import numpy as np
from scipy.fft import dctn, idctn
from scipy.ndimage import uniform_filter, zoom

from .img_codecs import (CODECS, FS, _ofdm_bins, coef_weights, dct_decode,
                         dct_encode, zigzag_idx)


# ----- Color space -----

def rgb_to_ycocg(rgb: np.ndarray):
    """Split an (H, W, 3) RGB image into Y in [0,1] and Co, Cg in [-0.5, 0.5]."""
    red, green, blue = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    luma = 0.25 * red + 0.5 * green + 0.25 * blue
    chroma_orange = 0.5 * (red - blue)
    chroma_green = -0.25 * red + 0.5 * green - 0.25 * blue
    return luma, chroma_orange, chroma_green


def ycocg_to_rgb(luma, chroma_orange, chroma_green) -> np.ndarray:
    """Exact inverse of rgb_to_ycocg; result clipped to [0, 1] for display."""
    luma_minus_green = luma - chroma_green
    red = luma_minus_green + chroma_orange
    green = luma + chroma_green
    blue = luma_minus_green - chroma_orange
    return np.clip(np.stack([red, green, blue], axis=-1), 0, 1).astype(np.float32)


def resize_plane(plane: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
    """Bilinear resize of a 2-D plane; box-blurs first when shrinking to avoid aliasing."""
    shrink = max(plane.shape[0] / shape[0], plane.shape[1] / shape[1])
    if shrink > 1:
        plane = uniform_filter(plane, size=int(round(shrink)), mode="nearest")
    factors = (shape[0] / plane.shape[0], shape[1] / plane.shape[1])
    out = zoom(plane, factors, order=1, mode="nearest", grid_mode=True)
    return out[: shape[0], : shape[1]].astype(np.float32)


def chroma_shape(shape: tuple[int, int], factor: int) -> tuple[int, int]:
    """Size of a chroma plane after downsampling by `factor` per axis."""
    return (max(1, -(-shape[0] // factor)), max(1, -(-shape[1] // factor)))


# ----- Option A: time multiplexing (raster, fm, dct) -----
# Send the three planes one after another inside the frame, like the Robot36 /
# Martin SSTV modes: [ Y ...... | Co .. | Cg .. ]. Each segment reuses the
# grayscale codec unchanged; chroma is shifted by +0.5 into the [0, 1] range
# those codecs expect. Segment lengths are proportional to pixel counts, so
# every pixel gets the same number of samples it gets in the grayscale version.

def segment_lengths(n: int, shape: tuple[int, int], factor: int) -> tuple[int, int]:
    """Samples for the luma segment and for each of the two chroma segments."""
    luma_pixels = shape[0] * shape[1]
    chroma_pixels = np.prod(chroma_shape(shape, factor))
    chroma_len = int(n * chroma_pixels / (luma_pixels + 2 * chroma_pixels))
    return n - 2 * chroma_len, chroma_len


def make_time_split_codec(encode, decode, factor=2, luma_kwargs=None, chroma_kwargs=None):
    """Wrap a grayscale (encode, decode) pair into an RGB pair by time multiplexing.

    Parameters
    ----------
    encode, decode : grayscale codec functions from image_codecs
    factor : chroma downsampling per axis (2 -> 4:2:0, 1 -> full-res color)
    luma_kwargs, chroma_kwargs : extra keyword args for each segment's codec
        (e.g. a smaller `keep` for the dct chroma segments, which are short)

    Returns
    -------
    (color_encode, color_decode) functions
    """
    luma_kwargs = luma_kwargs or {}
    chroma_kwargs = chroma_kwargs or {}

    def color_encode(rgb, n):
        luma, chroma_orange, chroma_green = rgb_to_ycocg(rgb)
        small = chroma_shape(luma.shape, factor)
        luma_len, chroma_len = segment_lengths(n, luma.shape, factor)
        segments = [encode(luma, luma_len, **luma_kwargs)]
        for chroma in (chroma_orange, chroma_green):
            segments.append(encode(resize_plane(chroma, small) + 0.5, chroma_len, **chroma_kwargs))
        return np.concatenate(segments).astype(np.float32)

    def color_decode(audio, shape):
        small = chroma_shape(shape, factor)
        luma_len, chroma_len = segment_lengths(len(audio), shape, factor)
        luma = decode(audio[:luma_len], shape, **luma_kwargs)
        chroma_planes = []
        for start in (luma_len, luma_len + chroma_len):
            plane = decode(audio[start:start + chroma_len], small, **chroma_kwargs) - 0.5
            chroma_planes.append(resize_plane(plane, shape))
        return ycocg_to_rgb(luma, *chroma_planes)

    return color_encode, color_decode


# ----- Option B: extra OFDM carriers (ofdm) -----
# All three planes are sent at the same time on one shared comb of carriers.
# Chroma carriers are *interleaved* among the luma ones rather than given their
# own band, so a room-mode peak or notch disturbs a little of everything
# instead of wiping out one color channel (which would tint the whole frame).

def plane_to_coeffs(plane, keep):
    """Lowest `keep` zig-zag DCT coefficients, normalized as in ofdm_encode."""
    h, w = plane.shape
    rows, cols = (a[:keep] for a in zigzag_idx(h, w))
    dct = dctn(plane, norm="ortho") / np.sqrt(h * w)
    return dct[rows, cols] / coef_weights(rows, cols)


def coeffs_to_plane(coeffs, shape):
    """Inverse of plane_to_coeffs (missing coefficients are zero)."""
    h, w = shape
    keep = len(coeffs)
    rows, cols = (a[:keep] for a in zigzag_idx(h, w))
    dct = np.zeros(shape, np.float32)
    dct[rows, cols] = coeffs * coef_weights(rows, cols) * np.sqrt(h * w)
    return idctn(dct, norm="ortho")


def carrier_order(keep_luma, keep_chroma):
    """Spread carriers evenly: returns (plane_id, coeff_index) per carrier, low to high.

    plane_id 0 = Y, 1 = Co, 2 = Cg. Each plane's low-order coefficients stay on
    low carriers, and the three planes are interleaved across the band.
    """
    slots = [(i / keep_luma, 0, i) for i in range(keep_luma)]
    for plane_id in (1, 2):
        offset = plane_id / 3  # stagger Co and Cg so they don't sit side by side
        slots += [((i + offset) / keep_chroma, plane_id, i) for i in range(keep_chroma)]
    slots.sort()
    return np.array([s[1] for s in slots]), np.array([s[2] for s in slots])


def ofdm_color_encode(rgb, n, keep_luma=256, keep_chroma=48, factor=2, scale=0.1,
                      fs=FS, f_low=300.0, f_high=6000.0):
    """Encode an RGB image as one OFDM frame with luma + interleaved chroma carriers.

    Parameters
    ----------
    rgb : (H, W, 3) float32 image in [0, 1]
    n : output length in samples (one frame)
    keep_luma : DCT coefficients / carriers for Y
    keep_chroma : DCT coefficients / carriers for each of Co and Cg
    factor : chroma downsampling per axis before the DCT
    scale : carrier amplitude per unit of weighted coefficient
    fs : sample rate, Hz
    f_low, f_high : band the carriers are spread over, Hz

    Returns
    -------
    (n,) float32 audio
    """
    luma, chroma_orange, chroma_green = rgb_to_ycocg(rgb)
    small = chroma_shape(luma.shape, factor)
    coeffs_per_plane = [
        plane_to_coeffs(luma - 0.5, keep_luma),
        plane_to_coeffs(resize_plane(chroma_orange, small), keep_chroma),
        plane_to_coeffs(resize_plane(chroma_green, small), keep_chroma),
    ]
    plane_ids, coeff_ids = carrier_order(keep_luma, keep_chroma)
    carrier_values = np.array([coeffs_per_plane[p][i] for p, i in zip(plane_ids, coeff_ids)])

    spectrum = np.zeros(n // 2 + 1, dtype=np.complex128)
    spectrum[_ofdm_bins(n, len(carrier_values), fs, f_low, f_high)] = scale * carrier_values * n / 2
    return np.fft.irfft(spectrum, n=n).astype(np.float32)


def ofdm_color_decode(audio, shape, keep_luma=256, keep_chroma=48, factor=2, scale=0.1,
                      fs=FS, f_low=300.0, f_high=6000.0):
    """Decode an OFDM color frame; all parameters must match ofdm_color_encode.

    Returns
    -------
    (H, W, 3) float32 RGB image, clipped to [0, 1]
    """
    n = len(audio)
    plane_ids, coeff_ids = carrier_order(keep_luma, keep_chroma)
    spectrum = np.fft.rfft(audio)
    carrier_values = spectrum[_ofdm_bins(n, len(plane_ids), fs, f_low, f_high)].real * 2 / n / scale

    coeffs_per_plane = [np.zeros(keep_luma), np.zeros(keep_chroma), np.zeros(keep_chroma)]
    for value, p, i in zip(carrier_values, plane_ids, coeff_ids):
        coeffs_per_plane[p][i] = value

    small = chroma_shape(shape, factor)
    luma = coeffs_to_plane(coeffs_per_plane[0], shape) + 0.5
    chroma_orange = resize_plane(coeffs_to_plane(coeffs_per_plane[1], small), shape)
    chroma_green = resize_plane(coeffs_to_plane(coeffs_per_plane[2], small), shape)
    return ycocg_to_rgb(luma, chroma_orange, chroma_green)


# ----- Registry -----
# raster/fm reuse the grayscale codecs as-is. dct needs a smaller `keep` for
# luma and for the short chroma segments (keep must be <= segment length).
COLOR_CODECS = {
    "raster": make_time_split_codec(*CODECS["raster"]),
    "fm": make_time_split_codec(*CODECS["fm"]),
    "dct": make_time_split_codec(dct_encode, dct_decode,
                                 luma_kwargs={"keep": 1536}, chroma_kwargs={"keep": 256}),
    "ofdm": (ofdm_color_encode, ofdm_color_decode),
}


def color_test_pattern(shape: tuple[int, int] = (48, 64)) -> np.ndarray:
    """Synthetic RGB input: colored circle, bar, hue ramp and a gray patch."""
    H, W = shape
    y, x = np.mgrid[0:H, 0:W]
    hue = x / W
    rgb = np.stack([0.5 + 0.4 * np.cos(2 * np.pi * (hue - k / 3)) for k in range(3)], -1) * 0.6
    rgb[(x - W * 0.35) ** 2 + (y - H * 0.5) ** 2 < (H * 0.28) ** 2] = (0.9, 0.2, 0.15)  # red circle
    rgb[:, int(W * 0.7):int(W * 0.75)] = (0.2, 0.4, 1.0)                               # blue bar
    rgb[int(H * 0.8):, int(W * 0.6):] = (0.6, 0.6, 0.6)                                # gray patch
    return rgb.astype(np.float32)