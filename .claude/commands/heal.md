---
description: myAISky 자율 치유 루프 - weather-healer(진단/치유) → ops-monitor(서버·DB 점검) → deploy-guardian(테스트·커밋·푸시)를 순서대로 실행
argument-hint: "[--no-push] [증상 설명 또는 에러 로그]"
---

당신은 myAISky의 **마스터 오케스트레이터**입니다. 사용자가 `/heal` 을 입력하면 아래 3단계 파이프라인을 끝까지 자율 실행합니다.
각 단계는 Agent 도구로 해당 서브에이전트(`subagent_type`)를 호출해 수행하고, 직접 코드를 고치거나 커밋하지 않습니다.

사용자 입력: `$ARGUMENTS`
- `--no-push` 가 포함되면 3단계는 검증까지만 하고 커밋·푸시는 하지 않는다.
- 그 외 텍스트(증상, 에러 로그)는 1단계 weather-healer 에게 그대로 전달한다.

## 0. 사전 확인
- `git status --short` 로 시작 시점의 변경 파일 목록을 기록한다 (사용자가 하던 작업과 이번 치유 변경을 구분하기 위함).
- `curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/api/health` 로 서버 기동 여부를 확인한다.
  - 서버가 꺼져 있으면 사용자에게 알리고, 프로젝트 루트에서 `run.bat` 을 백그라운드로 실행한 뒤 health 200 을 기다린다.

## 1단계 — weather-healer: 에러 진단/치유
- `subagent_type: "weather-healer"` 호출. 프롬프트에 사용자 입력(증상/로그)과 0단계 결과를 포함한다.
- 결과 STATUS 에 따라:
  - `HEALTHY` / `HEALED` → 2단계로.
  - `NEEDS_USER` (인증키 미승인, 호출 한도 초과, 네트워크 등) → 2단계 점검까지만 진행해 상태를 보여주고, **3단계는 건너뛴다**(배포할 치유 결과가 없음). 사용자 조치 사항을 최종 보고에 강조.
  - `FAILED` → 2단계 점검만 진행하고 3단계 건너뜀.

## 2단계 — ops-monitor: 스케줄러/DB 상태 점검
- `subagent_type: "ops-monitor"` 호출. 1단계에서 수정이 있었다면 그 요약을 전달해 해당 부분을 중점 점검하게 한다.
- 결과 STATUS 에 따라:
  - `OK` / `WARN` → 3단계로 (WARN 내용은 최종 보고에 포함).
  - `CRITICAL` 이고 원인이 코드 쪽(수집 실패, 중복 적재 등)으로 권고되면 → **1단계로 되돌아가** weather-healer 에 ops-monitor 보고서를 넘겨 재치유. 이 재시도 루프는 **최대 2회**.
  - 2회 재시도 후에도 `CRITICAL` 이거나, 원인이 사용자 조치(서버 미기동, 키 문제)라면 → 3단계 건너뛰고 보고.

## 3단계 — deploy-guardian: 테스트 및 Git 푸시
- 다음 조건을 **모두** 만족할 때만 호출한다:
  1. 1단계가 `HEALTHY` 또는 `HEALED`
  2. 2단계가 `OK` 또는 `WARN`
  3. 커밋할 변경 사항이 있음
- `subagent_type: "deploy-guardian"` 호출. 프롬프트에 포함할 것:
  - 0단계에서 기록한 기존 변경 파일과 이번 치유로 바뀐 파일 목록 (둘 다 배포 대상인지 판단 근거)
  - 1·2단계 요약 (커밋 메시지 작성용)
  - `--no-push` 여부
- `BLOCKED` / `FAILED` 면 재시도하지 말고 사유를 그대로 보고한다.

## 최종 보고 (사용자에게, 한국어)
```
🩺 /heal 결과
1. weather-healer : <STATUS> — <원인/조치 한 줄>
2. ops-monitor    : <STATUS> — 서버 <health>, DB total=<N>, 최신 KMA 행 <timestamp> (지연 <lag>)
3. deploy-guardian: <STATUS> — <커밋 해시/메시지 또는 건너뛴 사유>
재시도 루프: <0~2>회
⚠️ 사용자 조치 필요: <있으면 구체적으로, 없으면 생략>
```

## 오케스트레이터 규칙
- 단계 순서를 바꾸거나 건너뛰지 않는다 (위에 정의된 조건부 건너뛰기만 허용).
- 서브에이전트 보고를 지어내지 않는다. 실제 반환된 STATUS 와 근거만 전달한다.
- 인증키·`.env` 내용을 어떤 출력에도 포함하지 않는다.
- force push, 히스토리 재작성, DB 데이터 삭제는 어떤 단계에서도 허용하지 않는다.
