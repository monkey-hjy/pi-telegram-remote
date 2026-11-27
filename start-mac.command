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
[[ -f config.toml ]] || { print -u2 -- '缺少 config.toml。请先在 config.toml 配置 bot_token、allowed_user_ids 和项目目录。'; exit 2; }
py=''
for candidate in python3.12 python3 python3.11; do
  if (( $+commands[$candidate] )) && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3,11))'; then py="$commands[$candidate]"; break; fi
done
[[ -n $py ]] || { print -u2 -- '需要 Python 3.11 或更高版本。'; exit 2; }
if [[ $mode == run ]]; then "$py" -m pi_remote --config config.toml doctor; fi
allowlist=$("$py" -c 'from pi_remote.config import load; print(", ".join(str(x) for x in load("config.toml").allowlist))')
has_cfg_token=$("$py" -c 'from pi_remote.config import load; print("1" if load("config.toml").bot_token else "0")')
print -- "允许私聊的白名单用户 ID：$allowlist（不是 Bot 的 ID）。如果不是你，请按 Ctrl+C，修改 config.toml。"
if [[ $mode == richcheck ]]; then print -- '仅向首个白名单私聊发样例并检查 Telegram 回执；不抢占轮询、不启动 Pi。'
else print -- '请使用没有被 Takopi 或其他程序接收消息的 Bot。'; fi
if [[ $has_cfg_token != 1 && -z ${TELEGRAM_BOT_TOKEN:-} ]]; then
  [[ -t 0 && -t 1 ]] || { print -u2 -- '请在 config.toml 中填写 bot_token，或设置 TELEGRAM_BOT_TOKEN 环境变量。'; exit 2; }
  IFS= read -rs 'TELEGRAM_BOT_TOKEN?Telegram Bot Token（粘贴后按回车，不回显）：' || { print; exit 1; }
  print
  [[ -n $TELEGRAM_BOT_TOKEN ]] || { print -u2 -- '未输入 Token，未启动。'; exit 2; }
  export TELEGRAM_BOT_TOKEN
fi
exec "$py" -m pi_remote --config config.toml "$mode"
