"""人工核实后恢复旧用户，保留任务、历史和原有权限。

旧管理员无法进入网页时，先停止服务，在共用原数据卷的维护容器内执行：
  python -m app.account_recovery --user-id 原用户ID --account-name 12306唯一用户名 --confirm
必须通过本人或可信渠道核对归属；姓名、旧登录凭据都不能代替核实。
维护时暂停服务是为了避免两个进程同时改写用户文件。普通旧用户可由已核实管理员在网页恢复。
"""
from __future__ import annotations

import argparse
import re

from . import login_service, sessions_store, whitelist_store


def restore_account(user_id: str, account_name: str, *, confirmed: bool = False) -> dict:
    if confirmed is not True:
        raise ValueError("请先独立核实原用户与12306唯一用户名的归属，不能只凭姓名或旧登录记录")
    account_name = account_name.strip()
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{5,29}", account_name):
        raise ValueError("请填写12306个人信息中的唯一用户名，不能填写姓名")
    # 与网页的12306调用使用同一把锁。先清理不可信凭据，再开放新身份。
    with login_service._12306_call_lock(user_id), whitelist_store._store.lock:
        entry = whitelist_store.get_by_user_id(user_id)
        if not entry:
            raise ValueError("原用户不存在")
        existing = whitelist_store.get_by_user_name(account_name)
        if existing and existing["user_id"] != user_id:
            raise ValueError("该12306用户名已绑定其他用户，请先核对，不能覆盖现有账号")
        if entry.get("identity_kind") == "username":
            if entry.get("user_name_12306") != account_name:
                raise ValueError("已核实的账号不能通过旧用户恢复流程更换")
            return entry
        if entry.get("disabled"):
            raise ValueError("原用户已禁用，请先由管理员核实是否恢复其使用权限")
        login_service.logout(user_id)
        sessions_store.delete_sessions_for_user(user_id)
        return whitelist_store.bind_verified_account(user_id, account_name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-id", required=True)
    parser.add_argument("--account-name", required=True)
    parser.add_argument("--confirm", action="store_true", help="已通过本人或可信渠道独立核实账号归属")
    args = parser.parse_args()
    try:
        restore_account(args.user_id, args.account_name, confirmed=args.confirm)
    except ValueError as exc:
        parser.error(str(exc))
    print("原用户身份已恢复，旧登录凭据已清除；任务和历史保留，请重新扫码登录。")


if __name__ == "__main__":
    main()
