"""
Shared acknowledgement and chunking utilities for AppSync Events.

AppSync Events has a 240KB per-message limit, but Lambda supports 6MB (sync).
This module provides utilities to split large messages into chunks, transmit
them over AppSync, and reassemble them on the other end.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from websockets import WebSocketClientProtocol

APPSYNC_ACK_TIMEOUT = 10

# 200KB chunk size (leaves ~40KB for AppSync overhead/metadata)
MAX_CHUNK_SIZE = 200_000

# An incomplete transfer is dropped this many seconds after its last chunk
CHUNK_TIMEOUT = 30

# The deployed function's own values the dev stub sends and the local side copies into the
# handler's env. Here because this module ships next to the stub as stlv_chunking.
STUB_LAMBDA_ENV_KEYS = (
    "AWS_LAMBDA_FUNCTION_NAME",
    "AWS_LAMBDA_FUNCTION_VERSION",
    "AWS_LAMBDA_LOG_GROUP_NAME",
    "AWS_LAMBDA_LOG_STREAM_NAME",
)


async def wait_for_appsync_ack(
    ws: WebSocketClientProtocol,
    expected_type: str,
    *,
    operation_id: str | None = None,
    channel: str | None = None,
) -> None:
    """Wait for the matching AppSync acknowledgement within one keepalive-safe deadline."""
    deadline = asyncio.get_running_loop().time() + APPSYNC_ACK_TIMEOUT
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError(f"Timed out waiting for AppSync {expected_type}")
        try:
            raw_message = await asyncio.wait_for(ws.recv(), timeout=remaining)
        except TimeoutError as exc:
            raise TimeoutError(f"Timed out waiting for AppSync {expected_type}") from exc
        message = json.loads(raw_message)
        message_type = message.get("type")
        if message_type == "ka":
            continue
        if message_type == "subscribe_error":
            raise ConnectionError(
                f"AppSync subscribe to {channel!r} failed: {message.get('errors', [])}"
            )
        details = f": {message['errors']}" if "errors" in message else ""
        if message_type != expected_type:
            raise ConnectionError(
                f"Expected AppSync {expected_type}, received {message_type!r}{details}"
            )
        if operation_id is not None and message.get("id") != operation_id:
            raise ConnectionError(
                f"AppSync {expected_type} acknowledgement had an unexpected operation ID{details}"
            )
        return


def channel_segment(name: str) -> str:
    """Sanitize a string for use as an AppSync Events channel segment.

    AppSync Events rejects channel segments containing underscores and
    segments that do not start with a letter. Underscores are replaced
    with hyphens and segments not starting with a letter are prefixed
    with ``s`` so paths like ``/stelvio/_test/...`` become
    ``/stelvio/s-test/...``.
    """
    sanitized = name.replace("_", "-")
    if not sanitized or not sanitized[0].isalpha():
        return f"s{sanitized}"
    return sanitized


@dataclass
class ChunkBuffer:
    """Buffer for collecting chunks of a chunked message."""

    chunk_id: str
    request_id: str
    total_chunks: int
    chunks: dict[int, str] = field(default_factory=dict)
    last_chunk_at: float = field(default_factory=time.time)

    @property
    def is_complete(self) -> bool:
        """Check if all chunks have been received."""
        return len(self.chunks) == self.total_chunks

    def get_payload(self) -> str:
        """Reassemble and return the complete payload."""
        if not self.is_complete:
            raise ValueError("Cannot get payload from incomplete buffer")
        # Concatenate chunks in order
        ordered_chunks = [self.chunks[i] for i in range(self.total_chunks)]
        combined_b64 = "".join(ordered_chunks)
        return base64.b64decode(combined_b64).decode("utf-8")


def is_chunked_message(msg: dict) -> bool:
    """Check if a message is a chunked message."""
    return msg.get("chunked") is True


def split_message(msg: dict, request_id: str) -> list[dict]:
    """
    Split a message into chunks if it exceeds MAX_CHUNK_SIZE.

    Returns a list of chunk messages, or a list with the original message
    if chunking is not needed.
    """
    serialized = json.dumps(msg)
    serialized_bytes = serialized.encode("utf-8")

    if len(serialized_bytes) <= MAX_CHUNK_SIZE:
        return [msg]

    # Encode to base64 for safe transport
    payload_b64 = base64.b64encode(serialized_bytes).decode("ascii")

    # Calculate chunk size for base64 payload
    # We need to account for the chunk wrapper overhead
    chunk_wrapper_overhead = 200  # JSON wrapper for chunk metadata
    effective_chunk_size = MAX_CHUNK_SIZE - chunk_wrapper_overhead

    # Split the base64 payload into chunks
    chunk_id = str(uuid.uuid4())
    chunks = []
    offset = 0

    while offset < len(payload_b64):
        chunk_data = payload_b64[offset : offset + effective_chunk_size]
        chunks.append(chunk_data)
        offset += effective_chunk_size

    # Create chunk messages
    chunk_messages = []
    for i, chunk_data in enumerate(chunks):
        chunk_msg = {
            "chunked": True,
            "chunkId": chunk_id,
            "requestId": request_id,
            "chunkIndex": i,
            "totalChunks": len(chunks),
            "payload": chunk_data,
        }
        chunk_messages.append(chunk_msg)

    return chunk_messages


def reassemble_chunk(chunk: dict, buffers: dict[str, ChunkBuffer]) -> tuple[dict | None, bool]:
    """
    Process a chunk and attempt to reassemble the complete message.

    Args:
        chunk: The chunk message to process
        buffers: Dictionary of chunk_id -> ChunkBuffer for tracking incomplete transfers

    Returns:
        Tuple of (complete_message, is_complete):
        - If all chunks received: (reassembled_message_dict, True)
        - If still waiting for chunks: (None, False)
    """
    chunk_id = chunk["chunkId"]
    request_id = chunk["requestId"]
    chunk_index = chunk["chunkIndex"]
    total_chunks = chunk["totalChunks"]
    payload = chunk["payload"]

    # Get or create buffer for this chunk_id
    if chunk_id not in buffers:
        buffers[chunk_id] = ChunkBuffer(
            chunk_id=chunk_id,
            request_id=request_id,
            total_chunks=total_chunks,
        )

    buffer = buffers[chunk_id]

    # Store the chunk (handles duplicates by overwriting)
    buffer.chunks[chunk_index] = payload
    buffer.last_chunk_at = time.time()

    # Check if complete
    if buffer.is_complete:
        # Reassemble the message
        complete_payload = buffer.get_payload()
        complete_message = json.loads(complete_payload)

        # Clean up the buffer
        del buffers[chunk_id]

        return complete_message, True

    return None, False


def publish_refusal(message: dict) -> list | None:
    """What AppSync says about an event it didn't take; None for every other message. It answers
    `publish_success` also when it refuses an event, such as one with half an emoji, and lists that
    event under `failed`."""
    match message.get("type"):
        case "publish_error":
            return message.get("errors") or []
        case "publish_success":
            return message.get("failed") or None
    return None


def cleanup_stale_buffers(buffers: dict[str, ChunkBuffer]) -> list[str]:
    """
    Remove stale buffers that have timed out.

    Args:
        buffers: Dictionary of chunk_id -> ChunkBuffer

    Returns:
        List of chunk_ids that were cleaned up
    """
    now = time.time()
    stale_ids = []

    for chunk_id, buffer in list(buffers.items()):
        if now - buffer.last_chunk_at > CHUNK_TIMEOUT:
            stale_ids.append(chunk_id)
            del buffers[chunk_id]

    return stale_ids
