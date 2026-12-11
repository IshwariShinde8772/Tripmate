import os 
import certifi
from dotenv import load_dotenv

load_dotenv()

os.environ["SSL_CERT_FILE"] = certifi.where()
os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()

from typing import TypedDict, Annotated
import operator
import uuid
import asyncio
import psycopg
from psycopg.rows import dict_row

from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.postgres import PostgresSaver
from langchain_core.messages import (
    AnyMessage,
    HumanMessage,
    AIMessage,
    SystemMessage,
)
from langchain_groq import ChatGroq
from tools.flight_tool import search_flights
from mcp_client import (
    tavily_mcp_search,
    extract_destination,
    forecast_mcp_search,
    weather_mcp_search,
)


def get_database_url():
    database_url = os.getenv("DATABASE_URL")

    if not database_url:
        raise ValueError(
            "DATABASE_URL is missing. Please add your Render PostgreSQL External Database URL to .env"
        )

    if "sslmode=" not in database_url:
        separator = "&" if "?" in database_url else "?"
        database_url = f"{database_url}{separator}sslmode=require"

    return database_url


GROQ_API_KEY = os.getenv("GROQ_API_KEY")
if not GROQ_API_KEY:
    raise ValueError("GROQ_API_KEY is missing. Please add it to your .env file.")


# =========================
# LLM
# =========================

llm = ChatGroq(
    model="qwen/qwen3.8-27b",
    max_tokens=900,
    api_key=GROQ_API_KEY
)

itinerary_llm = ChatGroq(
    model="openai/gpt-oss-120b",
    max_tokens=500,
    reasoning_effort="low",
    reasoning_format="hidden",
    api_key=GROQ_API_KEY
)


# =========================
# State
# =========================

class TravelState(TypedDict):
    messages: Annotated[list[AnyMessage], operator.add]
    user_query: str
    flight_results: str
    hotel_results: str
    itinerary: str
    llm_calls: int
    weather_results: str


# Flight Agent
def flight_agent(state: TravelState):
    flight_data = search_flights(state["user_query"], limit=3)

    return {
        "flight_results": flight_data,
        "messages": [AIMessage(content="Flight search completed.")]
    }





# =========================
# Hotel Agent
# =========================

def hotel_agent(state: TravelState):
    query = f"Best hotels for {state['user_query']}"
    # hotel_results = tavily_search(query)
    hotel_results = asyncio.run(tavily_mcp_search(query))

    return {
        "hotel_results": hotel_results,
        "messages": [
            AIMessage(content="Hotel information fetched.")
        ]
    }




# =========================
# Weather Agent
# =========================

def weather_agent(state: TravelState):

    city = extract_destination(state["user_query"])

    weather_data = asyncio.run(
        weather_mcp_search(city)
    )

    forecast_data = asyncio.run(
        forecast_mcp_search(city)
    )

    return {
        "weather_results": f"""
        Current Weather:
        {weather_data}

        Forecast:
        {forecast_data}
        """,
        "messages": [
            AIMessage(
                content="Weather information fetched"
            )
        ],
        "llm_calls": state.get("llm_calls", 0) + 1
    }




# =========================
# Itinerary Agent
# =========================

def itinerary_agent(state: TravelState):
    facts_prompt = f"""
Write only these four concise Markdown sections:
## Trip Summary
## Flight Information
## Hotel Suggestions
## Weather Information

User Query:
{state['user_query']}

Flight Results:
{state['flight_results']}

Hotel Results:
{state['hotel_results']}

Weather Results:
{state['weather_results']}

Write one short paragraph under each heading. Do not use bullets, numbered
lists, or tables. Keep the summary to destination, duration, and traveler
details from the request; never mention tool failures there. Keep flight
status and any search failure only under Flight Information. Summarize up to
three returned flight options with airline, flight number, route, and schedule
when available. AviationStack provides live flight status, not ticket prices.
State when data is unavailable. Use only supplied facts and do not invent
prices. Do not write an itinerary, recommendations, or budget.
"""

    facts = llm.bind(max_tokens=300).invoke([
        SystemMessage(
            content=(
                "You summarize supplied travel facts in short paragraphs only. "
                "Do not use bullets or invent live availability, prices, or weather."
            )
        ),
        HumanMessage(content=facts_prompt)
    ])

    itinerary_prompt = f"""
Write only the remaining final-plan sections in concise Markdown:
## Day-by-Day Itinerary
## Final Recommendations

User request:
{state['user_query']}

Verified trip facts:
{facts.content}

For every requested day, include one heading followed by exactly one short
paragraph of no more than 40 words. Cover morning, afternoon, and evening in
that paragraph, separated by semicolons. Include every day; if space is tight,
shorten each paragraph rather than omitting later days. Do not repeat the
summary, flights, hotels, or weather sections. Write Final Recommendations as
one short paragraph containing only the 2-3 most useful tips. Use paragraphs
only throughout: no bullets, numbered lists, or tables. Finish both sections.
"""

    itinerary = itinerary_llm.invoke([
        SystemMessage(
            content=(
                "You are a practical travel itinerary planner. Write concise "
                "paragraphs only and include every requested day and both sections."
            )
        ),
        HumanMessage(content=itinerary_prompt)
    ])
    itinerary_text = itinerary.content.strip()
    if not itinerary_text:
        raise RuntimeError("Itinerary model returned an empty response.")
    if (
        "day-by-day itinerary" not in itinerary_text.lower()
        or "final recommendations" not in itinerary_text.lower()
    ):
        raise RuntimeError("Itinerary model omitted a required section.")

    budget_prompt = f"""
Write only the ## Estimated Budget heading and one concise paragraph.

User request:
{state['user_query']}

Verified trip facts:
{facts.content}

Give a plausible estimated total and brief cost breakdown in prose, using a
clearly named currency. State the assumptions behind the estimate. Exclude
airfare if no fare data was supplied and say so. Label all amounts as
estimates, never as live prices. Do not use bullets, lists, or a table.
"""

    budget = itinerary_llm.bind(max_tokens=150).invoke([
        SystemMessage(
            content=(
                "You provide transparent travel-budget estimates in one short "
                "paragraph. Never present estimates as live prices."
            )
        ),
        HumanMessage(content=budget_prompt)
    ])
    budget_text = budget.content.strip()
    if not budget_text:
        raise RuntimeError("Budget model returned an empty response.")
    if not budget_text.lower().startswith("## estimated budget"):
        budget_text = f"## Estimated Budget\n\n{budget_text}"

    complete_plan = "\n\n".join(
        part.strip()
        for part in (facts.content, itinerary_text, budget_text)
        if part and part.strip()
    )

    return {
        "itinerary": complete_plan,
        "messages": [facts, itinerary, budget],
        "llm_calls": state.get("llm_calls", 0) + 3
    }



# =========================
# Final Response Agent
# =========================

def final_agent(state: TravelState):
    return {
        "messages": [AIMessage(content=state["itinerary"])]
    }


# =========================
# Build Graph
# =========================

graph = StateGraph(TravelState)

graph.add_node("flight_agent", flight_agent)
graph.add_node("hotel_agent", hotel_agent)
graph.add_node("weather_agent", weather_agent)
graph.add_node("itinerary_agent", itinerary_agent)
graph.add_node("final_agent", final_agent)

graph.add_edge(START, "flight_agent")
graph.add_edge("flight_agent", "hotel_agent")
graph.add_edge("hotel_agent", "weather_agent")
graph.add_edge("weather_agent", "itinerary_agent")
graph.add_edge("itinerary_agent", "final_agent")
graph.add_edge("final_agent", END)


# =========================
# PostgreSQL Checkpointer
# =========================
DATABASE_URL = get_database_url()

_conn = psycopg.connect(
    DATABASE_URL,
    autocommit=True,
    row_factory=dict_row
)

checkpointer = PostgresSaver(_conn)
checkpointer.setup()

travel_graph = graph.compile(checkpointer=checkpointer)



# =========================
# Function for FastAPI
# =========================

def run_travel_agent(user_input: str, thread_id: str | None = None):
    if not thread_id:
        thread_id = f"user_{uuid.uuid4().hex}"

    config = {
        "configurable": {
            "thread_id": thread_id
        }
    }

    result = travel_graph.invoke(
        {
            "messages": [
                HumanMessage(content=user_input)
            ],
            "user_query": user_input,
            "flight_results": "",
            "hotel_results": "",
            "weather_results": "",
            "itinerary": "",
            "llm_calls": 0
        },
        config=config
    )

    final_answer = result.get("itinerary", "").strip()
    if not final_answer:
        raise RuntimeError("Travel workflow returned an empty itinerary.")

    return {
        "thread_id": thread_id,
        "answer": final_answer,
        "flight_results": result.get("flight_results", ""),
        "hotel_results": result.get("hotel_results", ""),
        "weather_results": result.get("weather_results", ""),
        "itinerary": result.get("itinerary", ""),
        "llm_calls": result.get("llm_calls", 0),
    }