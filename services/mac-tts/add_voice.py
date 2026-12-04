"""将本地参考 WAV 建为新音色，已存在的档案不能覆盖。"""
import argparse
import json
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
import numpy as np
import soundfile as sf

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('voice_id')
parser.add_argument('wav',type=Path)
args=parser.parse_args()
if not re.fullmatch(r'[A-Za-z0-9_-]+',args.voice_id):
    parser.error('音色名称可使用英文字母、数字、下划线和短横线')
audio,rate=sf.read(args.wav,always_2d=True)
seconds=len(audio)/rate
if not 5<=seconds<=15 or not np.isfinite(audio).all() or np.abs(audio).max()<.001:
    parser.error('需要 5–15 秒的有效人声 WAV')
parent=Path(os.environ['TTS_DIR'])/'profiles'
target=parent/args.voice_id
if target.exists():
    parser.error('音色已存在')
with TemporaryDirectory(dir=parent) as tmp:
    staging=Path(tmp)/'voice'
    staging.mkdir()
    sf.write(staging/'reference.wav',audio.mean(axis=1),rate)
    meta={'voice_id':args.voice_id,'version':1,'model':'mlx-community/IndexTTS-2-MLX','method':'reference_audio','reference_seconds':round(seconds,2),'source':args.wav.name}
    (staging/'profile.json').write_text(json.dumps(meta,ensure_ascii=False,indent=2))
    staging.rename(target)
print(target)
