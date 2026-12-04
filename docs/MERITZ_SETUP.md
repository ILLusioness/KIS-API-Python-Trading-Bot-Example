# 메리츠증권 Open API 전환 가이드

한투(KIS) 대신 메리츠증권으로 이 봇을 돌릴 때 설정입니다. 전략 코드(무매 V4)는 그대로 두고, 브로커 계층만 바꿉니다.

## 1. 준비

1. 메리츠증권 해외주식 계좌 개설
2. [Open API 포털](https://openapi.imeritz.com)에서 API 신청·앱키/시크릿 발급
3. 포털에서 **해외주식 주문·조회 권한**이 앱키에 붙어 있는지 확인 (`0760`이면 권한 재신청)
4. 한투 계좌의 SOXL 등 보유를 메리츠로 **이체/대체**한 뒤, 봇 `data/` 장부는 그대로 두고 `/sync`로 잔고만 맞출 것

메리츠는 앱키에 계좌가 묶입니다. 요청에 계좌번호를 넣지 않습니다. 모의투자는 없습니다.

## 2. `.env`

```bash
BROKER=meritz
APP_KEY=메리츠_앱키
APP_SECRET=메리츠_시크릿
# CANO는 선택(토큰 파일명 라벨). 없어도 됨
CANO=meritz
TELEGRAM_TOKEN=...
ADMIN_CHAT_ID=...
```

한투로 되돌릴 때는 `BROKER=kis`와 한투 키·`CANO`를 다시 넣으면 됩니다.

## 3. GCP에서 업데이트

```bash
cd /path/to/bot
# .env 수정 후
# 텔레그램 /update 또는 git pull + 프로세스 재시작
```

## 4. 동작 확인

1. 봇 기동 로그에 `🔌 [Broker] backend=meritz`가 보이는지
2. 텔레그램에서 잔고/통합지시서(`/sync`)가 메리츠 잔고와 맞는지
3. 장 시작 전 **1주 소액 LOC**로 접수·취소가 되는지 한 번 확인

## 5. 주문 코드 대응

| 봇 order_type | 메리츠 oder_cls_code | 조건 |
| --- | --- | --- |
| LIMIT | 01 | 0 |
| LOC | 32 | 7 (종가) |
| MOC | 34 | 7 |
| VWAP | 37 | 0 |

응답은 기존 스케줄러가 쓰는 `rt_cd` / `odno` / `sll_buy_dvsn_cd` 형태로 정규화합니다.

## 6. 주의

- 초당 호출 한도: 앱키당 REST 합산 약 10건 (`EGW00200`)
- 주문 경고(`warn_cls_code` 1·3)는 봇이 `warn_cnfr_yn=Y`로 한 번 재전송합니다
- `mac_address` 헤더는 자동 생성됩니다
- 수수료·환전 우대는 메리츠 이벤트/계좌 조건을 앱·고객센터에서 확인하세요
