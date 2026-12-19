#!/usr/bin/env bash
# TG 群管机器人一键部署（交互式）
# 用法: bash install.sh
set -euo pipefail

REPO_RAW="https://raw.githubusercontent.com/Q303835/My_TG_bot/main"
INSTALL_DIR="/opt/tg-guard"
SERVICE_FILE="/etc/systemd/system/tg-guard.service"

if [ "$(id -u)" -ne 0 ]; then
  echo "请用 root 运行: sudo bash install.sh"
  exit 1
fi
command -v python3 >/dev/null || { echo "缺少 python3，请先安装"; exit 1; }
command -v curl >/dev/null || { echo "缺少 curl，请先安装"; exit 1; }

echo "=== TG 群管机器人 ==="
echo "  1) 安装 / 重新部署"
echo "  2) 卸载"
read -rp "请选择 [1]: " ACTION
if [ "${ACTION:-1}" = "2" ]; then
  read -rp "确认卸载？将停止服务并删除 $INSTALL_DIR 和管理命令 [y/N]: " CONFIRM
  case "${CONFIRM:-N}" in
    y|Y) ;;
    *) echo "已取消"; exit 0 ;;
  esac
  systemctl disable --now tg-guard 2>/dev/null || true
  rm -f "$SERVICE_FILE" /usr/local/bin/tg-guard
  rm -rf "$INSTALL_DIR"
  systemctl daemon-reload
  echo "✅ 已卸载。记得去群里把 bot 管理员移除。"
  exit 0
fi
echo
echo "前提: 已在 BotFather 建好 bot；不要和青龙通知共用同一个 bot。"
echo

# 已装过则读旧配置作默认，重新部署不用重填
env_old() { grep -o "Environment=$1=[^ ]*" "$SERVICE_FILE" 2>/dev/null | head -1 | cut -d= -f3-; }
OLD_TOKEN="$(env_old BOT_TOKEN || true)"
OLD_MODE="$(env_old VERIFY_MODE || true)"
OLD_CAPTCHA="$(env_old CAPTCHA_MAX || true)"
OLD_WELCOME="$(env_old WELCOME_DELETE_SECONDS || true)"
[ -n "$OLD_TOKEN" ] && echo "检测到已部署，回车即保留原 Token 和原设置。"

# 1. Token（隐藏输入）
while true; do
  if [ -n "$OLD_TOKEN" ]; then
    read -rsp "请输入 Bot Token（输入不显示，回车保留原 Token）: " BOT_TOKEN
  else
    read -rsp "请输入 Bot Token（输入不显示）: " BOT_TOKEN
  fi
  echo
  BOT_TOKEN="${BOT_TOKEN:-$OLD_TOKEN}"
  [ -n "$BOT_TOKEN" ] && break
  echo "Token 不能为空"
done

# 2. 验证模式
echo
echo "验证模式:"
echo "  1) 私信验证（审核卡片 + 私信答题，推荐）"
echo "  2) 群内验证（进群禁言出题）"
if [ "$OLD_MODE" = "group" ]; then MODE_DEFAULT=2; else MODE_DEFAULT=1; fi
read -rp "请选择 [$MODE_DEFAULT]: " MODE_CHOICE
case "${MODE_CHOICE:-$MODE_DEFAULT}" in
  2) VERIFY_MODE="group" ;;
  *) VERIFY_MODE="private" ;;
esac

# 3. 算术题范围
read -rp "算术题最大数（两个数相加）[${OLD_CAPTCHA:-25}]: " CAPTCHA_MAX
CAPTCHA_MAX="${CAPTCHA_MAX:-${OLD_CAPTCHA:-25}}"

# 4. 欢迎语删除秒数
read -rp "欢迎语自动删除秒数（0=不删）[${OLD_WELCOME:-10}]: " WELCOME_DELETE_SECONDS
WELCOME_DELETE_SECONDS="${WELCOME_DELETE_SECONDS:-${OLD_WELCOME:-10}}"

echo
echo "模式=$VERIFY_MODE 算术题最大数=$CAPTCHA_MAX 欢迎语删除=${WELCOME_DELETE_SECONDS}s"
read -rp "确认部署？[Y/n]: " CONFIRM
case "${CONFIRM:-Y}" in
  n|N) echo "已取消"; exit 0 ;;
esac

# 下载脚本（本地有就用本地）
mkdir -p "$INSTALL_DIR"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$SCRIPT_DIR/tg_group_guard.py" ]; then
  cp "$SCRIPT_DIR/tg_group_guard.py" "$INSTALL_DIR/"
  [ -f "$SCRIPT_DIR/tg-guard" ] && cp "$SCRIPT_DIR/tg-guard" /usr/local/bin/tg-guard
  [ -f "$SCRIPT_DIR/README.md" ] && cp "$SCRIPT_DIR/README.md" "$INSTALL_DIR/"
else
  curl -fsSL "$REPO_RAW/tg_group_guard.py" -o "$INSTALL_DIR/tg_group_guard.py"
  curl -fsSL "$REPO_RAW/tg-guard" -o /usr/local/bin/tg-guard
  curl -fsSL "$REPO_RAW/README.md" -o "$INSTALL_DIR/README.md" || true
fi
chmod +x /usr/local/bin/tg-guard

# 备份旧 service
[ -f "$SERVICE_FILE" ] && cp "$SERVICE_FILE" "$SERVICE_FILE.bak-$(date +%Y%m%d%H%M%S)"

cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=TG group guard
After=network.target

[Service]
Environment=BOT_TOKEN=$BOT_TOKEN
Environment=VERIFY_MODE=$VERIFY_MODE
Environment=CAPTCHA_MAX=$CAPTCHA_MAX
Environment=WELCOME_DELETE_SECONDS=$WELCOME_DELETE_SECONDS
ExecStart=/usr/bin/python3 $INSTALL_DIR/tg_group_guard.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
chmod 600 "$SERVICE_FILE"

systemctl daemon-reload
systemctl enable tg-guard >/dev/null 2>&1 || true
# 必须 restart：enable --now 对已运行的服务不会重启，改的模式/Token 不生效
systemctl restart tg-guard
sleep 3

echo
if systemctl is-active --quiet tg-guard; then
  echo "✅ 部署成功，服务运行中"
  journalctl -u tg-guard -n 3 --no-pager || true
else
  echo "❌ 服务没起来，看日志: journalctl -u tg-guard -n 20"
  exit 1
fi

echo
echo "=== TG 端设置步骤 ==="
echo "1. BotFather 的 Group Privacy 保持默认即可（管理员 bot 能收所有群消息）"
echo "2. 把 bot 拉进群，设为管理员，勾「删除消息」+「封禁用户/限制成员」+「通过链接邀请用户」"
echo "3. 群设置 -> 管理员/权限 -> 开启「批准新成员」（新成员需批准才能加入）"
echo "4. 用小号点邀请链接申请入群测试验证流程"
echo
echo "管理命令: tg-guard（菜单）/ tg-guard log / tg-guard restart"
echo "卸载: 重新运行本脚本选 2"
