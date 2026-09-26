"""重置（或补建）管理员账号密码。

跑法（在 llm-gateway 目录）：

    set MYSQL_ROOT_PASSWORD=<管理员密码>          # 只在用 MySQL 时需要
    python tools/reset_admin_password.py --list
    python tools/reset_admin_password.py --username admin            # 自动生成新密码
    python tools/reset_admin_password.py --username admin --password '你想设的密码'
    python tools/reset_admin_password.py --delete admin              # 删掉，让下次启动重新建号

**为什么需要它**：初始密码只在启动日志里出现一次（设计如此，不落库明文）。
日志被清掉、或者接手的人换了，就再也没法登录 —— 而管理面没有「忘记密码」流程
（也不该有：那是给多租户产品用的，这里是内网单管理员）。
所以必须有一条**离线**的重置路径：能直接连库的人才能重置。

安全语义（和在线改密一致，不是绕过）：
- 密码仍然只存哈希（`store/admins.py::set_password` 用的是同一套 PBKDF2）；
- 重置会**递增 `token_version`**，所以该账号此前签发的 token 立即失效 ——
  否则「密码改了但旧 token 还有效」会让重置变得没有意义；
- 用 `--delete` 删号后，下次启动会按 `GW_BOOTSTRAP_ADMIN_*` 重新建号并打印一次性密码。

脚本**不打印密码到日志文件**，只打印到终端；`--password` 传的值不会被回显。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:  # noqa: BLE001
    pass

from gateway.config import load_settings  # noqa: E402
from gateway.store import Store  # noqa: E402


async def run(args: argparse.Namespace) -> int:
    settings = load_settings()
    if not settings.is_sqlite and not os.environ.get("GW_MYSQL_PASSWORD"):
        # 也允许从 .env / 环境里拿；这里只提示，不强制
        print(
            "提示：当前后端是 MySQL。密码来自 .env 的 GW_MYSQL_PASSWORD "
            "或进程环境变量（脚本不会自己去找管理员密码）。"
        )

    store = await Store.open(settings)
    try:
        admins = await store.admins.list_all()
        if args.list or not any((args.username, args.delete)):
            print(f"后端：{store.db.name}    管理员账号 {len(admins)} 个")
            for user in admins:
                print(
                    f"  #{user.id} {user.username:<16} {user.role:<12} "
                    f"{'启用' if user.enabled else '禁用'}  最近登录 {user.last_login_at or '—'}"
                )
            if not admins:
                print(
                    "\n  一个管理员都没有 —— 直接启动网关即可按 GW_BOOTSTRAP_ADMIN_* "
                    "创建初始账号（密码打印在启动日志里）。"
                )
            return 0

        target = args.delete or args.username
        user = await store.admins.get_by_username(target)
        if user is None:
            print(f"找不到账号：{target}", file=sys.stderr)
            return 2

        if args.delete:
            last_super = (
                user.role == "super_admin"
                and await store.admins.count_enabled_super_admins(exclude=user.id) == 0
            )
            if last_super and not settings.bootstrap_admin_enabled:
                # 这条拒绝是必要的：删掉最后一个超管 + 不自动建号 = 永久锁死管理面，
                # 而且没有任何在线手段能救（管理面本身进不去了）。
                print(
                    "拒绝：这是最后一个启用的超级管理员，而 GW_BOOTSTRAP_ADMIN_ENABLED=false\n"
                    "      —— 删掉之后没人能再进管理面。请二选一：\n"
                    "        · 用 --password 重置它的密码\n"
                    "        · 先建另一个超管，或把 GW_BOOTSTRAP_ADMIN_ENABLED 改成 true 再删",
                    file=sys.stderr,
                )
                return 2
            if not args.yes:
                print(f"将删除账号 {target}（不可恢复）。确认请加 --yes。")
                return 1
            await store.admins.delete(user.id)
            print(f"已删除账号 {target}。")
            if last_super:
                print(
                    "  这是最后一个超管，但 GW_BOOTSTRAP_ADMIN_ENABLED=true，\n"
                    "  所以下次启动会按 GW_BOOTSTRAP_ADMIN_* 重新建号，"
                    "并把一次性密码打印到启动日志里。"
                )
            return 0

        new_password = args.password or secrets.token_urlsafe(16)
        generated = not args.password
        await store.admins.set_password(user.id, new_password)
        print(f"已重置 {target} 的密码（token_version 已递增，旧 token 全部失效）。")
        if generated:
            print("\n  【新密码，只显示这一次 —— 请立刻保存到密码管理器】")
            print(f"    {new_password}")
        else:
            print("  （密码按你传入的值设置，未回显）")
        print("\n  现在用新密码登录控制台，登录后建议在「账号与权限」里再改一次。")
        return 0
    finally:
        await store.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="重置/补建管理员账号密码（离线操作）")
    parser.add_argument("--username", default="", help="要重置密码的账号")
    parser.add_argument("--password", default="", help="新密码；留空则自动生成")
    parser.add_argument("--delete", default="", help="删除该账号（下次启动会重新建号）")
    parser.add_argument("--list", action="store_true", help="只列出账号，不做修改")
    parser.add_argument("--yes", action="store_true", help="配合 --delete 跳过确认")
    args = parser.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
