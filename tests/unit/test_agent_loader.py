import subprocess
import sys
from unittest.mock import Mock, patch

import pytest

from backend.maa_worker import agent_loader
from backend.models.interface import Agent

# conftest 会在测试运行时把 sys.executable 改为临时目录下的 mwu.exe。
_PYTHON = sys.executable


def test_failed_connect_reaps_spawned_agent_process(tmp_path):
    worker = Mock()
    worker.context.app_root = tmp_path
    config = Agent(child_exec="python", child_args=["server.py"], embedded=False)
    env = {"PI_CLIENT_MAAFW_VERSION": "v6.0.0"}

    # 子进程等待读取 stdin；即使断言失败，退出 with 时关闭管道也会让它退出。
    with (
        subprocess.Popen(
            [_PYTHON, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
        ) as process,
        patch.object(agent_loader, "AgentClient") as client,
        patch.object(agent_loader.subprocess, "Popen", return_value=process),
    ):
        client.return_value.connect.return_value = False
        with pytest.raises(RuntimeError) as exc:
            agent_loader.load_agents([config], worker, env)

        assert process.poll() is not None
        assert env["PI_CLIENT_MAAFW_VERSION"] in str(exc.value)
