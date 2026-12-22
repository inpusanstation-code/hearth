# -*- coding: utf-8 -*-
"""예시: 자동 실행이 걸리면 한 줄을 파일에 적는다. 이 파일을 복사해서 하고 싶은 일을 적으면 된다.

앱이 넘겨주는 것 (환경 변수 HEARTH_TRIGGER, JSON):
  name   자동 실행 이름
  why    걸린 이유 (예: "새로 들어오거나 바뀐 문서 2개")
  at     걸린 시각
  test   [시험 실행]으로 돌렸으면 true
  docs   그때의 문서들 [{"path": "폴더/파일.pdf", "file": "C:/…/폴더/파일.pdf"}, …]  (문서 조건일 때만)
  vault  기본 볼트 폴더
print 한 글은 앱의 실행 기록에 남는다.
"""
import json
import os
from pathlib import Path

info = json.loads(os.environ.get("HEARTH_TRIGGER", "{}"))
docs = ", ".join(d.get("path", "") for d in info.get("docs") or [])
line = f"{info.get('at', '')}  {info.get('name', '')}  {info.get('why', '')}  {docs}\n"
out = Path(__file__).with_name("example_log.txt")
with out.open("a", encoding="utf-8") as f:
    f.write(line)
print("기록함:", line.strip())
