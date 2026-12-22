"""Hearth의 AI 연결을 LangChain 채팅 모델로.

공급자마다 langchain_openai·langchain_google_genai…를 들이지 않고 llm.py를 감싼다 — 붐빔 재시도(화면의 기다림 안내·취소),
Ollama 여러 주소, 생각하는 모델의 출력 여유가 classic과 똑같이 돈다. 다른 LangChain 모델을 쓰려면 GraphContext.chat_model을 바꾼다.
"""
import threading
from typing import Any, Dict, Iterator, List, Optional, Tuple

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult

import llm
from config import AppSettings


def to_messages(system: str, user: str, history: List[Dict[str, str]]) -> List[BaseMessage]:
    past = [(HumanMessage if h["role"] == "user" else AIMessage)(content=h["content"]) for h in history]
    return [SystemMessage(content=system), *past, HumanMessage(content=user)]


def _split(messages: List[BaseMessage]) -> Tuple[str, str, List[Dict[str, str]]]:
    """LangChain 메시지 → llm.py가 받는 (system, user, history)"""
    system = "\n\n".join(str(m.text) for m in messages if isinstance(m, SystemMessage))
    turns = [m for m in messages if not isinstance(m, SystemMessage)]
    if not turns or not all(isinstance(m, (HumanMessage, AIMessage)) for m in turns) or not isinstance(turns[-1], HumanMessage):
        raise ValueError("HearthChatModel은 사용자·AI 글만 받고, 마지막은 사용자 글이어야 합니다(도구 호출은 아직 안 됨).")
    history = [{"role": "user" if isinstance(m, HumanMessage) else "assistant", "content": str(m.text)} for m in turns[:-1]]
    return system, str(turns[-1].text), history


class HearthChatModel(BaseChatModel):
    client: Any                      # llm.LLM
    max_tokens: int = 4000
    temperature: float = 0.3
    timeout: int = 180
    stop_event: Any = None           # threading.Event — 켜지면 받던 답을 멈춘다(⏹)

    @property
    def _llm_type(self) -> str:
        return "hearth"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        system, user, history = _split(messages)
        text = self.client.chat(system, user, max_tokens=self.max_tokens, temperature=self.temperature,
                                timeout=self.timeout, history=history)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=text))])

    def _stream(self, messages, stop=None, run_manager=None, **kwargs) -> Iterator[ChatGenerationChunk]:
        system, user, history = _split(messages)
        for piece in self.client.stream(system, user, max_tokens=self.max_tokens, temperature=self.temperature,
                                        timeout=self.timeout, history=history, stop=self.stop_event):
            yield ChatGenerationChunk(message=AIMessageChunk(content=piece))


def hearth_chat_model(settings: AppSettings, stop_event: Optional[threading.Event] = None) -> HearthChatModel:
    return HearthChatModel(client=llm.LLM(settings.llm_config()), stop_event=stop_event)
