"""Pinned Responses transport. Proposals still pass through native FrameX policy."""
import copy
import json

from . import cooperation, grounding, tool_dialogue

VERSION = "praxis-dialogue-6"
CONTEXT = "praxis-context-13"
ADAPTER = "praxis-openai-responses-1"


def prompts():
    return cooperation.prompts()


def functions(context, manifest):
    # Arbitrary JSON values (write_json) cannot use the strict schema subset.
    # Host validation and native admission apply independently of API schemas.
    return [{"type": "function", **copy.deepcopy(tool["function"]), "strict": False}
            for tool in cooperation.functions(context, manifest)]


def prepare_json(config, prompt, context, schema=None):
    payload = {"model": config["model"], "store": False, "stream": False,
               "instructions": prompt, "input": [
                   {"role": "developer", "content": "Return one JSON object."},
                   {"role": "user", "content": context}],
               "max_output_tokens": config["max_output_tokens"],
               "reasoning": {"effort": config["effort"]},
               "include": ["reasoning.encrypted_content"],
               "text": {"format": {"type": "json_object"}}}
    if schema:
        payload["input"].append({"role": "user", "content": json.dumps(
            {"response_schema": schema}, ensure_ascii=False, allow_nan=False)})
    return payload


def prepare(config, prompt, context, tools, items):
    if context["phase"] == "contract":
        return prepare_json(config, prompt, json.dumps(context, ensure_ascii=False, allow_nan=False),
                            grounding.schema(context, {}))
    return {"model": config["model"], "store": False, "stream": False,
            "instructions": prompt, "input": [{"role": "user", "content": context["request"]},
                *copy.deepcopy(items), {"role": "user", "content": json.dumps(context, ensure_ascii=False, allow_nan=False)}],
            "tools": tools, "parallel_tool_calls": False, "tool_choice": "required",
            "max_output_tokens": config["max_output_tokens"], "reasoning": {"effort": config["effort"]},
            "include": ["reasoning.encrypted_content"]}


def replayable(output):
    if not isinstance(output, list) or not output or len(output) > 128:
        return False
    ids = set()
    for item in output:
        if not isinstance(item, dict) or item.get("type") not in {"reasoning", "message", "function_call"}:
            return False
        if item.get("status", "completed") != "completed":
            return False
        if item["type"] == "function_call":
            if not all(isinstance(item.get(k), str) and item[k] for k in ("call_id", "name", "arguments")):
                return False
            if item["call_id"] in ids:
                return False
            ids.add(item["call_id"])
        if item["type"] == "message" and (item.get("role") != "assistant" or not isinstance(item.get("content"), list)):
            return False
    return True


def decode(evidence, *, native):
    output = evidence.get("output")
    if not replayable(output):
        return None, "Invalid or incomplete Responses output; no calls were executed."
    calls = [item for item in output if item["type"] == "function_call"]
    if native:
        if len(calls) != 1:
            return None, "Call exactly one offered function, including a respond function for answers. No calls were executed."
        call = calls[0]
        try:
            arguments = grounding.strict_json(call["arguments"])
        except (ValueError, TypeError, RecursionError):
            return None, "Function arguments must be one valid JSON object without duplicate keys or non-finite values."
        return tool_dialogue.proposal({"role": "assistant", "tool_calls": [
            {"function": {"name": call["name"], "arguments": arguments}}]})
    if calls:
        return None, "The contract phase requires a JSON interpretation, not a tool call."
    try:
        parts = [part for item in output if item["type"] == "message" for part in item["content"]]
        if not parts or any(part.get("type") != "output_text" or not isinstance(part.get("text"), str) for part in parts):
            raise ValueError("no JSON text")
        return grounding.strict_json("".join(part["text"] for part in parts)), None
    except (ValueError, TypeError, AttributeError, RecursionError):
        return None, "Model response was not a valid JSON interpretation."


def append_turn(items, output, result):
    """Keep original call IDs and opaque reasoning; results are recorded receipts."""
    seen = {item["call_id"] for item in items if item.get("type") == "function_call"}
    if not replayable(output) or any(item.get("call_id") in seen for item in output if item.get("type") == "function_call"):
        items.append({"role": "user", "content": json.dumps({"invalid_provider_turn": result}, ensure_ascii=False)})
        return
    items.extend(copy.deepcopy(output))
    calls = [item for item in output if item["type"] == "function_call"]
    content = json.dumps(result, ensure_ascii=False, allow_nan=False)
    if calls:
        for call in calls:
            items.append({"type": "function_call_output", "call_id": call["call_id"], "output": content})
    else:
        items.append({"role": "user", "content": content})


def history(calls, context):
    items = []
    for turn in tool_dialogue.recorded_turns(calls, context, response_key="output"):
        append_turn(items, turn["message"], turn["result"])
    return items
