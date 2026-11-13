"""🎧 녹음 파일 → 받아쓰기(Gemini가 소리를 직접 듣는다, 없으면 OpenAI Whisper) → 메모로 정리.
데스크톱 '녹음 파일로 노트'와 휴대폰 PC 연결 모드의 '녹음 파일로 메모'가 쓴다(키는 PC에). 휴대폰 모드는 mobile.html이 같은 일을 직접 한다.
서버에서 하므로 큰 파일도 Gemini 파일 올리기로 보낸다(브라우저처럼 CORS에 막히지 않는다).
"""
import base64
import re
import time

import requests

import prompts

GEMINI = "https://generativelanguage.googleapis.com"
INLINE_MAX = 14_000_000          # 이보다 크면 Gemini 파일 올리기
AUDIO_MIME = {"m4a": "audio/mp4", "mp4": "audio/mp4", "aac": "audio/aac", "mp3": "audio/mp3", "wav": "audio/wav", "ogg": "audio/ogg",
              "oga": "audio/ogg", "opus": "audio/ogg", "flac": "audio/flac", "webm": "audio/webm", "amr": "audio/amr", "3gp": "audio/3gpp",
              "aiff": "audio/aiff", "aif": "audio/aiff"}
ALT_MIME = {"audio/mp4": "audio/aac", "audio/mp3": "audio/mpeg"}


class TranscribeError(Exception):
    pass


def _err(r, who):
    try:
        j = r.json()
        msg = (j.get("error") or {}).get("message") if isinstance(j.get("error"), dict) else j.get("error") or j
    except Exception:
        msg = r.text
    return TranscribeError(f"{who} 오류 {r.status_code}: {str(msg)[:240]}")


def _gemini_part(data: bytes, mime: str, name: str, key: str) -> dict:
    if len(data) <= INLINE_MAX:
        return {"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode()}}
    r = requests.post(f"{GEMINI}/upload/v1beta/files", params={"key": key}, timeout=60, json={"file": {"display_name": name[:100]}},
                      headers={"X-Goog-Upload-Protocol": "resumable", "X-Goog-Upload-Command": "start",
                               "X-Goog-Upload-Header-Content-Length": str(len(data)), "X-Goog-Upload-Header-Content-Type": mime})
    url = r.headers.get("x-goog-upload-url")
    if not r.ok or not url:
        raise _err(r, "Gemini 파일 올리기")
    r = requests.post(url, data=data, timeout=600, headers={"X-Goog-Upload-Offset": "0", "X-Goog-Upload-Command": "upload, finalize"})
    if not r.ok:
        raise _err(r, "Gemini 파일 올리기")
    f = r.json().get("file") or {}
    for _ in range(150):
        if f.get("state") != "PROCESSING":
            break
        time.sleep(2)
        f = requests.get(f"{GEMINI}/v1beta/{f['name']}", params={"key": key}, timeout=30).json()
    if f.get("state") == "FAILED":
        raise TranscribeError("Gemini가 이 녹음 파일을 읽지 못했습니다.")
    return {"file_data": {"mime_type": f.get("mimeType") or mime, "file_uri": f.get("uri")}}


def gemini(data: bytes, name: str, key: str, model: str) -> str:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    mime = AUDIO_MIME.get(ext, "audio/mpeg")
    for m in [mime] + ([ALT_MIME[mime]] if mime in ALT_MIME else []):
        part = _gemini_part(data, m, name, key)
        r = requests.post(f"{GEMINI}/v1beta/models/{model}:generateContent", params={"key": key}, timeout=900,
                          json={"contents": [{"role": "user", "parts": [part, {"text": prompts.REC_TRANSCRIBE}]}],
                                "generationConfig": {"temperature": 0}})
        if r.status_code == 400 and m != ALT_MIME.get(mime, m) and len(data) <= INLINE_MAX:
            continue   # 이 형식 이름을 못 받으면 다음 이름으로(m4a: audio/mp4 → audio/aac)
        if not r.ok:
            raise _err(r, "Gemini")
        parts = (((r.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
        return "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    raise TranscribeError("Gemini가 이 녹음 형식을 받지 않습니다.")


def whisper(data: bytes, name: str, key: str, base: str) -> str:
    if len(data) > 25_000_000:
        raise TranscribeError(f"OpenAI 받아쓰기는 25MB까지예요(이 파일 {len(data) / 1e6:.1f}MB) — 나눠서 넣거나 Gemini 키를 넣어 주세요.")
    r = requests.post(base.rstrip("/") + "/audio/transcriptions", headers={"Authorization": f"Bearer {key}"}, timeout=900,
                      files={"file": (name, data)}, data={"model": "whisper-1", "response_format": "text"})
    if not r.ok:
        raise _err(r, "OpenAI")
    return r.text.strip()


def transcribe(data: bytes, name: str, settings) -> tuple:
    """(받아쓴 글, 쓴 곳)"""
    if settings.gemini_api_key:
        return gemini(data, name, settings.gemini_api_key, settings.gemini_model or "gemini-2.5-flash"), "gemini"
    if settings.openai_api_key and "openai.com" in (settings.openai_base_url or ""):
        return whisper(data, name, settings.openai_api_key, settings.openai_base_url), "openai"
    raise TranscribeError("녹음을 받아 적으려면 설정에 Gemini(소리를 직접 들음) 또는 OpenAI 키가 있어야 합니다. "
                          "Claude·Ollama는 소리를 받지 못합니다(정리는 지금 고른 AI로 합니다).")


def tidy(raw: str, style: str, llm_client) -> tuple:
    """(제목, 본문) — style: clean | list | raw (녹음 정리) · voice | voice_list | voice_raw (말로 쓰기 — 군말만 빼고 말투 그대로)"""
    if style in ("raw", "voice_raw"):
        return "", raw if style == "raw" else re.sub(r"(^|\s)(음+|어+|으+)(?=[\s,.!?]|$)", r"\1", raw).replace("  ", " ").strip()
    system = prompts.VOICE_SYSTEM if style.startswith("voice") else prompts.REC_SYSTEM
    out = llm_client.chat(system + (prompts.REC_LIST if style.endswith("list") else ""), "[받아쓰기 원문]\n" + raw,
                          max_tokens=6000, temperature=0.2, timeout=300)
    out = re.sub(r"<think>[\s\S]*?</think>", "", out).strip()
    m = re.match(r"^\s*제목\s*[:：]\s*(.+)\n+-{3,}\s*\n?", out)
    if m:
        return m.group(1).strip().strip("\"'「」"), out[m.end():].strip()
    return "", out
