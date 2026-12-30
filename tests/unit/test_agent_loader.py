from unittest.mock import Mock, patch

import pytest

from backend.maa_worker import agent_loader
from backend.models.interface import Agent


def test_failed_connect_reaps_spawned_agent_process(tmp_path):
    worker = Mock()
    worker.context.app_root = tmp_path
    config = Agent(child_exec="python", child_args=["server.py"], embedded=False)
    env = {"PI_CLIENT_MAAFW_VERSION": "v6.0.0"}

    with (
        patch.object(agent_loader, "AgentClient") as client,
        patch.object(agent_loader.subprocess, "Popen") as spawn,
    ):
        client.return_value.connect.return_value = False
        process = spawn.return_value
        process.poll.return_value = None
        with pytest.raises(RuntimeError) as exc:
            agent_loader.load_agents([config], worker, env)

    process.terminate.assert_called_once()
    process.wait.assert_called_once()
    assert env["PI_CLIENT_MAAFW_VERSION"] in str(exc.value)
    assert "AgentServer" in str(exc.value)
