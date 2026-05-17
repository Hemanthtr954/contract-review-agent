import json
import time
from dataclasses import dataclass

from openai import AsyncOpenAI
from tenacity import retry, stop_after_attempt, wait_exponential

from app.config import settings


@dataclass
class LLMResponse:
    content: str
    confidence: float
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int
    model: str


class LLMService:
    def __init__(self):
        self.client = AsyncOpenAI(api_key=settings.openai_api_key)
        self.model = settings.llm_model

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        reraise=True,
    )
    async def extract_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        response_schema: dict,
    ) -> LLMResponse:
        """
        Call the LLM and return structured output with a confidence score.
        The LLM is asked to self-report confidence (0.0-1.0) alongside its answer.
        We then validate it against a second pass for low-confidence items.
        """
        schema_with_confidence = {
            **response_schema,
            "properties": {
                **response_schema.get("properties", {}),
                "confidence": {
                    "type": "number",
                    "description": "Your confidence in the accuracy of this extraction (0.0 = uncertain, 1.0 = certain). Be conservative — flag anything ambiguous.",
                },
            },
            "required": [*response_schema.get("required", []), "confidence"],
        }

        start = time.monotonic()
        response = await self.client.chat.completions.create(
            model=self.model,
            temperature=settings.llm_temperature,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "structured_output",
                        "description": "Return structured extraction result",
                        "parameters": schema_with_confidence,
                    },
                }
            ],
            tool_choice={"type": "function", "function": {"name": "structured_output"}},
        )
        latency_ms = int((time.monotonic() - start) * 1000)

        tool_call = response.choices[0].message.tool_calls[0]
        parsed = json.loads(tool_call.function.arguments)

        confidence = float(parsed.pop("confidence", 0.5))
        usage = response.usage

        return LLMResponse(
            content=json.dumps(parsed),
            confidence=confidence,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            latency_ms=latency_ms,
            model=self.model,
        )

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        reraise=True,
    )
    async def complete(self, system_prompt: str, user_prompt: str) -> LLMResponse:
        """Plain text completion with retry."""
        start = time.monotonic()
        response = await self.client.chat.completions.create(
            model=self.model,
            temperature=settings.llm_temperature,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        )
        latency_ms = int((time.monotonic() - start) * 1000)
        usage = response.usage

        return LLMResponse(
            content=response.choices[0].message.content,
            confidence=1.0,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            latency_ms=latency_ms,
            model=self.model,
        )


llm_service = LLMService()
