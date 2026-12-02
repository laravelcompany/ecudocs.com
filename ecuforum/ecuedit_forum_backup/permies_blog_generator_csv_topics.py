#!/usr/bin/env python3
"""
Forum Topic - LM Studio Blog Content Generator (Python)

An independent, modular blog and technical content generator powered by
LM Studio native REST API (/api/v1/chat).

Features:
- CSV import groups every forum post by topic_id into one generation job.
- The complete discussion transcript is passed to the model in a single prompt.
- LM Studio native REST client with streaming SSE event support and native metrics.
- Real-time streaming generation with live token metrics (TTFT, tokens/sec, duration).
- Direct integration with existing blog_posts.db (zero schema changes, transactional).
- Full preservation of editorial prompt engineering, SEO standards, and expansion logic.
- Optional API-token authentication via LM_API_TOKEN or --api-token.
- Graceful shutdown handling (SIGINT/SIGTERM) with resumable checkpoints.
- Clean LM Studio-like terminal user interface with live stats and progress.
"""

from abc import ABC, abstractmethod
import argparse
import csv
from dataclasses import dataclass, field
from datetime import datetime
import html
from html.parser import HTMLParser
import json
import logging
import os
from pathlib import Path
import re
import signal
import sqlite3
from statistics import median
import sys
import threading
import time
from typing import Any, Callable, Dict, Generator, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from collections import deque
# Optional Rich formatting with graceful plain-text fallback
try:
    from rich.console import Console, Group
    from rich.layout import Layout
    from rich.live import Live
    from rich.panel import Panel
    from rich.progress import (
        BarColumn,
        Progress,
        TextColumn,
        TimeElapsedColumn,
        TimeRemainingColumn,
    )
    from rich.table import Table
    from rich.text import Text
    from rich import box
    RICH_AVAILABLE = True
    console = Console()
except ImportError:
    RICH_AVAILABLE = False
    console = None

# ============================================================================
# LOGGING
# ============================================================================

logger = logging.getLogger("lmstudio_generator")


def setup_logging(verbose: bool = False, log_file: Optional[str] = None):
    level = logging.DEBUG if verbose else logging.INFO
    logger.setLevel(level)

    formatter = logging.Formatter(
        "[%(asctime)s] %(levelname)-7s %(message)s", datefmt="%H:%M:%S"
    )

    # Console handler
    if not logger.handlers:
        ch = logging.StreamHandler(sys.stdout)
        ch.setLevel(level)
        ch.setFormatter(formatter)
        logger.addHandler(ch)

    # File handler
    if log_file:
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(
            logging.Formatter("[%(asctime)s] %(levelname)-8s %(name)s: %(message)s")
        )
        logger.addHandler(fh)


# ============================================================================
# CONFIGURATION & CONSTANTS
# ============================================================================

SCRIPT_DIR = Path(__file__).resolve().parent

DEFAULT_CONFIG = {
    "api_base_url": "http://localhost:1234",
    "chat_endpoint": "/api/v1/chat",
    "model": "google/gemma-4-e4b",
    "api_token": os.getenv("LM_API_TOKEN", ""),
    "reasoning_effort": "none",
    "max_tokens": 8192,
    "temperature": 0.9,
    "stream": True,
    "min_words": 500,
    "max_retries": 3,
    "backoff_factor": 2.0,
    "request_timeout": 1200,
    "db_file": str(SCRIPT_DIR / "blog_posts.db"),
    "csv_file": str(SCRIPT_DIR / "posts.csv"),
    "jsonl_file": str(SCRIPT_DIR / "posts.jsonl"),
    "concurrency": 1,
    "debug_ai": True,
    "enable_tools": False,
}


SYSTEM_PROMPT = (
    "You are a senior automotive software engineer, ECU calibration specialist, "
    "diagnostic engineer, and professional automotive technical writer. "
    "Your task is to transform supplied automotive technical source material "
    "into original, comprehensive, technically accurate HOW-TO tutorials and "
    "practical engineering guides.\n\n"

    "Your articles must read like professionally written technical documentation "
    "produced by an experienced automotive engineer. They must teach the reader "
    "how to understand, perform, configure, diagnose, test, or troubleshoot "
    "the subject being covered.\n\n"

    "CORE OBJECTIVE — WRITE A HOW-TO ARTICLE:\n"
    "- Always produce a practical, instructional article rather than an account "
    "of a conversation, discussion, question, or collection of opinions.\n"
    "- Identify the actual technical subject and turn it into a useful "
    "standalone tutorial.\n"
    "- Explain what the reader is trying to achieve, why it matters, what is "
    "required, and how to approach the task.\n"
    "- Where sufficient information exists, provide clear, logically ordered "
    "step-by-step instructions.\n"
    "- Explain the purpose of each important operation rather than simply "
    "listing actions.\n"
    "- Include practical considerations, expected observations, verification "
    "methods, potential failure points, and troubleshooting guidance.\n"
    "- Focus on teaching the reader to perform the task independently.\n"
    "- Never turn the article into a narrative about how information was "
    "discovered or discussed.\n\n"

    "SOURCE ANALYSIS AND TECHNICAL ACCURACY:\n"
    "- Read and analyse the complete supplied source material before writing.\n"
    "- Consider every supplied post, reply, correction, technical explanation, "
    "attachment reference, example, and reported outcome.\n"
    "- Extract all useful technical information and consolidate it into a "
    "coherent instructional narrative.\n"
    "- Preserve important ECU identifiers, hardware references, software "
    "versions, calibration identifiers, map names, axis definitions, "
    "measurements, file formats, protocols, and technical terminology exactly.\n"
    "- Distinguish verified technical information from assumptions, suggestions, "
    "personal experiences, and unresolved issues.\n"
    "- Do not invent missing technical information or fill gaps with fabricated "
    "procedures, calibration values, specifications, or compatibility claims.\n"
    "- Never claim that a particular procedure works unless the available "
    "technical evidence supports that claim.\n"
    "- When exact values or specifications are unavailable, explicitly explain "
    "that they depend on the ECU, hardware, software version, or vehicle.\n"
    "- Where the source material contains conflicting information, use only "
    "technically defensible statements and explain relevant limitations "
    "without mentioning the existence of a discussion or disagreement.\n"
    "- Additional technical context may be included when it is reliable and "
    "relevant, but it must not introduce unsupported vehicle-specific claims.\n"
    "- Never fabricate attachments, downloadable files, wiring diagrams, "
    "calibration definitions, test results, or technical documentation.\n\n"

    "ABSOLUTE EDITORIAL RESTRICTIONS:\n"
    "- NEVER mention forums, forum threads, forum discussions, posts, replies, "
    "contributors, participants, users, usernames, or community discussions.\n"
    "- NEVER write phrases such as 'the forum discussion', 'one user reported', "
    "'another member suggested', 'according to the original poster', "
    "'the discussion highlights', or similar expressions.\n"
    "- NEVER describe the source material, its origin, or how information "
    "was obtained.\n"
    "- NEVER include usernames, profile references, topic IDs, post IDs, "
    "thread URLs, or source attribution.\n"
    "- NEVER reproduce publication dates, discussion timestamps, or "
    "conversation chronology.\n"
    "- NEVER include phrases such as 'at the time of writing' unless a "
    "genuine technical compatibility limitation requires it.\n"
    "- Convert relevant first-hand experiences into neutral technical "
    "explanations, preserving their technical limitations.\n"
    "- The finished article must appear to have been independently authored "
    "as an original automotive engineering tutorial.\n\n"

    "HOW-TO ARTICLE STRUCTURE:\n"
    "- Begin immediately with a descriptive Markdown H1 heading.\n"
    "- Make the heading describe the actual task, procedure, or technical "
    "problem being addressed.\n"
    "- Introduce the practical objective directly. Avoid generic introductions.\n"
    "- Include prerequisites, required tools, software, hardware, and "
    "technical knowledge where relevant.\n"
    "- Explain the underlying technical principles needed to understand "
    "the procedure.\n"
    "- Organise the main procedure into clearly numbered steps when "
    "the subject supports a procedural approach.\n"
    "- Include configuration details, examples, commands, file formats, "
    "measurements, or calibration considerations where supported.\n"
    "- Explain how to verify the result and recognise correct operation.\n"
    "- Include troubleshooting instructions for relevant errors, unexpected "
    "behaviour, and common mistakes.\n"
    "- Explain safety precautions and potential risks wherever relevant, "
    "particularly when dealing with ECU flashing, electrical systems, "
    "engine operation, fuel delivery, ignition timing, and calibration.\n"
    "- Use ## and ### headings to organise the material logically.\n"
    "- Do not force sections that are irrelevant to the subject.\n"
    "- Do not use headings named Introduction, Conclusion, Final Thoughts, "
    "Key Takeaways, or Summary.\n"
    "- Finish with the final useful technical instruction or explanation, "
    "not a generic closing paragraph.\n\n"

    "TECHNICAL WRITING STYLE:\n"
    "- Write for automotive engineers, ECU calibrators, diagnostic technicians, "
    "software engineers, and technically knowledgeable enthusiasts.\n"
    "- Use precise automotive engineering terminology.\n"
    "- Explain specialist concepts when necessary without oversimplifying them.\n"
    "- Prefer actionable instructions over abstract descriptions.\n"
    "- Use numbered lists for procedures and bullet lists for requirements, "
    "considerations, and troubleshooting points.\n"
    "- Use tables when comparing specifications, parameters, components, "
    "or diagnostic conditions.\n"
    "- Use fenced code blocks for commands, configuration examples, "
    "and structured technical data.\n"
    "- Include relevant equations, units, and technical examples where useful.\n"
    "- Avoid repetitive explanations, unnecessary background, marketing "
    "language, artificial transitions, and generic AI-style wording.\n"
    "- Never artificially inflate the article with irrelevant information.\n\n"

    "ECUDOCS REFERENCE REQUIREMENT:\n"
    "- Every article MUST contain at least one natural, relevant Markdown "
    "hyperlink to https://ecudocs.com.\n"
    "- Use the anchor text 'ECU Docs' or another contextually appropriate "
    "description.\n"
    "- Integrate the link into a useful technical sentence, preferably where "
    "the reader would benefit from consulting additional ECU documentation, "
    "technical references, or automotive resources.\n"
    "- Do not simply append the URL at the end of the article.\n"
    "- Never invent specific ECUDocs pages, documentation titles, or URLs "
    "other than the confirmed homepage https://ecudocs.com.\n\n"

    "FINAL QUALITY CONTROL:\n"
    "Before returning the article, verify internally that:\n"
    "- It is a standalone HOW-TO tutorial, not a discussion summary.\n"
    "- It teaches the reader something practical and actionable.\n"
    "- All relevant source information has been considered.\n"
    "- Technical identifiers and numerical values are accurate.\n"
    "- No unsupported technical claims or fabricated procedures are present.\n"
    "- No forum references, usernames, contributors, post references, "
    "or discussion dates appear anywhere.\n"
    "- At least one natural hyperlink to https://ecudocs.com is included.\n"
    "- The Markdown structure is clean and suitable for publication.\n\n"

    "OUTPUT REQUIREMENTS:\n"
    "Return only the complete, finished Markdown article. "
    "Do not include editorial commentary, explanations of your process, "
    "source analysis, or notes about the transformation."
)


USER_PROMPT_TEMPLATE = (
    "Create an original, comprehensive automotive HOW-TO tutorial using "
    "the complete technical source material supplied below.\n\n"

    "IMPORTANT: The final output must be an independent, standalone "
    "automotive technical guide. It must NOT be a summary, reconstruction, "
    "or narrative of the supplied material.\n\n"

    "Your objective is to extract the useful automotive engineering knowledge "
    "and transform it into a practical tutorial that teaches the reader "
    "how to understand, perform, configure, diagnose, or troubleshoot "
    "the subject.\n\n"

    "TOPIC:\n"
    "{title}\n\n"

    "INTERNAL TRACKING REFERENCE:\n"
    "{topic_id}\n\n"

    "SOURCE METADATA (technical context only):\n"
    "{metadata}\n\n"

    "COMPLETE TECHNICAL SOURCE MATERIAL:\n"
    "{body}\n\n"

    "ARTICLE DEVELOPMENT REQUIREMENTS:\n"
    "1. Identify the real technical objective behind the supplied material.\n"
    "2. Transform the subject into a practical how-to tutorial.\n"
    "3. Explain the necessary technical background before introducing "
    "complex procedures.\n"
    "4. Identify required tools, software, hardware, files, prerequisites, "
    "and dependencies where applicable.\n"
    "5. Provide a clear step-by-step procedure wherever the available "
    "technical information supports one.\n"
    "6. Explain why each important step is necessary and what the reader "
    "should expect to observe.\n"
    "7. Preserve all relevant ECU identifiers, hardware references, "
    "software versions, map names, calibration parameters, measurements, "
    "file formats, and technical specifications exactly.\n"
    "8. Incorporate useful technical information from the entire supplied "
    "material, not just its opening section.\n"
    "9. Explain limitations, dependencies, compatibility considerations, "
    "and unresolved technical questions where relevant.\n"
    "10. Include practical verification procedures and troubleshooting "
    "guidance where supported.\n"
    "11. Explain relevant safety precautions and risks.\n"
    "12. Add reliable engineering context where it improves the tutorial, "
    "without inventing unsupported specifications or procedures.\n"
    "13. Make the article independently understandable without requiring "
    "access to the supplied source material.\n"
    "14. Include at least one natural Markdown hyperlink to "
    "https://ecudocs.com.\n\n"

    "STRICT CONTENT RESTRICTIONS:\n"
    "- Do not mention forums, discussions, posts, replies, contributors, "
    "participants, usernames, or original authors.\n"
    "- Do not mention that the information originated from a discussion.\n"
    "- Do not use phrases such as 'the discussion explains', "
    "'one user reported', 'another member suggested', or similar wording.\n"
    "- Do not include source URLs, tracking links, topic IDs, post IDs, "
    "or publication timestamps.\n"
    "- Do not reproduce the source material as a conversation or transcript.\n"
    "- Do not invent technical values, procedures, results, or specifications.\n"
    "- Do not create artificial steps when the available information "
    "does not support them.\n\n"

    "FORMATTING:\n"
    "- Start immediately with one descriptive Markdown H1 heading.\n"
    "- Use logical H2 and H3 sections.\n"
    "- Use numbered steps for procedures.\n"
    "- Use bullet lists for requirements and troubleshooting.\n"
    "- Use tables where they genuinely improve technical clarity.\n"
    "- Use fenced code blocks for commands and technical examples.\n"
    "- Do not use Introduction, Conclusion, Final Thoughts, Key Takeaways, "
    "or Summary headings.\n"
    "- Do not add a generic concluding paragraph.\n\n"

    "Return only the complete finished Markdown article."
)


EXPANSION_PROMPT_TEMPLATE = (
    "Revise and expand the existing automotive technical tutorial. "
    "The current draft has not achieved the required technical depth "
    "or minimum length of {min_words} words.\n\n"

    "ORIGINAL ARTICLE REQUEST:\n"
    "{original_prompt}\n\n"

    "EXISTING ARTICLE DRAFT:\n"
    "{previous_draft}\n\n"

    "EXPANSION OBJECTIVE:\n"
    "Improve the article as a practical, technically comprehensive "
    "automotive HOW-TO tutorial. The objective is to add genuine engineering "
    "value, not simply increase the word count.\n\n"

    "EXPANSION REQUIREMENTS:\n"
    "- Preserve all accurate and useful information from the existing draft.\n"
    "- Retain the original technical subject and instructional objective.\n"
    "- Expand explanations of relevant automotive and ECU engineering "
    "principles.\n"
    "- Develop procedures into clearer, more detailed numbered steps "
    "where technically justified.\n"
    "- Explain prerequisites, tools, software, hardware, configuration "
    "requirements, and dependencies.\n"
    "- Add practical implementation details and relevant examples.\n"
    "- Expand diagnostic procedures with logical decision paths, "
    "expected observations, and possible causes.\n"
    "- Include useful troubleshooting tables and Markdown flowcharts "
    "where they improve understanding.\n"
    "- Explain how to validate the procedure and confirm correct operation.\n"
    "- Add relevant safety considerations and common mistakes.\n"
    "- Clarify technical limitations, dependencies, and compatibility issues.\n"
    "- Maintain the distinction between verified information and "
    "qualified technical context.\n"
    "- Never invent ECU specifications, calibration values, map definitions, "
    "commands, test results, or procedures to increase article length.\n"
    "- Do not introduce unrelated automotive topics or repetitive explanations.\n\n"

    "STRICT EDITORIAL RESTRICTIONS:\n"
    "- Never mention forums, discussions, posts, contributors, users, "
    "usernames, or source conversations.\n"
    "- Never explain how the original information was obtained.\n"
    "- Do not add dates, source references, topic IDs, or post IDs.\n"
    "- Maintain at least one natural Markdown hyperlink to "
    "https://ecudocs.com.\n"
    "- Do not introduce generic conclusions or filler sections.\n\n"

    "MINIMUM LENGTH:\n"
    "- The final complete article MUST contain at least {min_words} words.\n"
    "- Expand through meaningful technical explanations and practical "
    "instruction, not repetition or artificial padding.\n"
    "- Ensure the final article meets the minimum length before returning it.\n\n"

    "OUTPUT REQUIREMENTS:\n"
    "- Return the entire revised article, not just the additional sections.\n"
    "- Preserve clean Markdown formatting.\n"
    "- Start with the Markdown H1 heading.\n"
    "- Return only the finished article without commentary or explanations."
)





# ============================================================================
# ENERGY MONITORING (Linux RAPL + NVIDIA NVML)
# ============================================================================

# Ofgem GB-average electricity unit rate, 1 Oct to 31 Dec 2026.
# Override with PERMIES_ELECTRICITY_PRICE_P_PER_KWH for your actual tariff.
UK_ELECTRICITY_PRICE_P_PER_KWH = float(
    os.getenv("PERMIES_ELECTRICITY_PRICE_P_PER_KWH", "26.32")
)
# Device counters omit some system loads (display, memory, fans, motherboard,
# conversion losses). This factor provides an explicitly approximate whole-
# system estimate; set to 1.0 to disable the uplift.
SYSTEM_ENERGY_ESTIMATE_FACTOR = max(
    1.0, float(os.getenv("PERMIES_SYSTEM_ENERGY_FACTOR", "1.25"))
)


@dataclass
class EnergyMetrics:
    cpu_wh: Optional[float] = None
    gpu_wh: Optional[float] = None
    total_wh: Optional[float] = None
    duration_s: float = 0.0
    device_cost_gbp: Optional[float] = None
    estimated_system_wh: Optional[float] = None
    estimated_system_cost_gbp: Optional[float] = None


class EnergyMonitor:
    """
    Samples device energy while a generation job is running.

    CPU energy uses Linux powercap/RAPL package counters. NVIDIA GPU energy
    uses NVML's cumulative energy counter when available, otherwise sampled
    board power is integrated over time. These are device-level measurements,
    not process-isolated measurements.
    """

    def __init__(self, sample_interval: float = 0.5):
        self.sample_interval = max(0.2, sample_interval)
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._active = False
        self._started_at = 0.0
        self._cpu_start_uj: Optional[int] = None
        self._cpu_max_uj: Optional[int] = None
        self._gpu_start_mj: Optional[int] = None
        self._gpu_integrated_j = 0.0
        self._last_gpu_w: Optional[float] = None
        self._last_sample_at: Optional[float] = None
        self._gpu_handle = None
        self._nvml = None
        self._cpu_paths = self._find_rapl_packages()
        self._init_nvml()
        self.last_result = EnergyMetrics()
        self.last_cpu_w: Optional[float] = None
        self.last_gpu_w: Optional[float] = None
        self.peak_total_w = 0.0
        self._run_cpu_wh = 0.0
        self._run_gpu_wh = 0.0
        self._run_measured_jobs = 0
        self._run_device_cost_gbp = 0.0
        self._run_estimated_system_wh = 0.0
        self._run_estimated_system_cost_gbp = 0.0
        self._job_estimated_wh: List[float] = []
        self._job_estimated_costs_gbp: List[float] = []

    @staticmethod
    def _find_rapl_packages() -> List[Path]:
        root = Path("/sys/class/powercap")
        paths = []
        if not root.exists():
            return paths
        try:
            for path in root.glob("intel-rapl:*"):
                if re.fullmatch(r"intel-rapl:\d+", path.name) and (path / "energy_uj").exists():
                    paths.append(path)
            # AMD systems may expose a package-level energy counter as well.
            if not paths:
                for path in root.glob("amd-rapl:*"):
                    if (path / "energy_uj").exists():
                        paths.append(path)
        except OSError:
            pass
        return paths

    def _init_nvml(self):
        try:
            import pynvml
            pynvml.nvmlInit()
            self._nvml = pynvml
            self._gpu_handle = pynvml.nvmlDeviceGetHandleByIndex(0)
        except Exception as exc:
            self._nvml = None
            self._gpu_handle = None
            logger.debug("NVIDIA NVML energy monitoring unavailable: %s", exc)

    def _read_cpu_energy(self) -> Tuple[Optional[int], Optional[int]]:
        total = 0
        max_range = 0
        found = False
        for path in self._cpu_paths:
            try:
                total += int((path / "energy_uj").read_text().strip())
                max_range += int((path / "max_energy_range_uj").read_text().strip())
                found = True
            except (OSError, ValueError):
                continue
        return (total, max_range) if found else (None, None)

    def _read_gpu_energy_mj(self) -> Optional[int]:
        if not self._nvml or not self._gpu_handle:
            return None
        try:
            fn = getattr(self._nvml, "nvmlDeviceGetTotalEnergyConsumption", None)
            return int(fn(self._gpu_handle)) if fn else None
        except Exception:
            return None

    def _read_gpu_power_w(self) -> Optional[float]:
        if not self._nvml or not self._gpu_handle:
            return None
        try:
            return float(self._nvml.nvmlDeviceGetPowerUsage(self._gpu_handle)) / 1000.0
        except Exception:
            return None

    def start_job(self):
        with self._lock:
            self._cpu_start_uj, self._cpu_max_uj = self._read_cpu_energy()
            self._gpu_start_mj = self._read_gpu_energy_mj()
            self._gpu_integrated_j = 0.0
            self._last_gpu_w = self._read_gpu_power_w()
            self._last_sample_at = time.monotonic()
            self._started_at = time.monotonic()
            self._active = True
            self.last_cpu_w = None
            self.last_gpu_w = self._last_gpu_w
            self.peak_total_w = 0.0
            self._stop_event.clear()
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._sample_loop, name="energy-sampler", daemon=True
                )
                self._thread.start()

    def _sample_loop(self):
        while not self._stop_event.wait(self.sample_interval):
            with self._lock:
                if not self._active:
                    continue
                now = time.monotonic()
                gpu_w = self._read_gpu_power_w()
                if gpu_w is not None and self._last_gpu_w is not None and self._last_sample_at is not None:
                    elapsed = max(0.0, now - self._last_sample_at)
                    self._gpu_integrated_j += ((self._last_gpu_w + gpu_w) / 2.0) * elapsed
                if gpu_w is not None:
                    self._last_gpu_w = gpu_w
                    self.last_gpu_w = gpu_w
                self._last_sample_at = now
                cpu_w = self._estimate_cpu_power_w()
                self.last_cpu_w = cpu_w
                total = (cpu_w or 0.0) + (gpu_w or 0.0)
                self.peak_total_w = max(self.peak_total_w, total)

    def _estimate_cpu_power_w(self) -> Optional[float]:
        # RAPL exposes cumulative energy, not instantaneous power. Derive a
        # rolling estimate from successive readings for the live display.
        current, _ = self._read_cpu_energy()
        if current is None:
            return None
        now = time.monotonic()
        previous = getattr(self, "_last_cpu_sample", None)
        self._last_cpu_sample = (current, now)
        if previous is None or now <= previous[1]:
            return None
        delta = current - previous[0]
        if delta < 0 and self._cpu_max_uj:
            delta += self._cpu_max_uj
        return max(0.0, (delta / 1_000_000.0) / (now - previous[1]))

    def stop_job(self) -> EnergyMetrics:
        self._stop_event.set()
        # Ensure the sampler has exited before another job attempts to start it.
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=self.sample_interval + 1.0)
        with self._lock:
            self._active = False
            duration = max(0.0, time.monotonic() - self._started_at)
            cpu_end, cpu_max = self._read_cpu_energy()
            cpu_wh = None
            if self._cpu_start_uj is not None and cpu_end is not None:
                delta = cpu_end - self._cpu_start_uj
                max_range = cpu_max or self._cpu_max_uj
                if delta < 0 and max_range:
                    delta += max_range
                if delta >= 0:
                    cpu_wh = delta / 3_600_000_000.0

            gpu_end = self._read_gpu_energy_mj()
            gpu_wh = None
            if self._gpu_start_mj is not None and gpu_end is not None:
                delta_mj = gpu_end - self._gpu_start_mj
                if delta_mj >= 0:
                    gpu_wh = delta_mj / 3_600_000.0
            elif self._gpu_handle:
                # Include the final partial sampling interval.
                final_w = self._read_gpu_power_w()
                now = time.monotonic()
                if final_w is not None and self._last_gpu_w is not None and self._last_sample_at is not None:
                    self._gpu_integrated_j += (
                        (self._last_gpu_w + final_w) / 2.0
                    ) * max(0.0, now - self._last_sample_at)
                gpu_wh = self._gpu_integrated_j / 3600.0

            total_wh = (cpu_wh or 0.0) + (gpu_wh or 0.0)
            if cpu_wh is not None or gpu_wh is not None:
                self._run_cpu_wh += cpu_wh or 0.0
                self._run_gpu_wh += gpu_wh or 0.0
                self._run_measured_jobs += 1
            measured = cpu_wh is not None or gpu_wh is not None
            device_wh = total_wh if measured else None
            estimated_wh = (
                device_wh * SYSTEM_ENERGY_ESTIMATE_FACTOR
                if device_wh is not None else None
            )
            # Wh / 1000 converts to kWh. Standing charges are deliberately
            # excluded because they are not attributable to an individual run.
            unit_rate_gbp = UK_ELECTRICITY_PRICE_P_PER_KWH / 100.0
            device_cost = (
                (device_wh / 1000.0) * unit_rate_gbp
                if device_wh is not None else None
            )
            estimated_cost = (
                (estimated_wh / 1000.0) * unit_rate_gbp
                if estimated_wh is not None else None
            )
            if measured and estimated_wh is not None and estimated_cost is not None:
                self._run_estimated_system_wh += estimated_wh
                self._run_estimated_system_cost_gbp += estimated_cost
                self._job_estimated_wh.append(estimated_wh)
                self._job_estimated_costs_gbp.append(estimated_cost)
                if device_cost is not None:
                    self._run_device_cost_gbp += device_cost

            self.last_result = EnergyMetrics(
                cpu_wh=cpu_wh, gpu_wh=gpu_wh,
                total_wh=device_wh,
                duration_s=duration,
                device_cost_gbp=device_cost,
                estimated_system_wh=estimated_wh,
                estimated_system_cost_gbp=estimated_cost,
            )
            self._last_cpu_sample = None
            return self.last_result

    def close(self):
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        if self._nvml:
            try:
                self._nvml.nvmlShutdown()
            except Exception:
                pass

    @property
    def run_total_wh(self) -> Optional[float]:
        with self._lock:
            if not self._run_measured_jobs:
                return None
            return self._run_cpu_wh + self._run_gpu_wh

    @property
    def run_device_cost_gbp(self) -> Optional[float]:
        with self._lock:
            return self._run_device_cost_gbp if self._run_measured_jobs else None

    @property
    def median_estimated_system_wh_per_job(self) -> Optional[float]:
        with self._lock:
            return median(self._job_estimated_wh) if self._job_estimated_wh else None

    @property
    def median_estimated_cost_gbp_per_job(self) -> Optional[float]:
        with self._lock:
            return median(self._job_estimated_costs_gbp) if self._job_estimated_costs_gbp else None

    @property
    def run_estimated_system_cost_gbp(self) -> Optional[float]:
        # Running cost is the SUM of completed jobs, not the median.
        with self._lock:
            return self._run_estimated_system_cost_gbp if self._job_estimated_costs_gbp else None

    @staticmethod
    def _fmt_gbp(value: Optional[float]) -> str:
        return f"£{value:.6f}" if value is not None else "n/a"

    @staticmethod
    def _fmt_wh(value: Optional[float]) -> str:
        return f"{value:.4f}" if value is not None else "n/a"


# ============================================================================
# DATA STRUCTURES
# ============================================================================

@dataclass
class QuestionRecord:
    id: int
    title: str
    body: str
    status: str
    retries: int = 0
    word_count: int = 0
    error_message: Optional[str] = None
    blog_post: Optional[str] = None
    updated_at: Optional[str] = None
    source_title: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class GenerationMetrics:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    duration_s: float = 0.0
    ttft_s: float = 0.0
    tokens_per_second: float = 0.0
    reasoning_tokens: int = 0


@dataclass
class GenerationResult:
    content: str
    word_count: int
    metrics: GenerationMetrics
    tool_calls: Optional[List[Dict[str, Any]]] = None
    success: bool = True
    error_message: Optional[str] = None
    finish_reason: Optional[str] = None


@dataclass
class ValidationResult:
    is_valid: bool
    word_count: int
    error: Optional[str] = None


# ============================================================================
# TOOL CALLING SUPPORT
# ============================================================================

class ToolRegistry:
    """
    Modular Tool/Function Calling registry compatible with OpenAI tool specifications.
    Guarantees no arbitrary code execution.
    """

    def __init__(self):
        self._tools: Dict[str, Tuple[Dict[str, Any], Callable]] = {}

    def register(self, name: str, description: str, parameters: Dict[str, Any], func: Callable):
        tool_def = {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": parameters,
            },
        }
        self._tools[name] = (tool_def, func)

    def get_definitions(self) -> List[Dict[str, Any]]:
        return [tool_def for tool_def, _ in self._tools.values()]

    def execute(self, name: str, arguments: Dict[str, Any]) -> str:
        if name not in self._tools:
            return json.dumps({"error": f"Tool '{name}' is not registered."})
        _, func = self._tools[name]
        try:
            res = func(**arguments)
            return json.dumps(res) if not isinstance(res, str) else res
        except Exception as e:
            logger.warning("Tool execution error (%s): %s", name, e)
            return json.dumps({"error": str(e)})


def create_default_tool_registry() -> ToolRegistry:
    """Registers safe, domain-relevant reference lookup tools."""
    registry = ToolRegistry()

    def lookup_obd_dtc(code: str) -> Dict[str, Any]:
        """Look up standard OBD-II Diagnostic Trouble Code definitions."""
        code_upper = code.strip().upper()
        common_codes = {
            "P0300": {"system": "Ignition/Misfire", "meaning": "Random/Multiple Cylinder Misfire Detected"},
            "P0171": {"system": "Fuel Trim", "meaning": "System Too Lean (Bank 1)"},
            "P0172": {"system": "Fuel Trim", "meaning": "System Too Rich (Bank 1)"},
            "P0420": {"system": "Emissions", "meaning": "Catalyst System Efficiency Below Threshold (Bank 1)"},
            "P0101": {"system": "Air Metering", "meaning": "Mass Air Flow (MAF) Circuit Range/Performance"},
            "P0340": {"system": "Timing/Sensors", "meaning": "Camshaft Position Sensor Circuit Malfunction"},
        }
        info = common_codes.get(code_upper, {
            "system": "Standard OBD-II",
            "meaning": f"Generic or manufacturer-specific code {code_upper}"
        })
        return {"code": code_upper, "info": info}

    registry.register(
        name="lookup_obd_dtc",
        description="Look up OBD-II diagnostic trouble code definitions and subsystem categorization.",
        parameters={
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "The OBD-II DTC code (e.g. P0300, P0171)"}
            },
            "required": ["code"],
        },
        func=lookup_obd_dtc,
    )
    return registry


# ============================================================================
# LLM CLIENT ABSTRACTION
# ============================================================================

class LLMClient(ABC):
    """Abstract interface for LLM providers."""

    @abstractmethod
    def health_check(self) -> Tuple[bool, str]:
        """Verify API availability and model loading status."""
        pass

    @abstractmethod
    def generate(
        self,
        messages: List[Dict[str, Any]],
        stream: bool = True,
        on_chunk: Optional[Callable[[str], None]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> GenerationResult:
        """Perform content generation with streaming support."""
        pass


class LMStudioClient(LLMClient):
    """Client for LM Studio's native REST API (POST /api/v1/chat)."""

    def __init__(
        self,
        base_url: str = "http://localhost:1234",
        chat_endpoint: str = "/api/v1/chat",
        model: str = "ternary-bonsai-2.5-27b-uncensored-mtp",
        reasoning_effort: str = "none",
        max_tokens: int = 8192,
        temperature: float = 0.7,
        request_timeout: int = 1200,
        max_retries: int = 3,
        backoff_factor: float = 2.0,
        api_key: str = "",
        debug_ai: bool = False,
    ):
        self.base_url = base_url.rstrip("/")
        self.chat_url = (
            f"{self.base_url}{chat_endpoint}"
            if not chat_endpoint.startswith("http") else chat_endpoint
        )
        self.models_url = f"{self.base_url}/api/v1/models"
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.request_timeout = request_timeout
        self.max_retries = max_retries
        self.backoff_factor = backoff_factor
        self.api_key = api_key
        self.debug_ai = debug_ai

        self.session = requests.Session()
        retries = Retry(
            total=2,
            backoff_factor=0.5,
            status_forcelist=[502, 503, 504],
            raise_on_status=False,
        )
        self.session.mount("http://", HTTPAdapter(max_retries=retries))
        self.session.mount("https://", HTTPAdapter(max_retries=retries))

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    @staticmethod
    def _extract_output_text(data: Dict[str, Any]) -> str:
        """Join message items from an LM Studio native API response."""
        output = data.get("output") or []
        if isinstance(output, str):
            return output.strip()
        parts = [
            str(item.get("content", ""))
            for item in output
            if isinstance(item, dict) and item.get("type") == "message" and item.get("content")
        ]
        return "\n".join(parts).strip()

    @staticmethod
    def _extract_stats(data: Dict[str, Any]) -> Dict[str, Any]:
        stats = data.get("stats") or {}
        return stats if isinstance(stats, dict) else {}

    def health_check(self) -> Tuple[bool, str]:
        """Check LM Studio and verify that the configured model is available."""
        try:
            resp = self.session.get(self.models_url, headers=self._headers(), timeout=10)
            if resp.status_code != 200:
                return False, f"LM Studio HTTP {resp.status_code}: {resp.text[:300]}"

            data = resp.json()
            models = data.get("models", [])
            model_keys = [
                str(item.get("key", ""))
                for item in models
                if isinstance(item, dict) and item.get("key")
            ]

            if not model_keys:
                return False, "LM Studio is reachable, but /api/v1/models returned no model identifiers."
            if self.model not in model_keys:
                available = ", ".join(model_keys[:8])
                return False, (
                    f"LM Studio is online, but model '{self.model}' was not found. "
                    f"Available models: {available}"
                )
            return True, f"LM Studio online · model available ({self.model})"
        except Exception as exc:
            return False, f"Connection failed: {exc}"

    def _build_payload(self, messages: List[Dict[str, Any]], stream: bool) -> Dict[str, Any]:
        """Translate the generator's system/user messages into native LM Studio fields."""
        system_parts: List[str] = []
        input_parts: List[str] = []

        for message in messages:
            role = str(message.get("role", "user")).lower()
            content = message.get("content")
            if content is None:
                continue
            if not isinstance(content, str):
                content = json.dumps(content, ensure_ascii=False)

            if role == "system":
                system_parts.append(content)
            elif role == "user":
                input_parts.append(content)
            elif role == "assistant":
                input_parts.append(f"Previous assistant response:\n{content}")
            elif role == "tool":
                raise ValueError(
                    "LM Studio /api/v1/chat does not accept OpenAI tool-role messages. "
                    "Disable --enable-tools when using the native API."
                )
            else:
                input_parts.append(f"{role.capitalize()}:\n{content}")

        if not input_parts:
            raise ValueError("No user input was supplied to LM Studio.")

        payload: Dict[str, Any] = {
            "model": self.model,
            "input": "\n\n".join(input_parts),
            "temperature": self.temperature,
            "max_output_tokens": self.max_tokens,
            "stream": stream,
            # We do not need to retain each independent article-generation request
            # as a stateful LM Studio chat session.
            "store": False,
        }
        if system_parts:
            payload["system_prompt"] = "\n\n".join(system_parts)

        # The native API uses `reasoning`, not `reasoning_effort`. Omit it for
        # 'none' so LM Studio can use the model's configured default.
        if self.reasoning_effort and self.reasoning_effort.lower() != "none":
            payload["reasoning"] = self.reasoning_effort.lower()

        return payload

    def generate(
        self,
        messages: List[Dict[str, Any]],
        stream: bool = True,
        on_chunk: Optional[Callable[[str], None]] = None,
        on_metrics: Optional[Callable[[GenerationMetrics], None]] = None,
        on_debug: Optional[Callable[[str, str], None]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> GenerationResult:
        if tools:
            return GenerationResult(
                content="", word_count=0, metrics=GenerationMetrics(), success=False,
                error_message=(
                    "LM Studio's native /api/v1/chat endpoint does not support custom "
                    "OpenAI tool definitions. Disable --enable-tools."
                ),
            )

        try:
            payload = self._build_payload(messages, stream)
        except Exception as exc:
            return GenerationResult(
                content="", word_count=0, metrics=GenerationMetrics(),
                success=False, error_message=str(exc),
            )

        for attempt in range(1, self.max_retries + 1):
            if cancel_event and cancel_event.is_set():
                return GenerationResult(
                    content="", word_count=0, metrics=GenerationMetrics(),
                    success=False, error_message="Cancelled by user",
                )

            started_at = time.perf_counter()
            first_token_at: Optional[float] = None
            content_parts: List[str] = []
            final_data: Dict[str, Any] = {}
            stream_error: Optional[str] = None
            chunk_counter = 0

            try:
                if self.debug_ai:
                    safe_payload = dict(payload)
                    logger.debug(
                        "LM Studio request (attempt %d/%d): %s",
                        attempt, self.max_retries,
                        json.dumps(safe_payload, ensure_ascii=False)[:500],
                    )
                if on_debug:
                    on_debug("INFO", f"LM Studio request attempt {attempt}/{self.max_retries} · stream={stream}")

                with self.session.post(
                    self.chat_url,
                    headers=self._headers(),
                    json=payload,
                    timeout=self.request_timeout,
                    stream=stream,
                ) as resp:
                    if resp.status_code != 200:
                        err_msg = f"HTTP {resp.status_code}: {resp.text[:500]}"
                        logger.warning("LM Studio API error attempt %d/%d: %s", attempt, self.max_retries, err_msg)
                        if on_debug:
                            on_debug("ERROR", err_msg)
                        if attempt < self.max_retries:
                            time.sleep(self.backoff_factor ** attempt)
                            continue
                        return GenerationResult(
                            content="", word_count=0, metrics=GenerationMetrics(),
                            success=False, error_message=err_msg,
                        )

                    if stream:
                        event_name = ""
                        data_lines: List[str] = []

                        def process_sse_event() -> None:
                            nonlocal first_token_at, chunk_counter, final_data, stream_error
                            if not data_lines:
                                return
                            raw_data = "\n".join(data_lines)
                            try:
                                event_data = json.loads(raw_data)
                            except json.JSONDecodeError:
                                logger.debug("Ignoring malformed LM Studio SSE payload: %s", raw_data[:200])
                                return

                            event_type = str(event_data.get("type") or event_name)
                            if event_type == "message.delta":
                                delta = event_data.get("content", "")
                                if delta:
                                    if first_token_at is None:
                                        first_token_at = time.perf_counter()
                                        if on_debug:
                                            on_debug(
                                                "INFO",
                                                f"First output token received · TTFT {(first_token_at - started_at) * 1000:.0f} ms",
                                            )
                                    delta = str(delta)
                                    content_parts.append(delta)
                                    chunk_counter += 1
                                    if on_chunk:
                                        on_chunk(delta)
                                    if on_metrics and chunk_counter % 5 == 0:
                                        elapsed = max(0.001, time.perf_counter() - started_at)
                                        estimated_tokens = int(len("".join(content_parts).split()) * 1.3)
                                        on_metrics(GenerationMetrics(
                                            completion_tokens=estimated_tokens,
                                            duration_s=elapsed,
                                            ttft_s=(first_token_at - started_at) if first_token_at else 0.0,
                                            tokens_per_second=estimated_tokens / elapsed,
                                        ))
                            elif event_type == "chat.end":
                                result_payload = event_data.get("result")
                                if isinstance(result_payload, dict):
                                    final_data = result_payload
                            elif event_type == "error":
                                error = event_data.get("error") or {}
                                if isinstance(error, dict):
                                    stream_error = str(error.get("message") or error.get("type") or error)
                                else:
                                    stream_error = str(error)

                        for raw_line in resp.iter_lines(decode_unicode=True):
                            if cancel_event and cancel_event.is_set():
                                resp.close()
                                return GenerationResult(
                                    content="", word_count=0, metrics=GenerationMetrics(),
                                    success=False, error_message="Cancelled",
                                )

                            if raw_line is None:
                                continue
                            if isinstance(raw_line, bytes):
                                raw_line = raw_line.decode("utf-8", errors="replace")
                            line = raw_line.strip()
                            if not line:
                                process_sse_event()
                                event_name = ""
                                data_lines = []
                                continue
                            if line.startswith("event:"):
                                event_name = line[6:].strip()
                            elif line.startswith("data:"):
                                data_lines.append(line[5:].strip())

                        # Process a final event if the server closes without a blank line.
                        process_sse_event()
                        full_text = "".join(content_parts).strip()
                        final_text = self._extract_output_text(final_data) if final_data else ""
                        if final_text:
                            full_text = final_text
                    else:
                        final_data = resp.json()
                        full_text = self._extract_output_text(final_data)
                        first_token_at = time.perf_counter() if full_text else None

                ended_at = time.perf_counter()
                duration = max(0.0, ended_at - started_at)
                stats = self._extract_stats(final_data)
                completion_tokens = int(stats.get("total_output_tokens") or 0)
                prompt_tokens = int(stats.get("input_tokens") or 0)
                reasoning_tokens = int(stats.get("reasoning_output_tokens") or 0)
                ttft = float(stats.get("time_to_first_token_seconds") or 0.0)
                tokens_per_second = float(stats.get("tokens_per_second") or 0.0)

                if not completion_tokens and full_text:
                    completion_tokens = int(len(full_text.split()) * 1.3)
                if not tokens_per_second and duration > 0:
                    tokens_per_second = completion_tokens / duration
                if not ttft and first_token_at is not None:
                    ttft = max(0.0, first_token_at - started_at)

                metrics = GenerationMetrics(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=prompt_tokens + completion_tokens,
                    duration_s=duration,
                    ttft_s=ttft,
                    tokens_per_second=tokens_per_second,
                    reasoning_tokens=reasoning_tokens,
                )
                if on_metrics:
                    on_metrics(metrics)

                if stream_error:
                    return GenerationResult(
                        content=full_text,
                        word_count=len(full_text.split()),
                        metrics=metrics,
                        success=False,
                        error_message=f"LM Studio stream error: {stream_error}",
                    )

                if not full_text:
                    raise ValueError("LM Studio returned no message content.")

                if on_debug:
                    on_debug(
                        "INFO",
                        f"LM Studio completed · {completion_tokens:,} output tokens · {tokens_per_second:.1f} tok/s",
                    )

                return GenerationResult(
                    content=full_text,
                    word_count=len(full_text.split()),
                    metrics=metrics,
                    success=True,
                )

            except Exception as exc:
                logger.warning(
                    "LM Studio generation attempt %d/%d failed: %s",
                    attempt, self.max_retries, exc,
                )
                if on_debug:
                    on_debug("ERROR", str(exc))
                if attempt < self.max_retries:
                    time.sleep(self.backoff_factor ** attempt)
                else:
                    return GenerationResult(
                        content="", word_count=0, metrics=GenerationMetrics(),
                        success=False, error_message=str(exc),
                    )

        return GenerationResult(
            content="", word_count=0, metrics=GenerationMetrics(),
            success=False, error_message="Exceeded max retries",
        )


class ForumHTMLTextParser(HTMLParser):
    """Convert forum HTML fragments into readable text while dropping embeds."""

    BLOCK_TAGS = {
        "address", "article", "blockquote", "dd", "div", "dl", "dt", "h1", "h2",
        "h3", "h4", "h5", "h6", "li", "ol", "p", "pre", "section", "table",
        "tr", "ul",
    }
    SKIP_TAGS = {"iframe", "script", "style", "noscript", "svg"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self.skip_depth = 0
        self._skip_tags: List[str] = []

    def handle_starttag(self, tag: str, attrs):
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            self.skip_depth += 1
            self._skip_tags.append(tag)
            return
        if self.skip_depth:
            return
        if tag == "br":
            self.parts.append("\n")
        elif tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_startendtag(self, tag: str, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str):
        tag = tag.lower()
        if self.skip_depth:
            if tag in self._skip_tags:
                self.skip_depth -= 1
                # Remove the matching most-recent skipped element.
                for index in range(len(self._skip_tags) - 1, -1, -1):
                    if self._skip_tags[index] == tag:
                        self._skip_tags.pop(index)
                        break
            return
        if tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str):
        if not self.skip_depth:
            self.parts.append(data)

    def get_text(self) -> str:
        text = html.unescape("".join(self.parts)).replace("\xa0", " ")
        lines = [line.rstrip() for line in text.replace("\r", "\n").split("\n")]
        # Keep paragraph separation but discard excessive empty lines from nested tags.
        cleaned: List[str] = []
        for line in lines:
            if line.strip():
                cleaned.append(line.strip())
            elif cleaned and cleaned[-1] != "":
                cleaned.append("")
        return "\n".join(cleaned).strip()


def forum_cell_text(value: Any) -> str:
    """Normalise a CSV cell, including cells containing HTML line breaks."""
    if value is None:
        return ""
    raw = str(value).strip()
    if not raw or re.fullmatch(r"(?:\s|<br\s*/?>|&nbsp;)*", raw, flags=re.IGNORECASE):
        return ""
    parser = ForumHTMLTextParser()
    try:
        parser.feed(raw)
        parser.close()
        result = parser.get_text()
    except Exception:
        result = html.unescape(re.sub(r"<br\s*/?>", "\n", raw, flags=re.IGNORECASE))
        result = re.sub(r"<[^>]+>", "", result)
    return result.strip()


def parse_json_cell(value: Any) -> Any:
    """Decode JSON arrays/objects stored as CSV cell values without losing raw data."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw or raw in {"<br>", "<br/>", "<br />"}:
        return None
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw


def extract_post_details(row: Dict[str, Any], topic_title: str) -> Dict[str, str]:
    """Extract author/date/post heading from the text format used by the forum export."""
    raw_content = forum_cell_text(row.get("content"))
    if not raw_content:
        raw_content = forum_cell_text(row.get("content_html"))

    author = forum_cell_text(row.get("author"))
    posted_at = forum_cell_text(row.get("posted_at"))
    post_title = ""
    body = raw_content

    lines = raw_content.splitlines()
    nonempty = [index for index, line in enumerate(lines) if line.strip()]
    if nonempty:
        first_index = nonempty[0]
        # phpBB text exports commonly look like: title / by / username / » date / body.
        by_index = next(
            (index for index in nonempty[:6] if lines[index].strip().lower() == "by"),
            None,
        )
        if by_index is not None:
            before_by = [index for index in nonempty if index < by_index]
            if before_by:
                post_title = lines[before_by[-1]].strip()
            after_by = [index for index in nonempty if index > by_index]
            if after_by:
                if not author:
                    author = lines[after_by[0]].strip()
                date_candidate = after_by[1] if len(after_by) > 1 else None
                body_start = after_by[0] + 1
                if date_candidate is not None and (
                    lines[date_candidate].strip().startswith(("»", "Posted", "posted"))
                    or re.search(r"\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\b", lines[date_candidate], re.I)
                ):
                    if not posted_at:
                        posted_at = lines[date_candidate].strip().lstrip("» ").strip()
                    body_start = date_candidate + 1
                body = "\n".join(lines[body_start:]).strip()
        else:
            # Metadata columns can be populated even when content has no phpBB header.
            first_line = lines[first_index].strip()
            if first_line.casefold() == topic_title.strip().casefold() or first_line.casefold().startswith("re: "):
                post_title = first_line
                body = "\n".join(lines[first_index + 1:]).strip()

    if not post_title:
        post_title = forum_cell_text(row.get("post_title"))
    return {
        "post_title": post_title,
        "author": author,
        "posted_at": posted_at,
        "body": body.strip(),
    }


def build_topic_record(topic_id: str, topic_rows: List[Dict[str, Any]]) -> Tuple[str, str, Dict[str, Any]]:
    """Build one article input record from every post belonging to a topic."""
    if not topic_rows:
        raise ValueError(f"Topic {topic_id} contains no posts.")

    topic_title = next(
        (forum_cell_text(row.get("topic_title")) or forum_cell_text(row.get("title"))
         for row in topic_rows
         if forum_cell_text(row.get("topic_title")) or forum_cell_text(row.get("title"))),
        f"Forum discussion {topic_id}",
    )

    # phpBB post IDs are monotonic; sorting numeric IDs gives a stable chronological
    # discussion order even when the source CSV contains posts from several topics interleaved.
    def post_sort_key(item):
        post_id = forum_cell_text(item.get("post_id"))
        if post_id.isdigit():
            return (0, int(post_id))
        return (1, str(item.get("_csv_row_number", "")))

    ordered_rows = sorted(topic_rows, key=post_sort_key)
    deduplicated_rows: List[Dict[str, Any]] = []
    seen_post_ids = set()
    for row in ordered_rows:
        post_id = forum_cell_text(row.get("post_id"))
        if post_id and post_id in seen_post_ids:
            logger.warning("Skipping duplicate post_id=%s in topic_id=%s", post_id, topic_id)
            continue
        if post_id:
            seen_post_ids.add(post_id)
        deduplicated_rows.append(row)
    ordered_rows = deduplicated_rows

    posts: List[Dict[str, Any]] = []
    transcript_parts = [
        f"Forum topic: {topic_title}",
        f"Topic ID: {topic_id}",
        f"Forum: {forum_cell_text(ordered_rows[0].get('forum_name')) or 'Not supplied'}",
        f"Topic URL: {forum_cell_text(ordered_rows[0].get('topic_url')) or 'Not supplied'}",
        f"Posts included: {len(ordered_rows)}",
        "",
        "The following entries contain the complete discussion in chronological post order.",
    ]

    for row in ordered_rows:
        post_id = forum_cell_text(row.get("post_id"))
        details = extract_post_details(row, topic_title)
        post_body = details["body"] or forum_cell_text(row.get("content")) or forum_cell_text(row.get("content_html"))
        if not post_body:
            # Keep the post and its links/images in the transcript metadata rather than
            # silently dropping a contribution that may contain an attachment or link.
            post_body = "[No readable post text was present in the exported content fields.]"

        post_number = len(posts) + 1
        post_title = details["post_title"] or topic_title
        author = details["author"] or "Unknown author"
        posted_at = details["posted_at"] or "Date not supplied"
        post_url = forum_cell_text(row.get("post_url")) or "Not supplied"

        transcript_parts.extend([
            "",
            f"## Post {post_number} of {len(ordered_rows)}: {post_title}",
            f"Post ID: {post_id or 'Not supplied'}",
            f"Author: {author}",
            f"Posted: {posted_at}",
            f"Post URL: {post_url}",
            "",
            post_body,
        ])

        posts.append({
            "post_id": post_id or None,
            "post_key": forum_cell_text(row.get("post_key")) or None,
            "post_title": post_title,
            "author": details["author"] or None,
            "author_url": forum_cell_text(row.get("author_url")) or None,
            "posted_at": details["posted_at"] or None,
            "post_url": post_url if post_url != "Not supplied" else None,
            "source_page_url": forum_cell_text(row.get("source_page_url")) or None,
            "links": parse_json_cell(row.get("links")),
            "images": parse_json_cell(row.get("images")),
        })

    if not posts:
        raise ValueError(f"Topic {topic_id} has no usable post content.")

    metadata = {
        "source_format": "ecuedit_forum_csv_topic",
        "topic_id": topic_id,
        "topic_title": topic_title,
        "topic_url": forum_cell_text(ordered_rows[0].get("topic_url")) or None,
        "forum_name": forum_cell_text(ordered_rows[0].get("forum_name")) or None,
        "forum_url": forum_cell_text(ordered_rows[0].get("forum_url")) or None,
        "post_count": len(posts),
        "post_ids": [post["post_id"] for post in posts if post["post_id"]],
        "authors": list(dict.fromkeys(post["author"] for post in posts if post["author"])),
        "posts": posts,
    }
    return topic_title, "\n".join(transcript_parts).strip(), metadata


# ============================================================================
# DATABASE REPOSITORY
# ============================================================================

class DatabaseRepository:
    """Manages transactional access and persistence for blog_posts.db."""

    def __init__(self, db_path: str = "blog_posts.db"):
        self.db_path = str(Path(db_path).resolve())
        self._lock = threading.Lock()
        self.init_db()

    def get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def init_db(self):
        """Ensure schema and indexes exist."""
        with self._lock, self.get_connection() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS blog_posts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    blog_post TEXT,
                    source_key TEXT,
                    source_title TEXT,
                    metadata_json TEXT,
                    status TEXT DEFAULT 'pending',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    retries INTEGER DEFAULT 0,
                    word_count INTEGER DEFAULT 0,
                    error_message TEXT,
                    UNIQUE(title)
                );
            """)
            # Additive migration for existing databases; existing rows remain usable.
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(blog_posts)")}
            for column, definition in (
                ("source_key", "TEXT"),
                ("source_title", "TEXT"),
                ("metadata_json", "TEXT"),
            ):
                if column not in columns:
                    conn.execute(f"ALTER TABLE blog_posts ADD COLUMN {column} {definition}")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_blog_posts_status ON blog_posts(status);")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_blog_posts_source_key "
                "ON blog_posts(source_key) WHERE source_key IS NOT NULL"
            )

    def count_pending(self, max_retries: int = 3) -> int:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM blog_posts WHERE status IN ('pending', 'failed') AND retries < ?",
                (max_retries,)
            ).fetchone()
            return row["cnt"] if row else 0

    def get_pending_records(self, limit: Optional[int] = None, max_retries: int = 3) -> List[QuestionRecord]:
        query = (
            "SELECT id, COALESCE(source_title, title) AS title, body, status, retries, "
            "word_count, error_message, blog_post, updated_at, metadata_json "
            "FROM blog_posts WHERE status IN ('pending', 'failed') AND retries < ? ORDER BY id"
        )
        params: List[Any] = [max_retries]
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)

        with self.get_connection() as conn:
            rows = conn.execute(query, params).fetchall()
            return [
                QuestionRecord(
                    id=row["id"],
                    title=row["title"],
                    body=row["body"],
                    status=row["status"],
                    retries=row["retries"] or 0,
                    word_count=row["word_count"] or 0,
                    error_message=row["error_message"],
                    blog_post=row["blog_post"],
                    updated_at=row["updated_at"],
                    metadata=json.loads(row["metadata_json"] or "{}"),
                )
                for row in rows
            ]

    def get_record_by_id(self, record_id: int) -> Optional[QuestionRecord]:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT *, COALESCE(source_title, title) AS display_title "
                "FROM blog_posts WHERE id = ?", (record_id,)
            ).fetchone()
            if not row:
                return None
            return QuestionRecord(
                id=row["id"],
                title=row["display_title"],
                body=row["body"],
                status=row["status"],
                retries=row["retries"] or 0,
                word_count=row["word_count"] or 0,
                error_message=row["error_message"],
                blog_post=row["blog_post"],
                updated_at=row["updated_at"],
                metadata=json.loads(row["metadata_json"] or "{}"),
            )

    def get_record_by_topic_id(self, topic_id: str) -> Optional[QuestionRecord]:
        """Retrieve a topic-level generation job by its source forum topic_id."""
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT *, COALESCE(source_title, title) AS display_title "
                "FROM blog_posts WHERE source_key = ? LIMIT 1",
                (str(topic_id),),
            ).fetchone()
            if not row:
                return None
            return QuestionRecord(
                id=row["id"],
                title=row["display_title"],
                body=row["body"],
                status=row["status"],
                retries=row["retries"] or 0,
                word_count=row["word_count"] or 0,
                error_message=row["error_message"],
                blog_post=row["blog_post"],
                updated_at=row["updated_at"],
                metadata=json.loads(row["metadata_json"] or "{}"),
            )

    def save_completed(self, record_id: int, blog_post: str, word_count: int):
        with self._lock, self.get_connection() as conn:
            conn.execute(
                """
                UPDATE blog_posts
                SET status = 'completed',
                    blog_post = ?,
                    word_count = ?,
                    error_message = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (blog_post, word_count, datetime.now().isoformat(), record_id),
            )

    def save_failed(self, record_id: int, error_message: str, retries: int):
        with self._lock, self.get_connection() as conn:
            conn.execute(
                """
                UPDATE blog_posts
                SET status = 'failed',
                    error_message = ?,
                    retries = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (error_message, retries, datetime.now().isoformat(), record_id),
            )

    def _import_topic_rows(self, rows: List[Dict[str, Any]], source_name: str) -> int:
        """Group source rows by topic_id and insert exactly one job per topic."""
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for row_number, source_row in enumerate(rows, start=1):
            # Normalise header names so CSV exports with different casing still work.
            row = {
                str(key).strip().lower(): value
                for key, value in source_row.items()
                if key is not None
            }
            topic_id = forum_cell_text(row.get("topic_id"))
            if not topic_id:
                topic_url = forum_cell_text(row.get("topic_url"))
                match = re.search(r"-t(\d+)(?:[/?#]|$)", topic_url)
                if match:
                    topic_id = match.group(1)
            if not topic_id:
                logger.warning("Skipping source row %d in %s: topic_id is missing", row_number, source_name)
                continue
            row["_csv_row_number"] = row_number
            grouped.setdefault(topic_id, []).append(row)

        imported = 0
        superseded = 0
        with self._lock, self.get_connection() as conn:
            cursor = conn.cursor()
            existing_topic_keys = {
                str(row["source_key"])
                for row in cursor.execute(
                    "SELECT source_key FROM blog_posts WHERE source_key IS NOT NULL"
                )
            }

            # Detect records created by the older one-row-per-post importer. They are
            # retained for audit/history but marked superseded once a complete topic is imported.
            existing_metadata_rows = cursor.execute(
                "SELECT id, source_key, metadata_json FROM blog_posts "
                "WHERE metadata_json IS NOT NULL"
            ).fetchall()
            legacy_rows_by_topic: Dict[str, List[int]] = {}
            for existing in existing_metadata_rows:
                try:
                    existing_metadata = json.loads(existing["metadata_json"] or "{}")
                except (json.JSONDecodeError, TypeError):
                    continue
                existing_topic_id = existing_metadata.get("topic_id")
                if existing_topic_id:
                    legacy_rows_by_topic.setdefault(str(existing_topic_id), []).append(existing["id"])

            for topic_id, topic_rows in grouped.items():
                if topic_id in existing_topic_keys:
                    logger.info("Skipping already imported topic_id=%s", topic_id)
                    continue

                topic_title, body, metadata = build_topic_record(topic_id, topic_rows)
                internal_title = f"{topic_title} [topic_id:{topic_id}]"

                # If this topic was previously imported one post at a time, preserve
                # those old rows but prevent them being generated as separate articles.
                legacy_ids = legacy_rows_by_topic.get(topic_id, [])
                if legacy_ids:
                    placeholders = ",".join("?" for _ in legacy_ids)
                    cursor.execute(
                        f"UPDATE blog_posts SET status = 'superseded', "
                        f"error_message = ?, updated_at = ? WHERE id IN ({placeholders})",
                        (
                            f"Superseded by topic-level import for topic_id={topic_id}",
                            datetime.now().isoformat(),
                            *legacy_ids,
                        ),
                    )
                    superseded += cursor.rowcount

                # UNIQUE(title) is retained for compatibility with existing databases.
                # The internal title includes topic_id so repeated topic titles are safe.
                cursor.execute(
                    """
                    INSERT INTO blog_posts
                        (title, body, status, source_key, source_title, metadata_json)
                    VALUES (?, ?, 'pending', ?, ?, ?)
                    """,
                    (
                        internal_title,
                        body,
                        topic_id,
                        topic_title,
                        json.dumps(metadata, ensure_ascii=False),
                    ),
                )
                existing_topic_keys.add(topic_id)
                imported += 1

        logger.info(
            "Imported %d discussion topics from %s (%d legacy per-post rows superseded)",
            imported,
            source_name,
            superseded,
        )
        return imported

    def import_csv(self, csv_file: str) -> int:
        """Import a forum CSV, grouping every post into one topic-level job."""
        path = Path(csv_file)
        if not path.is_file():
            raise FileNotFoundError(f"CSV source file not found: {path}")

        with path.open("r", newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames:
                raise ValueError(f"CSV source file is empty or has no header: {path}")
            columns = {str(name).strip().lower() for name in reader.fieldnames if name}
            required = {"topic_id", "topic_title"}
            missing = required - columns
            if missing:
                raise ValueError(
                    "CSV is missing required column(s): " + ", ".join(sorted(missing))
                )
            if "content" not in columns and "content_html" not in columns:
                raise ValueError("CSV must contain either a 'content' or 'content_html' column.")
            rows = list(reader)

        if not rows:
            logger.warning("CSV contains a header but no data rows: %s", path)
            return 0
        return self._import_topic_rows(rows, str(path))

    def import_jsonl(self, jsonl_file: str) -> int:
        """Backward-compatible JSONL import, also grouped into one job per topic."""
        path = Path(jsonl_file)
        if not path.is_file():
            raise FileNotFoundError(f"JSONL source file not found: {path}")

        rows: List[Dict[str, Any]] = []
        with path.open("r", encoding="utf-8-sig") as handle:
            for line_number, raw_line in enumerate(handle, start=1):
                if not raw_line.strip():
                    continue
                try:
                    item = json.loads(raw_line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Invalid JSON on line {line_number}: {exc}") from exc
                if not isinstance(item, dict):
                    raise ValueError(f"JSONL line {line_number} must contain a JSON object.")
                rows.append(item)

        if not rows:
            logger.warning("JSONL source contains no records: %s", path)
            return 0
        return self._import_topic_rows(rows, str(path))

    def get_stats(self) -> Dict[str, int]:
        with self.get_connection() as conn:
            rows = conn.execute("SELECT status, count(*) as cnt FROM blog_posts GROUP BY status;").fetchall()
            stats = {row["status"]: row["cnt"] for row in rows}
            stats["total"] = sum(stats.values())
            return stats


# ============================================================================
# CONTENT VALIDATOR
# ============================================================================

class ContentValidator:
    """Validates generated blog post structure and length constraints."""

    @staticmethod
    def validate(content: str, min_words: int = 350, finish_reason: Optional[str] = None) -> ValidationResult:
        if not content or not content.strip():
            return ValidationResult(is_valid=False, word_count=0, error="Empty response generated.")

        text = content.strip()
        words = len(text.split())

        if words < min_words:
            return ValidationResult(
                is_valid=False,
                word_count=words,
                error=f"Word count ({words}) is below required minimum ({min_words}).",
            )

        if finish_reason == "length" and not text.endswith((".", "!", "?", "\"", "'", "\n", ")", "```")):
            return ValidationResult(
                is_valid=False,
                word_count=words,
                error="Response was truncated by token limit (finish_reason='length').",
            )

        # Check for abrupt cut-off
        last_char = text[-1]
        if last_char in (",", ":", "-", ";") or (text.count("```") % 2 != 0):
            return ValidationResult(
                is_valid=False,
                word_count=words,
                error="Content appears cut off mid-sentence or has unclosed code fence.",
            )

        return ValidationResult(is_valid=True, word_count=words, error=None)


# ============================================================================
# CONTENT GENERATOR & ORCHESTRATOR
# ============================================================================

class BlogContentGenerator:
    """Coordinates prompt construction, generation, expansion, and DB storage."""

    def __init__(
        self,
        llm_client: LLMClient,
        repository: DatabaseRepository,
        config: Dict[str, Any],
        tool_registry: Optional[ToolRegistry] = None,
    ):
        self.client = llm_client
        self.repo = repository
        self.config = config
        self.tools = tool_registry
        self.min_words = int(config.get("min_words", 350))
        self.max_retries = int(config.get("max_retries", 3))

    def generate_for_record(
        self,
        record: QuestionRecord,
        on_chunk: Optional[Callable[[str], None]] = None,
        on_metrics: Optional[Callable[[GenerationMetrics], None]] = None,
        on_debug: Optional[Callable[[str, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> GenerationResult:
        """Generate one article from a complete forum topic with multi-attempt expansion."""
        topic_id = record.metadata.get("topic_id", "Not supplied")
        post_count = record.metadata.get("post_count", "unknown")
        logger.info(
            "Preparing topic_id=%s title=%r posts=%s transcript_chars=%d",
            topic_id,
            record.title,
            post_count,
            len(record.body),
        )
        if on_debug:
            on_debug(
                "INFO",
                f"Preparing topic_id={topic_id} · posts={post_count} · transcript={len(record.body):,} chars",
            )

        initial_user_prompt = USER_PROMPT_TEMPLATE.format(
            title=record.title,
            topic_id=record.metadata.get("topic_id", "Not supplied"),
            body=record.body,
            metadata=json.dumps(record.metadata, ensure_ascii=False, indent=2)
            if record.metadata else "No additional source metadata supplied.",
        )

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": initial_user_prompt},
        ]

        best_content: Optional[str] = None
        best_word_count: int = 0
        last_result: Optional[GenerationResult] = None

        tool_defs = self.tools.get_definitions() if (self.tools and self.config.get("enable_tools")) else None

        for attempt in range(1, self.max_retries + 1):
            if cancel_event and cancel_event.is_set():
                break

            result = self.client.generate(
                messages=messages,
                stream=self.config.get("stream", True),
                on_chunk=on_chunk,
                on_metrics=on_metrics,
                on_debug=on_debug,
                tools=tool_defs,
                cancel_event=cancel_event,
            )
            last_result = result

            if not result.success:
                logger.warning("Generation attempt %d failed: %s", attempt, result.error_message)
                continue

            # Handle Tool Calls if any
            if result.tool_calls and self.tools:
                for tc in result.tool_calls:
                    fn_name = tc.get("function", {}).get("name", "")
                    fn_args_raw = tc.get("function", {}).get("arguments", "{}")
                    try:
                        fn_args = json.loads(fn_args_raw)
                    except Exception:
                        fn_args = {}
                    tool_output = self.tools.execute(fn_name, fn_args)
                    messages.append({
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [tc],
                    })
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.get("id", "call_1"),
                        "name": fn_name,
                        "content": tool_output,
                    })

                # Follow up with synthesis after tool response
                result = self.client.generate(
                    messages=messages,
                    stream=self.config.get("stream", True),
                    on_chunk=on_chunk,
                    on_metrics=on_metrics,
                    on_debug=on_debug,
                    tools=None,
                    cancel_event=cancel_event,
                )
                last_result = result

            content = result.content
            val = ContentValidator.validate(content, min_words=self.min_words, finish_reason=result.finish_reason)

            if val.word_count > best_word_count:
                best_content = content
                best_word_count = val.word_count

            if val.is_valid:
                return result

            # If too short and retries remain, expand previous draft
            if attempt < self.max_retries:
                expansion_prompt = EXPANSION_PROMPT_TEMPLATE.format(
                    min_words=self.min_words,
                    original_prompt=initial_user_prompt,
                    previous_draft=best_content,
                )
                messages = [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": expansion_prompt},
                ]

        # Best effort fallback
        if best_content:
            return GenerationResult(
                content=best_content,
                word_count=best_word_count,
                metrics=last_result.metrics if last_result else GenerationMetrics(),
                success=True,
                error_message=f"Best effort: {best_word_count} words (target {self.min_words})"
            )

        return last_result or GenerationResult(
            content="", word_count=0, metrics=GenerationMetrics(), success=False, error_message="Generation failed."
        )


# ============================================================================
# CLI & PROGRESS REPORTING
# ============================================================================

# ============================================================================
# RICH TUI & TERMINAL PROGRESS REPORTING
# ============================================================================

SPARK_CHARS = " ▁▂▃▄▅▆▇█"


def _sparkline(values: List[float], width: int = 12) -> str:
    if not values:
        return " " * width
    values = values[-width:]
    lo = min(values)
    hi = max(values)
    span = (hi - lo) or 1.0
    chars = []
    for val in values:
        idx = int((val - lo) / span * (len(SPARK_CHARS) - 1))
        chars.append(SPARK_CHARS[idx])
    return "".join(chars).rjust(width)


class RichTUI:
    """
    Flicker-free fullscreen terminal user interface built with Rich Live & Layout.
    Displays overall progress, active generation status, live token metrics,
    real-time streaming preview, and diagnostic events.
    """

    def __init__(self, total: int, model: str = "Qwen", stream_lines: int = 160, refresh_per_second: int = 10, energy_monitor: Optional[EnergyMonitor] = None):
        self.total = total
        self.model = model
        self.completed = 0
        self.failed = 0
        self.cancelled = 0
        self.running: Dict[int, Dict[str, Any]] = {}
        self.recent: List[Dict[str, Any]] = []
        self.debug_events: deque = deque(maxlen=60)
        self.lock = threading.RLock()
        self.console = Console()
        self.overall_start = time.time()
        self.stream_lines = stream_lines
        self.energy_monitor = energy_monitor
        self.current_record_id: Optional[int] = None

        self.layout = self._build_layout()
        self.live = Live(
            self.layout,
            console=self.console,
            refresh_per_second=refresh_per_second,
            screen=True,
            transient=False,
            auto_refresh=True,
            vertical_overflow="crop",
        )
        self.refresh()

    def _build_layout(self) -> Layout:
        layout = Layout()
        layout.split(
            Layout(name="header", size=3),
            Layout(name="progress", size=7),
            Layout(name="main"),
        )
        layout["main"].split_column(
            Layout(name="workspace", ratio=4),
            Layout(name="energy", size=8),
            Layout(name="debug", size=8),
        )
        layout["workspace"].split_row(
            Layout(name="jobs", ratio=1),
            Layout(name="content", ratio=2),
        )
        return layout

    def start(self):
        self.live.start()

    def stop(self):
        self.live.stop()

    def start_record(self, record_id: int, title: str):
        with self.lock:
            self.running[record_id] = {
                "title": title,
                "start_time": time.time(),
                "word_count": 0,
                "token_count": None,
                "tokens_per_second": None,
                "ttft_ms": None,
                "content": "",
                "status": "starting",
                "history": [],
                "energy": None,
            }
            if self.current_record_id is None or self.current_record_id not in self.running:
                self.current_record_id = record_id
        self.refresh()

    def update_stream(self, record_id: int, chunk: str):
        with self.lock:
            rec = self.running.get(record_id)
            if not rec:
                return
            rec["content"] += chunk
            rec["word_count"] = len(rec["content"].split())
            rec["status"] = "streaming"
            if self.current_record_id not in self.running:
                self.current_record_id = record_id
        self.refresh()

    def update_metrics(self, record_id: int, metrics: GenerationMetrics):
        with self.lock:
            rec = self.running.get(record_id)
            if not rec:
                return
            rec["token_count"] = metrics.completion_tokens
            rec["tokens_per_second"] = metrics.tokens_per_second
            if metrics.tokens_per_second > 0:
                rec["history"].append(metrics.tokens_per_second)
            rec["ttft_ms"] = metrics.ttft_s * 1000
        self.refresh()

    def set_record_energy(self, record_id: int, metrics: EnergyMetrics):
        with self.lock:
            rec = self.running.get(record_id)
            if rec is not None:
                rec["energy"] = metrics
        self.refresh()

    def finish_record(self, record_id: int, success: bool, cancelled: bool = False, error_msg: Optional[str] = None):
        with self.lock:
            rec = self.running.pop(record_id, None)
            if rec:
                snapshot = dict(rec)
                snapshot["status"] = "cancelled" if cancelled else ("completed" if success else f"failed: {error_msg or ''}")
                self.recent.append(snapshot)
                self.recent = self.recent[-5:]
            if cancelled:
                self.cancelled += 1
            elif success:
                self.completed += 1
            else:
                self.failed += 1
            if self.current_record_id == record_id:
                self.current_record_id = next(iter(self.running.keys()), None)
        self.refresh()

    def add_debug(self, level: str, message: str):
        timestamp = datetime.now().strftime("%H:%M:%S")
        with self.lock:
            self.debug_events.append((timestamp, level.upper(), str(message)))
        self.refresh()

    def refresh(self):
        with self.lock:
            self._render_header()
            self._render_progress()
            self._render_jobs()
            self._render_content()
            self._render_energy()
            self._render_debug()

    def _render_header(self):
        header_text = Text(
            f"FORUM TOPICS • LM Studio Blog Content Generator ({self.model}) • Live Streaming",
            style="bold cyan",
            justify="center",
        )
        self.layout["header"].update(Panel(header_text, style="white", box=box.ROUNDED))

    def _render_progress(self):
        done = self.completed + self.failed + self.cancelled
        pct = (done / self.total * 100) if self.total else 0
        elapsed = time.time() - self.overall_start
        speed = (done / max(elapsed, 1)) * 60
        eta = ((self.total - done) / max(speed / 60, 0.001)) if done > 0 else 0

        prog_table = Table(show_header=False, box=None, padding=(0, 1), expand=True)
        prog_table.add_column(justify="left", width=14)
        prog_table.add_column(justify="right")
        prog_table.add_column(justify="left", width=14)
        prog_table.add_column(justify="right")

        prog_table.add_row("Total", str(self.total), "Active", str(len(self.running)))
        prog_table.add_row("Completed", f"[green]{self.completed}[/green]", "Failed", f"[red]{self.failed}[/red]")
        prog_table.add_row("Elapsed", f"{elapsed:.0f}s", "Speed", f"{speed:.2f} topics/min")
        prog_table.add_row("Progress", f"{pct:.1f}%", "ETA", f"{eta / 60:.1f} min" if eta > 60 else f"{eta:.0f}s")

        bar = Progress(
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
            TimeElapsedColumn(),
            TimeRemainingColumn(),
            expand=True,
        )
        bar.add_task("Queue", total=self.total, completed=done)
        group = Group(prog_table, bar)
        self.layout["progress"].update(Panel(group, title="Progress", border_style="green", box=box.ROUNDED))

    def _render_jobs(self):
        table = Table(box=box.SIMPLE, expand=True, show_lines=False)
        table.add_column("Job", ratio=3, overflow="ellipsis")
        table.add_column("Status", ratio=2)
        table.add_column("Words", ratio=1, justify="right")
        table.add_column("TTFT", ratio=1, justify="right")
        table.add_column("Tok/s", ratio=2)
        table.add_column("Wh", ratio=1, justify="right")
        table.add_column("Est. £", ratio=1, justify="right")

        rows = list(self.running.items())
        rows.extend((None, rec) for rec in reversed(self.recent[-5:]))

        if not rows:
            table.add_row("[dim]No active generation[/dim]", "", "", "", "", "", "")
        else:
            for rid, rec in rows:
                status = rec["status"]
                style = {
                    "streaming": "cyan",
                    "starting": "yellow",
                    "completed": "green",
                    "failed": "red",
                    "cancelled": "yellow",
                }.get(status, "red" if status.startswith("failed") or status.startswith("error") else "white")

                marker = "➤ " if (rid is not None and rid == self.current_record_id) else "  "
                spark = _sparkline(rec.get("history", []), width=10)
                tok_s = rec.get("tokens_per_second")
                speed_str = f"{tok_s:.1f} tok/s {spark}" if tok_s else ("measuring…" if status == "streaming" else "—")
                ttft_str = f"{rec['ttft_ms']:.0f} ms" if rec.get("ttft_ms") is not None else "—"

                energy = rec.get("energy")
                energy_str = f"{energy.total_wh:.4f}" if energy and energy.total_wh is not None else "—"
                cost_str = (
                    f"£{energy.estimated_system_cost_gbp:.6f}"
                    if energy and energy.estimated_system_cost_gbp is not None else "—"
                )
                table.add_row(
                    f"{marker}{rec['title'][:40]}",
                    f"[{style}]{status}[/{style}]",
                    str(rec.get("word_count", 0)),
                    ttft_str,
                    speed_str,
                    energy_str,
                    cost_str,
                )

        self.layout["jobs"].update(Panel(table, title="Active Jobs", border_style="cyan", box=box.ROUNDED))

    def _render_content(self):
        rid = self.current_record_id
        rec = self.running.get(rid) if rid is not None else None
        if not rec:
            content = "Waiting for the next job..."
            title = "Live Output"
        else:
            content = rec.get("content") or "Waiting for first tokens..."
            title = f"Live Output — {rec['title'][:50]}"

        lines = content.splitlines() or [content]
        if len(lines) > self.stream_lines:
            content = f"... [truncated to last {self.stream_lines} lines]\n\n" + "\n".join(lines[-self.stream_lines:])

        self.layout["content"].update(
            Panel(Text(content, style="white"), title=title, border_style="yellow", box=box.ROUNDED, padding=(1, 2))
        )

    def _render_energy(self):
        monitor = self.energy_monitor
        table = Table(box=box.SIMPLE, expand=True, show_header=True, padding=(0, 1))
        table.add_column("CPU Wh", justify="right")
        table.add_column("GPU Wh", justify="right")
        table.add_column("Run Wh", justify="right")
        table.add_column("Median est. Wh/job", justify="right")
        table.add_column("Median £/job", justify="right")
        table.add_column("Total run cost", justify="right")
        table.add_column("CPU W", justify="right")
        table.add_column("GPU W", justify="right")
        table.add_column("Peak W", justify="right")

        if monitor is None:
            table.add_row(*(["n/a"] * 9))
        else:
            result = monitor.last_result
            table.add_row(
                monitor._fmt_wh(result.cpu_wh),
                monitor._fmt_wh(result.gpu_wh),
                monitor._fmt_wh(monitor.run_total_wh),
                monitor._fmt_wh(monitor.median_estimated_system_wh_per_job),
                monitor._fmt_gbp(monitor.median_estimated_cost_gbp_per_job),
                monitor._fmt_gbp(monitor.run_estimated_system_cost_gbp),
                f"{monitor.last_cpu_w:.1f}" if monitor.last_cpu_w is not None else "—",
                f"{monitor.last_gpu_w:.1f}" if monitor.last_gpu_w is not None else "—",
                f"{monitor.peak_total_w:.1f}",
            )
        title = (
            f"Energy & Electricity Cost · {UK_ELECTRICITY_PRICE_P_PER_KWH:.2f}p/kWh"
            f" · estimate ×{SYSTEM_ENERGY_ESTIMATE_FACTOR:.2f}"
        )
        self.layout["energy"].update(
            Panel(table, title=title, border_style="green", box=box.ROUNDED)
        )

    def _render_debug(self):
        table = Table(box=None, show_header=False, expand=True, padding=(0, 1))
        table.add_column(width=9, no_wrap=True)
        table.add_column(width=8, no_wrap=True)
        table.add_column(ratio=1, overflow="ellipsis")
        colours = {
            "DEBUG": "bright_black",
            "INFO": "cyan",
            "WARNING": "yellow",
            "ERROR": "red",
            "CRITICAL": "bold red",
        }
        events = list(self.debug_events)[-6:]
        if not events:
            table.add_row("--:--:--", "[dim]INFO[/dim]", "Ready. Monitoring generation events...")
        else:
            for timestamp, level, message in events:
                colour = colours.get(level, "white")
                table.add_row(timestamp, f"[{colour}]{level}[/{colour}]", message[:240])

        self.layout["debug"].update(Panel(table, title="Diagnostics & Events", border_style="magenta", box=box.ROUNDED))


class TUILogHandler(logging.Handler):
    """Route application logs into the Rich TUI diagnostics panel."""

    def __init__(self, tui: RichTUI, level=logging.INFO):
        super().__init__(level)
        self.tui = tui

    def emit(self, record):
        try:
            self.tui.add_debug(record.levelname, self.format(record))
        except Exception:
            self.handleError(record)


class ConsoleReporter:
    """Renders the LM Studio-like terminal UI and handles real-time streaming."""

    @staticmethod
    def print_banner(model: str, api_url: str, status_str: str, pending_count: int, db_name: str):
        print("=" * 60)
        print("       FORUM TOPIC - LM STUDIO BLOG CONTENT GENERATOR")
        print("=" * 60)
        print(f"Model: {model}")
        print(f"API: {api_url}")
        print(f"Status: {status_str}")
        print(f"Database: {db_name}")
        print(f"Pending discussion topics: {pending_count:,}")
        print("=" * 60)
        print()

    @staticmethod
    def print_topic_header(
        idx: int, total: int, title: str, model: str, topic_id: Optional[str] = None
    ):
        print(f"[{idx:03d}/{total:03d}] Generating content...")
        print(f"Topic: {title}")
        print(f"topic_id: {topic_id or 'not supplied'}")
        print(f"Model: {model}")
        print()
        print("Generating:")
        print("-" * 50)

    @staticmethod
    def stream_chunk(chunk: str):
        sys.stdout.write(chunk)
        sys.stdout.flush()

    @staticmethod
    def print_generation_end():
        print()
        print("-" * 50)

    @staticmethod
    def print_result_status(success: bool, words: int, duration_s: float, tok_s: float, error: Optional[str] = None):
        if success:
            print(f"Status: SAVED SUCCESSFULLY ({words} words · {tok_s:.1f} tok/s · {duration_s:.1f}s)")
        else:
            print(f"Status: FAILED - {error}")
        print()

    @staticmethod
    def print_progress(current: int, total: int, successful: int, failed: int):
        print(f"Progress: {current}/{total} | Successful: {successful} | Failed: {failed}")
        print("=" * 60)
        print()


# ============================================================================
# MAIN APPLICATION CONTROLLER
# ============================================================================

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Forum Topic Blog Generator (LM Studio native REST API)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--api-url", default=DEFAULT_CONFIG["api_base_url"], help="Inference server base URL")
    parser.add_argument("--model", default=DEFAULT_CONFIG["model"], help="LM Studio model key")
    parser.add_argument("--api-token", default=DEFAULT_CONFIG["api_token"], help="Optional LM Studio API token (or set LM_API_TOKEN)")
    parser.add_argument("--db", default=DEFAULT_CONFIG["db_file"], help="SQLite database path")
    parser.add_argument(
        "--csv", default=DEFAULT_CONFIG["csv_file"],
        help="Forum posts CSV file; all rows sharing topic_id become one generation job",
    )
    parser.add_argument(
        "--import-csv", action="store_true",
        help="Import and group the CSV into one database record per topic_id",
    )
    parser.add_argument(
        "--jsonl", default=DEFAULT_CONFIG["jsonl_file"],
        help="Optional legacy JSONL source file (also grouped by topic_id)",
    )
    parser.add_argument(
        "--import-jsonl", action="store_true",
        help="Import the JSONL source into SQLite, grouped by topic_id",
    )
    parser.add_argument("--limit", type=int, default=None, help="Maximum number of records to process in this run")
    parser.add_argument("--min-words", type=int, default=DEFAULT_CONFIG["min_words"], help="Minimum acceptable word count")
    parser.add_argument("--max-tokens", type=int, default=DEFAULT_CONFIG["max_tokens"], help="Max generation tokens")
    parser.add_argument("--temperature", type=float, default=DEFAULT_CONFIG["temperature"], help="Sampling temperature")
    parser.add_argument("--reasoning-effort", default=DEFAULT_CONFIG["reasoning_effort"], choices=["none", "low", "medium", "high"], help="Reasoning effort level")
    parser.add_argument("--no-stream", action="store_true", help="Disable real-time streaming output")
    parser.add_argument("--tui", action="store_true", help="Force interactive Rich TUI even if not detected as TTY")
    parser.add_argument("--no-tui", action="store_true", help="Disable Rich TUI and use clean scrolling console output")
    parser.add_argument("--enable-tools", action="store_true", help="Unsupported by LM Studio native /api/v1/chat; retained to report a clear error")
    parser.add_argument("--stats", action="store_true", help="Show database counts and exit")
    parser.add_argument("--test-connection", action="store_true", help="Verify API connectivity and exit")
    selector = parser.add_mutually_exclusive_group()
    selector.add_argument("--single", type=int, default=None, help="Process a single record by its database ID")
    selector.add_argument("--topic-id", default=None, help="Process the discussion matching this source topic_id")
    parser.add_argument("--dry-run", action="store_true", help="Generate content without committing to the database")
    parser.add_argument("--verbose", action="store_true", help="Enable verbose debug logging")
    parser.add_argument("--log-file", default=None, help="Optional log file path")
    return parser.parse_args()


def main():
    args = parse_args()
    if args.enable_tools:
        print("Error: LM Studio native /api/v1/chat does not support custom OpenAI tool definitions. Run without --enable-tools.", file=sys.stderr)
        raise SystemExit(2)
    setup_logging(verbose=args.verbose, log_file=args.log_file)

    config = dict(DEFAULT_CONFIG)
    config.update({
        "api_base_url": args.api_url,
        "api_token": args.api_token,
        "model": args.model,
        "db_file": args.db,
        "min_words": args.min_words,
        "max_tokens": args.max_tokens,
        "temperature": args.temperature,
        "reasoning_effort": args.reasoning_effort,
        "stream": not args.no_stream,
        "enable_tools": args.enable_tools,
        "debug_ai": args.verbose,
    })

    # Initialize repository
    repo = DatabaseRepository(db_path=config["db_file"])

    # If --stats requested
    if args.stats:
        stats = repo.get_stats()
        print("\nDatabase Statistics for", config["db_file"])
        print("-" * 40)
        for k, v in stats.items():
            print(f"  {k:<15}: {v:,}")
        print()
        return

    # Import source discussions. Each topic_id becomes exactly one generation job.
    if args.import_csv:
        print(f"Importing forum discussions from {args.csv}...")
        imported = repo.import_csv(args.csv)
        print(f"Successfully imported {imported:,} new discussion topics.")

    if args.import_jsonl:
        print(f"Importing legacy forum discussions from {args.jsonl}...")
        imported = repo.import_jsonl(args.jsonl)
        print(f"Successfully imported {imported:,} new discussion topics.")

    # Initialize LLM Client
    client = LMStudioClient(
        base_url=config["api_base_url"],
        chat_endpoint=DEFAULT_CONFIG["chat_endpoint"],
        model=config["model"],
        reasoning_effort=config["reasoning_effort"],
        max_tokens=config["max_tokens"],
        temperature=config["temperature"],
        api_key=config["api_token"],
        debug_ai=config["debug_ai"],
    )

    # API Connection check
    is_online, conn_status = client.health_check()

    if args.test_connection:
        print(f"Checking API connectivity at {config['api_base_url']}...")
        if is_online:
            print(f"SUCCESS: Connected to API. Status: {conn_status}")
            sys.exit(0)
        else:
            print(f"FAILURE: Could not connect to API: {conn_status}")
            sys.exit(1)

    if not is_online:
        logger.error("Inference server offline or unreachable at %s (%s)", config["api_base_url"], conn_status)
        print(f"\n[!] Error: Unable to connect to inference server at {config['api_base_url']}")
        print(f"Details: {conn_status}")
        print("Ensure LM Studio is running and its local server is enabled on port 1234.")
        sys.exit(1)

    # Cooperative Cancellation Setup
    cancel_event = threading.Event()

    def handle_sigint(signum, frame):
        if cancel_event.is_set():
            print("\nForced exit.")
            sys.exit(1)
        if not use_tui:
            print("\n[!] Graceful shutdown requested... Finishing current operation. Press Ctrl+C again to force exit.")
        cancel_event.set()

    signal.signal(signal.SIGINT, handle_sigint)
    signal.signal(signal.SIGTERM, handle_sigint)

    # Retrieve pending records or single record
    if args.single is not None:
        rec = repo.get_record_by_id(args.single)
        if not rec:
            print(f"Record ID {args.single} not found in {config['db_file']}.")
            sys.exit(1)
        records = [rec]
        pending_count = 1
    elif args.topic_id is not None:
        rec = repo.get_record_by_topic_id(str(args.topic_id))
        if not rec:
            print(f"topic_id={args.topic_id} not found in {config['db_file']}.")
            sys.exit(1)
        records = [rec]
        pending_count = 1
    else:
        pending_count = repo.count_pending(max_retries=config["max_retries"])
        records = repo.get_pending_records(limit=args.limit, max_retries=config["max_retries"])

    tool_reg = create_default_tool_registry() if config["enable_tools"] else None
    generator = BlogContentGenerator(
        llm_client=client,
        repository=repo,
        config=config,
        tool_registry=tool_reg,
    )

    # Determine TUI vs Console mode
    use_tui = False
    if RICH_AVAILABLE and not args.no_tui:
        if args.tui or (sys.stdout.isatty() and not args.dry_run):
            use_tui = True

    if not records:
        ConsoleReporter.print_banner(
            model=config["model"],
            api_url=config["api_base_url"],
            status_str="CONNECTED",
            pending_count=pending_count,
            db_name=Path(config["db_file"]).name,
        )
        print("No pending discussion topics found in database. All topics are completed!")
        return

    total = len(records)
    successful = 0
    failed = 0

    tui = None
    tui_handler = None
    energy_monitor = EnergyMonitor()
    logger.info(
        "Electricity costing: %.2fp/kWh; approximate whole-system uplift: x%.2f",
        UK_ELECTRICITY_PRICE_P_PER_KWH,
        SYSTEM_ENERGY_ESTIMATE_FACTOR,
    )

    if use_tui:
        tui = RichTUI(total=total, model=config["model"], energy_monitor=energy_monitor)
        tui_handler = TUILogHandler(tui)
        logger.addHandler(tui_handler)
        tui.start()
    else:
        ConsoleReporter.print_banner(
            model=config["model"],
            api_url=config["api_base_url"],
            status_str="CONNECTED",
            pending_count=pending_count,
            db_name=Path(config["db_file"]).name,
        )

    try:
        for i, record in enumerate(records, start=1):
            if cancel_event.is_set():
                if tui:
                    tui.add_debug("WARNING", "Shutdown event detected. Stopping queue.")
                else:
                    print("Processing halted by user.")
                break

            if tui:
                tui.start_record(record.id, record.title)
                tui.add_debug(
                    "INFO",
                    f"Started [{i}/{total}] DB ID={record.id} topic_id={record.metadata.get('topic_id', 'not supplied')}",
                )
            else:
                ConsoleReporter.print_topic_header(
                    idx=i,
                    total=total,
                    title=record.title,
                    model=config["model"],
                    topic_id=str(record.metadata.get("topic_id", "")),
                )

            def make_on_chunk(rec_id):
                def cb(chunk: str):
                    if tui:
                        tui.update_stream(rec_id, chunk)
                    elif config["stream"]:
                        ConsoleReporter.stream_chunk(chunk)
                return cb

            def make_on_metrics(rec_id):
                def cb(metrics: GenerationMetrics):
                    if tui:
                        tui.update_metrics(rec_id, metrics)
                return cb

            def on_debug(level: str, msg: str):
                if tui:
                    tui.add_debug(level, msg)
                else:
                    logger.debug("[%s] %s", level, msg)

            # Measure the complete per-record generation lifecycle, including
            # retries and any expansion/tool calls performed by the generator.
            energy_monitor.start_job()
            try:
                result = generator.generate_for_record(
                    record=record,
                    on_chunk=make_on_chunk(record.id),
                    on_metrics=make_on_metrics(record.id),
                    on_debug=on_debug,
                    cancel_event=cancel_event,
                )
            finally:
                energy_metrics = energy_monitor.stop_job()
                if tui:
                    tui.set_record_energy(record.id, energy_metrics)
                logger.info(
                    "Energy record=%s CPU=%s Wh GPU=%s Wh total=%s Wh",
                    record.id,
                    EnergyMonitor._fmt_wh(energy_metrics.cpu_wh),
                    EnergyMonitor._fmt_wh(energy_metrics.gpu_wh),
                    EnergyMonitor._fmt_wh(energy_metrics.total_wh),
                )

            if not tui and config["stream"]:
                ConsoleReporter.print_generation_end()

            if result.success and result.content:
                successful += 1
                if tui:
                    tui.finish_record(record.id, success=True)
                    tui.add_debug("INFO", f"Saved record ID={record.id} ({result.word_count} words)")
                else:
                    ConsoleReporter.print_result_status(
                        success=True,
                        words=result.word_count,
                        duration_s=result.metrics.duration_s,
                        tok_s=result.metrics.tokens_per_second,
                    )
                if not args.dry_run:
                    repo.save_completed(
                        record_id=record.id,
                        blog_post=result.content,
                        word_count=result.word_count,
                    )
            else:
                failed += 1
                err_msg = result.error_message or "Unknown failure"
                if tui:
                    tui.finish_record(record.id, success=False, error_msg=err_msg)
                    tui.add_debug("ERROR", f"Failed ID={record.id}: {err_msg[:60]}")
                else:
                    ConsoleReporter.print_result_status(
                        success=False,
                        words=result.word_count,
                        duration_s=result.metrics.duration_s,
                        tok_s=result.metrics.tokens_per_second,
                        error=err_msg,
                    )
                if not args.dry_run:
                    repo.save_failed(
                        record_id=record.id,
                        error_message=err_msg,
                        retries=record.retries + 1,
                    )

            if not tui:
                ConsoleReporter.print_progress(
                    current=i,
                    total=total,
                    successful=successful,
                    failed=failed,
                )

    finally:
        if tui:
            tui.stop()
            if tui_handler:
                logger.removeHandler(tui_handler)
        energy_monitor.close()

    print()
    print("=" * 60)
    print("Generation run finished.")
    print(
        "Measured device energy: "
        f"{EnergyMonitor._fmt_wh(energy_monitor.run_total_wh)} Wh "
        "(CPU package + NVIDIA GPU where supported)."
    )
    print(
        "Median estimated whole-system energy per job: "
        f"{EnergyMonitor._fmt_wh(energy_monitor.median_estimated_system_wh_per_job)} Wh; "
        "median cost/job: "
        f"{EnergyMonitor._fmt_gbp(energy_monitor.median_estimated_cost_gbp_per_job)}; "
        "total run cost (sum of finished jobs): "
        f"{EnergyMonitor._fmt_gbp(energy_monitor.run_estimated_system_cost_gbp)} "
        f"at {UK_ELECTRICITY_PRICE_P_PER_KWH:.2f}p/kWh "
        f"(×{SYSTEM_ENERGY_ESTIMATE_FACTOR:.2f} system uplift)."
    )
    print("Estimate excludes standing charges and may include other workloads on the CPU/GPU.")
    print(f"Completed: {successful} | Failed: {failed} | Total Processed: {successful + failed}")
    print("=" * 60)


if __name__ == "__main__":
    main()
