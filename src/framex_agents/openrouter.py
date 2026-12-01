"""Pinned OpenRouter Chat Completions transport; all actions remain proposals."""
import copy
import json

from . import cooperation, grounding, tool_dialogue

VERSION = "praxis-dialogue-7"
CONTEXT = "praxis-context-14"
ADAPTER = "praxis-openrouter-tools-1"


def prompts():
    return {phase: text.replace("Praxis", "FrameX-Agents")
            for phase, text in cooperation.prompts().items()}


def prepare_json(config, prompt, context, schema=None):
    messages = [{"role": "system", "content": prompt + "\nReturn exactly one JSON object, without Markdown."},
                {"role": "user", "content": context}]
    if schema:
        messages.append({"role": "user", "content": json.dumps({"response_schema": schema}, ensure_ascii=False)})
    # Prompted JSON avoids assuming that every tool-capable model supports JSON
    # mode. The same strict local parser validates the received interpretation.
    return {"model": config["model"], "stream": False, "messages": messages,
            "max_tokens": config["max_output_tokens"], "provider": {"require_parameters": True}}


def prepare(config, prompt, context, tools, items):
    if context["phase"] == "contract":
        return prepare_json(config, prompt, json.dumps(context, ensure_ascii=False, allow_nan=False),
                            grounding.schema(context, {}))
    return {"model": config["model"], "stream": False,
            "messages": [{"role": "system", "content": prompt},
                         {"role": "user", "content": context["request"]}, *copy.deepcopy(items),
                         {"role": "user", "content": json.dumps(context, ensure_ascii=False, allow_nan=False)}],
            # OpenRouter's parameter filter rejects parallel_tool_calls for
            # some advertised tool-capable endpoints. Require supported tools;
            # the prompt and strict decoder enforce exactly one proposed call.
            "tools": tools, "tool_choice": "required",
            "max_tokens": config["max_output_tokens"], "provider": {"require_parameters": True}}


def message(evidence):
    choices = evidence.get("choices")
    if (not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict)
            or choices[0].get("finish_reason") not in {"stop", "tool_calls"}):
        return None
    value = choices[0].get("message")
    if not isinstance(value, dict) or value.get("role") != "assistant" or value.get("refusal"):
        return None
    return value


def call_ids(value):
    calls = value.get("tool_calls", [])
    if not isinstance(calls, list):
        raise ValueError("Invalid tool call list")
    ids = []
    for call in calls:
        if (not isinstance(call, dict) or call.get("type") != "function"
                or not isinstance(call.get("id"), str) or not 1 <= len(call["id"]) <= 256
                or not isinstance(call.get("function"), dict)
                or not isinstance(call["function"].get("name"), str)
                or not isinstance(call["function"].get("arguments"), str)):
            raise ValueError("Invalid tool call envelope")
        ids.append(call["id"])
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate tool call IDs")
    return ids


def decode(evidence, *, native):
    value = message(evidence)
    if value is None or evidence.get("error") is not None:
        return None, "Provider response was incomplete, refused or failed; no calls were executed."
    try:
        ids = call_ids(value)
        if native:
            if len(ids) != 1:
                raise ValueError("Call exactly one offered function, including a respond function for answers.")
            function = value["tool_calls"][0]["function"]
            return tool_dialogue.proposal({"role": "assistant", "tool_calls": [{"function": {
                "name": function["name"], "arguments": grounding.strict_json(function["arguments"])}}]})
        if ids:
            raise ValueError("The contract phase requires a JSON interpretation, not a tool call.")
        return grounding.strict_json(value["content"]), None
    except (ValueError, KeyError, TypeError, RecursionError):
        return None, "Return one complete JSON interpretation or exactly one valid offered function. No calls were executed."


def history(calls, context):
    items, seen = [], set()
    for turn in tool_dialogue.recorded_turns(calls, context, response_key="choices"):
        value = message({"choices": turn["message"]})
        try:
            ids = call_ids(value) if value is not None else None
            if ids is None or any(identity in seen for identity in ids):
                raise ValueError("Invalid or reused call identity")
        except ValueError:
            items.append({"role": "user", "content": json.dumps({"invalid_provider_turn": turn["result"]}, ensure_ascii=False)})
            continue
        seen.update(ids)
        # Keep provider call IDs and opaque reasoning_details unchanged. Do not
        # replay provider-only metadata as request fields.
        items.append({key: copy.deepcopy(value[key]) for key in
                      ("role", "content", "tool_calls", "reasoning", "reasoning_details") if key in value})
        content = json.dumps(turn["result"], ensure_ascii=False, allow_nan=False)
        if ids:
            items.extend({"role": "tool", "tool_call_id": identity, "content": content} for identity in ids)
        else:
            items.append({"role": "user", "content": content})
    return items
