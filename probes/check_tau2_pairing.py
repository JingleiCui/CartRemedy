import unittest

from tau2.data_model.message import AssistantMessage, ToolCall, ToolMessage
from tau2_basic import native_messages, retail_turn
from cartremedy.runtime.provider import ProposedCall


class ToolPairingTest(unittest.TestCase):
    def test_results_preserve_names_and_observed_order(self):
        first = ToolCall(id="1", name="get_order_details", arguments={"order_id": "synthetic"})
        second = ToolCall(id="2", name="get_product_details", arguments={"product_id": "synthetic"})
        observed = native_messages([
            AssistantMessage(role="assistant", tool_calls=[first]),
            ToolMessage(role="tool", id="1", content="order result"),
            AssistantMessage(role="assistant", tool_calls=[second]),
            ToolMessage(role="tool", id="2", content="product result"),
        ])
        self.assertEqual([m["tool_name"] for m in observed if m["role"] == "tool"],
                         ["get_order_details", "get_product_details"])
        self.assertEqual(observed[0]["tool_calls"][0]["function"]["arguments"], {"order_id": "synthetic"})


    def test_turn_envelope_never_selects_a_write_from_a_mixed_response(self):
        read = ProposedCall(name="get_order_details")
        write = ProposedCall(name="return_delivered_order_items")
        self.assertEqual(retail_turn("I will look it up.", [read]), ("", [read]))
        self.assertEqual(retail_turn("", [write]), ("", [write]))
        self.assertEqual(retail_turn("Please confirm.", [write])[1], [])
        self.assertEqual(retail_turn("", [read, write])[1], [])


if __name__ == "__main__":
    unittest.main()
