# Mac 语音合成 AI

工具箱中选择「3. Mac AI服务 → 2. 语音合成AI」。运行目录位于图像识别/语音合成，模型、独立 Python 环境、原始 Parquet、参考音色、缓存与日志都在该目录。

通过 110 的 POST /voice/speech 提交文本，按返回的 url 读取已存储 WAV。Mac 的 8112 端口提供内部 /voice/speech 推理。安装环境命令使用本项目交付的本地模型及引擎目录。服务日志为运行目录的 runtime/service.log。

## 新建音色

在本代码目录中使用 bash 执行以下命令，输入 5–15 秒的本地参考 WAV：

```bash
source env.sh
"$TTS_DIR/.venv/bin/python" add_voice.py my_voice "$TTS_DIR/downloads/my_voice.wav"
```

新增音色在下一次请求中可用。使用 GET /voice/profiles 查看档案。每个音色独立保存 reference.wav 与 profile.json，共用基础模型。
