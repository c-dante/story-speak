import json

import httpx


# Talks to any OpenAI-compatible server (llama-server, Ollama, LM Studio) with schema-constrained output. Passes that
# label and summarize run at temperature 0, so the same input gives the same answer; prose wants more.
class ChatClient:
    def __init__(self, base_url: str, model: str, timeout: float = 600, temperature: float = 0):
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self.timeout = timeout
        self.temperature = temperature

    def complete_json(self, system: str, user: str, schema: dict) -> dict:
        response_format = {"type": "json_schema", "json_schema": {"name": "result", "strict": True, "schema": schema}}
        response = self._complete(system, user, {"response_format": response_format})
        try:
            return json.loads(response)
        except Exception as e:
            print(f"  JSON error: {e} with response: {response}")
            raise e

    # Free text, for prose: a JSON string makes a writer escape every quote and line break, and it ends early. prefill
    # starts the reply, so the model carries on from it; only what it adds is returned (llama-server echoes the prefill).
    # temperature overrides the client's for this one request; generation ends at any of stop. An empty system sends no
    # system message at all.
    def complete_text(self, system: str, user: str, max_tokens: int, prefill: str = "", temperature: float | None = None,
                      stop: list[str] | None = None) -> str:
        options = {"max_tokens": max_tokens, **({"temperature": temperature} if temperature is not None else {}),
                   **({"stop": stop} if stop else {})}
        reply = self._complete(system, user, options, prefill)
        for start in (prefill, prefill.rstrip()):
            if start and reply.startswith(start):
                return reply[len(start):]
        return reply

    def _complete(self, system: str, user: str, options: dict, prefill: str = "") -> str:
        messages = [*([{"role": "system", "content": system}] if system else []), {"role": "user", "content": user}]
        if prefill:
            messages.append({"role": "assistant", "content": prefill})
        payload = {"model": self.model, "temperature": self.temperature, "messages": messages, **options}
        try:
            response = httpx.post(self.url, json=payload, timeout=self.timeout)
        except httpx.ConnectError:
            raise SystemExit(f"No model service at {self.url}. Start llama-server or pass --llm-url.")
        if response.status_code != 200:
            raise SystemExit(f"Model service at {self.url} returned {response.status_code}: {response.text[:500]}")
        return response.json()["choices"][0]["message"]["content"]
