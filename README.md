# TG 群管机器人（自建版 · 当前规则）

零依赖纯 Python 标准库，任意 VPS 上 `python3` 直接跑。2026-12-19 定版，部署目录 `/opt/tg-guard/`，systemd 服务 `tg-guard`。多人同时加群由 16 线程并发处理，CAS 查询结果缓存 1 小时，不会排队卡住。

## 现在做四件事

1. **自动审批入群申请**：群开「批准新成员」时，有人申请先查 CAS，没命中自动通过。
2. **CAS 共享黑名单**：申请时命中直接拒绝；直接进群命中直接封禁。CAS 接口异常时自动放行，不误伤。
3. **新成员算术验证**：进群立刻禁言，群里发带 @提及的算术题（推荐两个 2~25 的数相加，代码默认上限 30，4 个答案横排按钮，新人点通知即可跳到题目）。
   - 答对：解除禁言，验证题删除，群里发带 @提及的欢迎语，**欢迎语 10 秒后自动删除**（`WELCOME_DELETE_SECONDS=10`）。
   - **答错 1 次就踢出**（不封禁，文案为「答错或超时将被移出（可退群重新加入）」）。
   - 5 分钟超时没答：踢出，可重新加入。

4. **防刷屏**：10 秒内发超过 6 条禁言 5 分钟，群里提示 10 秒自动删，管理员豁免。参数 `FLOOD_LIMIT`/`FLOOD_WINDOW`/`FLOOD_MUTE_MINUTES` 可调。

## 两种验证模式（`VERIFY_MODE`）

- `VERIFY_MODE=group`（默认）：自动批准进群 → 禁言 → 群里出算术题，答对解除。
- `VERIFY_MODE=private`：新人申请后群里立刻只发一张审核卡片（CAS 黑名单后台查，命中撤卡拒绝，不拖慢卡片）（👉 点击这里私信验证 👈 / 通过 / 拒绝 / 拒绝并举报骚扰），新人点按钮去机器人私信答算术题，答对自动批准进群 + 欢迎语，私信里给「点击返回群组」按钮，答错或 5 分钟超时拒绝申请；重复点私信按钮还是同一道题；管理员也可点卡片手动通过/拒绝/拒绝并封禁。验证全程不在群里刷屏，广告号连群都进不来，代价是新人要多点一步去私信。

切模式就是改 service 里的 `Environment=VERIFY_MODE=private`（或 `group`）后重启；群必须开「批准新成员」，bot 管理员权限要勾「通过链接邀请用户」。

**没有的功能**：链接/黑名单词过滤、垃圾广告封禁。群里正常聊天机器人不管。

## 自己管理

SSH 登录服务器后只记一个命令：

```bash
tg-guard
```

菜单数字选择：1 状态 / 2 最近日志 / 3 实时日志 / 4 重启 / 5 启动 / 6 停止 / 7 改配置（保存后自动重载重启）/ 8 改代码（编辑前自动备份，改完自动重启）/ 9 备份 / 0 恢复备份 / q 退出。也可以带参数：`tg-guard log`、`tg-guard restart`、`tg-guard config`。

文件位置：

- 脚本：`/opt/tg-guard/tg_group_guard.py`
- 待验证状态：`/opt/tg-guard/state.json`（重启/改设置后自动恢复待验证名单，别手动删；禁言另带约 7 分钟截止兜底，机器人挂了也会自动解禁）
- 说明：`/opt/tg-guard/README.md`
- 备份：`/opt/tg-guard/*.bak-*`（改坏了用菜单 0 恢复）
- 服务配置：`/etc/systemd/system/tg-guard.service`（token 在这里面，别发给别人、别进 GitHub）

## 能改的配置

`tg-guard` 菜单选 7，在 service 文件里加 `Environment=` 行，保存自动重启：

- `CAPTCHA_TIMEOUT=300` — 验证超时秒数（默认 300）
- `CAPTCHA_MAX=25` — 算术题每个加数的上限（推荐 25，即两个 2~25 相加、和最大 50；代码默认 30）
- `CAS_CHECK=0` — 关 CAS 黑名单（默认开）
- `WELCOME_TEXT=你的文案 {name}` — 欢迎语，`{name}` 自动换成新人名字
- `WELCOME_DELETE_SECONDS=10` — 欢迎语几秒后删（推荐 10，代码默认 30，设 0 不删）
- `GROUP_IDS=-1001234567890` — 只管指定群（不填 = 管 bot 所在所有群）
- `VERIFY_MODE=private` — 私信验证模式（默认 `group` 群内验证，区别见上）

## 一键部署（交互式）

前提：BotFather 建好 bot 拿 token。**不要和青龙通知共用同一个 bot**——长轮询同一个 token 只能跑一个实例。

VPS 上 root 运行一行，按提示填 token、选验证模式即可：

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/Q303835/My_TG_bot/main/install.sh)
```

脚本是菜单式：选 1 安装/重新部署，选 2 卸载（停服务、删 `/opt/tg-guard/` 和管理命令）。

### TG 端设置步骤

1. **BotFather**：`/mybots` 选你的 bot → Bot Settings → Group Privacy → **Turn off**（防刷屏需要读群消息；改完要把 bot 移出群再拉回来才生效）。
2. 把 bot 拉进群，设为**管理员**，勾「删除消息」+「封禁用户/限制成员」+「通过链接邀请用户」。
3. 群设置 → 开启**「批准新成员」**（新成员需批准才能加入）。
4. 用小号点邀请链接申请入群，测试验证流程。

管理命令 `tg-guard`（菜单）/ `tg-guard log` / `tg-guard restart`。
