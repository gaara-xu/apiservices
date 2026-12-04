#!/bin/bash
# 只接收固定的状态与重启动作，并返回实际 systemd 状态。
read -r -t 3 action || exit 1
case "$action" in
  restart) systemctl restart v2ray.service || { echo failed; exit 1; } ;;
  status) ;;
  *) echo invalid; exit 1 ;;
esac
systemctl is-active v2ray.service
