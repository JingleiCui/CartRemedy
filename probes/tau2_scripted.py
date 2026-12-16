"""Task 0 development-only caller, using only the public user scenario."""
import re

from tau2.data_model.message import UserMessage
from tau2.user.user_simulator import UserSimulator


class ScriptedExchangeUser(UserSimulator):
    def _generate_next_message(self, message, state):
        turns = sum(isinstance(item, UserMessage) for item in state.messages)
        content = (message.content or "").lower()
        if turns == 0:
            response = ("I am Yusuf Rossi, ZIP 19122. I don't remember my email. "
                        "For order #W2378156, exchange the keyboard for clicky, full size, RGB, "
                        "or no backlight if RGB is unavailable. Exchange the thermostat for "
                        "the Google Home-compatible version.")
        elif "you are being transferred" in content or re.search(r"\bexchange (?:has been|is now) (?:requested|submitted|processed)\b", content):
            return UserMessage(role="user", content="###STOP###", cost=0.0)
        elif re.search(r"\b(confirm|proceed|approve)\b", content) and all(
            word in content for word in ("keyboard", "thermostat", "clicky", "google")
        ):
            response = "Yes, I confirm those two exchange selections."
        else:
            response = ("Please continue with both requested items. I can confirm once you show "
                        "the full selections and payment details.")
        return UserMessage(role="user", content=response, cost=0.0)
