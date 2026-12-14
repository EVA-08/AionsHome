"""One-off Grok-only migration for AionsHome.

Dry-run by default. ``--apply`` rewrites the non-secret config and the
chatroom config after backing both up. Secrets are never read, printed or
written by this script; the four secret names that still need values are
printed at the end.

Usage (from the repository root):

    python scripts/apply_grok_migration.py
    python scripts/apply_grok_migration.py --apply

The script refuses to apply when ``config.json`` is missing but the legacy
``settings.json`` exists, because running the legacy importer first is the only
way to preserve the operator's existing keys.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CHAT_DIR = ROOT / "aion-chat"
DEFAULT_DATA_DIR = CHAT_DIR / "data"

if str(CHAT_DIR) not in sys.path:
    sys.path.insert(0, str(CHAT_DIR))

import config_store  # noqa: E402

GROK_ROUTE_ID = "grok"
GROK_MODEL_KEY = "Grok-4.7"
GROK_MODEL_ID = "grok-4.7"
GROK_BASE_URL = "https://api.x.ai/v1"
IMAGE_PRESET_ID = "grok-imagine"
IMAGE_MODEL_ID = "grok-imagine-image-2.0"
IMAGE_ENDPOINT = "https://api.x.ai/v1/images/generations"
EMBEDDING_BASE_URL = "https://api.siliconflow.cn/v1"
EMBEDDING_MODEL = "BAAI/bge-m3"

SECRETS_TO_FILL = (
    f"custom_model_routes.{GROK_ROUTE_ID}.api_key",
    "sentinel_api_key",
    f"image_gen_api_presets.{IMAGE_PRESET_ID}.api_key",
    "embedding_api_key",
)


def _replace_by_id(items: list[dict], entry: dict) -> list[dict]:
    kept = [
        item
        for item in items
        if isinstance(item, dict) and str(item.get("id") or "") != entry["id"]
    ]
    return [*kept, entry]


def _proposed_updates(flat: dict[str, Any]) -> dict[str, Any]:
    routes = list(flat.get("custom_model_routes") or [])
    presets = list(flat.get("image_gen_api_presets") or [])
    defaults = dict(flat.get("models_defaults") or {})

    defaults.update({"chat": GROK_MODEL_KEY, "embedding": "custom_openai", "image": "openai_api"})

    return {
        "custom_model_routes": _replace_by_id(
            routes,
            {
                "id": GROK_ROUTE_ID,
                "name": "xAI Grok",
                "base_url": GROK_BASE_URL,
                "models": [
                    {
                        "key": GROK_MODEL_KEY,
                        "model": GROK_MODEL_ID,
                        "vision": True,
                        "audio": False,
                        "use_default_reasoning_effort": True,
                    }
                ],
            },
        ),
        "image_gen_api_presets": _replace_by_id(
            presets,
            {
                "id": IMAGE_PRESET_ID,
                "name": "Grok Imagine",
                "base_url": IMAGE_ENDPOINT,
                "model": IMAGE_MODEL_ID,
            },
        ),
        "image_gen_active_preset_id": IMAGE_PRESET_ID,
        "image_gen_provider": "existing",
        "models_defaults": defaults,
        "models_fallbacks": {},
        "models_visible_providers": ["custom_openai"],
        "sentinel_route": "original",
        "sentinel_base_url": GROK_BASE_URL,
        "sentinel_model": GROK_MODEL_ID,
        "embedding_base_url": EMBEDDING_BASE_URL,
        "embedding_model": EMBEDDING_MODEL,
        "song_gen_enabled": False,
    }


def _backup(path: Path) -> None:
    if not path.exists():
        return
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    shutil.copy2(path, path.with_name(f"{path.name}.bak-{stamp}"))


def _apply_chatroom(data_dir: Path) -> dict[str, Any]:
    path = data_dir / "chatroom_config.json"
    current: dict[str, Any] = {}
    if path.exists():
        current = json.loads(path.read_text(encoding="utf-8"))
    current.update(
        {
            "connor_model": GROK_MODEL_KEY,
            "connor_random_model_enabled": False,
        }
    )
    _backup(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(current, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)
    return current


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    parser.add_argument("--apply", action="store_true", help="write the changes")
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir).expanduser().resolve()
    config_path = data_dir / "config.json"
    legacy_path = data_dir / "settings.json"

    if args.apply and not config_path.exists() and legacy_path.exists():
        print(
            "拒绝写入：config.json 不存在，但发现旧 settings.json。\n"
            "请先运行旧配置导入，再重新执行本脚本：\n"
            f"  python scripts/import_legacy_settings.py --data-dir {data_dir} --apply\n"
        )
        return 2

    state = config_store.load_state(data_dir, legacy_settings_path=None)
    flat = state.to_flat_settings()
    updates = _proposed_updates(flat)

    print("将写入以下非密钥配置：")
    print(json.dumps(updates, ensure_ascii=False, indent=2))

    if not args.apply:
        print("\nDry-run：未写入。确认后加 --apply。")
        print("仍需填写的密钥：")
        for name in SECRETS_TO_FILL:
            print(f"  - {name}")
        return 0

    _backup(config_path)
    _backup(data_dir / "secrets.json")
    config_store.update_config(data_dir, updates)
    config_store.update_integration(data_dir, "lyria_song", {"enabled": False})
    _apply_chatroom(data_dir)

    print("\n已写入 config.json / chatroom_config.json（secrets.json 原样保留）。")
    print("仍需填写的密钥（不要写进 config.json）：")
    for name in SECRETS_TO_FILL:
        print(f"  - {name}")
    print("\n建议在设置页清空 gemini_key / gemini_free_key；本脚本不改动密钥。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
