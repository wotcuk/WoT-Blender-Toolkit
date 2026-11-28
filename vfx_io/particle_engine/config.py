# -*- coding: utf-8 -*-
from __future__ import annotations
import configparser
import ctypes
import os
import sys
from dataclasses import dataclass
from pathlib import Path

@dataclass(frozen=True)
class EngineConfig:
    enabled: bool = True
    backend: str = "auto"
    fixed_timestep: float = 1.0 / 60.0
    max_particles_per_emitter: int = 200000
    disable_legacy_geometry_nodes: bool = True
    preview_point_size: float = 4.0
    seed: int = 1337
    debug_console: bool = False
    profiling: bool = False
    log_systems: bool = False


def _b(cp, section, key, default):
    try:
        return cp.getboolean(section, key, fallback=default)
    except Exception:
        return default


def load_config() -> EngineConfig:
    path = Path(__file__).with_name("config.ini")
    cp = configparser.ConfigParser()
    try:
        cp.read(path, encoding="utf-8")
    except Exception:
        pass
    try:
        dt = max(1.0 / 1000.0, min(0.1, cp.getfloat("engine", "fixed_timestep", fallback=1.0/60.0)))
    except Exception:
        dt = 1.0 / 60.0
    try:
        maxp = max(1, cp.getint("engine", "max_particles_per_emitter", fallback=200000))
    except Exception:
        maxp = 200000
    try:
        point_size = max(1.0, min(32.0, cp.getfloat("engine", "preview_point_size", fallback=4.0)))
    except Exception:
        point_size = 4.0
    try:
        seed = cp.getint("engine", "seed", fallback=1337)
    except Exception:
        seed = 1337
    return EngineConfig(
        enabled=_b(cp, "engine", "enabled", True),
        backend=cp.get("engine", "backend", fallback="auto").strip().lower(),
        fixed_timestep=dt,
        max_particles_per_emitter=maxp,
        disable_legacy_geometry_nodes=_b(cp, "engine", "disable_legacy_geometry_nodes", True),
        preview_point_size=point_size,
        seed=seed,
        debug_console=_b(cp, "debug", "console", False),
        profiling=_b(cp, "debug", "profiling", False),
        log_systems=_b(cp, "debug", "log_systems", False),
    )

_CONFIG = None
_CONSOLE_ALLOCATED = False

def get_config(refresh=False) -> EngineConfig:
    global _CONFIG
    if _CONFIG is None or refresh:
        _CONFIG = load_config()
    return _CONFIG


def maybe_open_debug_console():
    global _CONSOLE_ALLOCATED
    cfg = get_config()
    if not cfg.debug_console or _CONSOLE_ALLOCATED or os.name != "nt":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        if kernel32.GetConsoleWindow() == 0:
            if not kernel32.AllocConsole():
                return
        # Rebind streams only when a console was explicitly requested.
        try:
            sys.stdout = open("CONOUT$", "w", buffering=1, encoding="utf-8", errors="replace")
            sys.stderr = open("CONOUT$", "w", buffering=1, encoding="utf-8", errors="replace")
        except Exception:
            pass
        _CONSOLE_ALLOCATED = True
        print("[WoT Particle Engine] debug console enabled")
    except Exception:
        pass
