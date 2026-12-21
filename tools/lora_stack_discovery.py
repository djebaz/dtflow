"""Compatibility entry point for the standalone LoRA pilot."""

from dtflow.services.lora_study.discovery import (
    fingerprint as fingerprint,
    comparison_key as comparison_key,
    entry_key as entry_key,
    is_substack as is_substack,
    case_info as case_info,
    extra_cases as extra_cases,
    rank_cases as rank_cases,
)
