"""Restricted ACP form translation. Tool permissions never enter this path."""

import re

from .backend import question_text, tool_question


def parse_form(params):
    if (
        not isinstance(params, dict)
        or params.get("mode") != "form"
        or params.keys() - {"sessionId", "toolCallId", "mode", "message", "requestedSchema"}
        or not question_text(params.get("message", ""), optional=True)
    ):
        return None
    schema = params.get("requestedSchema")
    if (
        not isinstance(schema, dict)
        or schema.get("type") != "object"
        or schema.keys() - {"type", "properties", "required", "additionalProperties", "$schema"}
    ):
        return None
    props = schema.get("properties")
    if not isinstance(props, dict) or not 1 <= len(props) <= 64:
        return None
    keys = [k for k in props if isinstance(k, str) and re.fullmatch(r"q[0-9]{1,3}", k)]
    required = schema.get("required", [])
    if (
        not 1 <= len(keys) <= 32
        or set(props) - set(keys) - {k + "_other" for k in keys}
        or not isinstance(required, list)
        or any(k not in keys for k in required)
    ):
        return None
    questions, fields = [], []
    for key in sorted(keys, key=lambda k: int(k[1:])):
        field = props[key]
        if (
            not isinstance(field, dict)
            or field.get("type") not in ("string", "array")
            or field.keys()
            - {"type", "title", "description", "oneOf", "anyOf", "items", "minItems", "uniqueItems"}
            or not question_text(field.get("description", ""), optional=True)
        ):
            return None
        multi = field["type"] == "array"
        spec = field.get("items") if multi else field
        if not isinstance(spec, dict) or ("oneOf" in spec and "anyOf" in spec):
            return None
        if multi and (spec.keys() - {"type", "oneOf", "anyOf"} or spec.get("type", "string") != "string"):
            return None
        choices = spec.get("oneOf", spec.get("anyOf", []))
        if not isinstance(choices, list) or len(choices) > 256:
            return None
        other = key + "_other"
        if other in props:
            extra = props[other]
            if (
                not isinstance(extra, dict)
                or extra.get("type") != "string"
                or extra.keys() - {"type", "title", "description"}
                or not all(question_text(extra.get(k, ""), optional=True) for k in ("title", "description"))
            ):
                return None
        mapping, labels = {}, []
        for c in choices:
            if (
                not isinstance(c, dict)
                or c.keys() - {"const", "title", "description", "type"}
                or not question_text(c.get("const"))
                or c["const"] in mapping.values()
            ):
                return None
            label = c.get("title", c["const"])
            if not question_text(label):
                return None
            mapping[label] = c["const"]
            labels.append({"label": label, "description": c.get("description", "")})
        q = tool_question(
            {"question": field.get("title"), "options": labels},
            multiple=multi,
            free_text=other in props or (not choices and not multi),
        )
        if not q:
            return None
        questions.append(q)
        fields.append((key, multi, mapping))

    def encode(answers):
        result = {}
        for (key, multi, mapping), values in zip(fields, answers):
            if not mapping:
                result[key] = values[0]
            elif all(v in mapping for v in values):
                result[key] = [mapping[v] for v in values] if multi else mapping[values[0]]
            else:
                result[key + "_other"] = values[0]
        return result

    return questions, encode
