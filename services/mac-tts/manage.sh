#!/bin/bash
# 由用户 launchd 管理独立语音进程，按服务标签启动、停止和检查状态。
set -eu
cd "$(dirname "$0")"
source env.sh
label=local.gaara.mac-tts
domain="gui/$(id -u)"
plist="$TTS_DIR/runtime/service.plist"
case "$1" in
    serve) exec "$TTS_DIR/.venv/bin/python" -m uvicorn server:app --host 0.0.0.0 --port 8112 ;;
    start)
        if ! launchctl print "$domain/$label" >/dev/null 2>&1; then
            "$TTS_DIR/.venv/bin/python" - "$plist" "$PWD" "$TTS_DIR" <<'PY'
import plistlib,sys
path,code,data=sys.argv[1:]
with open(path,'wb') as f:
    plistlib.dump(dict(Label='local.gaara.mac-tts',WorkingDirectory=code,RunAtLoad=True,ProgramArguments=['/bin/bash',code+'/manage.sh','serve'],StandardOutPath=data+'/runtime/service.log',StandardErrorPath=data+'/runtime/service.log'),f)
PY
            launchctl bootstrap "$domain" "$plist"
        else
            launchctl kickstart "$domain/$label"
        fi
        for ((i=0;i<180;i++)); do
            if curl --noproxy '*' -fsS --max-time 1 http://127.0.0.1:8112/voice/health/ready 2>/dev/null | grep -q mac-tts; then
                if ! "$TTS_DIR/.venv/bin/python" -c 'from server import register_address; register_address()'; then
                    echo '语音服务已就绪，110 暂不可达，后台将重试登记'
                    exit 0
                fi
                echo '语音服务已就绪，已向 110 登记地址'; exit 0
            fi
            if launchctl print "$domain/$label" | grep -Eq 'last exit code = [1-9][0-9]*' && ! launchctl print "$domain/$label" | grep -q 'state = running'; then
                tail -20 "$TTS_DIR/runtime/service.log"
                exit 1
            fi
            sleep 1
        done
        tail -20 "$TTS_DIR/runtime/service.log"; exit 1 ;;
    stop) if launchctl print "$domain/$label" >/dev/null 2>&1; then
            launchctl bootout "$domain/$label"
            for ((i=0;i<60;i++)); do
                if ! launchctl print "$domain/$label" >/dev/null 2>&1 && ! curl --noproxy '*' -fsS --max-time 1 http://127.0.0.1:8112/voice/health/ready >/dev/null 2>&1; then exit 0; fi
                sleep 1
            done
            echo '等待语音进程退出超时'; exit 1
        fi ;;
    restart) bash "$0" stop && bash "$0" start ;;
    status) if curl --noproxy '*' -fsS --max-time 2 http://127.0.0.1:8112/voice/health/ready 2>/dev/null; then echo; else echo '语音服务离线'; fi ;;
esac
