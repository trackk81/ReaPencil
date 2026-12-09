"""Pure-Python GPU classification, multiplier filtering, and UI helpers for NVIDIA DLSS Frame Generation."""
from __future__ import annotations

import math
import re

MODE_OFF = 0
MODE_AUTO = 1
MODE_2X = 2
MODE_3X = 3
MODE_4X = 4
MODE_5X = 5
MODE_6X = 6

_RTX_4DIGIT_RE = re.compile(r'RTX\s+(\d{4})\b')


def classify_rtx_gpu(name: str, vendor_id: int = 0, device_id: int = 0) -> dict:
    """Classify an adapter into RTX generation and hardware DLSS Frame Generation max multiplier.

    Mirrors reatoon_rtx::RtxEngine::classifyNvidiaGpu in native/rtx_engine.cpp.
    Returns dict with keys: name, vendor_id, device_id, rtx_series, max_mult.
    """
    raw_name = (name or '').strip()
    up = raw_name.upper()
    vid = int(vendor_id or 0)
    did = int(device_id or 0)

    info = {
        'name': raw_name,
        'vendor_id': vid,
        'device_id': did,
        'rtx_series': 0,
        'max_mult': 1,
    }

    is_nvidia = (vid == 0x10DE) or (
        vid == 0 and any(tok in up for tok in ('NVIDIA', 'GEFORCE', 'RTX'))
    )
    if not is_nvidia:
        return info

    # 1. Ada Lovelace workstation cards BEFORE generic 5000/6000 digits (e.g. "RTX 5000 Ada Generation")
    if 'ADA' in up or ' L40' in up or ' L4' in up:
        info['rtx_series'] = 40
        info['max_mult'] = 2
        return info

    # 2. Blackwell / RTX 50 Series / RTX PRO Blackwell (DLSS 4 & 4.5 Multi Frame Generation up to 6x)
    if 'BLACKWELL' in up or 'RTX 50' in up or 'RTX PRO ' in up:
        info['rtx_series'] = 50
        info['max_mult'] = 6
        return info

    # 3. Ada Lovelace / RTX 40 Series (DLSS 3 Frame Generation 2x)
    if 'RTX 40' in up:
        info['rtx_series'] = 40
        info['max_mult'] = 2
        return info

    # 4. Ampere / RTX 30 Series & RTX Axxxx workstation
    if 'RTX A' in up or 'RTX 30' in up or 'A100' in up or 'A40' in up:
        info['rtx_series'] = 30
        info['max_mult'] = 1
        return info

    # 5. Turing / RTX 20 Series / Quadro RTX / Titan RTX
    if 'RTX 20' in up or 'QUADRO RTX' in up or 'TITAN RTX' in up:
        info['rtx_series'] = 20
        info['max_mult'] = 1
        return info

    # 6. Future RTX 60xx+ naming ("RTX NNNN")
    m = _RTX_4DIGIT_RE.search(up)
    if m:
        model_num = int(m.group(1))
        series = (model_num // 1000) * 10
        if series >= 50:
            info['rtx_series'] = series
            info['max_mult'] = 6
            return info
        if series == 40:
            info['rtx_series'] = 40
            info['max_mult'] = 2
            return info
        if series in (20, 30):
            info['rtx_series'] = series
            info['max_mult'] = 1
            return info

    # 7. PCI Device ID fallback for NVIDIA adapters with custom OEM strings
    if vid == 0x10DE and did != 0:
        if 0x2B00 <= did <= 0x2F9F:
            info['rtx_series'] = 50
            info['max_mult'] = 6
        elif 0x2680 <= did <= 0x28FF:
            info['rtx_series'] = 40
            info['max_mult'] = 2
        elif 0x2200 <= did <= 0x25FF:
            info['rtx_series'] = 30
            info['max_mult'] = 1
        elif 0x1E00 <= did <= 0x21FF:
            info['rtx_series'] = 20
            info['max_mult'] = 1

    return info


def supported_fg_modes(max_mult: int) -> tuple[int, ...]:
    """Return selectable DLSS Frame Generation mode values for a given max multiplier."""
    cap = int(max_mult or 1)
    if cap < 2:
        return (MODE_OFF,)
    cap = min(cap, MODE_6X)
    return (MODE_OFF, MODE_AUTO) + tuple(range(MODE_2X, cap + 1))


def clamp_fg_mode(mode: int, max_mult: int) -> int:
    """Clamp a stored/requested FG mode to the supported range for max_mult."""
    m = int(mode)
    cap = int(max_mult or 1)
    if m <= MODE_OFF or cap < 2:
        return MODE_OFF
    if m == MODE_AUTO:
        return MODE_AUTO
    return min(max(m, MODE_2X), min(cap, MODE_6X))


def select_auto_fg_multiplier(
    real_interval_ms: float,
    display_hz: float,
    max_mult: int,
    prev_mult: int = 2,
    candidate_mult: int = 2,
    candidate_frames: int = 0,
    frame_count: int = 0,
    real_render_ms: float = 0.0,
    target_period_ms: float = 41.67,
) -> tuple[int, int, int]:
    """Mirror of C++ Auto multiplier selector with 12-frame hysteresis and heavy-scene budget cap.

    Returns (active_mult, next_candidate_mult, next_candidate_frames).
    """
    cap = int(max_mult or 1)
    if cap < 2:
        return (1, 1, 0)
    eff_interval_ms = max(float(real_interval_ms), float(real_render_ms or 0.0))
    real_fps = (1000.0 / eff_interval_ms) if eff_interval_ms > 1.0 else 24.0
    target_hz = max(60.0, min(360.0, float(display_hz or 60.0)))

    if real_fps >= target_hz * 0.92:
        desired = 1
    else:
        raw = int(math.floor(target_hz / max(real_fps, 1.0) + 0.25))
        desired = max(2, min(cap, raw))

    if desired >= 2 and real_render_ms > 1.0:
        tp = max(16.0, min(250.0, float(target_period_ms or 41.67)))
        if real_render_ms > tp * 0.90:
            sub_display_ms = max(6.0, min(12.0, 1000.0 / target_hz))
            budget_ms = max(14.0, min(32.0, real_render_ms * 0.30))
            heavy_cap = max(2, min(min(cap, 4), int(math.floor(budget_ms / sub_display_ms)) + 1))
            desired = min(desired, heavy_cap)

    if frame_count <= 2:
        cur = desired
        cand = desired
        cand_frames = 0
    elif desired == prev_mult:
        cur = prev_mult
        cand = candidate_mult
        cand_frames = 0
    else:
        if desired == candidate_mult:
            cand = candidate_mult
            cand_frames = candidate_frames + 1
        else:
            cand = desired
            cand_frames = 1
        if cand_frames >= 12:
            cur = desired
            cand_frames = 0
        else:
            cur = prev_mult

    cur = min(cur, cap)
    return (cur, cand, cand_frames)


def mode_menu_items(max_mult: int, lang: str = 'ko') -> list[tuple[int, str]]:
    """Build localized (mode_value, label) entries filtered to the detected GPU's max multiplier."""
    is_en = (lang == 'en')
    labels = {
        MODE_OFF: 'Off' if is_en else '끄기',
        MODE_AUTO: (
            'Auto (Match Monitor Hz · Recommended)'
            if is_en
            else '자동 / Auto (모니터 주사율 맞춤 · 권장)'
        ),
        MODE_2X: (
            '2x (+1 AI Frame · RTX 40/50)'
            if is_en
            else '2배 / 2x (AI 프레임 +1 · RTX 40/50)'
        ),
        MODE_3X: (
            '3x (+2 AI Frames · RTX 50)'
            if is_en
            else '3배 / 3x (AI 프레임 +2 · RTX 50)'
        ),
        MODE_4X: (
            '4x (+3 AI Frames · RTX 50)'
            if is_en
            else '4배 / 4x (AI 프레임 +3 · RTX 50)'
        ),
        MODE_5X: (
            '5x (+4 AI Frames · RTX 50 · DLSS 4.5)'
            if is_en
            else '5배 / 5x (AI 프레임 +4 · RTX 50 · DLSS 4.5)'
        ),
        MODE_6X: (
            '6x (+5 AI Frames · RTX 50 · DLSS 4.5)'
            if is_en
            else '6배 / 6x (AI 프레임 +5 · RTX 50 · DLSS 4.5)'
        ),
    }
    return [(m, labels[m]) for m in supported_fg_modes(max_mult)]


def format_fg_status(
    status: int,
    gpu_name: str,
    rtx_series: int,
    max_mult: int,
    active_mult: int = 1,
    raw_info: str = '',
    lang: str = 'ko',
) -> str:
    """Format user-facing DLSS Frame Generation status line for Preview Performance settings."""
    is_en = (lang == 'en')
    gpu_label = gpu_name.strip() if gpu_name else ('Unknown GPU' if is_en else '미감지 GPU')
    cap = max(1, int(max_mult or 1))
    act_tag = ''
    if active_mult >= 2:
        act_tag = f' [Live: {active_mult}x]' if is_en else f' [현재 동작: {active_mult}x]'

    if status == 1 and cap >= 2:
        if cap > 2:
            if is_en:
                return f'DLSS Multi Frame Generation ready — {gpu_label} (up to {cap}x during playback).{act_tag}'
            return f'DLSS 멀티 프레임 생성 준비됨 — {gpu_label} (플레이백 시 최대 {cap}x 지원).{act_tag}'
        if is_en:
            return f'DLSS Frame Generation ready — {gpu_label} (up to 2x during playback).{act_tag}'
        return f'DLSS 프레임 생성 준비됨 — {gpu_label} (플레이백 시 최대 2x 지원).{act_tag}'

    if status == -1 and cap >= 2:
        if is_en:
            return f'nvngx_dlssg.dll detected on {gpu_label} (up to {cap}x) — activates during RTX playback.'
        return f'{gpu_label}에서 nvngx_dlssg.dll 감지됨 (최대 {cap}x) — RTX 플레이백 시작 시 자동 활성.'

    if status == -2 and cap >= 2:
        if is_en:
            return f'{gpu_label} supports up to {cap}x FG, but nvngx_dlssg.dll was not found in plug-ins/2025/.'
        return f'{gpu_label} (최대 {cap}x 지원) — plug-ins/2025/ 폴더에 nvngx_dlssg.dll을 배치해 주세요.'

    raw_low = (raw_info or '').lower()
    if 'hags' in raw_low:
        if is_en:
            return f'DLSS Frame Generation unavailable on {gpu_label} — enable Windows Hardware-Accelerated GPU Scheduling (HAGS) & update NVIDIA driver.'
        return f'{gpu_label}에서 DLSS 프레임 생성 비활성 — Windows 하드웨어 가속 GPU 예약(HAGS) 켜기 및 최신 NVIDIA 드라이버가 필요합니다.'

    if 'driver' in raw_low:
        if is_en:
            return f'NVIDIA driver update required for DLSS Frame Generation on {gpu_label}.'
        return f'{gpu_label}에서 DLSS 프레임 생성을 사용하려면 NVIDIA 드라이버 업데이트가 필요합니다.'

    if 'nvngx_dlssg.dll' in raw_low:
        if is_en:
            return f'nvngx_dlssg.dll not found — place it in plug-ins/2025/ ({gpu_label}).'
        return f'nvngx_dlssg.dll 미감지 — plug-ins/2025/ 폴더에 배치해 주세요 ({gpu_label}).'

    if cap < 2:
        if rtx_series in (20, 30):
            if is_en:
                return f'Not supported on {gpu_label} (RTX {rtx_series} Series) — requires NVIDIA RTX 40 Series (2x) or RTX 50 Series (up to 6x).'
            return f'{gpu_label} (RTX {rtx_series} 시리즈) 미지원 — NVIDIA RTX 40 시리즈(2x) 또는 RTX 50 시리즈(최대 6x) 이상 필요.'
        if is_en:
            return f'Not supported on {gpu_label} — requires NVIDIA RTX 40/50 Series GPU.'
        return f'{gpu_label} 미지원 — NVIDIA RTX 40/50 시리즈 GPU가 필요합니다.'

    if raw_info:
        return raw_info
    if is_en:
        return f'DLSS Frame Generation unavailable ({gpu_label}).'
    return f'DLSS 프레임 생성을 사용할 수 없습니다 ({gpu_label}).'
