from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
COMPOSE = (ROOT / "docker-compose.yml").read_text()
README = (ROOT / "README.md").read_text()
FRONTEND_DOCKERFILE = (ROOT / "frontend" / "Dockerfile").read_text()


def test_compose_never_overrides_what_backend_env_chose():
    """`${X:-}` puts an empty or default value in the container, which beats backend/.env."""
    lines = [line.strip() for line in COMPOSE.splitlines()]
    for name in (
        "API_PROVIDER",
        "MODEL_NAME",
        "WORKER_MODEL_NAME",
        "VISION_MODEL_NAME",
        "OLLAMA_BASE_URL",
        "LMSTUDIO_BASE_URL",
        "LMSTUDIO_API_KEY",
        "API_KEY",
    ):
        assert f"- {name}" in lines, name
        assert not any(line.startswith(f"- {name}=") for line in lines), name


def test_compose_cors_default_allows_both_localhost_spellings():
    assert ("CORS_ALLOW_ORIGINS=${CORS_ALLOW_ORIGINS:-http://localhost:3000,http://127.0.0.1:3000}") in COMPOSE


def test_frontend_api_url_is_passed_to_next_build():
    compose_build_args = "NEXT_PUBLIC_API_URL: ${NEXT_PUBLIC_API_URL:-http://localhost:8000}"
    assert compose_build_args in COMPOSE
    assert "ARG NEXT_PUBLIC_API_URL=http://localhost:8000" in FRONTEND_DOCKERFILE
    assert FRONTEND_DOCKERFILE.index("ENV NEXT_PUBLIC_API_URL=") < FRONTEND_DOCKERFILE.index("RUN pnpm run build")


def test_manual_source_setup_uses_two_root_relative_terminals():
    assert "In one terminal, from the repository root:" in README
    assert "In a second terminal, also from the repository root:" in README
    assert "cd frontend && pnpm install && pnpm dev" in README


def test_ollama_url_docs_distinguish_container_and_host_install_defaults():
    ollama_row = next(line for line in README.splitlines() if "| `OLLAMA_BASE_URL` |" in line)
    assert "Container:" in ollama_row
    assert "http://127.0.0.1:11434" in ollama_row
    assert "`host.docker.internal` is for a backend running in Docker" in ollama_row
