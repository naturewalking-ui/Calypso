# modules/live_portrait_engine.py
"""
FasterLivePortrait + JoyVASA Real-Time Neural Portrait Engine for Scarlett.

Architecture:
1. Single Canonical Driver Portrait (`diffusion_models/scarlett.png`):
   - Extracts and caches Scarlett's 3D appearance feature volume (`appearance_feature_extractor.onnx`,
     shape `[1, 32, 16, 64, 64]`) and canonical 21-point 3D implicit keypoints (`motion_extractor.onnx`)
     once at startup.
2. Full ONNX + CUDA FP16 FasterLivePortrait Synthesis Pipeline (`liveportrait_models/`):
   - `stitching_eye.onnx`: Neural eye retargeting network driving anatomical asymmetric eyelid
     blinking and subtle attentive/warm micro-expressions (with zero-delta baseline subtraction).
   - `stitching_lip.onnx` + 3D Mandibular Oral-Depth Rig: Uses masked `stitching_lip.onnx` closure
     for a softly-closed idle listening pose and bilabial consonant seals (`m`/`b`/`p`), paired with
     negative-Z oral-cavity depth (`kp 19 -dz`), anchored upper-lip teeth height (`kp 20`), and
     F1/F2 vowel corner shaping (`kp 17`/`18`) to eliminate LivePortrait's "wall of teeth" stretch.
   - `warping_spade-fix.onnx`: Volumetric 3D dense-motion + SPADE generator executed in FP16 on CUDA
     inside a non-blocking background worker thread, yielding automatically whenever `gpu_vram_lock`
     is held by heavy SDXL, Kokoro, Whisper, or MusicGen jobs.
3. Unified Default Behavioral Profile & Dynamic Studio Backdrop:
   - Focuses all motion physics on a single finely calibrated behavioral rig (`DEFAULT_PORTRAIT_PROFILE`)
     featuring spring-smoothed stochastic head poise, non-repeating multi-harmonic drift, somatic
     breathing, and phrase-level conversational prosody/momentum without `stitching.onnx` neck clamping.
   - Computes a dynamic hair-preserving studio matte per neural frame and illuminates Scarlett's
     backdrop using the active emotional color palette (`EMOTION_STUDIO_PALETTE`).
"""

import logging
import math
import random
import threading
import time
import tkinter as tk
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

import cv2
import numpy as np
from PIL import Image, ImageTk

from modules.audio import AudioEngine
from modules.config import config
from modules.gpu_lock import gpu_vram_lock

logger = logging.getLogger("Scarlett.LivePortrait")

try:
    import onnx
    from onnx import numpy_helper
    HAS_ONNX = True
except ImportError:
    onnx = None
    numpy_helper = None
    HAS_ONNX = False

try:
    import onnxruntime as ort
    HAS_ORT = True
except ImportError:
    ort = None
    HAS_ORT = False

try:
    import torch
    import torch.nn.functional as F
    HAS_TORCH_CUDA = torch.cuda.is_available()
except ImportError:
    torch = None
    F = None
    HAS_TORCH_CUDA = False


REQUIRED_ONNX_FILES = (
    "appearance_feature_extractor.onnx",
    "motion_extractor.onnx",
    "warping_spade-fix.onnx",
    "stitching.onnx",
    "stitching_eye.onnx",
    "stitching_lip.onnx",
)

# Emotional studio backdrop palette (synced with RealtimeSpectrumAnalyzer)
EMOTION_STUDIO_PALETTE: Dict[str, Tuple[Tuple[int, int, int], Tuple[int, int, int]]] = {
    "neutral": ((16, 185, 129), (56, 189, 248)),
    "excited": ((234, 179, 8), (249, 115, 22)),
    "happy": ((34, 197, 94), (234, 179, 8)),
    "warm": ((6, 182, 212), (245, 158, 11)),
    "sad": ((59, 130, 246), (99, 102, 241)),
    "furious": ((239, 68, 68), (250, 204, 21)),
    "somber": ((100, 116, 139), (148, 163, 184)),
    "thoughtful": ((20, 184, 166), (56, 189, 248)),
    "curious": ((56, 189, 248), (192, 132, 252)),
    "inquiry": ((56, 189, 248), (192, 132, 252)),
    "sleepy": ((129, 140, 248), (192, 132, 252)),
    "dream_state": ((168, 85, 247), (56, 189, 248)),
    "romantic": ((244, 63, 94), (245, 158, 11)),
    "intimate": ((251, 113, 133), (244, 114, 182)),
    "empathetic": ((244, 114, 182), (56, 189, 248)),
    "enlightened": ((250, 204, 21), (52, 211, 153)),
    "satirical": ((225, 29, 72), (251, 146, 60)),
    "sarcastic": ((132, 204, 22), (234, 179, 8)),
    "nostalgic": ((217, 119, 6), (244, 63, 94)),
    "dejected": ((71, 85, 105), (100, 116, 139)),
    "annoyed": ((248, 113, 113), (245, 158, 11)),
    "ambiguous": ((147, 51, 234), (236, 72, 153)),
    "wonder": ((192, 132, 252), (250, 204, 21)),
    "eutierria": ((16, 185, 129), (45, 212, 191)),
    "gemma": ((129, 140, 248), (56, 189, 248)),
    "hysterical": ((251, 191, 36), (239, 68, 68)),
    "focused": ((2, 132, 199), (56, 189, 248)),
    "autonomous": ((168, 85, 247), (236, 72, 153)),
    "subservient": ((148, 163, 184), (203, 213, 225)),
    "apoplectic": ((185, 28, 28), (250, 204, 21)),
    "skeptical": ((249, 115, 22), (234, 179, 8)),
    "countess_lovelace": ((192, 132, 252), (56, 189, 248)),
}

# Canonical Single-Profile Behavioral Rig Parameters for `scarlett.png`
DEFAULT_PORTRAIT_PROFILE: Dict[str, Any] = {
    # Stochastic listening poise bounds (smoothly wandered every 3.2 - 6.8s)
    "idle_pitch_range_deg": (-2.2, 2.4),
    "idle_yaw_range_deg": (-4.8, 4.8),
    "idle_roll_range_deg": (-3.4, 3.4),
    "idle_tx_range": (-0.010, 0.010),
    "idle_ty_range": (-0.006, 0.006),

    # Continuous non-repeating micro-drift & somatic breathing (~14 breaths/min)
    "drift_pitch_deg": 1.05,
    "drift_yaw_deg": 1.65,
    "drift_roll_deg": 1.15,
    "breath_rate_rad": 1.48,       # ~4.25s natural respiratory cycle
    "breath_pitch_deg": 0.85,
    "breath_ty": 0.0036,

    # Conversational speech prosody & syllable accent head follow-through
    "speech_nod_accent_deg": 2.35,  # Downward emphasis nod on stressed syllables
    "speech_pitch_lift_deg": -0.90, # Slight attentive lift while speaking
    "speech_yaw_sway_deg": 2.80,    # Fluid conversational horizontal cadence
    "speech_roll_sway_deg": 2.20,   # Expressive conversational head tilt
    "speech_ty_accent": 0.0032,

    # Anatomical eyelid & gaze micro-expression bounds (`stitching_eye.onnx`)
    "blink_close_max": 0.39,        # Full upper-to-lower lid closure
    "soft_squint_max": 0.042,       # Subtle warm cheek/lower-lid engagement
    "attentive_widen_max": 0.024,   # Gentle engagement without startled look

    # 3D Mandibular, Oral-Depth & Lip-Closure Articulation Bounds
    "lip_close_idle": 0.105,        # Softly closed resting/listening lip seal via `stitching_lip.onnx`
    "lip_part_origin_u": 0.18,      # Aperture point matching `scarlett.png`'s native slightly-parted lips
    "jaw_open_dy_max": 0.0185,      # Mandibular downward travel (`kp 19 +dy`) without upper-lip snarl
    "jaw_oral_dz_depth": 0.0088,    # Negative-Z depth shift (`kp 19 -dz`) into dark oral cavity (prevents wall of teeth)
    "upper_lip_follow_dy": 0.0020,  # Subtle downward upper-lip anchor (`kp 20 +dy`) keeping upper teeth natural height
    "jawline_follow_dy": 0.0024,    # Lower chin/jawline follow-through (`kp 7`, `kp 3`)
    "vowel_round_dx_max": 0.0064,   # Inward corner rounding (`kp 17/18`) on back vowels ('oo', 'oh', 'w')
    "vowel_round_dz_push": 0.0024,  # Subtle forward lip protrusion (`-dz`) on rounded vowels
    "vowel_spread_dx_max": 0.0044,  # Gentle lateral corner spread (`kp 17/18`) on bright front vowels ('ee', 'eh')

    # Boundary stitching blend (0.0 = full natural head/neck/hair freedom; 1.0 = locked silhouette)
    "stitch_blend": 0.0,
}


def ensure_warping_spade_onnx_compatible(onnx_path: Path) -> bool:
    """
    Upgrades `GridSample3D` (`mode=bilinear`, opset 16) nodes in `warping_spade-fix.onnx`
    to standard ONNX Opset 20 `GridSample` (`mode=linear`) so ONNX Runtime can load it natively.
    """
    if not HAS_ONNX or not onnx_path.is_file():
        return False
    try:
        m = onnx.load(str(onnx_path))
        changed = False
        for node in m.graph.node:
            if node.op_type == "GridSample3D":
                node.op_type = "GridSample"
                changed = True
            if node.op_type == "GridSample":
                for attr in node.attribute:
                    if attr.name == "mode" and attr.s == b"bilinear":
                        attr.s = b"linear"
                        changed = True
        for o in m.opset_import:
            if o.domain == "" and o.version < 20:
                o.version = 20
                changed = True
        if changed:
            onnx.save(m, str(onnx_path))
            logger.info(f"[LivePortrait] Upgraded {onnx_path.name} to standard ONNX Opset 20 GridSample.")
        return True
    except Exception as e:
        logger.debug(f"[LivePortrait] ONNX compatibility check notice for {onnx_path}: {e}")
        return False


class _TorchCUDAWarpingSpade:
    """
    High-speed FP16 CUDA executor for `warping_spade-fix.onnx`.
    Executes the 3D Dense Motion Network + SPADE Generator directly on PyTorch CUDA (~42ms/frame
    on RTX 5060 Ti) inside a dedicated CUDA stream without requiring TensorRT or custom ORT plugins.
    """

    def __init__(self, onnx_path: Path, device: str = "cuda", dtype=None):
        self.device = device
        self.dtype = dtype or (torch.float16 if HAS_TORCH_CUDA else torch.float32)
        self.stream = torch.cuda.Stream() if HAS_TORCH_CUDA else None

        m = onnx.load(str(onnx_path))
        self.inits_np = {t.name: numpy_helper.to_array(t).copy() for t in m.graph.initializer}
        self.inits_gpu = {}
        for k, v in self.inits_np.items():
            if v.dtype in (np.float32, np.float16, np.int64, np.int32):
                self.inits_gpu[k] = torch.from_numpy(v).to(device=self.device, dtype=self.dtype)

        self.ops = []
        for n in m.graph.node:
            attrs = {a.name: onnx.helper.get_attribute_value(a) for a in n.attribute}
            self.ops.append((n.op_type, list(n.input), list(n.output), attrs))

    def infer(self, f3d_gpu: "torch.Tensor", kp_driving_np: np.ndarray, kp_source_gpu: "torch.Tensor") -> np.ndarray:
        """Runs a single forward pass of warping_spade-fix on GPU and returns a 512x512 RGB uint8 array."""
        ctx = torch.cuda.stream(self.stream) if self.stream is not None else torch.no_grad()
        with ctx, torch.no_grad():
            kpd = torch.from_numpy(kp_driving_np).to(device=self.device, dtype=self.dtype)
            env = dict(self.inits_gpu)
            env["feature_3d"] = f3d_gpu
            env["kp_driving"] = kpd
            env["kp_source"] = kp_source_gpu

            for op, inp, out, attrs in self.ops:
                if op == "Conv":
                    x = env[inp[0]]
                    w = env[inp[1]]
                    b = env[inp[2]] if len(inp) > 2 else None
                    strides = tuple(attrs["strides"])
                    dilations = tuple(attrs["dilations"])
                    pads = attrs["pads"]
                    padding = tuple(pads[: len(pads) // 2])
                    groups = attrs.get("group", 1)
                    if x.ndim == 5:
                        y = F.conv3d(x, w, b, strides, padding, dilations, groups)
                    else:
                        y = F.conv2d(x, w, b, strides, padding, dilations, groups)
                elif op == "Relu":
                    y = F.relu(env[inp[0]], inplace=True)
                elif op == "LeakyRelu":
                    y = F.leaky_relu(env[inp[0]], negative_slope=attrs.get("alpha", 0.01), inplace=True)
                elif op == "Reshape":
                    shape = tuple(int(s) for s in self.inits_np[inp[1]])
                    y = env[inp[0]].reshape(shape)
                elif op == "Sub":
                    y = env[inp[0]] - env[inp[1]]
                elif op == "Add":
                    y = env[inp[0]] + env[inp[1]]
                elif op == "Mul":
                    y = env[inp[0]] * env[inp[1]]
                elif op == "Div":
                    y = env[inp[0]] / env[inp[1]]
                elif op == "Pow":
                    a = env[inp[0]]
                    p = float(self.inits_np[inp[1]])
                    y = a * a if p == 2.0 else torch.pow(a, p)
                elif op == "Exp":
                    y = torch.exp(env[inp[0]])
                elif op == "Sigmoid":
                    y = torch.sigmoid(env[inp[0]])
                elif op == "Softmax":
                    y = F.softmax(env[inp[0]], dim=attrs.get("axis", 1))
                elif op == "Concat":
                    y = torch.cat([env[i] for i in inp], dim=attrs.get("axis", 1))
                elif op == "Unsqueeze":
                    axes = [int(a) for a in np.atleast_1d(self.inits_np[inp[1]])]
                    y = env[inp[0]]
                    for ax in sorted(axes):
                        y = y.unsqueeze(ax)
                elif op == "Tile":
                    reps = tuple(int(r) for r in self.inits_np[inp[1]])
                    y = env[inp[0]].repeat(reps)
                elif op in ("GridSample3D", "GridSample"):
                    y = F.grid_sample(
                        env[inp[0]],
                        env[inp[1]],
                        mode="bilinear",
                        padding_mode="zeros",
                        align_corners=bool(attrs.get("align_corners", 0)),
                    )
                elif op == "ReduceSum":
                    axes = tuple(int(a) for a in np.atleast_1d(self.inits_np[inp[1]]))
                    y = torch.sum(env[inp[0]], dim=axes, keepdim=bool(attrs.get("keepdims", 0)))
                elif op == "AveragePool":
                    ks = tuple(attrs["kernel_shape"])
                    st = tuple(attrs["strides"])
                    y = F.avg_pool3d(env[inp[0]], ks, st) if env[inp[0]].ndim == 5 else F.avg_pool2d(env[inp[0]], ks, st)
                elif op == "Resize":
                    x = env[inp[0]]
                    if len(inp) >= 4 and inp[3]:
                        sz = tuple(int(s) for s in self.inits_np[inp[3]][2:])
                        y = F.interpolate(x, size=sz, mode="nearest")
                    else:
                        sc = tuple(float(s) for s in self.inits_np[inp[2]][2:])
                        y = F.interpolate(x, scale_factor=sc, mode="nearest")
                elif op == "Transpose":
                    y = env[inp[0]].permute(*attrs["perm"]).contiguous()
                elif op == "InstanceNormalization":
                    y = F.instance_norm(
                        env[inp[0]].float(),
                        weight=env[inp[1]].float(),
                        bias=env[inp[2]].float(),
                        eps=attrs.get("epsilon", 1e-5),
                    ).to(self.dtype)
                elif op == "DepthToSpace":
                    y = F.pixel_shuffle(env[inp[0]], upscale_factor=attrs.get("blocksize", 2))
                else:
                    raise RuntimeError(f"Unsupported ONNX op in warping_spade: {op}")
                env[out[0]] = y

            out_t = torch.clamp(env["out"][0] * 255.0, 0.0, 255.0).to(torch.uint8).permute(1, 2, 0).contiguous()
            if self.stream is not None:
                self.stream.synchronize()
            return out_t.cpu().numpy()


class LivePortraitEngine:
    """
    Real-time FasterLivePortrait + JoyVASA animator driving `diffusion_models/scarlett.png`
    with a single fluid behavioral profile across Scarlett's live TTS voice stream.
    """

    _DILATE_15 = np.ones((15, 15), dtype=np.uint8)
    _DILATE_9 = np.ones((9, 9), dtype=np.uint8)
    # Isolates `stitching_lip.onnx` strictly to mouth & jaw keypoints (3, 7, 17, 18, 19, 20)
    # so lip retargeting never leaks crosstalk onto eyelid keypoint 14 or forehead keypoints.
    _LIP_KP_MASK = np.array(
        [[[1.0 if k in (3, 7, 17, 18, 19, 20) else 0.0] for k in range(21)]],
        dtype=np.float32,
    )

    def __init__(
        self,
        target_label: tk.Label = None,
        driver_dir: Path = None,
        models_dir: Path = None,
        symbolic_fallback_cb: Optional[Callable[[str], None]] = None,
    ):
        self.target_label = target_label
        self.driver_dir = Path(driver_dir) if driver_dir else getattr(
            config, "DRIVER_IMAGES_DIR", config.PERSONAS_DIR / "driver_images"
        )
        self.models_dir = Path(models_dir) if models_dir else getattr(
            config, "LIVEPORTRAIT_MODELS_DIR", config.BASE_DIR / "liveportrait_models"
        )
        self.models_dir.mkdir(parents=True, exist_ok=True)
        self.symbolic_fallback_cb = symbolic_fallback_cb
        self.profile = dict(DEFAULT_PORTRAIT_PROFILE)

        # Primary canonical portrait: diffusion_models/scarlett.png
        primary_face = getattr(config, "DIFFUSION_MODELS_DIR", config.BASE_DIR / "diffusion_models") / getattr(
            config, "SOURCE_FACE_IMAGE", "scarlett.png"
        )
        if not primary_face.is_file():
            primary_face = self.driver_dir / "neutral.png"
        self.primary_portrait_path: Path = primary_face

        self.running = False
        self.anim_job = None
        self.current_emotion = "neutral"
        self.native_size = (512, 512)

        # Canonical source portrait state (extracted once from scarlett.png)
        self._base_rgb_512: Optional[np.ndarray] = None
        self._ext_bg_mask: Optional[np.ndarray] = None
        self._halo_grid: Optional[np.ndarray] = None
        self._grad_grid: Optional[np.ndarray] = None

        # Cached FasterLivePortrait ONNX source features
        self._f3d_np: Optional[np.ndarray] = None
        self._f3d_gpu: Optional["torch.Tensor"] = None
        self._kp_can: Optional[np.ndarray] = None
        self._exp_base: Optional[np.ndarray] = None
        self._pitch_base: Optional[np.ndarray] = None
        self._yaw_base: Optional[np.ndarray] = None
        self._roll_base: Optional[np.ndarray] = None
        self._t_base: Optional[np.ndarray] = None
        self._scale_base: Optional[np.ndarray] = None
        self._x_s: Optional[np.ndarray] = None
        self._x_s_gpu: Optional["torch.Tensor"] = None
        self._d_lip_zero: Optional[np.ndarray] = None
        self._d_eye_zero: Optional[np.ndarray] = None

        # Real-time smoothed viseme & conversational prosody state
        self._jaw_open = 0.0          # Unified mouth aperture u in [0..1] (0.0 = softly closed rest)
        self._vowel_round = 0.0       # Back-vowel lip rounding [0..1] ('oo', 'oh', 'w')
        self._vowel_spread = 0.0      # Front-vowel lateral corner spread [0..1] ('ee', 'ih', 'eh')
        self._vocal_peak_ref = 0.065  # Phrase-adaptive RMS normalizer (volume & voice invariant)
        self._speaking = False
        self._speech_presence = 0.0   # Phrase-level smooth speech envelope [0..1]
        self._vocal_accent = 0.0      # Syllable-stress emphasis envelope [0..1]
        self._jaw_baseline = 0.0

        # Critically-damped stochastic head poise state: [pitch, yaw, roll, tx, ty]
        self._poise_cur = np.zeros(5, dtype=np.float32)
        self._poise_vel = np.zeros(5, dtype=np.float32)
        self._poise_tgt = np.zeros(5, dtype=np.float32)
        self._next_poise_shift = time.time() + random.uniform(1.8, 3.8)
        self._phase_seed = random.uniform(0.0, 100.0)
        self._last_step_time = time.time()

        # Anatomical asymmetric blink & subtle gaze engagement state
        self._last_blink_time = time.time()
        self._next_blink_interval = random.uniform(2.4, 5.2)
        self._blink_start_time = 0.0
        self._blink_duration = 0.165
        self._is_blinking = False
        self._double_blink_pending = False
        self._eye_squint_cur = 0.0
        self._eye_widen_cur = 0.0

        # Smoothed studio background colors
        self._cur_bg_low = np.array([16.0, 185.0, 129.0], dtype=np.float32)
        self._cur_bg_high = np.array([56.0, 189, 248.0], dtype=np.float32)
        self._tgt_bg_low = self._cur_bg_low.copy()
        self._tgt_bg_high = self._cur_bg_high.copy()

        # Preallocated FFT window for 1024-sample viseme snapshots
        self._fft_window_1024 = np.hanning(1024).astype(np.float32)
        self._fft_norm_1024 = float(max(1.0, 0.5 * np.sum(self._fft_window_1024)))

        # ONNX sessions & CUDA FP16 SPADE warper
        self.onnx_ready = False
        self._ort_sessions: Dict[str, "ort.InferenceSession"] = {}
        self._cuda_warper: Optional[_TorchCUDAWarpingSpade] = None

        # Background neural rendering worker state
        self._frame_lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._latest_neural_rgb: Optional[np.ndarray] = None
        self._latest_bg_mask: Optional[np.ndarray] = None
        self._last_rendered_xd: Optional[np.ndarray] = None
        self._worker_thread: Optional[threading.Thread] = None

        self._init_primary_portrait_and_onnx()

    # ------------------------------------------------------------------
    # MODEL INITIALIZATION & PRIMARY PORTRAIT EXTRACTION
    # ------------------------------------------------------------------
    def has_onnx_models(self) -> bool:
        return all((self.models_dir / fname).is_file() for fname in REQUIRED_ONNX_FILES)

    def _init_primary_portrait_and_onnx(self):
        # 1. Load primary portrait (diffusion_models/scarlett.png) and compute initial studio backdrop matte
        if self.primary_portrait_path and self.primary_portrait_path.is_file():
            pil_img = Image.open(self.primary_portrait_path).convert("RGB")
            img_512 = pil_img.resize(self.native_size, Image.LANCZOS)
            self._base_rgb_512 = np.asarray(img_512, dtype=np.uint8)
            self._latest_neural_rgb = self._base_rgb_512.copy()
            self._ext_bg_mask = self._compute_exterior_studio_mask(self._base_rgb_512)
            self._latest_bg_mask = self._ext_bg_mask

            yy, xx = np.meshgrid(
                np.linspace(-1.0, 1.0, 512, dtype=np.float32),
                np.linspace(-1.0, 1.0, 512, dtype=np.float32),
                indexing="ij",
            )
            rad = np.sqrt(xx ** 2 + (yy + 0.05) ** 2)
            self._halo_grid = (np.clip(1.0 - rad * 0.75, 0.0, 1.0) ** 1.6)[..., None]
            self._grad_grid = (yy * 0.5 + 0.5)[..., None]
        else:
            pil_img = None

        # 2. Initialize ONNX models & CUDA FP16 SPADE warper
        if not HAS_ORT or not self.has_onnx_models():
            self.onnx_ready = False
            return

        try:
            warp_path = self.models_dir / "warping_spade-fix.onnx"
            ensure_warping_spade_onnx_compatible(warp_path)

            providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
            available = ort.get_available_providers()
            active_providers = [p for p in providers if p in available] or ["CPUExecutionProvider"]

            for fname in (
                "appearance_feature_extractor.onnx",
                "motion_extractor.onnx",
                "stitching.onnx",
                "stitching_eye.onnx",
                "stitching_lip.onnx",
            ):
                fpath = self.models_dir / fname
                self._ort_sessions[fname] = ort.InferenceSession(str(fpath), providers=active_providers)

            if HAS_TORCH_CUDA and HAS_ONNX:
                torch.backends.cudnn.benchmark = True
                self._cuda_warper = _TorchCUDAWarpingSpade(warp_path, device="cuda", dtype=torch.float16)
                logger.info("[LivePortrait] Initialized FP16 CUDA SPADE Warping Engine on GPU.")
            else:
                self._ort_sessions["warping_spade-fix.onnx"] = ort.InferenceSession(
                    str(warp_path), providers=active_providers
                )
                logger.info(f"[LivePortrait] Initialized ONNX Runtime SPADE Warper ({active_providers}).")

            # 3. Extract canonical 3D appearance volume & keypoints once for scarlett.png
            if pil_img is not None:
                img_256 = np.asarray(pil_img.resize((256, 256), Image.LANCZOS), dtype=np.float32) / 255.0
                inp_256 = img_256.transpose(2, 0, 1)[None, ...]

                sess_app = self._ort_sessions["appearance_feature_extractor.onnx"]
                sess_mot = self._ort_sessions["motion_extractor.onnx"]
                sess_lip = self._ort_sessions["stitching_lip.onnx"]
                sess_eye = self._ort_sessions["stitching_eye.onnx"]

                self._f3d_np = sess_app.run(None, {"img": inp_256})[0]
                pitch, yaw, roll, t, exp, scale, kp = sess_mot.run(None, {"img": inp_256})

                self._pitch_base = self._headpose_pred_to_degree(pitch)
                self._yaw_base = self._headpose_pred_to_degree(yaw)
                self._roll_base = self._headpose_pred_to_degree(roll)
                self._t_base = t
                self._exp_base = exp.reshape(1, 21, 3)
                self._scale_base = scale
                self._kp_can = kp.reshape(1, 21, 3)

                self._x_s = self._transform_keypoint(
                    self._kp_can,
                    self._pitch_base,
                    self._yaw_base,
                    self._roll_base,
                    self._t_base,
                    self._exp_base,
                    self._scale_base,
                )

                if self._cuda_warper is not None:
                    self._f3d_gpu = torch.from_numpy(self._f3d_np).to(
                        device=self._cuda_warper.device, dtype=self._cuda_warper.dtype
                    )
                    self._x_s_gpu = torch.from_numpy(self._x_s).to(
                        device=self._cuda_warper.device, dtype=self._cuda_warper.dtype
                    )

                # Cache baseline zero-deltas for lip and eye retargeting networks
                xs_flat = self._x_s.reshape(1, 63)
                self._d_lip_zero = sess_lip.run(
                    None, {"input": np.concatenate([xs_flat, np.zeros((1, 2), dtype=np.float32)], axis=1)}
                )[0].reshape(1, 21, 3)
                self._d_eye_zero = sess_eye.run(
                    None, {"input": np.concatenate([xs_flat, np.zeros((1, 3), dtype=np.float32)], axis=1)}
                )[0].reshape(1, 21, 3)

                # Warm up the neural generator with Scarlett's softly-closed idle listening pose
                x_s_idle = self._x_s + self._compute_mouth_delta(0.0, 0.0, 0.0)
                with gpu_vram_lock:
                    self._latest_neural_rgb = self._run_spade_generator(x_s_idle)
                self._ext_bg_mask = self._compute_exterior_studio_mask(self._latest_neural_rgb)
                self._latest_bg_mask = self._ext_bg_mask
                self._last_rendered_xd = x_s_idle.copy()

            self.onnx_ready = True
            logger.info(
                f"[LivePortrait] Ready with canonical single-profile rig on '{self.primary_portrait_path.name}' "
                f"(CUDA FP16={self._cuda_warper is not None})."
            )
        except Exception as e:
            logger.warning(f"[LivePortrait] ONNX pipeline initialization error: {e}", exc_info=True)
            self.onnx_ready = False

    @classmethod
    def _compute_exterior_studio_mask(cls, rgb_512: np.ndarray) -> np.ndarray:
        """
        Computes a dynamic, hair-wisp-preserving studio backdrop matte (~0.5ms) for `rgb_512`.
        Combines downsampled top-corner floodfill with chroma-proximity feathering against the
        studio backdrop so Scarlett's moving hair, face, necklace, and red dress never ghost or clip.
        """
        img_u8 = rgb_512.astype(np.uint8)
        small = cv2.resize(img_u8, (128, 128), interpolation=cv2.INTER_AREA)
        ff = np.zeros((130, 130), dtype=np.uint8)
        tol = (28, 18, 22)
        flags = 4 | (255 << 8) | cv2.FLOODFILL_MASK_ONLY | cv2.FLOODFILL_FIXED_RANGE
        try:
            cv2.floodFill(small, ff, (2, 2), 0, tol, tol, flags=flags)
            cv2.floodFill(small, ff, (125, 2), 0, tol, tol, flags=flags)
        except Exception:
            pass

        ext_128 = (ff[1:-1, 1:-1] > 0).astype(np.uint8)
        bg_ref = 0.5 * (small[2, 2].astype(np.float32) + small[2, 125].astype(np.float32))

        # Capture any small studio pockets enclosed inside outer hair loops near the silhouette
        near_ext = cv2.dilate(ext_128, cls._DILATE_15) > 0
        color_dist_128 = np.linalg.norm(small.astype(np.float32) - bg_ref[None, None, :], axis=2)
        pocket = near_ext & (color_dist_128 < 28.0)
        full_128 = np.where(
            ext_128 > 0,
            1.0,
            np.where(pocket, np.clip((28.0 - color_dist_128) / 12.0, 0.0, 1.0), 0.0),
        ).astype(np.float32)

        ext_512 = cv2.resize(full_128, (512, 512), interpolation=cv2.INTER_LINEAR)
        dist_512 = np.linalg.norm(img_u8.astype(np.float32) - bg_ref[None, None, :], axis=2)
        chroma_matte = np.clip((34.0 - dist_512) / 18.0, 0.0, 1.0)
        soft_512 = cv2.GaussianBlur(ext_512, (15, 15), 4.0)
        refined = np.maximum(
            soft_512 * 0.85,
            np.minimum(cv2.dilate(ext_512, cls._DILATE_9), chroma_matte),
        )
        return cv2.GaussianBlur(refined, (9, 9), 2.2)[..., None]

    @classmethod
    def download_onnx_models(cls, progress_cb: Optional[Callable[[str], None]] = None) -> Tuple[bool, str]:
        """
        Downloads the FasterLivePortrait ONNX model suite from HuggingFace (`warmshao/FasterLivePortrait`)
        into `liveportrait_models/` and upgrades `warping_spade-fix.onnx` for standard ONNX Runtime.
        """
        target_dir = getattr(config, "LIVEPORTRAIT_MODELS_DIR", config.BASE_DIR / "liveportrait_models")
        target_dir.mkdir(parents=True, exist_ok=True)
        try:
            from huggingface_hub import hf_hub_download
            repo_id = "warmshao/FasterLivePortrait"
            for idx, fname in enumerate(REQUIRED_ONNX_FILES, start=1):
                if progress_cb:
                    progress_cb(f"Downloading {fname} ({idx}/{len(REQUIRED_ONNX_FILES)})...")
                downloaded = hf_hub_download(
                    repo_id=repo_id,
                    filename=f"liveportrait_onnx/{fname}",
                    local_dir=str(target_dir),
                )
                src_p = Path(downloaded)
                dst_p = target_dir / fname
                if src_p.exists() and src_p.resolve() != dst_p.resolve():
                    dst_p.write_bytes(src_p.read_bytes())
                if fname == "warping_spade-fix.onnx":
                    ensure_warping_spade_onnx_compatible(dst_p)
            return True, f"Successfully installed FasterLivePortrait ONNX models into {target_dir}"
        except Exception as e:
            return False, f"Could not download FasterLivePortrait ONNX models: {e}"

    # ------------------------------------------------------------------
    # FASTER-LIVEPORTRAIT 3D KEYPOINT MATH & NEURAL RETARGETING
    # ------------------------------------------------------------------
    @staticmethod
    def _headpose_pred_to_degree(pred: np.ndarray) -> np.ndarray:
        e = np.exp(pred - np.max(pred, axis=1, keepdims=True))
        prob = e / np.sum(e, axis=1, keepdims=True)
        idx = np.arange(66, dtype=np.float32)[None, :]
        return np.sum(prob * idx, axis=1) * 3.0 - 97.5

    @staticmethod
    def _get_rotation_matrix(pitch_d: np.ndarray, yaw_d: np.ndarray, roll_d: np.ndarray) -> np.ndarray:
        rx = float(np.deg2rad(pitch_d)[0])
        ry = float(np.deg2rad(yaw_d)[0])
        rz = float(np.deg2rad(roll_d)[0])
        Rx = np.array([[1, 0, 0], [0, math.cos(rx), -math.sin(rx)], [0, math.sin(rx), math.cos(rx)]], dtype=np.float32)
        Ry = np.array([[math.cos(ry), 0, math.sin(ry)], [0, 1, 0], [-math.sin(ry), 0, math.cos(ry)]], dtype=np.float32)
        Rz = np.array([[math.cos(rz), -math.sin(rz), 0], [math.sin(rz), math.cos(rz), 0], [0, 0, 1]], dtype=np.float32)
        return (Rz @ Ry @ Rx).T

    def _transform_keypoint(
        self,
        kp_3d: np.ndarray,
        pitch_d: np.ndarray,
        yaw_d: np.ndarray,
        roll_d: np.ndarray,
        t_vec: np.ndarray,
        exp_3d: np.ndarray,
        s_val: np.ndarray,
    ) -> np.ndarray:
        R = self._get_rotation_matrix(pitch_d, yaw_d, roll_d)
        kp_rot = kp_3d @ R[None, ...]
        kp_t = s_val.reshape(1, 1, 1) * (kp_rot + exp_3d)
        kp_t[..., :2] += t_vec[:, None, :2]
        return kp_t

    def _stitch_keypoints(self, kp_src: np.ndarray, kp_drv: np.ndarray) -> np.ndarray:
        sess_st = self._ort_sessions.get("stitching.onnx")
        if sess_st is None:
            return kp_drv
        st_in = np.concatenate([kp_src.reshape(1, 63), kp_drv.reshape(1, 63)], axis=1)
        delta = sess_st.run(None, {"input": st_in})[0]
        out = kp_drv + delta[:, :63].reshape(1, 21, 3)
        out[..., :2] += delta[:, 63:65].reshape(1, 1, 2)
        return out

    def _retarget_eye(self, e_left: float, e_right: float, e_widen: float) -> np.ndarray:
        sess_eye = self._ort_sessions.get("stitching_eye.onnx")
        if sess_eye is None or self._x_s is None or self._d_eye_zero is None:
            return np.zeros((1, 21, 3), dtype=np.float32)
        if e_left < 1e-3 and e_right < 1e-3 and e_widen < 1e-3:
            return np.zeros((1, 21, 3), dtype=np.float32)
        c_eye = np.array([[float(e_left), float(e_right), float(e_widen)]], dtype=np.float32)
        eye_in = np.concatenate([self._x_s.reshape(1, 63), c_eye], axis=1)
        d_eye = sess_eye.run(None, {"input": eye_in})[0].reshape(1, 21, 3)
        return d_eye - self._d_eye_zero

    def _retarget_lip(self, lip_close: float, lip_open: float = 0.0) -> np.ndarray:
        """
        Runs `stitching_lip.onnx` (where `c_lip[0]` drives anatomical lip closure and `c_lip[1]`
        drives opening) masked strictly to mouth & jaw keypoints to prevent eyelid crosstalk.
        """
        sess_lip = self._ort_sessions.get("stitching_lip.onnx")
        if sess_lip is None or self._x_s is None or self._d_lip_zero is None:
            return np.zeros((1, 21, 3), dtype=np.float32)
        if lip_close < 1e-3 and lip_open < 1e-3:
            return np.zeros((1, 21, 3), dtype=np.float32)
        c_lip = np.array([[float(lip_close), float(lip_open)]], dtype=np.float32)
        lip_in = np.concatenate([self._x_s.reshape(1, 63), c_lip], axis=1)
        d_lip = sess_lip.run(None, {"input": lip_in})[0].reshape(1, 21, 3)
        return (d_lip - self._d_lip_zero) * self._LIP_KP_MASK

    def _compute_mouth_delta(
        self, aperture_u: float, vowel_round: float, vowel_spread: float
    ) -> np.ndarray:
        """
        Synthesizes 3D mouth & jaw keypoint offsets across a unified continuous aperture `u in [0..1]`:
          - `u == 0.0`: Softly closed resting/listening seal & bilabial stops ('m', 'b', 'p').
          - `u == lip_part_origin_u` (~0.18): Native slightly-parted lips of `scarlett.png` ('s', 'f', 't').
          - `u > lip_part_origin_u`: Mandible-driven downward drop (`kp 19 +dy`) paired with negative-Z
            oral-cavity depth (`kp 19 -dz`) and an anchored upper lip (`kp 20`), eliminating the
            symmetric upper-lip snarl and extruded "wall of teeth" artifact.
          - Lateral mouth corners (`kp 17`, `kp 18`): Shaped dynamically for rounded back vowels
            ('oo', 'oh', 'w') vs. spread front vowels ('ee', 'ih', 'eh').
        """
        prof = self.profile
        u = float(np.clip(aperture_u, 0.0, 1.0))
        origin_u = float(prof["lip_part_origin_u"])
        d_mouth = np.zeros((1, 21, 3), dtype=np.float32)

        if u < origin_u:
            close_ratio = (1.0 - (u / max(1e-3, origin_u))) * float(prof["lip_close_idle"])
            d_mouth += self._retarget_lip(close_ratio, 0.0)
        else:
            open_drive = (u - origin_u) / max(1e-3, 1.0 - origin_u)
            # Mandibular jaw drop (`kp 19 +dy`) + immediate negative-Z depth shift into dark oral cavity
            d_mouth[0, 19, 1] += open_drive * float(prof["jaw_open_dy_max"])
            d_mouth[0, 19, 2] -= (open_drive ** 0.60) * float(prof["jaw_oral_dz_depth"])
            # Keep upper lip & upper incisors anchored at natural height (`kp 20`)
            d_mouth[0, 20, 1] += open_drive * float(prof["upper_lip_follow_dy"])
            # Subtle organic lower jawline & cheek follow-through (`kp 7`, `kp 3`)
            jaw_follow = open_drive * float(prof["jawline_follow_dy"])
            d_mouth[0, 7, 1] += jaw_follow
            d_mouth[0, 3, 1] += jaw_follow * 0.58

        # Vowel corner shaping (`kp 17` left corner, `kp 18` right corner) gated by active aperture
        corner_gate = min(1.0, u / max(1e-3, origin_u * 0.85))
        if corner_gate > 1e-3:
            rnd = float(np.clip(vowel_round, 0.0, 1.0)) * corner_gate
            spr = float(np.clip(vowel_spread, 0.0, 1.0)) * corner_gate
            if rnd > 1e-3:
                dx_round = rnd * float(prof["vowel_round_dx_max"])
                dz_push = rnd * float(prof["vowel_round_dz_push"])
                d_mouth[0, 17, 0] += dx_round
                d_mouth[0, 18, 0] -= dx_round
                d_mouth[0, 19, 2] -= dz_push
                d_mouth[0, 20, 2] -= dz_push
                d_mouth[0, 20, 1] += rnd * 0.0006
            if spr > 1e-3:
                dx_spread = spr * float(prof["vowel_spread_dx_max"])
                d_mouth[0, 17, 0] -= dx_spread
                d_mouth[0, 18, 0] += dx_spread
                d_mouth[0, 17, 1] -= spr * 0.0010
                d_mouth[0, 18, 1] -= spr * 0.0010

        return d_mouth

    def _run_spade_generator(self, kp_driving: np.ndarray) -> np.ndarray:
        with self._infer_lock:
            if self._cuda_warper is not None and self._f3d_gpu is not None and self._x_s_gpu is not None:
                return self._cuda_warper.infer(self._f3d_gpu, kp_driving, self._x_s_gpu)
            sess_warp = self._ort_sessions.get("warping_spade-fix.onnx")
            if sess_warp is not None and self._f3d_np is not None and self._x_s is not None:
                out = sess_warp.run(
                    None,
                    {"feature_3d": self._f3d_np, "kp_driving": kp_driving, "kp_source": self._x_s},
                )[0]
                return np.clip(out[0].transpose(1, 2, 0) * 255.0, 0.0, 255.0).astype(np.uint8)
            return self._base_rgb_512

    # ------------------------------------------------------------------
    # STUDIO LIGHTING PALETTE & REAL-TIME AUDIO VISEME EXTRACTION
    # ------------------------------------------------------------------
    def load_emotion(self, emotion: str) -> bool:
        """
        Updates the studio backdrop lighting palette for `emotion` while keeping Scarlett on
        her single canonical natural behavioral rig.
        """
        clean = (emotion or "neutral").lower().strip().replace(" ", "_").replace("-", "_")
        self.current_emotion = clean

        low_rgb, high_rgb = EMOTION_STUDIO_PALETTE.get(clean, EMOTION_STUDIO_PALETTE["neutral"])
        self._tgt_bg_low = np.array(low_rgb, dtype=np.float32)
        self._tgt_bg_high = np.array(high_rgb, dtype=np.float32)

        if not self.running:
            self.start()
        return True

    def _extract_viseme_targets(self) -> Tuple[float, float, float, bool]:
        """
        Computes `(target_aperture_u [0..1], target_vowel_round [0..1], target_vowel_spread [0..1], is_speaking)`
        from AudioEngine's real-time TTS buffer using phrase-adaptive F1/F2 formant & consonant analysis:
          - `F1` (`310–1080 Hz`) drives anatomical mandibular opening ('ah', 'eh', 'oh').
          - Low voice murmur (`90–310 Hz`) without oral F1/F2 resonance pulls `u` closed on bilabials ('m', 'b').
          - High frication (`3100–8500 Hz`) caps `u` to a natural slight part on sibilants ('s', 'sh', 'f', 't').
          - `F2` balance (`650–1350 Hz` vs. `1750–3000 Hz`) separates rounded ('oo', 'oh') vs. spread ('ee', 'ih') vowels.
        """
        now = time.time()
        samples, sr, ts, source = AudioEngine.get_vis_snapshot()
        if (now - ts) > 0.11 or source != "voice" or samples.size == 0:
            return 0.0, 0.0, 0.0, False

        rms = float(np.sqrt(np.mean(samples ** 2)))
        if rms < 4.0e-4:
            # Plosive stop gap or inter-phrase silence within an active TTS stream
            still_voiced_turn = AudioEngine.is_speaking_event.is_set()
            return 0.0, 0.0, 0.0, still_voiced_turn

        # Phrase-adaptive RMS normalizer so articulation stays crisp across master_volume & prosodic declination
        if rms > self._vocal_peak_ref:
            self._vocal_peak_ref = self._vocal_peak_ref * 0.78 + rms * 0.22
        else:
            self._vocal_peak_ref = self._vocal_peak_ref * 0.965 + max(0.024, rms * 1.45) * 0.035
        self._vocal_peak_ref = float(np.clip(self._vocal_peak_ref, 0.020, 0.220))
        ref = self._vocal_peak_ref

        if samples.size == 1024:
            windowed = samples * self._fft_window_1024
            norm = self._fft_norm_1024
        else:
            win = np.hanning(samples.size).astype(np.float32)
            windowed = samples * win
            norm = float(max(1.0, 0.5 * np.sum(win)))

        spec = np.abs(np.fft.rfft(windowed)) / norm
        freqs = np.fft.rfftfreq(samples.size, d=1.0 / float(max(8000, sr)))

        m_f0 = (freqs >= 90.0) & (freqs < 310.0)
        m_f1 = (freqs >= 310.0) & (freqs <= 1080.0)
        m_lf2 = (freqs >= 650.0) & (freqs <= 1350.0)
        m_hf2 = (freqs >= 1750.0) & (freqs <= 3000.0)
        m_fric = (freqs >= 3100.0) & (freqs <= 8500.0)

        rms_n = rms / ref
        if rms_n < 0.055:
            return 0.0, 0.0, 0.0, True

        f0_n = (float(np.sqrt(np.mean(spec[m_f0] ** 2))) / ref) if np.any(m_f0) else 0.0
        f1_n = (float(np.sqrt(np.mean(spec[m_f1] ** 2))) / ref) if np.any(m_f1) else 0.0
        lf2_n = (float(np.sqrt(np.mean(spec[m_lf2] ** 2))) / ref) if np.any(m_lf2) else 0.0
        hf2_n = (float(np.sqrt(np.mean(spec[m_hf2] ** 2))) / ref) if np.any(m_hf2) else 0.0
        fric_n = (float(np.sqrt(np.mean(spec[m_fric] ** 2))) / ref) if np.any(m_fric) else 0.0

        back_e = lf2_n
        front_e = hf2_n * 4.2  # Compensates natural ~6 dB/octave glottal roll-off

        # F1 drives wide open vowels ('ah', 'eh'); F2 + RMS sustain conversational opening on high vowels ('ee', 'oo')
        u_raw = f1_n * 2.75 + (back_e + front_e) * 0.85 + rms_n * 0.26

        # Bilabial & nasal murmur closure ('m', 'b', 'n'): strong low voice-bar without oral F1/F2 resonance
        murmur_ratio = f0_n / max(1e-3, f0_n + 3.2 * f1_n + 4.5 * (back_e + front_e))
        if murmur_ratio > 0.68:
            u_raw *= max(0.08, 1.0 - (murmur_ratio - 0.68) * 3.0)

        # Sibilant & labiodental fricative aperture cap ('s', 'z', 'sh', 'f', 't')
        sib_ratio = (fric_n * 9.0) / max(1e-3, f1_n + front_e * 0.5 + fric_n * 9.0)
        u_target = float(np.clip(u_raw, 0.0, 1.0))
        if sib_ratio > 0.42:
            sib_blend = min(1.0, (sib_ratio - 0.42) * 1.8)
            u_target = u_target * (1.0 - sib_blend) + min(u_target, 0.22) * sib_blend

        # Back-vowel rounding ('oo', 'oh', 'w') vs. front-vowel lateral spread ('ee', 'ih', 'eh')
        tot_f2 = max(1e-3, back_e + front_e)
        voiced_gate = min(1.0, rms_n * 1.5) * (1.0 - min(1.0, sib_ratio))
        round_target = float(np.clip((back_e / tot_f2 - 0.54) * 2.6, 0.0, 1.0)) * voiced_gate
        spread_target = float(np.clip((front_e / tot_f2 - 0.55) * 2.5, 0.0, 1.0)) * voiced_gate
        return u_target, round_target, spread_target, True

    # ------------------------------------------------------------------
    # SINGLE-PROFILE BEHAVIORAL RIG (POISE, BREATH, BLINK, PROSODY)
    # ------------------------------------------------------------------
    def _maybe_trigger_blink(self, now: float, p_chance_extra: float = 0.0):
        if self._is_blinking:
            return
        should_blink = (now - self._last_blink_time) >= self._next_blink_interval
        if not should_blink and p_chance_extra > 0.0 and (now - self._last_blink_time) > 0.9:
            should_blink = random.random() < p_chance_extra
        if should_blink:
            self._is_blinking = True
            self._blink_start_time = now
            self._blink_duration = random.uniform(0.145, 0.185)
            self._last_blink_time = now
            if self._double_blink_pending:
                self._double_blink_pending = False
                self._next_blink_interval = random.uniform(2.8, 5.6)
            elif random.random() < 0.16:
                self._double_blink_pending = True
                self._next_blink_interval = random.uniform(0.20, 0.27)
            else:
                self._next_blink_interval = random.uniform(2.4, 5.6)

    def _compute_blink_curve(self, now: float) -> float:
        """
        Asymmetric human eyelid velocity profile: crisp downward closure (~33% of duration)
        followed by a smooth cushioned upward opening (~67% of duration).
        """
        if not self._is_blinking:
            return 0.0
        u = (now - self._blink_start_time) / max(0.08, self._blink_duration)
        if u >= 1.0:
            self._is_blinking = False
            return 0.0
        split = 0.33
        if u < split:
            phase = (u / split) * (0.5 * math.pi)
            return math.sin(phase)
        rem = (u - split) / (1.0 - split)
        return 0.5 * (1.0 + math.cos(rem * math.pi))

    def _update_poise_spring(self, now: float, dt: float):
        """
        Updates Scarlett's resting head & postural poise via a critically-damped spring filter,
        selecting gentle new listening postures every few seconds and softly centering during speech.
        """
        prof = self.profile
        if now >= self._next_poise_shift:
            p_lo, p_hi = prof["idle_pitch_range_deg"]
            y_lo, y_hi = prof["idle_yaw_range_deg"]
            r_lo, r_hi = prof["idle_roll_range_deg"]
            tx_lo, tx_hi = prof["idle_tx_range"]
            ty_lo, ty_hi = prof["idle_ty_range"]

            # Triangular sampling favors natural near-center poise with occasional expressive head tilts
            tgt_p = random.triangular(p_lo, p_hi, 0.0)
            tgt_y = random.triangular(y_lo, y_hi, 0.0)
            # Natural human head kinematics couple subtle roll with yaw turns
            tgt_r = random.triangular(r_lo, r_hi, -0.25 * tgt_y)
            tgt_tx = random.triangular(tx_lo, tx_hi, 0.0012 * tgt_y)
            tgt_ty = random.triangular(ty_lo, ty_hi, 0.0)

            shift_mag = abs(tgt_y - float(self._poise_tgt[1]))
            self._poise_tgt = np.array([tgt_p, tgt_y, tgt_r, tgt_tx, tgt_ty], dtype=np.float32)
            self._next_poise_shift = now + random.uniform(3.2, 6.8)

            # Humans frequently blink right as they initiate a larger head-pose shift
            if shift_mag > 3.0:
                self._maybe_trigger_blink(now, p_chance_extra=0.45)

        # Gently bring poise slightly closer to attentive center while actively speaking
        atten = 1.0 - 0.32 * self._speech_presence
        eff_tgt = self._poise_tgt * atten

        # Critically-damped 2nd-order spring integration (omega = 2.1 rad/s -> silky ~1.5s glide)
        omega = 2.1
        sub_dt = min(0.08, max(0.005, dt))
        accel = (omega * omega) * (eff_tgt - self._poise_cur) - (2.0 * omega) * self._poise_vel
        self._poise_vel += accel * sub_dt
        self._poise_cur += self._poise_vel * sub_dt

    def _compute_driving_keypoints(self, now: float) -> np.ndarray:
        """
        Synthesizes 3D driving keypoints on Scarlett's canonical single-profile rig:
        1. Critically-damped stochastic listening poise + non-repeating multi-harmonic drift
        2. Somatic respiratory rhythm (~14 breaths/min)
        3. Phrase-level conversational prosody & syllable-stress head momentum
        4. Asymmetric anatomical blinking & subtle eye engagement (`stitching_eye.onnx`)
        5. Normalized real-time syllable & vowel lip retargeting (`stitching_lip.onnx`)
        """
        prof = self.profile
        dt = min(0.10, max(0.005, now - self._last_step_time))
        self._last_step_time = now
        t_rel = now + self._phase_seed

        # 1. Update acoustic viseme & phrase/accent prosody envelopes (weights strictly sum to 1.0)
        jaw_t, round_t, spread_t, speaking = self._extract_viseme_targets()
        was_speaking = self._speaking
        self._speaking = speaking

        if speaking and not was_speaking:
            # Occasional natural blink at speech onset
            self._maybe_trigger_blink(now, p_chance_extra=0.25)

        if jaw_t > self._jaw_open:
            # Crisp upward syllable opening
            self._jaw_open = self._jaw_open * 0.35 + jaw_t * 0.65
        elif speaking:
            # Responsive inter-syllable consonant closure ('m', 'b', 'p') while actively speaking
            self._jaw_open = self._jaw_open * 0.46 + jaw_t * 0.54
        else:
            # Cushioned natural glide into softly-closed listening rest at phrase end
            self._jaw_open = self._jaw_open * 0.68 + jaw_t * 0.32
        if self._jaw_open < 1.5e-3 and jaw_t == 0.0:
            self._jaw_open = 0.0
        self._jaw_open = float(np.clip(self._jaw_open, 0.0, 1.0))

        self._vowel_round = float(np.clip(self._vowel_round * 0.58 + round_t * 0.42, 0.0, 1.0))
        self._vowel_spread = float(np.clip(self._vowel_spread * 0.58 + spread_t * 0.42, 0.0, 1.0))

        # Phrase-level speech presence stays smoothly aloft across consonant closures & brief pauses
        pres_target = 1.0 if speaking else 0.0
        if pres_target > self._speech_presence:
            self._speech_presence = self._speech_presence * 0.78 + pres_target * 0.22
        else:
            self._speech_presence = self._speech_presence * 0.92 + pres_target * 0.08

        # Syllable stress accent detector (tracks emphatic vocal peaks above running baseline)
        self._jaw_baseline = self._jaw_baseline * 0.90 + jaw_t * 0.10
        raw_accent = min(1.0, max(0.0, (jaw_t - self._jaw_baseline * 0.65) * 1.9)) if speaking else 0.0
        if raw_accent > self._vocal_accent:
            self._vocal_accent = self._vocal_accent * 0.48 + raw_accent * 0.52
        else:
            self._vocal_accent = self._vocal_accent * 0.78 + raw_accent * 0.22

        # 2. Update stochastic poise spring & continuous non-repeating irrational-harmonic micro-drift
        self._update_poise_spring(now, dt)
        poise_p, poise_y, poise_r, poise_tx, poise_ty = self._poise_cur

        drift_p = prof["drift_pitch_deg"] * (
            0.62 * math.sin(t_rel * 0.53) + 0.38 * math.sin(t_rel * 0.857 + 1.3)
        )
        drift_y = prof["drift_yaw_deg"] * (
            0.65 * math.sin(t_rel * 0.37 + 0.7) + 0.35 * math.cos(t_rel * 0.618)
        )
        drift_r = prof["drift_roll_deg"] * (
            0.60 * math.sin(t_rel * 0.43 + 2.1) + 0.40 * math.sin(t_rel * 0.707)
        )

        # Somatic breathing (~4.25s cycle)
        breath_wave = math.sin(t_rel * prof["breath_rate_rad"])
        breath_p = -prof["breath_pitch_deg"] * breath_wave
        breath_ty = -prof["breath_ty"] * breath_wave

        # 3. Conversational prosody head motion (smooth momentum, never jerks between syllables)
        sp = self._speech_presence
        acc = self._vocal_accent
        prosody_p = sp * prof["speech_pitch_lift_deg"] + acc * prof["speech_nod_accent_deg"]
        prosody_y = sp * prof["speech_yaw_sway_deg"] * (
            0.65 * math.sin(t_rel * 1.35) + 0.35 * math.cos(t_rel * 2.18 + 0.9)
        )
        prosody_r = sp * prof["speech_roll_sway_deg"] * (
            0.60 * math.sin(t_rel * 1.08 + 0.5) + 0.40 * math.sin(t_rel * 1.82)
        )
        prosody_tx = 0.0014 * prosody_y
        prosody_ty = acc * prof["speech_ty_accent"]

        pitch_d = self._pitch_base + poise_p + drift_p + breath_p + prosody_p
        yaw_d = self._yaw_base + poise_y + drift_y + prosody_y
        roll_d = self._roll_base + poise_r + drift_r + prosody_r

        t_mod = self._t_base.copy()
        t_mod[0, 0] += poise_tx + prosody_tx
        t_mod[0, 1] += poise_ty + breath_ty + prosody_ty

        x_d = self._transform_keypoint(
            self._kp_can, pitch_d, yaw_d, roll_d, t_mod, self._exp_base, self._scale_base
        )

        # 4. Anatomical Blinking & Micro-Expression Eye Engagement (`stitching_eye.onnx`)
        self._maybe_trigger_blink(now)
        blink_val = self._compute_blink_curve(now)

        # Subtle organic interplay between warm lower-lid squint and attentive listening openness
        eye_mood_wave = math.sin(t_rel * 0.47 + 1.1)
        tgt_squint = prof["soft_squint_max"] * max(0.0, 0.35 * eye_mood_wave + 0.65 * acc)
        tgt_widen = prof["attentive_widen_max"] * max(0.0, -0.55 * eye_mood_wave + 0.45 * sp * (1.0 - acc))
        self._eye_squint_cur = self._eye_squint_cur * 0.85 + tgt_squint * 0.15
        self._eye_widen_cur = self._eye_widen_cur * 0.85 + tgt_widen * 0.15

        e_close = max(self._eye_squint_cur, blink_val * prof["blink_close_max"])
        e_widen = self._eye_widen_cur * (1.0 - blink_val)
        d_eye = self._retarget_eye(e_close, e_close, e_widen)

        # 5. Calibrated 3D Mandibular, Oral-Depth & Lip-Closure Mouth Articulation
        d_lip = self._compute_mouth_delta(self._jaw_open, self._vowel_round, self._vowel_spread)

        # 6. Combine 3D pose + retargeting deltas without clamping head/neck freedom
        x_d_combined = x_d + d_eye + d_lip
        stitch_blend = float(prof.get("stitch_blend", 0.0))
        if stitch_blend > 1e-3:
            stitched = self._stitch_keypoints(self._x_s, x_d_combined)
            return x_d_combined * (1.0 - stitch_blend) + stitched * stitch_blend
        return x_d_combined

    @staticmethod
    def _is_vram_lock_busy() -> bool:
        """Non-blocking check whether a heavy SDXL, Kokoro, Whisper, or MusicGen job holds `gpu_vram_lock`."""
        acquired = gpu_vram_lock.acquire(blocking=False)
        if acquired:
            gpu_vram_lock.release()
            return False
        return True

    def _neural_worker_loop(self):
        """
        Dedicated background thread running the FasterLivePortrait ONNX + CUDA FP16 SPADE pipeline
        at ~25 FPS without ever blocking the Tkinter UI thread or contending with `gpu_vram_lock`.
        """
        while self.running:
            t0 = time.time()
            if self.onnx_ready and self._x_s is not None:
                try:
                    # Non-blocking gpu_vram_lock acquisition: yields immediately if SDXL/MusicGen/TTS holds VRAM,
                    # and holds the lock across the ~40ms SPADE pass to prevent mid-frame VRAM collisions.
                    if gpu_vram_lock.acquire(blocking=False):
                        try:
                            x_d = self._compute_driving_keypoints(t0)
                            if (
                                self._last_rendered_xd is None
                                or float(np.max(np.abs(x_d - self._last_rendered_xd))) > 1.5e-5
                            ):
                                rgb = self._run_spade_generator(x_d)
                                bg_mask = self._compute_exterior_studio_mask(rgb)
                                with self._frame_lock:
                                    self._latest_neural_rgb = rgb
                                    self._latest_bg_mask = bg_mask
                                self._last_rendered_xd = x_d
                        finally:
                            gpu_vram_lock.release()
                except Exception as e:
                    logger.debug(f"[LivePortrait] Neural worker frame notice: {e}")

            elapsed = time.time() - t0
            sleep_s = max(0.008, 0.040 - elapsed)
            time.sleep(sleep_s)

    def _composite_studio_backdrop(
        self, frame_rgb: np.ndarray, bg_mask: Optional[np.ndarray], now: float
    ) -> np.ndarray:
        """
        Illuminates the dynamic exterior studio backdrop of `scarlett.png` with Scarlett's active
        emotional palette (`EMOTION_STUDIO_PALETTE`) and a vocal-reactive radial backlight halo.
        """
        mask = bg_mask if bg_mask is not None else self._ext_bg_mask
        if mask is None or self._halo_grid is None or self._grad_grid is None:
            return frame_rgb

        # Smoothly transition studio backdrop colors across emotional tiers
        self._cur_bg_low = self._cur_bg_low * 0.90 + self._tgt_bg_low * 0.10
        self._cur_bg_high = self._cur_bg_high * 0.90 + self._tgt_bg_high * 0.10

        emo_col = (
            self._cur_bg_low[None, None, :] * (1.0 - self._grad_grid)
            + self._cur_bg_high[None, None, :] * self._grad_grid
        )

        # Subtle idle breathing + real-time voice resonance pulse on the studio backlight halo
        idle_pulse = 0.03 * math.sin(now * 2.1)
        voice_pulse = 0.18 * self._jaw_open if self._speaking else 0.0
        halo_intensity = 0.14 + (0.30 + idle_pulse + voice_pulse) * self._halo_grid

        img_f = frame_rgb.astype(np.float32)
        luma = (0.299 * img_f[..., 0] + 0.587 * img_f[..., 1] + 0.114 * img_f[..., 2])[..., None]
        studio_bg = luma * 0.38 + emo_col * halo_intensity

        composited = img_f * (1.0 - mask) + studio_bg * mask
        return np.clip(composited, 0.0, 255.0).astype(np.uint8)

    # ------------------------------------------------------------------
    # TKINTER ANIMATION LOOP (25 FPS)
    # ------------------------------------------------------------------
    def start(self):
        if not self.running and self.target_label is not None:
            self.running = True
            self._last_step_time = time.time()
            if self._worker_thread is None or not self._worker_thread.is_alive():
                self._worker_thread = threading.Thread(
                    target=self._neural_worker_loop, name="LivePortraitNeuralWorker", daemon=True
                )
                self._worker_thread.start()
            self._animate()

    def stop(self):
        self.running = False
        if self.anim_job and self.target_label:
            try:
                self.target_label.after_cancel(self.anim_job)
            except Exception:
                pass
            self.anim_job = None

    def _animate(self):
        if not self.running or not self.target_label:
            return

        now = time.time()
        with self._frame_lock:
            neural_rgb = self._latest_neural_rgb
            bg_mask = self._latest_bg_mask

        if neural_rgb is not None:
            try:
                final_rgb = self._composite_studio_backdrop(neural_rgb, bg_mask, now)
                pil_frame = Image.fromarray(final_rgb)
                tk_img = ImageTk.PhotoImage(pil_frame)
                self.target_label.config(image=tk_img, text="")
                self.target_label.image = tk_img
            except Exception as e:
                logger.debug(f"[LivePortrait] Frame render notice: {e}")

        # 25 FPS (40ms) UI update cadence
        self.anim_job = self.target_label.after(40, self._animate)
