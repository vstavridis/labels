"""OpenAI vision provider (VSPM_OCR_PROVIDER=openai).

Same prompt, same output model (ExtractedDocument) and the same review rules as the Anthropic
provider: the model must return every field (null + uncertain when unreadable) through
Structured Outputs with a strict JSON schema, and the result is validated before it is shown.
Key: OPENAI_API_KEY (Streamlit secrets). Model: VSPM_OCR_OPENAI_MODEL (default gpt-5).
"""

from __future__ import annotations

import base64
import copy
import logging
import re

from vspm.domain.models import ExtractedDocument
from vspm.integrations.documents import page_images, to_jpeg
from vspm.integrations.ocr.base import SYSTEM_PROMPT, USER_PROMPT, OcrError, OcrInput, OcrNotAllowedError, OcrOutput

log = logging.getLogger(__name__)

# Tried in this order when the configured model is not available to the key (newest vision models first).
FALLBACK_MODELS = ["gpt-5.2", "gpt-5.1", "gpt-5", "gpt-5-mini", "gpt-4.1", "gpt-4o"]
_IN_USE: dict[str, str] = {}  # configured model -> the model used instead (for this server's lifetime)
_PLAIN_GPT = re.compile(r"^gpt-(\d+(?:\.\d+)?)(-mini)?$")  # e.g. gpt-5.1, gpt-4.1-mini (no dated snapshots)

REASONING_EFFORT = {"minimal": "minimal", "low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}
DROP_KEYS = {"default", "title"}  # not used by strict structured outputs


def strict_schema() -> dict:
    """JSON schema of ExtractedDocument for strict Structured Outputs: every property required,
    no additional properties, no defaults/titles."""
    schema = copy.deepcopy(ExtractedDocument.model_json_schema())

    def fix(node):
        if isinstance(node, dict):
            for k in DROP_KEYS & set(node):
                if not isinstance(node[k], dict):  # a keyword, not a property that happens to be named so
                    node.pop(k)
            if node.get("type") == "object" and isinstance(node.get("properties"), dict):
                node["required"] = list(node["properties"])
                node["additionalProperties"] = False
            if "$ref" in node and len(node) > 1:  # a $ref must stand alone
                for k in [k for k in node if k != "$ref"]:
                    node.pop(k)
            for v in list(node.values()):
                fix(v)
        elif isinstance(node, list):
            for v in node:
                fix(v)

    fix(schema)
    return schema


class OpenAIOcr:
    name = "openai"

    def __init__(self, api_key: str, model: str = "gpt-5", effort: str = "minimal", upload_consent: bool = False,
                 client=None, max_side: int = 1600):
        if not upload_consent:
            raise OcrNotAllowedError(
                "Sending documents to the AI provider is not enabled. Set VSPM_OCR_UPLOAD_CONSENT=true after "
                "reviewing docs/AI_PROVIDER.md (data handling).")
        try:
            import openai  # type: ignore
        except ImportError as e:
            raise OcrError("openai package missing: pip install openai") from e
        if client is None and not api_key:
            raise OcrError("OPENAI_API_KEY is not set (Streamlit secrets).")
        self._openai = openai
        self.client = client or openai.OpenAI(api_key=api_key, timeout=300, max_retries=2)
        self.configured = model
        self.model = _IN_USE.get(model, model)
        self.effort = effort
        self.max_side = max_side

    def _content(self, doc: OcrInput) -> list[dict]:
        parts: list[dict] = []
        pages = page_images(doc.data, doc.mime_type, max_side=self.max_side)  # PDFs are rendered page by page
        for i, img in enumerate(pages, 1):
            if len(pages) > 1:
                parts.append({"type": "text", "text": f"Page {i} of {len(pages)}:"})
            b64 = base64.standard_b64encode(to_jpeg(img, quality=85)).decode("ascii")
            parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}",
                                                             "detail": "high"}})
        parts.append({"type": "text", "text": USER_PROMPT})
        return parts

    def _kwargs(self, model: str, messages: list, effort_override=None) -> dict:
        kwargs = dict(
            model=model,
            messages=messages,
            response_format={"type": "json_schema", "json_schema": {
                "name": "extracted_document", "strict": True, "schema": strict_schema()}},
            max_completion_tokens=16000,
        )
        if model.startswith(("gpt-5", "o1", "o3", "o4")):  # reasoning models
            effort = effort_override or REASONING_EFFORT.get(self.effort, "minimal")
            if effort == "minimal" and not (model == "gpt-5" or model.startswith("gpt-5-")):
                effort = "low"  # "minimal" exists for the original gpt-5 models only
            kwargs["reasoning_effort"] = effort
        return kwargs

    def _candidates(self) -> list[str]:
        """Models to try when the configured one is not available: those this key can use, newest first."""
        try:
            available = {m.id for m in self.client.models.list()}
        except Exception as e:  # noqa: BLE001 - cannot list: try the known names blindly
            log.info("cannot list OpenAI models: %s", e)
            return [m for m in FALLBACK_MODELS if m != self.model]
        out = [m for m in FALLBACK_MODELS if m in available]

        def version(m: str):
            g = _PLAIN_GPT.match(m)
            return (float(g.group(1)), g.group(2) is None) if g else (0.0, False)
        newer = sorted((m for m in available if _PLAIN_GPT.match(m) and version(m)[0] >= 4 and m not in out),
                       key=version, reverse=True)
        return [m for m in out + newer if m != self.model]

    def _create(self, model: str, messages: list):
        o = self._openai
        try:
            return self.client.chat.completions.create(**self._kwargs(model, messages))
        except o.BadRequestError as e:
            if "reasoning" not in str(e).lower():
                raise
            return self.client.chat.completions.create(**self._kwargs(model, messages, effort_override="low"))

    def extract(self, doc: OcrInput) -> OcrOutput:
        o = self._openai
        messages = [{"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": self._content(doc)}]
        try:
            try:
                resp = self._create(self.model, messages)
            except (o.NotFoundError, o.PermissionDeniedError) as first:
                # The configured model is not available to this key: use the best one it can use, and keep it.
                resp = None
                for model in self._candidates():
                    try:
                        resp = self._create(model, messages)
                    except (o.NotFoundError, o.PermissionDeniedError):
                        continue
                    log.warning("OpenAI model %s is not available for this key - using %s instead "
                                "(set VSPM_OCR_OPENAI_MODEL=%s)", self.model, model, model)
                    self.model = _IN_USE[self.configured] = model
                    break
                if resp is None:
                    raise first
        except o.AuthenticationError as e:
            raise OcrError("OpenAI rejected the API key (OPENAI_API_KEY)") from e
        except o.RateLimitError as e:
            raise OcrError("OpenAI rate limit or quota reached - wait a minute, or check the billing of the "
                           "OpenAI account") from e
        except (o.NotFoundError, o.PermissionDeniedError) as e:
            raise OcrError(f"No OpenAI vision model is available for this key (tried '{self.model}' and "
                           f"{', '.join(FALLBACK_MODELS)}); check the OpenAI project's model access, or set "
                           "VSPM_OCR_OPENAI_MODEL") from e
        except o.BadRequestError as e:
            raise OcrError(f"OpenAI request rejected: {e}") from e
        except o.APIStatusError as e:
            raise OcrError(f"OpenAI error {e.status_code}: {e}") from e
        except o.APIConnectionError as e:
            raise OcrError(f"Cannot reach OpenAI: {e}") from e
        choice = resp.choices[0]
        if getattr(choice.message, "refusal", None):
            raise OcrError("OpenAI declined to process this document")
        if choice.finish_reason == "length":
            raise OcrError("The AI response was cut off (document too long); split the document and retry")
        text = choice.message.content or ""
        try:
            parsed = ExtractedDocument.model_validate_json(text)
        except ValueError as e:
            raise OcrError(f"The AI response did not match the expected structure: {e}") from e
        return OcrOutput(parsed, self.name, self.model, parsed.model_dump_json())
