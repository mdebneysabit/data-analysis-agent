"""One-time setup: create (or update) the Managed Agents environment and agent.

Run once, and again whenever the prompt or tools change:

    cd backend && ../.venv/bin/python -m agent.setup_agent

The IDs go to backend/agent/agent_ids.json; the web app reads them and only creates sessions.
Never call agents.create() in the request path.

All five tools are custom tools: Anthropic runs the agent loop, and our backend runs every tool,
so the warehouse is never exposed to the internet and database credentials never leave this
machine. The built-in agent toolset (bash, files, web) is not enabled.
"""
from __future__ import annotations

import json

import anthropic

from app.config import AGENT_IDS_FILE, settings
from tools.schemas import tool_definitions

from .prompts import SYSTEM_PROMPT

AGENT_NAME = "Data Analysis Agent (MVP)"


def agent_config() -> dict:
    return {
        "name": AGENT_NAME,
        "model": {"id": settings.model, "effort": settings.effort},
        "system": SYSTEM_PROMPT,
        "tools": tool_definitions(),
        "description": "Answers sales questions with guarded SQL over the demo warehouse.",
        "metadata": {"app": "data-analysis-agent", "phase": "mvp"},
    }


def main() -> None:
    client = anthropic.Anthropic()
    ids = json.loads(AGENT_IDS_FILE.read_text()) if AGENT_IDS_FILE.exists() else {}

    if not ids.get("environment_id"):
        env = client.beta.environments.create(
            name="data-analysis-agent-env",
            # No outbound network: the agent needs none, since every tool runs on our side.
            config={"type": "cloud", "networking": {"type": "limited"}},
        )
        ids["environment_id"] = env.id
        print("created environment", env.id)

    config = agent_config()
    if ids.get("agent_id"):
        agent = client.beta.agents.update(ids["agent_id"], version=ids["agent_version"], **config)
        print(f"updated agent {agent.id} -> version {agent.version}")
    else:
        agent = client.beta.agents.create(**config)
        print(f"created agent {agent.id} version {agent.version}")
    ids["agent_id"], ids["agent_version"] = agent.id, agent.version

    AGENT_IDS_FILE.write_text(json.dumps(ids, indent=2) + "\n")
    print("saved", AGENT_IDS_FILE)


if __name__ == "__main__":
    main()
