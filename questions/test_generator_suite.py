#!/usr/bin/env python3
"""
Test Suite for blog_generator_qwen.py
Verifies API connectivity, generation, streaming, tool calling, database operations,
duplicate prevention, and transaction safety without touching production records.
"""

import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

# Add script directory to sys.path
SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from blog_generator_qwen import (
    QwenOpenAIClient,
    DatabaseRepository,
    ToolRegistry,
    create_default_tool_registry,
    ContentValidator,
    BlogContentGenerator,
    QuestionRecord,
    DEFAULT_CONFIG,
    USER_PROMPT_TEMPLATE,
    SYSTEM_PROMPT,
)


def run_tests():
    print("=" * 60)
    print("RUNNING BLOG GENERATOR QWEN VERIFICATION SUITE")
    print("=" * 60)
    all_passed = True

    # 1. API Connectivity Test
    print("\n[Test 1] Testing Qwen API Connectivity...")
    client = QwenOpenAIClient(
        base_url="http://127.0.0.1:8080",
        model="qwen3.6-35b-a3b-ud-q4_k_xl",
        reasoning_effort="none",
    )
    is_online, status = client.health_check()
    assert is_online, f"API health check failed: {status}"
    print(f"  Passed! API status: {status}")

    # 2. Non-Streaming Generation Test
    print("\n[Test 2] Testing Non-Streaming Generation (reasoning_effort='none')...")
    messages = [
        {"role": "system", "content": "You are a concise technical assistant."},
        {"role": "user", "content": "Explain what CAN bus is in 2 sentences."},
    ]
    res_non_stream = client.generate(messages, stream=False)
    assert res_non_stream.success, f"Generation failed: {res_non_stream.error_message}"
    assert len(res_non_stream.content.strip()) > 0, "Empty content returned"
    print(f"  Passed! Generated {res_non_stream.word_count} words in {res_non_stream.metrics.duration_s:.2f}s")
    print(f"  Snippet: {res_non_stream.content[:100]}...")

    # 3. Streaming Generation Test
    print("\n[Test 3] Testing Streaming Generation...")
    streamed_chunks = []
    def on_chunk(chunk):
        streamed_chunks.append(chunk)

    messages = [
        {"role": "system", "content": "You are a concise technical assistant."},
        {"role": "user", "content": "Name three common OBD-II protocols in a bullet list."},
    ]
    res_stream = client.generate(messages, stream=True, on_chunk=on_chunk)
    assert res_stream.success, f"Stream generation failed: {res_stream.error_message}"
    assert len(streamed_chunks) > 1, f"Expected multiple chunks, got {len(streamed_chunks)}"
    full_streamed = "".join(streamed_chunks).strip()
    assert full_streamed == res_stream.content, "Streamed content mismatch"
    print(f"  Passed! Received {len(streamed_chunks)} chunks, TTFT: {res_stream.metrics.ttft_s:.3f}s, Speed: {res_stream.metrics.tokens_per_second:.1f} tok/s")

    # 4. Tool Calling Test
    print("\n[Test 4] Testing Modular Tool Calling...")
    registry = create_default_tool_registry()
    tool_defs = registry.get_definitions()
    messages_tool = [
        {"role": "system", "content": "You are an automotive assistant. Look up the code using lookup_obd_dtc."},
        {"role": "user", "content": "What does DTC P0300 mean?"},
    ]
    res_tool = client.generate(messages_tool, stream=False, tools=tool_defs)
    assert res_tool.success, f"Tool call request failed: {res_tool.error_message}"
    assert res_tool.tool_calls is not None and len(res_tool.tool_calls) > 0, "No tool calls generated"
    tool_name = res_tool.tool_calls[0]["function"]["name"]
    assert tool_name == "lookup_obd_dtc", f"Unexpected tool name: {tool_name}"
    print(f"  Passed! Tool called: {tool_name} with args: {res_tool.tool_calls[0]['function']['arguments']}")

    # 5. Database Reading & Writing (Isolated Test DB)
    print("\n[Test 5] Testing Database Operations on Isolated Database...")
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
        temp_db = tf.name

    try:
        repo = DatabaseRepository(temp_db)
        # Check initial state
        assert repo.count_pending() == 0, "Initial pending should be 0"

        # Insert test records
        with repo.get_connection() as conn:
            conn.execute(
                "INSERT INTO blog_posts (title, body, status) VALUES (?, ?, ?)",
                ("Test Title 1", "Test Body 1", "pending")
            )
            conn.execute(
                "INSERT INTO blog_posts (title, body, status) VALUES (?, ?, ?)",
                ("Test Title 2", "Test Body 2", "pending")
            )

        assert repo.count_pending() == 2, "Pending count should be 2"
        records = repo.get_pending_records(limit=1)
        assert len(records) == 1, "Limit should return 1"
        rec = records[0]
        assert rec.title == "Test Title 1"

        # Save completed
        repo.save_completed(rec.id, "# Generated Post Content", 450)
        updated = repo.get_record_by_id(rec.id)
        assert updated.status == "completed"
        assert updated.word_count == 450
        assert updated.blog_post == "# Generated Post Content"
        assert repo.count_pending() == 1

        print("  Passed! Transactions, status transitions, and queries verified.")
    finally:
        if os.path.exists(temp_db):
            os.remove(temp_db)

    # 6. Duplicate Prevention Test
    print("\n[Test 6] Testing Duplicate Prevention on CSV Import...")
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
        temp_db = tf.name
    with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as cf:
        temp_csv = cf.name
        cf.write("Title,Body\n")
        cf.write("\"Unique Title A\",\"Body A\"\n")
        cf.write("\"Unique Title B\",\"Body B\"\n")
        cf.write("\"Unique Title A\",\"Body A duplicate\"\n")

    try:
        repo = DatabaseRepository(temp_db)
        imported_first = repo.import_csv(temp_csv)
        assert imported_first == 2, f"Expected 2 imported, got {imported_first}"

        # Re-import same CSV
        imported_second = repo.import_csv(temp_csv)
        assert imported_second == 0, f"Expected 0 re-imported, got {imported_second}"

        stats = repo.get_stats()
        assert stats.get("total") == 2, f"Total records should be 2, got {stats}"
        print("  Passed! Exact duplicates and re-imports successfully ignored.")
    finally:
        if os.path.exists(temp_db):
            os.remove(temp_db)
        if os.path.exists(temp_csv):
            os.remove(temp_csv)

    # 7. Interrupted Generation Handling (cancel_event)
    print("\n[Test 7] Testing Cooperative Cancellation / Interruption Handling...")
    cancel_event = threading.Event()
    cancel_event.set()  # Pre-cancelled
    res_cancelled = client.generate(messages, stream=True, cancel_event=cancel_event)
    assert not res_cancelled.success, "Cancelled request should return success=False"
    assert "Cancelled" in (res_cancelled.error_message or ""), "Error message should indicate cancellation"
    print("  Passed! Cancellation handled gracefully without throwing exceptions.")

    # 8. Content Validation Test
    print("\n[Test 8] Testing Content Validation Rules...")
    val_empty = ContentValidator.validate("")
    assert not val_empty.is_valid and val_empty.error == "Empty response generated."

    val_short = ContentValidator.validate("Only four words here.", min_words=100)
    assert not val_short.is_valid and "below required minimum" in val_short.error

    val_cutoff = ContentValidator.validate("This sentence ends abruptly and", min_words=5, finish_reason="length")
    assert not val_cutoff.is_valid and "truncated" in val_cutoff.error

    val_valid = ContentValidator.validate("This is a complete and valid technical answer for testing.", min_words=5)
    assert val_valid.is_valid and val_valid.error is None
    print("  Passed! ContentValidator accurately catches short, empty, and truncated outputs.")

    print("\n" + "=" * 60)
    print("ALL 8 VERIFICATION TESTS PASSED SUCCESSFULLY!")
    print("=" * 60)


if __name__ == "__main__":
    run_tests()
