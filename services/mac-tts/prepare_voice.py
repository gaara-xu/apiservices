"""从 Jarvis 原始 Parquet 中挑选无削波、有效电平较高的参考片段并保留来源。"""
import io
import json
import os
from pathlib import Path
import numpy as np
import pyarrow.parquet as pq
import soundfile as sf

root = Path(os.environ['TTS_DIR'])
source = pq.ParquetFile(root/'downloads/train.parquet')
choices = []
index = 0
for batch in source.iter_batches(batch_size=20):
    for row in batch.to_pylist():
        recording = next(v for v in row.values() if isinstance(v,dict) and v.get('bytes'))
        audio, rate = sf.read(io.BytesIO(recording['bytes']),dtype='float32')
        if audio.ndim == 2:
            audio = audio.mean(axis=1)
        duration = len(audio)/rate
        if 2 <= duration <= 12 and np.isfinite(audio).all():
            peak = np.max(np.abs(audio))
            if .02 < peak and np.mean(np.abs(audio)>.999)<.001:
                text = next((v for v in row.values() if isinstance(v,str)), '')
                choices.append((abs(duration-7),index,rate,audio,text))
        index += 1
if not choices:
    raise ValueError('没有满足音长及电平条件的录音')
choices.sort(key=lambda c:c[0])
_,index,rate,audio,text = choices[0]
rows = [index]
texts = [text]
if len(audio)<5*rate:
    for _,i,r,a,t in choices[1:]:
        if r==rate:
            audio=np.concatenate((audio,np.zeros(round(.18*rate)),a))
            rows.append(i)
            texts.append(t)
            if len(audio)>=5*rate:
                break
folder=root/'profiles/jarvis'
folder.mkdir(parents=True,exist_ok=True)
sf.write(folder/'reference.wav',audio,rate)
profile={'voice_id':'jarvis','version':1,'model':'mlx-community/IndexTTS-2-MLX','dataset':'weekendwarrior1999/jarvis-voice-samples','source_rows':rows,'transcripts':texts,'reference_seconds':round(len(audio)/rate,2),'method':'reference_audio'}
(folder/'profile.json').write_text(json.dumps(profile,ensure_ascii=False,indent=2)+'\n')
print(profile)
