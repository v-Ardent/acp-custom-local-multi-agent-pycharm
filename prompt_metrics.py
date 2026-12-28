import json
import logging
from pathlib import Path
from datetime import datetime, timezone
from time import perf_counter
from uuid import uuid4
from typing import Any


METRICS_DIR = Path(__file__).resolve().parent / "prompt_metrics"


class PromptMetrics:
    def __init__(self, session_id: str, prompt: Any):
        self.prompt_id = uuid4().hex
        self.session_id = session_id
        self.prompt = prompt

        self.timestamp = datetime.now(timezone.utc).isoformat()
        self.start_time = perf_counter()

        self.first_token_time = None
        self.first_answer_token_time = None

        self.agents = {}
        self.tool_executions = []
        self.events = []
        self.error = None


    def elapsed(self) -> float:
        return round(perf_counter() - self.start_time, 6)


    def get_agent(self, agent_name: str) -> dict:
        if agent_name not in self.agents:
            self.agents[agent_name] = {
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "time_to_first_token": None,
                "model_calls": 0,
                "thinking": "",
                "answer": "",
                "tool_calls": [],
                "model_usage": [],
            }

        return self.agents[agent_name]


    def record_chunk(self, agent_name: str, chunk: Any) -> None:
        agent = self.get_agent(agent_name)

        reasoning = chunk.additional_kwargs.get("reasoning_content")
        content = chunk.content
        tool_chunks = getattr(chunk, "tool_call_chunks", None)

        has_token = bool(reasoning or content or tool_chunks)

        if has_token:
            if self.first_token_time is None:
                self.first_token_time = self.elapsed()

            if agent["time_to_first_token"] is None:
                agent["time_to_first_token"] = self.elapsed()

        if reasoning:
            agent["thinking"] += str(reasoning)

        if isinstance(content, str) and content:
            agent["answer"] += content

            if agent_name in ("orchestrator", "synthesizer"):
                if self.first_answer_token_time is None:
                    self.first_answer_token_time = self.elapsed()

        usage = getattr(chunk, "usage_metadata", None)

        if usage:
            input_tokens = usage.get("input_tokens", 0) or 0
            output_tokens = usage.get("output_tokens", 0) or 0

            agent["input_tokens"] += input_tokens
            agent["output_tokens"] += output_tokens
            agent["total_tokens"] += input_tokens + output_tokens
            agent["model_calls"] += 1

            agent["model_usage"].append({
                "timestamp_seconds": self.elapsed(),
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": input_tokens + output_tokens,
                "usage_metadata": dict(usage),
                "response_metadata": dict(
                    getattr(chunk, "response_metadata", {}) or {}
                ),
            })


    def record_event(
        self,
        agent_name: str,
        event_type: str,
        data: Any = None,
    ) -> None:
        self.events.append({
            "timestamp_seconds": self.elapsed(),
            "agent": agent_name,
            "event": event_type,
            "data": data,
        })


    def record_tool(
        self,
        agent_name: str,
        tool_name: str,
        arguments: dict,
        result: Any,
        duration: float,
        status: str,
        call_id: str | None = None,
    ) -> None:

        execution = {
            "agent": agent_name,
            "tool_name": tool_name,
            "call_id": call_id,
            "arguments": arguments,
            "result": result,
            "status": status,
            "execution_time_seconds": round(duration, 6),
            "timestamp_seconds": self.elapsed(),
        }

        self.tool_executions.append(execution)
        self.get_agent(agent_name)["tool_calls"].append(execution)

        self.record_event(
            agent_name,
            "tool_execution",
            execution,
        )


    def save(self, final_answer: str = "") -> Path:
        input_tokens = sum(
            agent["input_tokens"]
            for agent in self.agents.values()
        )

        output_tokens = sum(
            agent["output_tokens"]
            for agent in self.agents.values()
        )

        total_execution_time = self.elapsed()

        total_tool_time = sum(
            tool["execution_time_seconds"]
            for tool in self.tool_executions
        )

        report = {
            "prompt_id": self.prompt_id,
            "session_id": self.session_id,
            "timestamp": self.timestamp,
            "prompt": self.prompt,

            "status": "error" if self.error else "completed",
            "error": self.error,

            "metrics": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": input_tokens + output_tokens,

                "time_to_first_token_seconds":
                    self.first_token_time,

                "time_to_first_answer_token_seconds":
                    self.first_answer_token_time,

                "total_execution_time_seconds":
                    total_execution_time,

                "total_tool_execution_time_seconds":
                    round(total_tool_time, 6),

                "total_model_calls": sum(
                    agent["model_calls"]
                    for agent in self.agents.values()
                ),

                "total_tool_calls": len(self.tool_executions),

                "agents_used": list(self.agents.keys()),
            },

            "agents": self.agents,
            "tool_executions": self.tool_executions,
            "events": self.events,
            "final_answer": final_answer,
        }

        METRICS_DIR.mkdir(parents=True, exist_ok=True)

        filename = (
            datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S")
            + f"_{self.prompt_id}.json"
        )

        file_path = METRICS_DIR / filename

        file_path.write_text(
            json.dumps(
                report,
                indent=4,
                ensure_ascii=False,
                default=str,
            ),
            encoding="utf-8",
        )

        logging.info("Prompt metrics saved to %s", file_path)

        return file_path