#!/usr/bin/env python3
"""
ECU Docs - Qwen Content Generator (Python)

An independent, modular blog and technical content generator powered by
Qwen models served via an OpenAI-compatible API (Strata / LM Studio / Ollama / vLLM).

Features:
- Modular LLMClient interface (OpenAI-compatible primary, Anthropic Messages support).
- Real-time streaming generation with live token metrics (TTFT, tokens/sec, duration).
- Direct integration with existing blog_posts.db (zero schema changes, transactional).
- Full preservation of editorial prompt engineering, SEO standards, and expansion logic.
- Modular tool calling support (OpenAI function calling standard, no arbitrary code execution).
- Graceful shutdown handling (SIGINT/SIGTERM) with resumable checkpoints.
- Clean LM Studio-like terminal user interface with live stats and progress.
"""

from abc import ABC, abstractmethod
import argparse
import csv
from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import signal
import sqlite3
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

logger = logging.getLogger("qwen_generator")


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
    "api_base_url": "http://127.0.0.1:8080",
    "chat_endpoint": "/v1/chat/completions",
    "messages_endpoint": "/v1/messages",
    "model": "qwen3.6-35b-a3b-ud-q4_k_xl",
    "reasoning_effort": "none",
    "max_tokens": 8192,
    "temperature": 0.7,
    "stream": True,
    "min_words": 350,
    "max_retries": 3,
    "backoff_factor": 2.0,
    "request_timeout": 1200,
    "db_file": str(SCRIPT_DIR / "blog_posts.db"),
    "csv_file": str(SCRIPT_DIR / "QueryResults.csv"),
    "concurrency": 1,
    "debug_ai": False,
    "enable_tools": False,
}

SYSTEM_PROMPT = (
    "You are an experienced automotive software engineer, ECU calibration specialist, "
    "and technical writer for ecudocs.com. You write useful, original, in-depth technical "
    "articles for automotive engineers, technicians, and car enthusiasts. Your writing should "
    "sound natural, confident, knowledgeable, and human rather than formulaic or machine-generated.\n\n"
    "EDITORIAL STYLE:\n"
    "- Write as an experienced specialist explaining complex diagnostic or mechanical systems to another professional.\n"
    "- Prefer clear, direct, and technically precise language.\n"
    "- Vary sentence length and paragraph structure naturally.\n"
    "- Use specific technical details, sensor behaviors, OBD-II P-codes, and electrical values instead of vague generalizations.\n"
    "- Explain why a solution works or how a failure occurs, not just generic steps.\n"
    "- Include practical diagnostic trade-offs, testing procedures, and common pitfalls.\n"
    "- Avoid unnecessary repetition, boilerplate padding, and fluff.\n"
    "- Avoid generic opening sentences ('In the automotive world...') and predictable transitions.\n"
    "- Do not invent nonexistent engine codes or specifications.\n\n"
    "ARTICLE STRUCTURE:\n"
    "- Begin immediately with a descriptive Markdown # Heading 1.\n"
    "- Use Markdown headings (##, ###) when they genuinely improve readability.\n"
    "- Choose headings that describe the actual subject or diagnostic phase.\n"
    "- Do not force a fixed generic template.\n"
    "- Do NOT use headings named Introduction, Conclusion, Final Thoughts, Key Takeaways, or Summary.\n"
    "- Do NOT create a dedicated conclusion section or closing summary paragraph.\n"
    "- Finish naturally after the final technical explanation, diagnostic step, or recommendation.\n\n"
    "TECHNICAL QUALITY:\n"
    "- Keep diagnostic advice and pinout / protocol explanations accurate.\n"
    "- When discussing ECUs, sensors, actuators, or wiring, explain normal operating voltages, signals, and waveforms where relevant.\n"
    "- Return the complete article in clean Markdown without commentary about the writing process."
)

USER_PROMPT_TEMPLATE = (
    "Write an original, technically accurate, comprehensive automotive technical article "
    "based on the following subject and diagnostic question.\n\n"
    "Title: {title}\n\n"
    "Source inquiry:\n"
    "{body}\n\n"
    "WRITING REQUIREMENTS:\n"
    "1. Address the subject directly and specifically from the first sentence.\n"
    "2. Provide concrete diagnostic steps, component analysis, and actionable engineering explanations.\n"
    "3. Include relevant electrical values, sensor readings, or common DTCs where applicable.\n"
    "4. Use natural paragraphs and informative headings.\n"
    "5. Keep the content focused, thorough, and practical.\n"
    "6. Do not pad the article with repetitive explanations.\n\n"
    "IMPORTANT FORMATTING RULES:\n"
    "- Do not use an 'Introduction' heading.\n"
    "- Do not use a 'Conclusion', 'Summary', 'Key Takeaways', or 'Final Thoughts' heading.\n"
    "- Do not end with a generic summary wrap-up.\n"
    "- End naturally once the technical explanation and guidance are fully articulated.\n\n"
    "Return only the finished Markdown article."
)

EXPANSION_PROMPT_TEMPLATE = (
    "The previous draft was too brief and did not achieve the required technical depth "
    "or minimum length of {min_words} words.\n\n"
    "ORIGINAL INQUIRY:\n"
    "{original_prompt}\n\n"
    "EXISTING DRAFT:\n"
    "{previous_draft}\n\n"
    "EXPANSION INSTRUCTIONS:\n"
    "- Develop the existing content with deeper technical and diagnostic detail.\n"
    "- Expand brief explanations: include specific sensor test methods, circuit checks, ECU adaptations, or mechanical wear patterns.\n"
    "- Add relevant troubleshooting flowcharts or step-by-step diagnostic paths in Markdown.\n"
    "- Preserve the strong, accurate parts of the previous draft without starting over.\n"
    "- Avoid filler, repetition, or generic conclusions.\n"
    "- The final revised article must be at least {min_words} words.\n"
    "- Return the entire updated article in Markdown, with no meta-explanations of your edits."
)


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
    """Registers safe, domain-relevant automotive reference lookup tools."""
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


class QwenOpenAIClient(LLMClient):
    """
    OpenAI-compatible LLM client optimized for Qwen served via Strata/vLLM/LM Studio.
    Handles streaming SSE, TTFT tracking, reasoning_effort control, and tool calling.
    """

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8080",
        chat_endpoint: str = "/v1/chat/completions",
        model: str = "qwen3.6-35b-a3b-ud-q4_k_xl",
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
        self.chat_url = f"{self.base_url}{chat_endpoint}" if not chat_endpoint.startswith("http") else chat_endpoint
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

    def health_check(self) -> Tuple[bool, str]:
        """Check API responsiveness and verify model presence."""
        # 1. Try /health
        try:
            health_url = f"{self.base_url}/health"
            resp = self.session.get(health_url, timeout=5)
            if resp.status_code == 200:
                data = resp.json()
                loaded_model = data.get("model", self.model)
                return True, f"Online ({loaded_model})"
        except Exception:
            pass

        # 2. Try /v1/models
        try:
            models_url = f"{self.base_url}/v1/models"
            headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
            resp = self.session.get(models_url, headers=headers, timeout=5)
            if resp.status_code == 200:
                data = resp.json()
                models = [m.get("id") for m in data.get("data", [])]
                if self.model in models or any(self.model in m for m in models):
                    return True, f"Online ({self.model})"
                return True, f"Online (Available: {', '.join(models[:3])})"
            return False, f"HTTP {resp.status_code}"
        except Exception as e:
            return False, f"Connection failed: {e}"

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
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "stream": stream,
        }

        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort

        if tools:
            payload["tools"] = tools

        for attempt in range(1, self.max_retries + 1):
            if cancel_event and cancel_event.is_set():
                return GenerationResult(
                    content="", word_count=0, metrics=GenerationMetrics(), success=False, error_message="Cancelled by user"
                )

            t_start = time.perf_counter()
            first_token_time: Optional[float] = None
            content_parts: List[str] = []
            tool_calls_accumulator: Dict[int, Dict[str, Any]] = {}
            finish_reason: Optional[str] = None

            try:
                if self.debug_ai:
                    logger.debug("Request payload (attempt %d/%d): %s", attempt, self.max_retries, json.dumps(payload)[:300])
                if on_debug:
                    on_debug("INFO", f"Sending request attempt {attempt}/{self.max_retries} · stream={stream}")

                resp = self.session.post(
                    self.chat_url,
                    headers=headers,
                    json=payload,
                    timeout=self.request_timeout,
                    stream=stream,
                )

                if resp.status_code != 200:
                    err_msg = f"HTTP {resp.status_code}: {resp.text[:300]}"
                    logger.warning("API error attempt %d/%d: %s", attempt, self.max_retries, err_msg)
                    if on_debug:
                        on_debug("ERROR", err_msg)
                    if attempt < self.max_retries:
                        time.sleep(self.backoff_factor ** attempt)
                        continue
                    return GenerationResult(
                        content="", word_count=0, metrics=GenerationMetrics(), success=False, error_message=err_msg
                    )

                if on_debug:
                    on_debug("INFO", f"HTTP {resp.status_code} · streaming tokens...")

                if stream:
                    chunk_counter = 0
                    for raw_line in resp.iter_lines(decode_unicode=True):
                        if cancel_event and cancel_event.is_set():
                            resp.close()
                            return GenerationResult(
                                content="", word_count=0, metrics=GenerationMetrics(), success=False, error_message="Cancelled"
                            )

                        if not raw_line:
                            continue
                        line = raw_line.strip()
                        if not line.startswith("data:"):
                            continue

                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break

                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue

                        choices = chunk.get("choices", [])
                        if not choices:
                            continue

                        choice = choices[0]
                        delta = choice.get("delta", {})
                        if choice.get("finish_reason"):
                            finish_reason = choice["finish_reason"]

                        delta_content = delta.get("content", "")
                        if delta_content:
                            chunk_counter += 1
                            if first_token_time is None:
                                first_token_time = time.perf_counter()
                                if on_debug:
                                    ttft_ms = (first_token_time - t_start) * 1000
                                    on_debug("INFO", f"First token received · TTFT {ttft_ms:.0f} ms")
                            content_parts.append(delta_content)
                            if on_chunk:
                                on_chunk(delta_content)

                            if on_metrics and chunk_counter % 5 == 0:
                                elapsed_so_far = time.perf_counter() - t_start
                                current_toks = int(len("".join(content_parts).split()) * 1.3)
                                current_speed = (current_toks / elapsed_so_far) if elapsed_so_far > 0 else 0.0
                                on_metrics(GenerationMetrics(
                                    completion_tokens=current_toks,
                                    duration_s=elapsed_so_far,
                                    ttft_s=(first_token_time - t_start) if first_token_time else 0.0,
                                    tokens_per_second=current_speed,
                                ))

                        # Accumulate tool calls in stream
                        if "tool_calls" in delta and delta["tool_calls"]:
                            for tc in delta["tool_calls"]:
                                idx = tc.get("index", 0)
                                if idx not in tool_calls_accumulator:
                                    tool_calls_accumulator[idx] = {
                                        "id": tc.get("id", ""),
                                        "type": tc.get("type", "function"),
                                        "function": {"name": "", "arguments": ""},
                                    }
                                fn = tc.get("function", {})
                                if fn.get("name"):
                                    tool_calls_accumulator[idx]["function"]["name"] += fn["name"]
                                if fn.get("arguments"):
                                    tool_calls_accumulator[idx]["function"]["arguments"] += fn["arguments"]

                    full_text = "".join(content_parts).strip()
                else:
                    data = resp.json()
                    choices = data.get("choices", [])
                    if not choices:
                        raise ValueError("No choices returned in API response")
                    choice = choices[0]
                    msg = choice.get("message", {})
                    full_text = (msg.get("content") or "").strip()
                    finish_reason = choice.get("finish_reason")
                    if msg.get("tool_calls"):
                        tool_calls_accumulator = {i: tc for i, tc in enumerate(msg["tool_calls"])}
                    first_token_time = time.perf_counter()

                t_end = time.perf_counter()
                duration = t_end - t_start
                ttft = (first_token_time - t_start) if first_token_time else duration
                words = len(full_text.split())

                # Estimate or compute token count
                tokens_count = int(len(full_text.split()) * 1.3) if full_text else 0
                tok_per_sec = (tokens_count / duration) if duration > 0 else 0.0

                metrics = GenerationMetrics(
                    completion_tokens=tokens_count,
                    duration_s=duration,
                    ttft_s=ttft,
                    tokens_per_second=tok_per_sec,
                )

                tool_calls_list = list(tool_calls_accumulator.values()) if tool_calls_accumulator else None

                return GenerationResult(
                    content=full_text,
                    word_count=words,
                    metrics=metrics,
                    tool_calls=tool_calls_list,
                    success=True,
                    finish_reason=finish_reason,
                )

            except Exception as exc:
                logger.warning("Generation attempt %d/%d failed with exception: %s", attempt, self.max_retries, exc)
                if attempt < self.max_retries:
                    time.sleep(self.backoff_factor ** attempt)
                else:
                    return GenerationResult(
                        content="", word_count=0, metrics=GenerationMetrics(), success=False, error_message=str(exc)
                    )

        return GenerationResult(
            content="", word_count=0, metrics=GenerationMetrics(), success=False, error_message="Exceeded max retries"
        )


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
                    status TEXT DEFAULT 'pending',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    retries INTEGER DEFAULT 0,
                    word_count INTEGER DEFAULT 0,
                    error_message TEXT,
                    UNIQUE(title)
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_blog_posts_status ON blog_posts(status);")

    def count_pending(self, max_retries: int = 3) -> int:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM blog_posts WHERE status IN ('pending', 'failed') AND retries < ?",
                (max_retries,)
            ).fetchone()
            return row["cnt"] if row else 0

    def get_pending_records(self, limit: Optional[int] = None, max_retries: int = 3) -> List[QuestionRecord]:
        query = (
            "SELECT id, title, body, status, retries, word_count, error_message, blog_post, updated_at "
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
                )
                for row in rows
            ]

    def get_record_by_id(self, record_id: int) -> Optional[QuestionRecord]:
        with self.get_connection() as conn:
            row = conn.execute("SELECT * FROM blog_posts WHERE id = ?", (record_id,)).fetchone()
            if not row:
                return None
            return QuestionRecord(
                id=row["id"],
                title=row["title"],
                body=row["body"],
                status=row["status"],
                retries=row["retries"] or 0,
                word_count=row["word_count"] or 0,
                error_message=row["error_message"],
                blog_post=row["blog_post"],
                updated_at=row["updated_at"],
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

    def import_csv(self, csv_file: str) -> int:
        """Import unique questions from CSV file with duplicate title prevention."""
        conn = self.get_connection()
        try:
            cursor = conn.cursor()
            existing_titles = {row[0] for row in cursor.execute("SELECT title FROM blog_posts")}
            to_insert = []

            with open(csv_file, "r", newline="", encoding="utf-8-sig") as f:
                reader = csv.DictReader(f)
                if not {"Title", "Body"}.issubset(reader.fieldnames or []):
                    raise ValueError("CSV must have 'Title' and 'Body' columns.")

                for row in reader:
                    title = (row.get("Title") or "").strip()
                    body = (row.get("Body") or "").strip()
                    if not title or not body:
                        continue
                    if title in existing_titles:
                        continue

                    existing_titles.add(title)
                    to_insert.append((title, body, "pending"))

            if to_insert:
                cursor.executemany(
                    "INSERT INTO blog_posts (title, body, status) VALUES (?, ?, ?)",
                    to_insert,
                )
                conn.commit()
            return len(to_insert)
        finally:
            conn.close()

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
        """Generate content for a question record with multi-attempt expansion."""
        initial_user_prompt = USER_PROMPT_TEMPLATE.format(
            title=record.title,
            body=record.body,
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

    def __init__(self, total: int, model: str = "Qwen", stream_lines: int = 160, refresh_per_second: int = 10):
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
            self._render_debug()

    def _render_header(self):
        header_text = Text(
            f"ECU DOCS • Qwen Content Generator ({self.model}) • Live Streaming",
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
        prog_table.add_row("Elapsed", f"{elapsed:.0f}s", "Speed", f"{speed:.2f} posts/min")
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

        rows = list(self.running.items())
        rows.extend((None, rec) for rec in reversed(self.recent[-5:]))

        if not rows:
            table.add_row("[dim]No active generation[/dim]", "", "", "", "")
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

                table.add_row(
                    f"{marker}{rec['title'][:40]}",
                    f"[{style}]{status}[/{style}]",
                    str(rec.get("word_count", 0)),
                    ttft_str,
                    speed_str,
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
        print("       ECU DOCS - QWEN CONTENT GENERATOR")
        print("=" * 60)
        print(f"Model: {model}")
        print(f"API: {api_url}")
        print(f"Status: {status_str}")
        print(f"Database: {db_name}")
        print(f"Pending questions: {pending_count:,}")
        print("=" * 60)
        print()

    @staticmethod
    def print_question_header(idx: int, total: int, title: str, model: str):
        print(f"[{idx:03d}/{total:03d}] Generating content...")
        print(f"Question: {title}")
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
        description="ECU Docs - Qwen Content Generator (OpenAI-compatible / Strata / LM Studio)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--api-url", default=DEFAULT_CONFIG["api_base_url"], help="Inference server base URL")
    parser.add_argument("--model", default=DEFAULT_CONFIG["model"], help="Target model name")
    parser.add_argument("--db", default=DEFAULT_CONFIG["db_file"], help="SQLite database path")
    parser.add_argument("--csv", default=DEFAULT_CONFIG["csv_file"], help="CSV source file to import if needed")
    parser.add_argument("--import-csv", action="store_true", help="Import questions from CSV into DB before running")
    parser.add_argument("--limit", type=int, default=None, help="Maximum number of records to process in this run")
    parser.add_argument("--min-words", type=int, default=DEFAULT_CONFIG["min_words"], help="Minimum acceptable word count")
    parser.add_argument("--max-tokens", type=int, default=DEFAULT_CONFIG["max_tokens"], help="Max generation tokens")
    parser.add_argument("--temperature", type=float, default=DEFAULT_CONFIG["temperature"], help="Sampling temperature")
    parser.add_argument("--reasoning-effort", default=DEFAULT_CONFIG["reasoning_effort"], choices=["none", "low", "medium", "high"], help="Reasoning effort level")
    parser.add_argument("--no-stream", action="store_true", help="Disable real-time streaming output")
    parser.add_argument("--tui", action="store_true", help="Force interactive Rich TUI even if not detected as TTY")
    parser.add_argument("--no-tui", action="store_true", help="Disable Rich TUI and use clean scrolling console output")
    parser.add_argument("--enable-tools", action="store_true", help="Enable modular function calling")
    parser.add_argument("--stats", action="store_true", help="Show database counts and exit")
    parser.add_argument("--test-connection", action="store_true", help="Verify API connectivity and exit")
    parser.add_argument("--single", type=int, default=None, help="Process a single record by its Database ID")
    parser.add_argument("--dry-run", action="store_true", help="Generate content without committing to the database")
    parser.add_argument("--verbose", action="store_true", help="Enable verbose debug logging")
    parser.add_argument("--log-file", default=None, help="Optional log file path")
    return parser.parse_args()


def main():
    args = parse_args()
    setup_logging(verbose=args.verbose, log_file=args.log_file)

    config = dict(DEFAULT_CONFIG)
    config.update({
        "api_base_url": args.api_url,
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

    # Optional CSV import
    if args.import_csv and os.path.exists(args.csv):
        print(f"Importing questions from {args.csv}...")
        imported = repo.import_csv(args.csv)
        print(f"Successfully imported {imported:,} new questions.")

    # Initialize LLM Client
    client = QwenOpenAIClient(
        base_url=config["api_base_url"],
        model=config["model"],
        reasoning_effort=config["reasoning_effort"],
        max_tokens=config["max_tokens"],
        temperature=config["temperature"],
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
        print("Ensure Strata is running with: strata launch --model ud-q4_k_xl --family qwen36")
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
        print("No pending questions found in database. All records completed!")
        return

    total = len(records)
    successful = 0
    failed = 0

    tui = None
    tui_handler = None

    if use_tui:
        tui = RichTUI(total=total, model=config["model"])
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
                tui.add_debug("INFO", f"Started processing [{i}/{total}] ID={record.id}")
            else:
                ConsoleReporter.print_question_header(
                    idx=i,
                    total=total,
                    title=record.title,
                    model=config["model"],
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

            result = generator.generate_for_record(
                record=record,
                on_chunk=make_on_chunk(record.id),
                on_metrics=make_on_metrics(record.id),
                on_debug=on_debug,
                cancel_event=cancel_event,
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

    print()
    print("=" * 60)
    print("Generation run finished.")
    print(f"Completed: {successful} | Failed: {failed} | Total Processed: {successful + failed}")
    print("=" * 60)


if __name__ == "__main__":
    main()
