"""PolyStrata (strata-poly) adapter, tuned for the 4 GB laptop.

Measured on 2026-12-08 (Qwen4-35B-A3B-UD-IQ3_S, RTX 3050 Ti Laptop 4 GB):

    short 32K   --kv nvfp4 --max-context 32768                        prefill 746  decode 47.6  39 slots
    long 81K    --basinkv --basinkv-resident 512 --basinkv-kv-quant int8
                --max-context 81920  (no --kv)                        prefill 539  decode 42.8  22 slots

`--basinkv` and `--kv` are mutually exclusive (the engine refuses both: it keeps
its own FP16 hot slab plus a quantized host tier).  DFlash2 does NOT fit in 4 GB:
0.74 GiB body + 1.0 GiB head on top of 3.2 GiB of non-expert weights.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

# Measured defaults.  Leave a number out rather than invent one.
SHORT_CTX = 32768
LONG_CTX = 81920
VRAM_RESERVE_MIB = 256          # the engine's floor
RAM_EXPERTS_MIB = 11264          # 11 GiB: leaves ~4 GiB for the system
BASINKV_RESIDENT = 512           # 512 > 1024 > 2048 for decode on 4 GB (42.8 / 37.5 / 34.6)
WINDOW = 8

MODES = {
    "short": {"ctx": SHORT_CTX, "basinkv": False},
    "long": {"ctx": LONG_CTX, "basinkv": True},
}

SLOTS_RE = re.compile(r"(\d+) of (\d+) routed experts in VRAM \(([\d.]+) GiB\)")
LOAD_RE = re.compile(r"loaded in ([\d.]+) s")
PREFILL_RE = re.compile(r"prompt (\d+) tokens ([\d.]+) tok/s")
DECODE_RE = re.compile(r"generated (\d+) tokens ([\d.]+) tok/s")
VRAM_PCT_RE = re.compile(r"experts from VRAM ([\d.]+)%")
ARENA_RE = re.compile(r"VRAM pressure guard[^\n]*arena=(\d+) MiB")
BASINKV_RE = re.compile(r"BasinKV: (\d+) attn layers, resident (\d+) tok")
PLE_RE = re.compile(r"PLE table:[^\n]*?(\d+) SSD reads of (\d+) bytes")
CTX_RE = re.compile(r"ready for requests \(context (\d+)\)")
EXCEED_RE = re.compile(r"prompt and --max-new together exceed --max-context")
NOVRAM_RE = re.compile(r"not enough VRAM")
BOTH_KV_RE = re.compile(r"--basinkv uses its own FP16 hot slab")


def _last(pattern: re.Pattern, text: str, cast=float):
    hits = pattern.findall(text or "")
    if not hits:
        return None
    hit = hits[-1]
    if isinstance(hit, tuple):
        return hit
    return cast(hit)


def _num(pattern: re.Pattern, text: str, idx: int = 0):
    """Last number of the last match; `idx` picks a group of a multi-group regex."""
    hits = pattern.findall(text or "")
    if not hits:
        return None
    hit = hits[-1]
    value = hit[idx] if isinstance(hit, tuple) else hit
    return float(value)


def build_args(mode: str = "short", model: str = "", *, mmproj: str | None = None,
               vision: str = "off", ram_experts_mib: int = RAM_EXPERTS_MIB,
               draft: str = "off", ctx: int | None = None,
               basinkv_resident: int = BASINKV_RESIDENT) -> list[str]:
    """The command line for one mode.  `draft` is kept for the launcher's UI:
    only "off" is real on 4 GB (DFlash2 needs memory this card does not have)."""
    spec = MODES.get(mode)
    if spec is None:
        raise ValueError(f"unknown mode: {mode}")
    args = ["--model", model]
    if ctx is None:
        ctx = spec["ctx"]
    args += ["--max-context", str(ctx), "--vram-reserve-mib", str(VRAM_RESERVE_MIB), "--ple-direct",
             "--ram-experts-mib", str(ram_experts_mib), "--window", str(WINDOW)]
    if spec["basinkv"]:
        args += ["--basinkv", "--basinkv-resident", str(basinkv_resident),
                 "--basinkv-kv-quant", "int8"]
    else:
        args += ["--kv", "nvfp4"]
    if draft == "dflash2":
        raise ValueError("dflash2 does not fit in 4 GB: 0.74 GiB body + 1.0 GiB head")
    if vision == "cpu" and mmproj:
        args += ["--mmproj", mmproj]
    return args


def parse(text: str) -> dict:
    """Everything the launcher shows, or None/absent when the log is silent."""
    out: dict = {}
    slots = _last(SLOTS_RE, text, str)
    if slots:
        out["slots"], out["slots_total"], out["cache_gib"] = int(slots[0]), int(slots[1]), float(slots[2])
    load_s = _num(LOAD_RE, text)
    if load_s is not None:
        out["load_s"] = load_s
    prefill = _num(PREFILL_RE, text, 1)
    if prefill is not None:
        out["prefill_tok_s"] = prefill
    decode = _num(DECODE_RE, text, 1)
    if decode is not None:
        out["decode_tok_s"] = decode
    arena = _num(ARENA_RE, text)
    if arena is not None:
        out["arena_mib"] = int(arena)
    ready = _num(CTX_RE, text)
    if ready is not None:
        out["ready_ctx"] = int(ready)
    vram_pct = _num(VRAM_PCT_RE, text)
    if vram_pct is not None:
        out["experts_vram_pct"] = float(vram_pct)
    basinkv = _last(BASINKV_RE, text, str)
    if basinkv:
        out["basinkv_layers"], out["basinkv_resident"] = int(basinkv[0]), int(basinkv[1])
    ple = _last(PLE_RE, text, str)
    if ple:
        out["ple_ssd_reads"], out["ple_ssd_bytes"] = int(ple[0]), int(ple[1])
    if EXCEED_RE.search(text or ""):
        out["error"] = "ctx_too_small"
    elif BOTH_KV_RE.search(text or ""):
        out["error"] = "basinkv_with_kv"
    elif NOVRAM_RE.search(text or ""):
        out["error"] = "no_vram"
    return out


def capacity_file(results: Path | str, model: str) -> Path:
    """Same stem the launcher derives: drop .gguf and the -00001-of-00002 shard suffix."""
    name = Path(model).name or "model"
    name = re.sub(r"(?i)\.gguf$", "", name)
    name = re.sub(r"(?i)-\d{5}-of-\d{5}$", "", name)
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "-", name)[:60]
    return Path(results) / f"poly-capacity-{stem}.json"


def capacity_read(results: Path | str, model: str) -> dict:
    p = capacity_file(results, model)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return {}


def capacity_record(results: Path | str, model: str, *, ctx: int, mode: str, observed: dict,
                    ceiling: int | None = None, ceiling_note: str = "") -> dict:
    """Store one measured point; only measured numbers go in.

    `ceiling` is the largest --max-context that actually started (measured by
    starting the engine and reading "ready for requests (context N)").  It is a
    startup ceiling, not a promise that N tokens will fit in RAM at runtime —
    hence `ceiling_note`.
    """
    data = capacity_read(results, model)
    if "points" not in data:
        data["points"] = {}
    point = {"mode": mode, "ctx": int(ctx)}
    for key in ("slots", "slots_total", "cache_gib", "prefill_tok_s", "decode_tok_s"):
        if observed.get(key) is not None:
            point[key] = observed[key]
    data["points"][str(int(ctx))] = point
    if ceiling is not None:
        data["ceiling"] = int(ceiling)
        data["ceiling_note"] = ceiling_note or "startup only: measured by launching the engine"
    p = capacity_file(results, model)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data
