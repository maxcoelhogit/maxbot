"""Single-pass structured vision calls. Account for the response before parsing it."""
from __future__ import annotations

import json
import logging
import os
from functools import lru_cache

from pydantic import ValidationError

from ai import RULES, _record_response_usage, _usage_value

log = logging.getLogger("moncoes-monitor")


class AnalysisError(RuntimeError):
    """Only safe diagnostics may reach reports. Never include API/body/image text."""
    def __init__(self, reason, *, fatal=False, responded=False, retryable=False):
        super().__init__(reason)
        self.fatal = fatal
        self.responded = responded
        self.retryable = retryable
        self.sent = ()


# Local policy is deterministic. Do not pay for the same description, rule and
# review decision in several different fields. Keep the human-review flag so a
# disagreement between the description/status and flag can still be checked.
REFERENCES = {
    "energy_room_object_removal": "ENERGY_ROOM", "pedestrian_garage_access": "GARAGE_PEDESTRIAN",
    "garage_gate_open": "GARAGE_AUTO_CLOSE_8S", "violence_or_harassment": "VIOLENCE_HARASSMENT",
    "technical_area_access": "TECHNICAL_AREA", "forced_access_attempt": "FORCED_ACCESS",
    "vandalism": "VANDALISM",
}


@lru_cache(maxsize=4)
def response_format(cls):
    # Both output models are flat, required-only Pydantic records.
    schema = cls.model_json_schema()
    props = schema["properties"]
    for derived in ("rule_reference", "reasons"):
        del props[derived]
    for field in props.values():
        field.pop("title", None)
        field.pop("description", None)
    schema.pop("title", None)
    schema.update(required=list(props), additionalProperties=False)
    return {"type": "json_schema", "name": cls.__name__, "strict": True, "schema": schema}


def decode(response, cls):
    """Do not repair fragments, accept refusals as JSON or infer a missing field."""
    status = response.status
    if status == "incomplete":
        reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
        if reason not in ("max_output_tokens", "content_filter"):
            reason = "motivo não informado"
        raise AnalysisError(f"IA / resposta incompleta ({reason})", responded=True)
    if status != "completed":
        code = getattr(getattr(response, "error", None), "code", None)
        if code not in ("server_error", "rate_limit_exceeded", "invalid_prompt",
                        "image_too_large", "invalid_image", "invalid_image_format"):
            code = "sem código"
        raise AnalysisError(f"IA / resposta não concluída ({code})", responded=True,
                            fatal=code == "rate_limit_exceeded")
    for item in response.output:
        if any(part.type == "refusal" for part in (getattr(item, "content", None) or ())):
            raise AnalysisError("IA / resposta recusada", responded=True)
    if not response.output_text:
        raise AnalysisError("IA / resposta vazia", responded=True)
    try:
        payload = json.loads(response.output_text)
    except (TypeError, ValueError):
        raise AnalysisError("IA / JSON inválido", responded=True) from None
    if not isinstance(payload, dict) or set(payload) != set(response_format(cls)["schema"]["required"]):
        raise AnalysisError("IA / campos incompatíveis", responded=True)
    try:
        category = payload["category"]
        reference = RULES.get(REFERENCES.get(category), {}).get("reference")
        payload.update(rule_reference=reference or ("nenhuma" if payload["status"] == "normal"
                                                   else "Revisão visual necessária"),
                       reasons=[payload["description"]])
        result = cls.model_validate(payload, strict=True)
    except (TypeError, ValidationError):
        raise AnalysisError("IA / valores incompatíveis", responded=True) from None
    return result


def request(client, cls, *, model, stage, instructions, content, effort, limit):
    try:
        response = client.responses.create(
            model=model, store=False, text={"format": response_format(cls)},
            input=[{"role": "system", "content": instructions}, {"role": "user", "content": content}],
            reasoning={"effort": effort}, max_output_tokens=limit,
            service_tier=os.getenv("MONCOES_AI_SERVICE_TIER", "default"),
            prompt_cache_key=os.getenv("MONCOES_AI_CACHE_KEY", "moncoes-ai-monitor"))
    except Exception as exc:
        code = getattr(exc, "status_code", None)
        reason = f"HTTP {code}" if isinstance(code, int) else type(exc).__name__
        detail = getattr(exc, "code", None)
        if detail in ("invalid_json_schema", "unsupported_parameter", "unsupported_value",
                      "model_not_found", "rate_limit_exceeded", "insufficient_quota",
                      "context_length_exceeded", "invalid_api_key"):
            reason += f" ({detail})"
        raise AnalysisError("IA / " + reason, fatal=code in (401, 403, 429),
                            retryable=code in (500, 502, 503, 504)) from None
    _record_response_usage(response, stage, model)
    try:
        return decode(response, cls)
    except AnalysisError as error:
        usage = getattr(response, "usage", None)
        log.warning("%s | %s | entrada=%d saída=%d raciocínio=%d limite=%d",
                    stage, error, _usage_value(usage, "input_tokens"),
                    _usage_value(usage, "output_tokens"),
                    _usage_value(getattr(usage, "output_tokens_details", None), "reasoning_tokens"), limit)
        raise
    except Exception:
        raise AnalysisError("IA / estrutura de retorno inesperada", responded=True) from None
