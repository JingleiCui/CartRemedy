"""Use the CartRemedy candidate selector within the upstream Retail runner."""

from cartremedy.runtime.candidates import candidates
from tau2.agent.llm_agent import LLMAgent
from tau2.data_model.message import UserMessage


class CandidateAgent(LLMAgent):
    def _generate_next_message(self, message, state):
        history = [item.content or "" for item in state.messages if isinstance(item, UserMessage)]
        if isinstance(message, UserMessage):
            history.append(message.content or "")
        if not history:
            return super()._generate_next_message(message, state)
        available = self.tools
        options = [(tool.name, tool.openai_schema["function"].get("description", "")) for tool in available]
        selected = candidates(options, " ".join(history[-3:]))
        # All environment actions remain available to the orchestrator.
        self.tools = [tool for tool in available if tool.name in selected]
        try:
            return super()._generate_next_message(message, state)
        finally:
            self.tools = available


def create_candidate_agent(tools, domain_policy, **kwargs):
    return CandidateAgent(tools=tools, domain_policy=domain_policy, llm=kwargs["llm"],
                          llm_args=kwargs.get("llm_args"),
                          additional_stop_tool_names=kwargs.get("additional_stop_tool_names", frozenset()))


class FullContextAgent(CandidateAgent):
    def _generate_next_message(self, message, state):
        from tau2.data_model.message import ToolMessage

        # Preserve policy, all user turns, and call/result pairs. Reduce older tool payloads
        # only in the model's copy of the trajectory. The evaluator receives the originals.
        original = state.messages
        model_view = []
        for index, entry in enumerate(original):
            if index < len(original) - 4 and isinstance(entry, ToolMessage) and len(entry.content or "") > 1800:
                preview = entry.content[:1500] + "\n[Tool result shortened. Re-query the environment for details.]"
                entry = entry.model_copy(update={"content": preview})
            model_view.append(entry)
        state.messages = model_view
        try:
            return super()._generate_next_message(message, state)
        finally:
            # The base method adds the new message to the working list. Restore the
            # original tool results and append only that new, untransformed input.
            state.messages = original + state.messages[len(original):]


def create_full_agent(tools, domain_policy, **kwargs):
    return FullContextAgent(tools=tools, domain_policy=domain_policy, llm=kwargs["llm"],
                            llm_args=kwargs.get("llm_args"),
                            additional_stop_tool_names=kwargs.get("additional_stop_tool_names", frozenset()))
