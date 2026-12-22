"""Single-shot local status for the Windows shortcut. No startup or DB access."""

import argparse
import asyncio
import json
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import aiohttp

from richletsgo.config import load_config
from richletsgo.keystore import KeyStore, windows_backend
from richletsgo.notify.wording import KINDS, WORDS

from .config import load
from .monitor import health

ROLES = ("Watchdog", "Trader", "Dashboard")


def describe(value: dict[str, Any], environment: str) -> str:
    unknown = "동기화 미확인 · 신규 진입 미확인 · 정지 사유 미확인"
    try:
        if value["environment"] != environment or value["alive"] is not True:
            return unknown
        sync, ready, private, public, opened = (
            value[k] for k in ("synchronized", "ready", "private_ws", "public_ws", "entry_open")
        )
        if any(type(b) is not bool for b in (sync, ready, private, public, opened)):
            return unknown
        if (ready and not (sync and private)) or (opened and not (ready and public)):
            return unknown
        kinds, details = value["pauses"], value["pause_details"]
        if not isinstance(kinds, list) or not isinstance(details, list):
            return unknown
        reasons = []
        global_stop = False
        for kind, detail in zip(kinds, details, strict=True):
            if type(detail["scoped"]) is not bool:
                return unknown
            global_stop |= not detail["scoped"]
            reason = WORDS.get(detail["reason"])
            reasons.append(KINDS[kind] + (f" ({reason})" if reason else ""))
        entry = "차단" if global_stop or not opened else ("일부 제한" if kinds else "가능")
        if not public:
            reasons.append("공개 시세 연결 대기")
        if not private:
            reasons.append("계좌 연결 대기")
        if not reasons and not opened:
            reasons.append("진입 준비 중" if not ready else "저장 결과 확인 대기")
        return (
            f"동기화 {'완료' if sync else '대기'} · 공개 시세 {'정상' if public else '끊김'}"
            f" · 계좌 연결 {'정상' if private else '끊김'}"
            f" · 신규 진입 {entry} · 정지 사유 {', '.join(reasons) or '없음'}"
        )
    except (ValueError, TypeError, KeyError):
        return unknown


async def inspect(path: Path, env: str, account: str, query: bool) -> dict[str, Any]:
    from richletsgo.app import loop_policy

    config = load_config(path)
    loop_policy(path)
    settings = load(path)
    if config.environment.value != env or settings.environment != env:
        raise ValueError
    required = {
        "Watchdog": [f"control_token_{env}", "telegram_bot"],
        "Dashboard": [f"control_token_{env}", "dashboard_access"],
    }
    required["Trader"] = [*required["Watchdog"], f"bybit_{env}_api"]
    missing = []
    for item in sorted(set().union(*required.values())):
        try:
            store = KeyStore(windows_backend())
            if item.endswith("_api"):
                store.api(config.keystore[item], config.api_created_at)
            else:
                store.get(config.keystore[item])
        except Exception:
            missing.append(item)
    value = {}
    if query:
        try:
            token = KeyStore(windows_backend()).get(settings.token_item)
            async with aiohttp.ClientSession(trust_env=False) as session:
                value = await health(session, settings, token)
        except Exception:
            pass
    roles = {}
    for role in ROLES:
        marker = settings.state_dir / (role + ".json")
        try:
            blocked = json.loads(marker.read_text("utf8"))["blocked"] is not False
        except FileNotFoundError:
            blocked = False
        except Exception:
            blocked = True
        roles[role] = {
            "blocked": blocked,
            "missing": sorted(set(missing).intersection(required[role])),
            "arguments": subprocess.list2cmdline(
                [
                    "-m",
                    "richletsgo_watchdog.service",
                    role,
                    "--config",
                    str(path),
                    "--account",
                    account,
                ]
            ),
        }
    return {
        "roles": roles,
        "paths": [
            str(p)
            for p in (
                settings.db,
                settings.state_dir,
                config.paths.log_dir,
                config.paths.backup_dir,
                config.paths.journal_dir,
            )
        ],
        "dashboard": config.control.dashboard_port,
        "status": describe(value, env),
    }


def missing_fields(path: Path, env: str) -> list[str]:
    fields = [
        "environment",
        "trader",
        "bybit",
        "risk",
        "ai.mode",
        "strategy.S1",
        "control.port",
        "control.allowed_ids",
        "dashboard.port",
        "telegram.allowed_user_ids",
        "watchdog.state_dir",
        "watchdog.disk_path",
        f"storage.{env}.db_file",
        f"paths.{env}.journal_dir",
        f"paths.{env}.log_dir",
        f"paths.{env}.backup_dir",
        f"keystore.control_token_{env}",
        f"keystore.bybit_{env}_api",
        "keystore.telegram_bot",
        "keystore.dashboard_access",
    ]
    data = tomllib.loads(path.read_text("utf8"))
    missing = []
    for name in fields:
        value: Any = data
        for part in name.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if value is None or value == "":
            missing.append(name)
    return missing


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    parser.add_argument("environment", choices=("demo", "live"))
    parser.add_argument("account")
    parser.add_argument("--query", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        if args.check:
            missing = missing_fields(args.config, args.environment)
            if missing:
                raise SystemExit(", ".join(missing))
        result = asyncio.run(
            inspect(args.config.resolve(), args.environment, args.account, args.query)
        )
        if args.check:
            print(args.environment, *result["paths"], sep="\n")
            for role, row in result["roles"].items():
                print(role, ", ".join(row["missing"]) or "OK")
        else:
            print(json.dumps(result))
    except Exception:
        raise SystemExit(
            "Configuration unavailable. Check environment and required fields."
        ) from None


if __name__ == "__main__":
    main()
