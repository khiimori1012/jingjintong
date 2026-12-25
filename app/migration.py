"""启动迁移：老路径文件 → 多租户目录，老邀请码 bound_user_name → 白名单。

历史背景：
  - v0.7 之前是单租户：data/routes.json / preferences.json 等直接放在 data/ 根目录
  - v0.7 引入多租户：data/users/<user_id>/ 子目录
  - v0.8 移除邀请码：扫码即登录 + 白名单维护
  v0.7 时通过"bootstrap 邀请码"作为引导首位用户的工具；v0.8 改为"首位扫码自动成 Owner"。

启动时按需做的事：
  1. 把根目录下的老数据迁到 data/users/<uid>/（找一个稳定的 uid）
  2. 把已绑定 12306 账号的旧邀请码 → 白名单
  3. 把旧 invites.json 里的 session_idle_seconds → app_settings.json

全部用 marker 文件防止重复跑，对新部署是纯粹的 no-op。
"""
from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path
from typing import Optional

from . import app_settings
from . import config as cfg
from . import whitelist_store

log = logging.getLogger("train.migration")


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #

def _read_legacy_invites() -> list[dict]:
    """直接读老 invites.json（绕过已废弃的 invite_store 模块）。"""
    if not cfg.INVITES_FILE.exists():
        return []
    try:
        data = json.loads(cfg.INVITES_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, dict):
        return []
    invs = data.get("invites") or []
    return [i for i in invs if isinstance(i, dict)]


def _read_legacy_idle() -> Optional[int]:
    """从老 invites.json 里读 session_idle_seconds。None 代表没有显式配置。"""
    if not cfg.INVITES_FILE.exists():
        return None
    try:
        data = json.loads(cfg.INVITES_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data.get("session_idle_seconds")


def has_legacy_data() -> bool:
    """是否有任何老路径下的数据文件存在。"""
    candidates = (
        cfg.LEGACY_ROUTES_FILE,
        cfg.LEGACY_PREFERENCES_FILE,
        cfg.LEGACY_GRAB_HISTORY_FILE,
        cfg.LEGACY_ORDERS_CACHE_FILE,
        cfg.LEGACY_PENDING_PAYMENT_FILE,
        cfg.LEGACY_ROUTE_EXPIRY_FILE,
        cfg.LEGACY_CALENDAR_OVERRIDES_FILE,
        cfg.LEGACY_NOTIFY_CONFIG_FILE,
        cfg.LEGACY_SESSION_COOKIES,
    )
    return any(p.exists() for p in candidates)


def _safe_move(src: Path, dst: Path) -> bool:
    if not src.exists():
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        log.warning("迁移目标已存在，跳过 %s -> %s", src, dst)
        return False
    shutil.move(str(src), str(dst))
    log.info("迁移 %s -> %s", src, dst)
    return True


def _migrate_files_to_user(user_id: str) -> dict[str, bool]:
    """把根目录老文件迁到该 user 目录。"""
    cfg.user_data_dir(user_id).mkdir(parents=True, exist_ok=True)
    cfg.user_runtime_dir(user_id).mkdir(parents=True, exist_ok=True)
    moves = [
        (cfg.LEGACY_ROUTES_FILE, cfg.user_routes_file(user_id)),
        (cfg.LEGACY_PREFERENCES_FILE, cfg.user_preferences_file(user_id)),
        (cfg.LEGACY_GRAB_HISTORY_FILE, cfg.user_grab_history_file(user_id)),
        (cfg.LEGACY_ORDERS_CACHE_FILE, cfg.user_orders_cache_file(user_id)),
        (cfg.LEGACY_PENDING_PAYMENT_FILE, cfg.user_pending_payment_file(user_id)),
        (cfg.LEGACY_ROUTE_EXPIRY_FILE, cfg.user_route_expiry_file(user_id)),
        (cfg.LEGACY_CALENDAR_OVERRIDES_FILE, cfg.user_calendar_overrides_file(user_id)),
        (cfg.LEGACY_NOTIFY_CONFIG_FILE, cfg.user_notify_config_file(user_id)),
        (cfg.LEGACY_SESSION_COOKIES, cfg.user_session_cookies_file(user_id)),
    ]
    return {src.name: _safe_move(src, dst) for src, dst in moves}


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #


def run_all_migrations() -> dict:
    """启动时跑一次。幂等 + marker 防重复。

    返回结构：
      - did_anything: bool         本次有没有实际改动
      - legacy_migrated: dict|None  老根目录文件迁移结果
      - whitelist_migrated: int     从 invites 迁到白名单的条数
      - session_idle_migrated: bool 是否把老 idle 配置迁到 app_settings
    """
    result = {
        "did_anything": False,
        "legacy_migrated": None,
        "whitelist_migrated": 0,
        "session_idle_migrated": False,
    }

    if cfg.WHITELIST_MIGRATED_MARKER.exists():
        return result

    # 1. 把老 invites 里 bound 的账号 → whitelist（保留原 user_id 以保留路径）
    legacy_invites = _read_legacy_invites()
    bound_users = [i for i in legacy_invites if i.get("bound_user_name")]

    # 2. 如果完全没有 invites 但有老根目录数据 → 给老用户分一个 user_id 迁移
    if not bound_users and has_legacy_data():
        new_entry = whitelist_store.add_whitelist(
            user_name_12306="<legacy_unbound>",
            note="老版本单租户数据自动迁移（请扫码后手动改 user_name_12306）",
            added_by="<migration>",
            identity_kind="legacy_name",
        )
        moved = _migrate_files_to_user(new_entry["user_id"])
        result["legacy_migrated"] = moved
        result["whitelist_migrated"] = 1
        result["did_anything"] = True
        log.info("老版本单租户数据迁移到 user_id=%s（请扫码登录后由 owner 修白名单）",
                 new_entry["user_id"])
    else:
        migrated_count = 0
        for inv in bound_users:
            bound = inv.get("bound_user_name")
            uid = inv.get("user_id")
            try:
                entry = whitelist_store.add_whitelist(
                    user_name_12306=bound,
                    note=inv.get("note") or "",
                    added_by="<migration>",
                    user_id=uid,
                    allow_notifications=bool(inv.get("allow_notifications")),
                    identity_kind="legacy_name",
                )
                if entry.get("user_id") == uid:
                    migrated_count += 1
                    log.info("迁移 invite → whitelist: user_id=%s 12306=%s", uid, bound)
                else:
                    log.info("白名单已含 12306=%s，跳过 invite user_id=%s", bound, uid)
            except Exception:
                log.exception("迁移 invite %s 失败", inv.get("code"))
        result["whitelist_migrated"] = migrated_count
        if migrated_count:
            result["did_anything"] = True

        # 顺带迁老根目录文件（如果 bound users 已存在但根目录还有老文件，给第一个 bound user）
        if has_legacy_data() and bound_users:
            primary_uid = bound_users[0].get("user_id")
            if primary_uid:
                moved = _migrate_files_to_user(primary_uid)
                result["legacy_migrated"] = moved
                result["did_anything"] = True

    # 3. 老 session_idle 配置 → app_settings.json
    idle = _read_legacy_idle()
    if idle is not None and not cfg.APP_SETTINGS_FILE.exists():
        try:
            app_settings.set_session_idle_seconds(idle if isinstance(idle, int) else None)
            result["session_idle_migrated"] = True
            result["did_anything"] = True
            log.info("迁移 session_idle_seconds=%s 到 app_settings.json", idle)
        except Exception:
            log.warning("迁移 session_idle 失败", exc_info=True)

    # 4. 写 marker 防止重复跑
    try:
        cfg.WHITELIST_MIGRATED_MARKER.parent.mkdir(parents=True, exist_ok=True)
        cfg.WHITELIST_MIGRATED_MARKER.write_text(
            "migration done\n", encoding="utf-8"
        )
    except OSError:
        log.warning("写 migration marker 失败（不影响功能）")

    return result
