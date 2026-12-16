import asyncio

import pytest

from cartremedy.tools import read_store_hours, load_skill


def test_allowlisted_mcp_tool_runs_through_stdio():
    assert asyncio.run(read_store_hours()) == {"hours": "Mon–Sat 09:00–18:00"}


def test_skill_loading_accepts_trusted_names_and_rejects_escape(tmp_path):
    skills = tmp_path / "skills"
    skills.mkdir()
    (skills / "support.md").write_text("Confirm order ownership.")
    secret = tmp_path / "secret.md"
    secret.write_text("invalid source")
    (skills / "escape.md").symlink_to(secret)
    assert load_skill(skills, "support", {"support"}) == "Confirm order ownership."
    for name in ("../secret", "escape", "unknown"):
        with pytest.raises(ValueError):
            load_skill(skills, name, {"support", "escape"})
