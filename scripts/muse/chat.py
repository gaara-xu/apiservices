"""本机离线运行 Muse Glimmer 1.5，聊天记录只保留在当前进程。"""

import re
from pathlib import Path

from mlx_vlm import load
from mlx_vlm.generate import PromptCacheState, stream_generate

MODEL = Path(__file__).with_name("Muse-Glimmer-1.5-30B-MLX-4bit")
CONTEXT = 16_384
ANSWER = re.compile(r"(?:^|<\|start\|>assistant)\s*to\s*=\s*user\s*<\|message\|>")


# 仅在 Muse 进入面向用户的回复通道后逐字输出，兼容跨分词的通道标记。
def show_answer(chunks):
    header = ""
    reply = []
    visible = False
    for chunk in chunks:
        text = chunk.text
        if not visible:
            header += text
            match = ANSWER.search(header)
            if not match:
                header = header[-96:]
                continue
            visible = True
            text = header[match.end():]
        reply.append(text)
        print(text, end="", flush=True)
    print()
    if not visible:
        print("本轮未生成完整回答，请缩短问题后重试。")
    elif chunk.finish_reason == "length":
        print("已达到本轮生成上限。")
    return "".join(reply).strip()


# 使用本机模型模板和对话缓存，按完整问答轮次控制上下文大小。
def main():
    if not MODEL.is_dir():
        raise SystemExit(f"缺少本地模型目录 {MODEL}")
    model, processor = load(str(MODEL), trust_remote_code=False)
    history = []
    cache = PromptCacheState()
    print("可以开始对话了。输入 /clear 清空对话，/exit 退出。")
    while True:
        question = input("\n你 > ").strip()
        if question == "/exit":
            break
        if question == "/clear":
            history.clear()
            cache = PromptCacheState()
            print("对话已清空。")
            continue
        if not question:
            continue
        user = {"role": "user", "content": question}
        prompt = processor.apply_chat_template(
            history + [user], tokenize=False, add_generation_prompt=True,
            reasoning_effort="low",
        )
        remaining = CONTEXT - len(processor.tokenizer.encode(prompt, add_special_tokens=False))
        if remaining < 256:
            print("上下文剩余空间不足，请缩短问题或输入 /clear。")
            continue
        print("Muse > ", end="", flush=True)
        chunks = stream_generate(
            model, processor, prompt, prompt_cache_state=cache,
            max_tokens=min(4096, remaining), prefill_step_size=512,
            temperature=1.0, top_p=0.95, top_k=64,
        )
        answer = show_answer(chunks)
        if answer:
            history.extend([user, {"role": "assistant", "content": answer}])
        else:
            cache = PromptCacheState()


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print()
