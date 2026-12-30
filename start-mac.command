#!/bin/sh
# 请直接运行，不要 source。交互式凭据由 Python 读取，不经过 shell。
set +x
set +v
set -eu
umask 077
mode=run
if [ "$#" -eq 1 ] && [ "$1" = --richcheck ]; then
  mode=richcheck
elif [ "$#" -ne 0 ]; then
  printf '%s\n' '用法：start-mac.command [--richcheck]' >&2
  exit 2
fi

export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
py=''
for candidate in python3.12 python3 python3.14 python3.13 python3.11; do
  if command -v "$candidate" >/dev/null 2>&1 &&
     script_dir=$("$candidate" -I -c '
import sys
from pathlib import Path
if sys.version_info < (3, 11):
    sys.exit(1)
print(Path(sys.argv[1]).resolve().parent)
' "$0"); then
    py=$(command -v "$candidate")
    case "$py" in /*) ;; *) py="$PWD/$py" ;; esac
    break
  fi
done
if [ -z "$py" ]; then
  printf '%s\n' '需要 Python 3.11 或更高版本。' >&2
  exit 2
fi

# Finder 双击从脚本目录读取默认配置。显式相对路径按调用者工作目录解释。
case "${PI_REMOTE_CONFIG:-}" in
  '') config_file="$script_dir/config.toml" ;;
  /*) config_file=$PI_REMOTE_CONFIG ;;
  '~/'*) config_file="$HOME/${PI_REMOTE_CONFIG#\~/}" ;;
  *) config_file="$PWD/$PI_REMOTE_CONFIG" ;;
esac
cd "$script_dir"
if [ ! -f "$config_file" ]; then
  printf '%s\n' '未找到配置。请将 config.example.toml 复制为 config.toml，或检查 PI_REMOTE_CONFIG。' >&2
  exit 2
fi
if [ "$mode" = run ]; then
  "$py" -m pi_remote --config "$config_file" doctor
  printf '%s\n' '请核对个人数字 ID 白名单，确保没有其他程序同时接收这个 Bot 的消息。'
else
  printf '%s\n' '仅向首个白名单私聊发送样例并检查 Telegram 回执，不轮询、不调用模型。'
fi
exec "$py" -m pi_remote --config "$config_file" "$mode" --prompt-token
