"""本地 mock 上游：模拟 MiMo /v1/chat/completions 的非流式与流式返回，
用于在没有真实 API Key 时验证代理的端到端行为。
"""

import base64
import io
import json
import os
import struct
import wave

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
import uvicorn


def make_wav_b64(duration_s: float = 0.2, rate: int = 24000) -> str:
    buf = io.BytesIO()
    n = int(rate * duration_s)
    frames = b"".join(struct.pack("<h", int(12000 * (i % 48) / 48)) for i in range(n))
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)
    return base64.b64encode(buf.getvalue()).decode()


WAV_B64 = make_wav_b64()

app = FastAPI()


@app.post("/v1/chat/completions")
async def completions(request: Request):
    body = await request.json()
    # 校验代理是否正确注入了样本
    audio = body.get("audio") or {}
    voice = audio.get("voice", "")
    model = body.get("model", "")
    presets = {"mimo_default", "冰糖", "茉莉", "苏打", "白桦", "Mia", "Chloe", "Milo", "Dean"}
    if model.endswith("voiceclone"):
        if not voice.startswith("data:audio/"):
            return JSONResponse(
                {"error": {"message": f"mock: voice 未注入样本, got {voice!r}", "type": "mock_error"}}, status_code=400
            )
    elif not (voice.startswith("data:audio/") or voice in presets):
        return JSONResponse(
            {"error": {"message": f"mock: 未知预置音色 {voice!r}", "type": "mock_error"}}, status_code=400
        )
    if not model.startswith("mimo-v2.5-tts"):
        return JSONResponse({"error": {"message": f"mock: 意外模型 {model}"}}, status_code=400)
    assistant_text = next((m["content"] for m in body.get("messages", []) if m.get("role") == "assistant"), "")

    if body.get("stream"):
        async def gen():
            chunk = {
                "id": "mock-1",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {"audio": {"data": WAV_B64, "format": "pcm16"}}}],
            }
            yield f"data: {json.dumps(chunk)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    return JSONResponse(
        {
            "id": "mock-1",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": assistant_text,
                        "audio": {"data": WAV_B64, "format": audio.get("format", "wav")},
                    },
                    "finish_reason": "stop",
                }
            ],
        }
    )


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("MOCK_PORT", "9099")))
