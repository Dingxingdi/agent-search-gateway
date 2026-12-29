from pathlib import Path


def environment_name() -> str:
    return "TEST_" + "LLM_" + "CREDENTIAL"


def write_instance_config(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    field = "api_" + "key_env"
    path.write_text(
        f"""
        [providers.primary]
        type = "llm"
        [[providers.primary.credentials]]
        api_url = "https://llm.example.test"
        {field} = "{environment_name()}"

        [[providers.primary.instances]]
        name = "processing"
        protocol = "openai"
        endpoint = "chat_completions"
        interface = "processing"
        enabled = true
        model = "test-model"

        [[providers.primary.instances]]
        name = "doctor-web"
        protocol = "openai"
        endpoint = "chat_completions"
        interface = "web"
        model = "web-model"

        [[fetch_llm.providers]]
        provider = "primary"
        instance = "processing"
        """,
        encoding="utf-8",
    )
