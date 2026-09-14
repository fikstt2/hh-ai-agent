from config import Settings
from database import Database
from llm.base import LLMProvider
from llm.errors import LLMConfigurationError
from llm.managed import ManagedLLMProvider
from llm.mistral_keys import MistralKeyManager
from llm.providers.ollama import OllamaProvider
from llm.providers.openai_compatible import OpenAICompatibleProvider
from llm.session import SessionLLMRouter


def create_llm_provider(settings: Settings, database: Database) -> LLMProvider:
    config = settings.llm
    if config.provider == "ollama":
        adapter = OllamaProvider(config.ollama_url)
    elif config.provider == "mistral":
        mistral = MistralKeyManager(config, database)
        fallback_configs = (
            (
                "groq",
                "https://api.groq.com/openai/v1",
                config.groq_api_key,
                config.groq_model,
            ),
            (
                "openrouter",
                "https://openrouter.ai/api/v1",
                config.openrouter_api_key,
                config.openrouter_model,
            ),
            (
                "opencode",
                "https://opencode.ai/zen/v1",
                config.opencode_api_key,
                config.opencode_model,
            ),
        )
        fallbacks = tuple(
            (
                name,
                model,
                ManagedLLMProvider(
                    OpenAICompatibleProvider(url, key, json_mode=False, name=name),
                    database,
                    max_retries=config.max_retries,
                    max_requests_per_day=config.max_requests_per_day,
                ),
            )
            for name, url, key, model in fallback_configs
            if key
        )
        return SessionLLMRouter(mistral, config.model, fallbacks)
    elif config.provider == "openai_compatible":
        adapter = OpenAICompatibleProvider(
            config.openai_compatible_base_url,
            config.openai_compatible_api_key,
            json_mode=config.openai_compatible_json_mode,
        )
    else:
        raise LLMConfigurationError()
    return ManagedLLMProvider(
        adapter,
        database,
        max_retries=config.max_retries,
        max_requests_per_day=config.max_requests_per_day,
    )
