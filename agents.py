"""
agents.py - City Assistant agent (LangChain + Groq + OpenWeatherMap + Tavily).

Used by main.py (FastAPI):  from agents import agent
Terminal chat (optional):   python agents.py

Human approval works over HTTP: HumanInTheLoopMiddleware pauses the run before
every tool call and the checkpointer stores the paused state until the user
approves or rejects it (FastAPI: POST /chat/approve, terminal: the prompt below).
"""

import os
from pathlib import Path
from uuid import uuid4

import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain.tools import tool
from langchain_core.runnables import RunnableConfig
from langchain_groq import ChatGroq
from langgraph.checkpoint.memory import InMemorySaver
from tavily import TavilyClient

REQUEST_TIMEOUT_SECONDS = 10


# =========================
# Weather tool
# =========================

@tool
def get_weather(city: str) -> str:
    """Get current weather of a city"""
    response = requests.get(
        "https://api.openweathermap.org/data/2.5/weather",
        params={
            "q": f"{city},IN",
            "appid": os.getenv("OPENWEATHER_API_KEY"),
            "units": "metric",
        },
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    data = response.json()

    if str(data.get("cod")) != "200":
        return f"Error: {data.get('message', 'Could not fetch weather')}"

    temp = data["main"]["temp"]
    desc = data["weather"][0]["description"]
    return f"Weather in {city}: {desc}, {temp}°C"


# =========================
# News tool (Tavily)
# =========================

tavily_client = TavilyClient(api_key=os.getenv("TAVILY_API_KEY"))


@tool
def get_news(city: str) -> str:
    """Get latest news about a city"""
    response = tavily_client.search(
        query=f"latest news in {city}",
        search_depth="basic",
        max_results=3,
    )
    results = response.get("results", [])
    if not results:
        return f"No news found for {city}"

    news_list = []
    for item in results:
        title = item.get("title", "No title")
        url = item.get("url", "")
        snippet = item.get("content", "")
        news_list.append(f"- {title}\n  🔗 {url}\n  📝 {snippet[:100]}...")

    return f"Latest news in {city}:\n\n" + "\n\n".join(news_list)


# =========================
# LLM + agent
# =========================

llm = ChatGroq(model="openai/gpt-oss-120b")

TOOLS = [get_weather, get_news]

agent = create_agent(
    llm,
    tools=TOOLS,
    system_prompt="You are a helpful city assistant.",
    # Pause before EVERY tool call until a human approves or rejects it.
    middleware=[HumanInTheLoopMiddleware(interrupt_on={t.name: True for t in TOOLS})],
    checkpointer=InMemorySaver(),
)


# =========================
# Optional terminal chat (never runs when imported by main.py)
# =========================

def run_cli() -> None:
    from langgraph.types import Command

    config: RunnableConfig = {"configurable": {"thread_id": uuid4().hex}}
    print("City Agent | type exit to quit")

    while True:
        user_input = input("You : ").strip()
        if user_input.lower() == "exit":
            break
        if not user_input:
            continue

        result = agent.invoke({"messages": [{"role": "user", "content": user_input}]}, config)

        while result.get("__interrupt__"):
            decisions = []
            for interrupt in result["__interrupt__"]:
                for request in interrupt.value["action_requests"]:
                    answer = input(
                        f"Agent wants to call '{request['name']}' with {request['args']}. Approve? (yes/no): "
                    )
                    if answer.strip().lower() == "yes":
                        decisions.append({"type": "approve"})
                    else:
                        decisions.append({"type": "reject", "message": "Tool call denied by user."})
            result = agent.invoke(Command(resume={"decisions": decisions}), config)

        print(f"bot: {result['messages'][-1].content}")


if __name__ == "__main__":
    run_cli()
