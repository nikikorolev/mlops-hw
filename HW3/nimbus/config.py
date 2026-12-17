"""Конфигурация на основе Hydra.

Собирает ``conf/config.yaml`` с группами data, model, retrieval, runtime, evaluation
и настройками ``preset``, выбранными через переменную окружения ``CONFIG`` или
``AGENT_VARIANT``: ``baseline`` либо ``candidate``. Секреты и адреса API остаются в ``.env``.
"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from hydra import compose, initialize_config_dir
from hydra.core.global_hydra import GlobalHydra
from omegaconf import DictConfig

CONF_DIR = Path(__file__).resolve().parents[1] / "conf"


def active_variant() -> str:
    name = os.getenv("CONFIG") or os.getenv("AGENT_VARIANT") or "baseline"
    if name not in ("baseline", "candidate"):
        raise ValueError(f"Unknown config preset: {name}")
    return name


@lru_cache(maxsize=8)
def get_config(variant: str | None = None) -> DictConfig:
    variant = variant or active_variant()
    GlobalHydra.instance().clear()
    with initialize_config_dir(config_dir=str(CONF_DIR), version_base=None):
        return compose(config_name="config", overrides=[f"preset={variant}"])
