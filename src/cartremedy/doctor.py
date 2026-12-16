"""Repeatable real-model checks with synthetic tools and image data."""

import base64
import json
import struct
import time
import zlib

from .ollama import Ollama, ProviderError


def tool(name, description, parameter):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": {parameter: {"type": "string"}},
                       "required": [parameter], "additionalProperties": False},
    }}


LOOKUP = tool("lookup_sku", "Look up the SKU for a product by name", "name")
STOCK = tool("stock_count", "Read inventory for a known SKU", "sku")


def red_image():
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    header = struct.pack(">2I5B", 224, 224, 8, 2, 0, 0, 0)
    pixels = (b"\x00" + b"\xff\x00\x00" * 224) * 224
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
    png += chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b"")
    return base64.b64encode(png).decode()


def run_checks(client=None):
    client = client or Ollama()
    yield {"environment": client.metadata(), "temperature": 0, "context": 8192, "max_output": 1024}
    failures = []

    def turn(label, history, expected, *, contains=None, think=False, tools=()):
        started = time.monotonic()
        value = client.chat(history, tools=tools, think=think)
        message = value["message"]
        calls = [call["function"] for call in message.get("tool_calls", [])]
        received = [(call["name"], call["arguments"]) for call in calls]
        record = {
            "case": label, "elapsed_s": round(time.monotonic() - started, 3),
            "calls": received, "has_thinking": bool(message.get("thinking")),
            "answer": message.get("content", ""),
            **{key: value.get(key) for key in ("prompt_eval_count", "eval_count", "load_duration",
                                              "eval_duration", "done_reason")},
        }
        record["passed"] = received == expected and (contains is None or contains in record["answer"].lower())
        record["passed"] &= record["has_thinking"] == think
        if not record["passed"]:
            failures.append(label)
        history.append(message)
        return record

    def reply(history, name, data):
        history.append({"role": "tool", "tool_name": name, "content": json.dumps(data)})

    def request(question):
        return [{"role": "user", "content": question}]

    experiments = [
        ("single_tool", lambda: request("Call lookup_sku for mug now. Do not answer without using it.")),
        ("multi_tool", lambda: request(
            "How many mugs are in stock? First call lookup_sku for mug. "
            "Then pass its sku to stock_count. Report the quantity from the tool.")),
        ("empty_tool_result", lambda: request(
            "Call lookup_sku for unknown-widget. If the tool returns an empty array, answer NOT FOUND.")),
    ]
    for label, history_factory in experiments:
        history = history_factory()
        product = "unknown-widget" if label == "empty_tool_result" else "mug"
        tools = [LOOKUP, STOCK] if label == "multi_tool" else [LOOKUP]
        try:
            first = turn(label, history, [("lookup_sku", {"name": product})], tools=tools)
            yield first
            if not first["passed"]:
                continue
            if label == "multi_tool":
                reply(history, "lookup_sku", {"sku": "MUG-ZQ-71"})
                second = turn("multi_tool_followup", history, [("stock_count", {"sku": "MUG-ZQ-71"})], tools=tools)
                yield second
                if not second["passed"]:
                    continue
                reply(history, "stock_count", {"quantity": 37})
                yield turn("multi_tool_final", history, [], contains="37", tools=tools)
            elif label == "empty_tool_result":
                reply(history, "lookup_sku", [])
                yield turn("empty_result_final", history, [], contains="not found", tools=tools)
            else:
                reply(history, "lookup_sku", {"sku": "MUG-ZQ-71"})
                yield turn("single_tool_final", history, [], contains="mug-zq-71", tools=tools)
        except ProviderError as exc:
            failures.append(label)
            yield {"case": label, "passed": False, "error": exc.code}

    for label, history, answer, think in [
        ("thinking_on", request("What is 17 + 19?"), "36", True),
        ("image", [{"role": "user", "content": "What is the dominant color? Reply with one word.",
                    "images": [red_image()]}], "red", False),
    ]:
        try:
            yield turn(label, history, [], contains=answer, think=think)
        except ProviderError as exc:
            failures.append(label)
            yield {"case": label, "passed": False, "error": exc.code}

    started = time.monotonic()
    try:
        with client.stream(request("List numbers 1 through 1000, one per line.")) as chunks:
            first_token = next(chunk for chunk in chunks if chunk.get("message", {}).get("content"))
        passed = not first_token.get("done", False)
        yield {"case": "cancel_stream", "passed": passed, "elapsed_s": round(time.monotonic() - started, 3),
               "observed": "client closed the HTTP stream before the terminal chunk"}
        if not passed:
            failures.append("cancel_stream")
    except (ProviderError, StopIteration) as exc:
        failures.append("cancel_stream")
        yield {"case": "cancel_stream", "passed": False, "error": getattr(exc, "code", "stream_empty")}
    yield {"passed": not failures, "failures": failures}
