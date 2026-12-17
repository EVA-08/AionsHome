"""Read-only feasibility probe for the Grok Build CLI (``grok``).

This script does not modify AionsHome. It only:

1. locates ``grok`` and prints version/model information;
2. speaks the Agent Client Protocol over ``grok agent stdio`` and prints the
   ``initialize`` / ``session/new`` capabilities and config options;
3. optionally sends one tiny prompt to inspect ``session/update`` events;
4. optionally runs one headless prompt to inspect the JSON output shape.

Prompts consume Grok Build plan usage, so they are opt-in via flags. Run this
after ``grok login`` (browser or ``grok login --device-auth``).

Examples:

    python scripts/probe_grok_build.py
    python scripts/probe_grok_build.py --run-acp-prompt
    python scripts/probe_grok_build.py --run-headless
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

PROBE_PROMPT = "Reply with exactly: PROBE_OK"


def _candidate_paths() -> list[Path]:
    home = Path.home()
    return [
        home / ".grok" / "bin" / "grok.exe",
        home / ".grok" / "bin" / "grok",
        home / ".local" / "bin" / "grok",
    ]


def find_grok() -> str | None:
    found = shutil.which("grok")
    if found:
        return found
    for path in _candidate_paths():
        if path.is_file():
            return str(path)
    return None


def _run(args: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
    try:
        completed = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
        return completed.returncode, completed.stdout.strip(), completed.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)


class AcpProbe:
    def __init__(
        self, binary: str, cwd: Path, timeout: float, agent_profile: str | None = None
    ) -> None:
        self.binary = binary
        self.cwd = cwd
        self.timeout = timeout
        self.agent_profile = agent_profile
        self.process: asyncio.subprocess.Process | None = None
        self.next_id = 0
        self.last_error: dict[str, Any] | None = None

    async def start(self) -> None:
        command = [self.binary, "agent", "--no-leader"]
        if self.agent_profile:
            command.extend(["--agent-profile", self.agent_profile])
        command.append("stdio")
        self.process = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(self.cwd),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # Grok Build emits large single-line JSON updates.
            limit=16 * 1024 * 1024,
        )

    async def stop(self) -> None:
        if self.process is None:
            return
        if self.process.returncode is None:
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), timeout=5)
            except asyncio.TimeoutError:
                self.process.kill()
                await self.process.wait()
        self.process = None

    async def _write(self, payload: dict[str, Any]) -> None:
        assert self.process is not None and self.process.stdin is not None
        self.process.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        await self.process.stdin.drain()

    async def _read(self) -> dict[str, Any] | None:
        assert self.process is not None and self.process.stdout is not None
        try:
            line = await asyncio.wait_for(self.process.stdout.readline(), timeout=self.timeout)
        except asyncio.TimeoutError:
            print(f"[probe] timeout waiting for ACP output after {self.timeout}s")
            return None
        if not line:
            return None
        text = line.decode("utf-8", errors="replace").strip()
        if not text:
            return {}
        try:
            return json.loads(text)
        except ValueError:
            print(f"[probe] non-JSON stdout: {text[:400]}")
            return {}

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any] | None:
        self.next_id += 1
        request_id = self.next_id
        await self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while True:
            message = await self._read()
            if message is None:
                return None
            if message.get("id") == request_id:
                if "error" in message:
                    self.last_error = message["error"]
                    print(f"[probe] {method} error: {message['error']}")
                    return None
                self.last_error = None
                return message.get("result") or {}
            if message.get("method") == "session/request_permission":
                # Deny: the companion chat must never run native tools.
                await self._write(
                    {
                        "jsonrpc": "2.0",
                        "id": message.get("id"),
                        "error": {"code": -32601, "message": "denied by probe"},
                    }
                )
                print("[probe] denied session/request_permission")
            elif message.get("method"):
                print(f"[probe] notification: {message.get('method')}")

    async def initialize(self) -> dict[str, Any] | None:
        result = await self.request(
            "initialize", {"protocolVersion": 1, "clientCapabilities": {}}
        )
        if result is None:
            return None
        print("\n== ACP initialize ==")
        print(json.dumps(result, ensure_ascii=False, indent=2)[:4000])
        caps = result.get("agentCapabilities") or {}
        print(f"protocolVersion: {result.get('protocolVersion')}")
        print(f"image prompt support: {bool((caps.get('promptCapabilities') or {}).get('image'))}")
        print(f"authMethods: {result.get('authMethods')}")
        return result

    async def authenticate(self, method_id: str) -> dict[str, Any] | None:
        result = await self.request("authenticate", {"methodId": method_id})
        if result is not None:
            print("\n== ACP authenticate ==")
            print(json.dumps(result, ensure_ascii=False, indent=2)[:4000])
        return result

    async def new_session(self, auth_method_id: str | None = None) -> dict[str, Any] | None:
        params: dict[str, Any] = {"cwd": str(self.cwd), "mcpServers": []}
        if auth_method_id:
            params["authMethodId"] = auth_method_id
        result = await self.request("session/new", params)
        if result is None:
            return None
        print("\n== ACP session/new ==")
        print(json.dumps(result, ensure_ascii=False, indent=2)[:4000])
        return result

    async def prompt(self, session_id: str) -> None:
        print("\n== ACP session/prompt ==")
        self.next_id += 1
        request_id = self.next_id
        await self._write(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": PROBE_PROMPT}],
                },
            }
        )
        while True:
            message = await self._read()
            if message is None:
                return
            if message.get("id") == request_id:
                print("final:", json.dumps(message, ensure_ascii=False)[:2000])
                return
            if message.get("method") == "session/request_permission":
                await self._write(
                    {
                        "jsonrpc": "2.0",
                        "id": message.get("id"),
                        "error": {"code": -32601, "message": "denied by probe"},
                    }
                )
                print("[probe] denied session/request_permission")
                continue
            params = message.get("params") or {}
            update_obj = params.get("update") or {}
            update = (
                update_obj.get("sessionUpdate")
                or message.get("sessionUpdate")
                or message.get("method")
            )
            content = update_obj.get("content") or message.get("content") or {}
            text = content.get("text") if isinstance(content, dict) else None
            print(
                f"update={update!r} text={text!r} "
                f"raw={json.dumps(message, ensure_ascii=False)[:1200]}"
            )


async def probe_acp(
    binary: str, *, run_prompt: bool, timeout: float, agent_profile: str | None = None
) -> bool:
    with tempfile.TemporaryDirectory(
        prefix="grok-acp-probe-", ignore_cleanup_errors=True
    ) as temp:
        probe = AcpProbe(binary, Path(temp), timeout, agent_profile)
        await probe.start()
        try:
            init = await probe.initialize()
            if init is None:
                return False
            auth_methods = init.get("authMethods") or []
            auth_id = str(auth_methods[0].get("id") or "") if auth_methods else ""
            session = await probe.new_session(auth_id or None)
            if session is None and auth_id:
                print(f"\n[probe] retrying after authenticate({auth_id!r}) ...")
                await probe.authenticate(auth_id)
                session = await probe.new_session(auth_id)
            if session is None:
                print(
                    "\n[probe] session/new failed. If the CLI is not signed in, run "
                    "`grok login` (or `grok login --device-auth`) and retry."
                )
                return False
            if run_prompt:
                session_id = str(session.get("sessionId") or "")
                if not session_id:
                    print("[probe] session/new did not return sessionId")
                    return False
                await probe.prompt(session_id)
            return True
        finally:
            await probe.stop()


def probe_headless(binary: str, timeout: float) -> bool:
    print("\n== headless: grok -p ... --output-format json ==")
    code, out, err = _run(
        [binary, "--no-auto-update", "-p", PROBE_PROMPT, "--output-format", "json"],
        timeout=timeout,
    )
    print(f"exit={code}")
    print(f"stdout={out[:4000]}")
    if err:
        print(f"stderr={err[:2000]}")
    print("\n== headless: grok -p ... --output-format streaming-json ==")
    code, out, err = _run(
        [binary, "--no-auto-update", "-p", PROBE_PROMPT, "--output-format", "streaming-json"],
        timeout=timeout,
    )
    print(f"exit={code}")
    print(f"stdout={out[:6000]}")
    if err:
        print(f"stderr={err[:2000]}")
    return code == 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-acp-prompt", action="store_true", help="send one ACP prompt (uses plan usage)")
    parser.add_argument("--run-headless", action="store_true", help="run one headless prompt (uses plan usage)")
    parser.add_argument("--agent-profile", default="", help="path to an agent.md definition")
    parser.add_argument("--timeout", type=float, default=45.0)
    args = parser.parse_args(argv)

    binary = find_grok()
    if not binary:
        print("未找到 `grok`。请先安装并登录：")
        print("  PowerShell: irm https://x.ai/cli/unified/install.ps1 | iex")
        print("  grok login")
        return 2

    print(f"grok: {binary}")
    for label, command in (
        ("version", [binary, "--version"]),
        ("models", [binary, "models"]),
        ("agent help", [binary, "agent", "--help"]),
    ):
        code, out, err = _run(command)
        print(f"\n== {label} (exit {code}) ==\n{out[:3000]}")
        if err:
            print(f"stderr: {err[:1000]}")

    acp_ok = asyncio.run(
        probe_acp(
            binary,
            run_prompt=args.run_acp_prompt,
            timeout=args.timeout,
            agent_profile=args.agent_profile or None,
        )
    )
    headless_ok = probe_headless(binary, args.timeout) if args.run_headless else None

    print("\n== summary ==")
    print(f"ACP initialize/session: {'OK' if acp_ok else 'FAILED'}")
    if headless_ok is None:
        print("headless probe: skipped (pass --run-headless)")
    else:
        print(f"headless probe: {'OK' if headless_ok else 'FAILED'}")
    print("把上面的输出发回来，就能确定是否需要新增 grok_build provider。")
    return 0 if acp_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
