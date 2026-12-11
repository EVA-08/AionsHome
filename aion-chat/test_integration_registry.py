"""Pure-local integration readiness registry (#40).

Every assertion drives the public ``integration_statuses`` function with an
explicit config snapshot, secret getter and data/source/home roots. The module
must never open a socket, start a subprocess, or import an optional heavy
dependency; a test patches both socket and subprocess to explode while all
default-enabled integrations are evaluated.
"""

from __future__ import annotations

import json
import socket
import subprocess

import pytest


EXPECTED_IDS = {
    "dashscope_asr",
    "minimax_tts",
    "elevenlabs",
    "expressive_voice",
    "codex_image",
    "flowwall_image",
    "lyria_song",
    "tavily",
    "location",
    "fund",
    "netease",
    "xhs",
    "taobao",
    "luckin",
    "home_assistant_control",
    "home_assistant_events",
    "ai_town_mcp",
    "lounge_mcp",
    "lounge_receptions",
    "qq",
    "wechat_webhook",
    "wechat_openclaw",
    "ipwho_is",
}


def default_config() -> dict:
    import config_store

    return config_store.ConfigFileModel(schema_version=1).model_dump()


def evaluate(tmp_path, config, *, secrets=None, find_spec=None, which=None):
    import integration_registry

    secret_values = secrets or {}
    kwargs = dict(
        config_snapshot=config,
        get_secret=lambda name: secret_values.get(name, ""),
        data_root=tmp_path / "data",
        source_dir=tmp_path / "aion-chat",
        home_dir=tmp_path / "home",
    )
    if find_spec is not None:
        kwargs["find_spec"] = find_spec
    if which is not None:
        kwargs["which"] = which
    return integration_registry.integration_statuses(**kwargs)


def test_registry_covers_every_optional_adapter_and_exact_shape(tmp_path):
    statuses = evaluate(tmp_path, default_config())

    assert set(statuses) == EXPECTED_IDS
    for status in statuses.values():
        assert set(status) == {"enabled", "ready", "reason"}
        assert isinstance(status["enabled"], bool)
        assert isinstance(status["ready"], bool)
        assert isinstance(status["reason"], str)


def test_disabled_integration_is_never_ready_and_reason_is_exactly_off(tmp_path):
    config = default_config()
    config["integrations"]["location"]["enabled"] = True
    statuses = evaluate(tmp_path, config)

    # Every optional adapter ships disabled; enabling one is explicit.
    assert statuses["location"]["enabled"] is True
    for integration_id, status in statuses.items():
        if not status["enabled"]:
            assert status["ready"] is False, integration_id
            assert status["reason"] == "未开启", integration_id

    # The disabled set still includes the preset defaults from the store.
    assert statuses["minimax_tts"]["reason"] == "未开启"
    assert statuses["tavily"]["enabled"] is True  # default enabled in the schema
    assert statuses["tavily"]["reason"] == "缺少Tavily API Key"


def test_missing_secret_and_enabled_integration_is_not_ready(tmp_path):
    config = default_config()
    config["integrations"]["location"]["enabled"] = True

    status = evaluate(tmp_path, config)["location"]

    assert status["enabled"] is True
    assert status["ready"] is False
    assert status["reason"] == "缺少高德 API Key"


def test_missing_config_is_named_before_the_secret(tmp_path):
    config = default_config()
    config["integrations"]["home_assistant"]["control_enabled"] = True

    status = evaluate(tmp_path, config)["home_assistant_control"]
    assert status["reason"] == "缺少配置：Home Assistant 地址"

    config["integrations"]["home_assistant"]["url"] = "http://ha.invalid:8123"
    status = evaluate(tmp_path, config)["home_assistant_control"]
    assert status["reason"] == "缺少Home Assistant Token"


def test_home_assistant_control_is_ready_when_url_and_token_exist(tmp_path):
    config = default_config()
    config["integrations"]["home_assistant"]["control_enabled"] = True
    config["integrations"]["home_assistant"]["url"] = "http://ha.invalid:8123"

    status = evaluate(
        tmp_path,
        config,
        secrets={"integrations.home_assistant.token": "HA_TOKEN_VALUE"},
    )["home_assistant_control"]

    assert status == {"enabled": True, "ready": True, "reason": ""}


def test_missing_python_module_reason(tmp_path):
    config = default_config()
    config["integrations"]["fund"]["enabled"] = True

    status = evaluate(
        tmp_path, config, find_spec=lambda name: None if name == "akshare" else object()
    )["fund"]

    assert status["reason"] == "未找到 Python 模块：akshare"


def test_missing_binary_then_missing_file_reasons(tmp_path):
    config = default_config()
    config["integrations"]["xhs"]["enabled"] = True
    secrets = {"integrations.xhs.cookie": "COOKIE_VALUE"}

    status = evaluate(tmp_path, config, secrets=secrets, which=lambda name: None)["xhs"]
    assert status["reason"] == "未找到本地命令：node"

    status = evaluate(
        tmp_path, config, secrets=secrets, which=lambda name: "/usr/bin/node"
    )["xhs"]
    assert status["reason"] == "未找到文件：xhs_lite_worker_runner.mjs"

    runner = tmp_path / "aion-chat" / "xhs_lite_worker_runner.mjs"
    runner.parent.mkdir(parents=True)
    runner.write_text("// worker", encoding="utf-8")
    status = evaluate(
        tmp_path, config, secrets=secrets, which=lambda name: "/usr/bin/node"
    )["xhs"]
    assert status == {"enabled": True, "ready": True, "reason": ""}


def test_missing_directory_reason_for_openclaw_home(tmp_path):
    config = default_config()
    wechat = config["integrations"]["wechat"]
    wechat["openclaw_enabled"] = True
    wechat["openclaw_home"] = str(tmp_path / "missing-openclaw")

    status = evaluate(tmp_path, config)["wechat_openclaw"]
    assert status["reason"] == "未找到目录：OpenClaw 目录"


def test_shared_integrations_split_into_independent_state_items(tmp_path):
    config = default_config()
    ha = config["integrations"]["home_assistant"]
    ha["url"] = "http://ha.invalid:8123"
    ha["control_enabled"] = True
    ha["events_enabled"] = False
    wechat = config["integrations"]["wechat"]
    wechat["webhook_enabled"] = True
    wechat["openclaw_enabled"] = False
    eleven = config["integrations"]["elevenlabs"]
    eleven["enabled"] = True
    eleven["expressive_voice_enabled"] = False

    statuses = evaluate(tmp_path, config)

    assert statuses["home_assistant_control"]["enabled"] is True
    assert statuses["home_assistant_events"]["enabled"] is False
    assert statuses["wechat_webhook"]["enabled"] is True
    assert statuses["wechat_openclaw"]["enabled"] is False
    assert statuses["elevenlabs"]["enabled"] is True
    assert statuses["expressive_voice"]["enabled"] is False


def test_wechat_webhook_and_openclaw_use_split_switches(tmp_path):
    config = default_config()
    wechat = config["integrations"]["wechat"]
    wechat["webhook_enabled"] = True
    wechat["openclaw_enabled"] = True

    statuses = evaluate(tmp_path, config)
    assert statuses["wechat_webhook"]["enabled"] is True
    assert statuses["wechat_openclaw"]["enabled"] is True
    assert statuses["wechat_webhook"]["reason"] == "缺少配置：微信 Webhook 地址"
    assert statuses["wechat_openclaw"]["reason"] == "缺少配置：OpenClaw 目录"

    # The legacy enabled/transport pair no longer decides readiness.
    legacy = default_config()
    legacy["integrations"]["wechat"]["enabled"] = True
    legacy["integrations"]["wechat"]["transport"] = "webhook"
    legacy_statuses = evaluate(tmp_path, legacy)
    assert legacy_statuses["wechat_webhook"]["enabled"] is False
    assert legacy_statuses["wechat_openclaw"]["enabled"] is False


def test_wechat_webhook_needs_url_and_token(tmp_path):
    config = default_config()
    wechat = config["integrations"]["wechat"]
    wechat["webhook_enabled"] = True

    status = evaluate(tmp_path, config)["wechat_webhook"]
    assert status["reason"] == "缺少配置：微信 Webhook 地址"

    wechat["webhook_url"] = "http://wechat.invalid/hook"
    status = evaluate(tmp_path, config)["wechat_webhook"]
    assert status["reason"] == "缺少微信 Webhook Token"

    status = evaluate(
        tmp_path,
        config,
        secrets={"wechat_bridge_webhook_token": "WEBHOOK_TOKEN"},
    )["wechat_webhook"]
    assert status == {"enabled": True, "ready": True, "reason": ""}


def test_taobao_accepts_a_configured_node_and_script_without_path_lookup(tmp_path):
    config = default_config()
    taobao = config["integrations"]["taobao"]
    taobao["enabled"] = True
    node = tmp_path / "node" / "node.exe"
    script = tmp_path / "taobao" / "cli-rpc.js"
    node.parent.mkdir(parents=True)
    script.parent.mkdir(parents=True)
    node.write_text("", encoding="utf-8")
    script.write_text("// cli", encoding="utf-8")
    taobao["cli"] = {"node": str(node), "script": str(script)}

    status = evaluate(tmp_path, config, which=lambda name: None)["taobao"]

    assert status == {"enabled": True, "ready": True, "reason": ""}


def test_taobao_configured_cli_script_must_exist(tmp_path):
    config = default_config()
    taobao = config["integrations"]["taobao"]
    taobao["enabled"] = True
    node = tmp_path / "node.exe"
    node.write_text("", encoding="utf-8")
    taobao["cli"] = {"node": str(node), "script": str(tmp_path / "missing-cli.js")}

    status = evaluate(tmp_path, config, which=lambda name: None)["taobao"]

    assert status["ready"] is False
    assert "淘宝 CLI 脚本" in status["reason"]


def test_taobao_unconfigured_node_falls_back_to_path(tmp_path):
    config = default_config()
    taobao = config["integrations"]["taobao"]
    taobao["enabled"] = True
    script = tmp_path / "cli-rpc.js"
    script.write_text("// cli", encoding="utf-8")
    taobao["cli"] = {"script": str(script)}

    missing = evaluate(tmp_path, config, which=lambda name: None)["taobao"]
    assert missing["ready"] is False
    assert missing["reason"] == "未找到本地命令：node"

    found = evaluate(
        tmp_path, config, which=lambda name: "/usr/bin/node" if name == "node" else None
    )["taobao"]
    assert found == {"enabled": True, "ready": True, "reason": ""}


def test_taobao_configured_node_does_not_silently_fall_back_to_path(tmp_path):
    config = default_config()
    taobao = config["integrations"]["taobao"]
    taobao["enabled"] = True
    script = tmp_path / "cli-rpc.js"
    script.write_text("// cli", encoding="utf-8")
    taobao["cli"] = {"node": str(tmp_path / "missing-node.exe"), "script": str(script)}

    status = evaluate(
        tmp_path, config, which=lambda name: "/usr/bin/node" if name == "node" else None
    )["taobao"]

    assert status["ready"] is False
    assert "Node" in status["reason"]


def test_missing_lounge_database_reasons(tmp_path):
    config = default_config()
    config["integrations"]["lounge_receptions"]["enabled"] = True
    config["integrations"]["lounge_mcp"]["enabled"] = True

    statuses = evaluate(tmp_path, config)
    assert statuses["lounge_receptions"]["reason"] == (
        "未找到文件：visitor-lounge.sqlite3"
    )
    assert statuses["lounge_mcp"]["reason"] == "未找到文件：lounge_friends.json"


def test_reasons_never_contain_secret_values(tmp_path):
    config = default_config()
    config["integrations"]["home_assistant"]["control_enabled"] = True
    secret = "SECRET_VALUE_THAT_MUST_NOT_LEAK_1234567890"

    statuses = evaluate(
        tmp_path,
        config,
        secrets={"integrations.home_assistant.token": secret},
    )

    text = json.dumps(statuses, ensure_ascii=False)
    assert secret not in text
    assert statuses["home_assistant_control"]["reason"] == (
        "缺少配置：Home Assistant 地址"
    )


def test_status_computation_does_not_open_sockets_or_start_processes(tmp_path, monkeypatch):
    import integration_registry

    def explode(*_args, **_kwargs):
        raise AssertionError("readiness checks must stay local and cheap")

    monkeypatch.setattr(socket, "socket", explode)
    monkeypatch.setattr(socket, "create_connection", explode)
    monkeypatch.setattr(subprocess, "Popen", explode)
    monkeypatch.setattr(subprocess, "run", explode)

    statuses = evaluate(
        tmp_path,
        default_config(),
        find_spec=lambda name: object(),
        which=lambda name: "/usr/bin/" + name,
    )

    # The default-enabled, dependency-free adapter still evaluates.
    assert statuses["ipwho_is"] == {"enabled": True, "ready": True, "reason": ""}
    assert statuses["tavily"]["reason"] == "缺少Tavily API Key"


def test_ready_requires_every_declared_requirement(tmp_path):
    config = default_config()
    config["integrations"]["qq"]["enabled"] = True
    config["integrations"]["qq"]["app_ids"] = {"aion": "10001"}

    status = evaluate(tmp_path, config)["qq"]
    assert status["reason"] == "缺少QQ App Secret"

    status = evaluate(
        tmp_path,
        config,
        secrets={"integrations.qq.app_ids.aion.app_secret": "QQ_SECRET"},
    )["qq"]
    assert status["reason"] == "未找到文件：QQ 管理密钥文件"

    qq_dir = tmp_path / "data" / "qq_social"
    qq_dir.mkdir(parents=True)
    (qq_dir / "management.key").write_text("key", encoding="utf-8")
    status = evaluate(
        tmp_path,
        config,
        secrets={"integrations.qq.app_ids.aion.app_secret": "QQ_SECRET"},
    )["qq"]
    assert status == {"enabled": True, "ready": True, "reason": ""}

    # The legacy shared name remains accepted for compat.
    status = evaluate(
        tmp_path,
        config,
        secrets={"integrations.qq.app_secret": "QQ_SECRET"},
    )["qq"]
    assert status == {"enabled": True, "ready": True, "reason": ""}
