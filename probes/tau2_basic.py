"""Keep the upstream orchestrator, policy and tools while using CartRemedy's provider."""
import asyncio
import time
from uuid import uuid4

from loguru import logger

from cartremedy.runtime.provider import ModelRequest, OllamaProvider
from tau2.agent.llm_agent import LLMAgent
from tau2.data_model.message import AssistantMessage, MultiToolMessage, ToolCall, ToolMessage


def native_messages(messages):
    names = {}
    result = []
    for message in messages:
        item = {"role": message.role, "content": message.content or ""}
        if isinstance(message, AssistantMessage) and message.tool_calls:
            item["tool_calls"] = []
            for call in message.tool_calls:
                names[call.id] = call.name
                item["tool_calls"].append({
                    "type": "function", "function": {"name": call.name, "arguments": call.arguments},
                })
        if isinstance(message, ToolMessage):
            item["tool_name"] = names[message.id]
        result.append(item)
    return result


def retail_turn(content, calls):
    """Enforce Retail's text/tool envelope without selecting a different tool."""
    if len(calls) > 1:
        return "I need to handle these actions one at a time.", []
    if calls and content.strip():
        if calls[0].name.startswith(("cancel_", "modify_", "return_", "exchange_")):
            return "I need to separate the action review from applying the change. No change was applied.", []
        return "", calls
    return content, calls


class BasicAgent(LLMAgent):
    @property
    def system_prompt(self):
        prompt = super().system_prompt
        if not self.llm_args.get("explicit_turn_contract"):
            return prompt
        return prompt + (
            "\nBefore every response choose exactly one mode. Tool mode sends exactly one native "
            "tool call with empty user-facing text, including for reads and writes. Text mode asks "
            "or answers with no tool calls. Reuse successful facts from prior tool results. "
            "For any write, present the full intended action and wait for the user's explicit "
            "approval in a separate message before issuing a tool call. Report the outcome after "
            "reading the tool result."
        )

    def _generate_next_message(self, message, state):
        state.messages.extend(message.tool_messages if isinstance(message, MultiToolMessage) else [message])
        request = ModelRequest(
            messages=native_messages(state.system_messages + state.messages),
            tools=[tool.openai_schema for tool in self.tools],
            request_id=uuid4().hex, max_output=self.llm_args["max_tokens"],
        )
        start = time.monotonic()
        response = asyncio.run(OllamaProvider(self.llm_args["api_base"], context_window=self.llm_args["num_ctx"]).complete(request))
        content, calls = response.content, response.calls
        if self.llm_args.get("explicit_turn_contract"):
            final_content, final_calls = retail_turn(content, calls)
            if (final_content, final_calls) != (content, calls):
                logger.info("Retail turn contract applied: proposed_calls={}, emitted_calls={}",
                            len(calls), len(final_calls))
            content, calls = final_content, final_calls
        return AssistantMessage(
            role="assistant", content=content or None,
            tool_calls=[ToolCall(id=call.provider_id or uuid4().hex, name=call.name, arguments=call.arguments)
                        for call in calls] or None,
            usage={"prompt_tokens": response.input_tokens, "completion_tokens": response.output_tokens},
            cost=0.0, generation_time_seconds=time.monotonic() - start,
        )


def create_basic_agent(tools, domain_policy, **kwargs):
    return BasicAgent(tools=tools, domain_policy=domain_policy, llm=kwargs["llm"],
                      llm_args=kwargs.get("llm_args"),
                      additional_stop_tool_names=kwargs.get("additional_stop_tool_names", frozenset()))
