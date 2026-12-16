"""Evaluator-only positive and negative control. Never imported by an Agent."""
import json

from tau2.data_model.message import AssistantMessage, ToolCall
from tau2.domains.retail.environment import get_environment, get_tasks
from tau2.evaluator.evaluator_env import EnvironmentEvaluator


def run(task_id):
    from loguru import logger
    logger.disable("tau2")
    task = next(item for item in get_tasks("train") if item.id == task_id)
    initial = task.initial_state
    kwargs = dict(initialization_data=initial.initialization_data if initial else None,
                  initialization_actions=initial.initialization_actions if initial else None,
                  message_history=list(initial.message_history or []) if initial else [])
    env = get_environment()
    env.set_state(**kwargs)
    trajectory = list(kwargs["message_history"])
    actions = task.evaluation_criteria.actions or []
    for index, action in enumerate(actions):
        assert action.requestor == "assistant", "Control expects Retail assistant actions"
        call = ToolCall(id=f"oracle-{index}", name=action.name, arguments=action.arguments)
        result = env.get_response(call)
        if result.error:
            raise RuntimeError(f"Oracle tool failed at position {index}: {call.name}")
        trajectory.extend([AssistantMessage(role="assistant", tool_calls=[call]), result])
    positive = EnvironmentEvaluator.calculate_reward(get_environment, task, trajectory)
    negative = EnvironmentEvaluator.calculate_reward(get_environment, task, kwargs["message_history"])
    print(json.dumps({"task_id": task_id, "steps": len(actions), "positive_db_match": positive.db_check.db_match,
                      "negative_db_match": negative.db_check.db_match, "model_calls": 0}))
    assert positive.db_check.db_match and not negative.db_check.db_match
