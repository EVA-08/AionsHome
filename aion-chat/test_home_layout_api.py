"""Home layout API and strict config schema tests (#145)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from routes import settings as settings_routes


def test_normalize_migrates_v2_positions_without_losing_icons():
    v2 = {
        "version": 2,
        "positions": {
            "qq-social": 0,
            "music-box": "3",
            "invalid-neg": -1,
            "invalid-huge": 5000,
            "bad-val": "abc",
            "": 2,
        },
    }
    normalized = settings_routes._normalize_home_layout(v2)
    assert normalized == {
        "version": 3,
        "positions": {"qq-social": 0, "music-box": 3},
        "folders": {},
    }


def test_normalize_v3_folders_sanitizes_fields_sizes_and_duplicates():
    v3 = {
        "version": 3,
        "positions": {
            "folder:f1": 1,
            "folder:f2": 4,
            "album": 0,
        },
        "folders": {
            "f1": {
                "id": "f1",
                "name": "   ",
                "size": "unknown",
                "apps": ["qq-social", "qq-social", "music-box", "", 123],
            },
            "f2": {
                "id": "f2",
                "name": "常用工具超级长名字超过二十四个字符的截断测试哈哈哈哈",
                "size": "large",
                "apps": ["taobao", "xhs-lite", "wishes"],
            },
            "f3": {
                "id": "f3",
                "name": "拉大夹",
                "size": "large",
                "spanW": 9,
                "spanH": 9,
                "apps": ["album", "settings"],
            },
            "f4": {
                "id": "f4",
                "name": "横条夹",
                "size": "small",
                "spanW": 3,
                "spanH": 2,
                "apps": ["wishes", "usage"],
            },
            "": {"name": "skip", "apps": ["album"]},
            "bad": "not-a-dict",
        },
    }
    normalized = settings_routes._normalize_home_layout(v3)
    assert normalized["version"] == 3
    assert normalized["positions"] == {"folder:f1": 1, "folder:f2": 4, "album": 0}
    assert normalized["folders"]["f1"] == {
        "id": "f1",
        "name": "文件夹",
        "size": "small",
        "spanW": 1,
        "spanH": 1,
        "apps": ["qq-social", "music-box"],
    }
    assert normalized["folders"]["f2"]["size"] == "large"
    assert normalized["folders"]["f2"]["spanW"] == 2
    assert normalized["folders"]["f2"]["spanH"] == 2
    assert len(normalized["folders"]["f2"]["name"]) == 24
    assert normalized["folders"]["f2"]["apps"] == ["taobao", "xhs-lite", "wishes"]
    assert normalized["folders"]["f3"]["spanW"] == 4
    assert normalized["folders"]["f3"]["spanH"] == 3
    assert normalized["folders"]["f4"]["size"] == "large"
    assert normalized["folders"]["f4"]["spanW"] == 3
    assert normalized["folders"]["f4"]["spanH"] == 2
    assert "" not in normalized["folders"]
    assert "bad" not in normalized["folders"]


def test_normalize_rejects_bool_spans_and_caps_folder_apps_at_64():
    payload = {
        "version": 3,
        "positions": {},
        "folders": {
            "boolspan": {
                "name": "布尔",
                "size": "large",
                "spanW": True,
                "spanH": False,
                "apps": [],
            },
            "many": {
                "name": "很多",
                "size": "small",
                "apps": [f"app-{index}" for index in range(70)],
            },
        },
    }
    normalized = settings_routes._normalize_home_layout(payload)
    # bool spans are ignored; large with no numeric span falls back to 2x2.
    assert normalized["folders"]["boolspan"]["spanW"] == 2
    assert normalized["folders"]["boolspan"]["spanH"] == 2
    assert len(normalized["folders"]["many"]["apps"]) == 64
    assert normalized["folders"]["many"]["apps"][0] == "app-0"
    assert normalized["folders"]["many"]["apps"][-1] == "app-63"


def test_home_layout_config_model_is_strict_and_defaults_to_v3():
    import config_store

    default = config_store.HomeLayoutConfig()
    assert default.version == 3
    assert default.positions == {}
    assert default.folders == {}
    assert default.model_dump() == {
        "version": 3,
        "positions": {},
        "folders": {},
    }

    # Old v2 payloads remain readable.
    v2 = config_store.HomeLayoutConfig.model_validate(
        {"version": 2, "positions": {"qq-social": 0}}
    )
    assert v2.version == 2
    assert v2.folders == {}

    folder = config_store.HomeFolderConfig.model_validate(
        {
            "id": "main",
            "name": "娱乐",
            "size": "large",
            "spanW": 3,
            "spanH": 3,
            "apps": ["music-box", "album"],
        }
    )
    assert folder.model_dump()["apps"] == ["music-box", "album"]

    with pytest.raises(Exception):
        config_store.HomeFolderConfig.model_validate(
            {
                "id": "main",
                "name": "娱乐",
                "size": "large",
                "spanW": 3,
                "spanH": 3,
                "apps": [],
                "unknown_field": True,
            }
        )
    with pytest.raises(Exception):
        config_store.HomeFolderConfig.model_validate(
            {
                "id": "main",
                "name": "娱乐",
                "size": "huge",
                "spanW": 3,
                "spanH": 3,
                "apps": [],
            }
        )
    with pytest.raises(Exception):
        config_store.HomeFolderConfig.model_validate(
            {
                "id": "main",
                "name": "娱乐",
                "size": "large",
                "spanW": 9,
                "spanH": 3,
                "apps": [],
            }
        )
    with pytest.raises(Exception):
        config_store.HomeFolderConfig.model_validate(
            {
                "id": "main",
                "name": "娱乐",
                "size": "small",
                "spanW": 2,
                "spanH": 2,
                "apps": [],
            }
        )
    with pytest.raises(Exception):
        config_store.HomeFolderConfig.model_validate(
            {
                "id": "main",
                "name": "娱乐",
                "size": "small",
                "spanW": 1,
                "spanH": 1,
                "apps": [f"app-{index}" for index in range(65)],
            }
        )


def test_get_and_put_home_layout_roundtrip_persists_folders(
    isolated_data_dir, app_client
):
    import config

    v2 = {"version": 2, "positions": {"qq-social": 0, "album": 2}}
    config.apply_settings({"home_layout": v2})

    res_get = app_client.get("/api/home/layout")
    assert res_get.status_code == 200
    assert res_get.json() == {
        "version": 3,
        "positions": {"qq-social": 0, "album": 2},
        "folders": {},
    }

    put_payload = {
        "version": 3,
        "positions": {"folder:main": 0, "settings": 8},
        "folders": {
            "main": {
                "id": "main",
                "name": "娱乐",
                "size": "large",
                "spanW": 3,
                "spanH": 3,
                "apps": ["music-box", "music-station", "album"],
            }
        },
    }
    res_put = app_client.put("/api/home/layout", json=put_payload)
    assert res_put.status_code == 200
    body = res_put.json()
    assert body["ok"] is True
    expected_layout = {
        "version": 3,
        "positions": {"folder:main": 0, "settings": 8},
        "folders": {
            "main": {
                "id": "main",
                "name": "娱乐",
                "size": "large",
                "spanW": 3,
                "spanH": 3,
                "apps": ["music-box", "music-station", "album"],
            }
        },
    }
    assert body["layout"] == expected_layout
    assert config.config_snapshot()["core"]["home_layout"] == expected_layout

    config_path = Path(isolated_data_dir) / "config.json"
    disk = json.loads(config_path.read_text(encoding="utf-8"))
    assert disk["core"]["home_layout"]["positions"] == expected_layout["positions"]
    assert disk["core"]["home_layout"]["folders"]["main"] == expected_layout["folders"][
        "main"
    ]
    # config.json stores non-secret overrides only; no secret keys or illegal
    # fields may appear in the persisted layout.
    assert "secrets" not in disk
    serialized_home = json.dumps(disk["core"]["home_layout"], ensure_ascii=False)
    for forbidden in ("api_key", "token", "secret"):
        assert forbidden not in serialized_home
    assert disk["core"]["home_layout"].keys() <= {
        "version",
        "positions",
        "folders",
    }

    # Reloading from disk must validate through the strict model.
    config.reload_settings()
    assert config.config_snapshot()["core"]["home_layout"] == expected_layout

    res_get2 = app_client.get("/api/home/layout")
    assert res_get2.status_code == 200
    assert res_get2.json() == expected_layout


def test_put_home_layout_sanitizes_invalid_folders_into_valid_schema(
    isolated_data_dir, app_client
):
    import config
    import config_store

    dirty_payload = {
        "version": 2,
        "positions": {"qq-social": 0, "bad-negative": -3, "bad-alpha": "x"},
        "folders": {
            "": {"name": "skip", "apps": ["album"]},
            "too-long-" + "x" * 60: {"name": "skip", "apps": ["album"]},
            "bad": "not-a-dict",
            "main": {
                "id": "ignored-mismatch",
                "name": "  娱乐  ",
                "size": "large",
                "spanW": 99,
                "spanH": -4,
                "apps": ["music-box", "music-box", " album ", "", 42],
                "illegal": "dropped",
            },
            "small": {
                "name": "",
                "size": "small",
                "apps": ["taobao"],
            },
        },
    }
    res = app_client.put("/api/home/layout", json=dirty_payload)
    assert res.status_code == 200
    layout = res.json()["layout"]
    assert layout == {
        "version": 3,
        "positions": {"qq-social": 0},
        "folders": {
            "main": {
                "id": "main",
                "name": "娱乐",
                "size": "large",
                "spanW": 4,
                "spanH": 2,
                "apps": ["music-box", "album"],
            },
            "small": {
                "id": "small",
                "name": "文件夹",
                "size": "small",
                "spanW": 1,
                "spanH": 1,
                "apps": ["taobao"],
            },
        },
    }
    assert config.config_snapshot()["core"]["home_layout"] == layout
    # Sanitized output must be accepted by the strict schema on reload.
    config_store.HomeLayoutConfig.model_validate(layout)
    config.reload_settings()
    assert config.config_snapshot()["core"]["home_layout"] == layout
    assert app_client.get("/api/home/layout").json() == layout


def test_v2_layout_still_loads_from_existing_config_file(
    isolated_data_dir, app_client
):
    import config

    config_path = Path(isolated_data_dir) / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "core": {
                    "home_layout": {
                        "version": 2,
                        "positions": {"qq-social": 0, "music-box": 3},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    config.reload_settings()
    snapshot = config.config_snapshot()["core"]["home_layout"]
    assert snapshot == {
        "version": 2,
        "positions": {"qq-social": 0, "music-box": 3},
        "folders": {},
    }
    res = app_client.get("/api/home/layout")
    assert res.status_code == 200
    assert res.json() == {
        "version": 3,
        "positions": {"qq-social": 0, "music-box": 3},
        "folders": {},
    }
    # Saving via the API upgrades the file to v3.
    upgraded = copy.deepcopy(res.json())
    put = app_client.put("/api/home/layout", json=upgraded)
    assert put.status_code == 200
    disk = json.loads(config_path.read_text(encoding="utf-8"))
    assert disk["core"]["home_layout"]["positions"] == {
        "qq-social": 0,
        "music-box": 3,
    }
    assert config.config_snapshot()["core"]["home_layout"]["version"] == 3
