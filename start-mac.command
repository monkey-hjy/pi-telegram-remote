#!/bin/zsh -f
# Run this file, do not source it. The token stays in this process and the bridge.
emulate -L zsh
unsetopt xtrace verbose
setopt errexit nounset pipefail
umask 077
mode=run
if (( $# == 1 )) && [[ $1 == --richcheck ]]; then mode=richcheck
elif (( $# != 0 )); then print -u2 -- '用法：start-mac.command [--richcheck]'; exit 2; fi
cd -- "${0:A:h}"
export PATH="${PATH}:/opt/homebrew/bin:/usr/local/bin"
[[ -f config.toml ]] || { print -u2 -- '缺少 config.toml。请先配置本人数字 owner_id 和要测试的本机项目目录。'; exit 2; }
py=''
for candidate in python3.12 python3 python3.11; do
  if (( $+commands[$candidate] )) && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3,11))'; then py="$commands[$candidate]"; break; fi
done
[[ -n $py ]] || { print -u2 -- '需要 Python 3.11 或更高版本。'; exit 2; }
if [[ $mode == run ]]; then "$py" -m pi_remote --config config.toml doctor; fi
owner=$("$py" -c 'import tomllib; from pathlib import Path; print(tomllib.loads(Path("config.toml").read_text())["owner_id"])')
print -- "允许私聊的个人数字 ID：$owner（不是 Bot 的 ID）。如果不是你，请按 Ctrl+C，修改 config.toml 的 owner_id。"
if [[ $mode == richcheck ]]; then print -- '仅向本人私聊发样例并检查 Telegram 回执；不抢占轮询、不启动 Pi。'
else print -- '请使用没有被 Takopi 或其他程序接收消息的 Bot。'; fi
if [[ -z ${TELEGRAM_BOT_TOKEN:-} ]]; then
  [[ -t 0 && -t 1 ]] || { print -u2 -- '请设置 TELEGRAM_BOT_TOKEN 环境变量，或从终端启动并输入 Token。'; exit 2; }
  IFS= read -rs 'TELEGRAM_BOT_TOKEN?Telegram Bot Token（粘贴后按回车，不回显）：' || { print; exit 1; }
  print
  [[ -n $TELEGRAM_BOT_TOKEN ]] || { print -u2 -- '未输入 Token，未启动。'; exit 2; }
fi
export TELEGRAM_BOT_TOKEN
exec "$py" -m pi_remote --config config.toml "$mode"
