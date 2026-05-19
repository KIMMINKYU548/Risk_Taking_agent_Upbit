# Upbit API Auth (Full - Offline Copy)

Source: https://docs.upbit.com/kr/reference/auth

> This file is an offline copy based on the provided reference content.
> The Korean documentation is the source of truth.

## 업비트 API 사용 안내

- 개요
- 인증
- 요청 수 제한(Rate Limits)
- REST API 사용 및 에러 안내
- WebSocket 사용 및 에러 안내

## QUOTATION API

- 페어(Trading Pairs)
  - 페어 목록 조회
- 캔들(OHLCV)
  - 초(Second) 캔들 조회
  - 분(Minute) 캔들 조회
  - 일(Day) 캔들 조회
  - 주(Week) 캔들 조회
  - 월(Month) 캔들 조회
  - 연(Year) 캔들 조회
- 체결(Trade)
  - 최근 체결 내역 조회
- 현재가(Ticker)
  - 페어 단위 현재가 조회
  - 마켓 단위 현재가 조회
- 호가(Orderbook)
  - 호가 조회
  - 호가 정책 조회

## EXCHANGE API

- 자산(Asset)
  - 계정 잔고 조회
- 주문(Order)
  - 페어별 주문 가능 정보 조회
  - 주문 생성
  - 주문 생성 테스트
  - 개별 주문 조회
  - id로 주문 목록 조회
  - 체결 대기 주문 목록 조회
  - 종료 주문 목록 조회
  - 개별 주문 취소 접수
  - id로 주문 목록 취소 접수
  - 주문 일괄 취소 접수
  - 취소 후 재주문
- 출금(Withdrawal)
  - 출금 가능 정보 조회
  - 출금 허용 주소 목록 조회
  - 디지털 자산 출금 요청
  - 원화 출금 요청
  - 개별 출금 조회
  - 출금 목록 조회
  - 디지털 자산 출금 취소 요청
- 입금(Deposit)
  - 디지털 자산 입금 가능 정보 조회
  - 입금 주소 생성 요청
  - 개별 입금 주소 조회
  - 입금 주소 목록 조회
  - 원화 입금
  - 개별 입금 조회
  - 입금 목록 조회
  - 트래블룰 검증
    - 계정주 확인 서비스 지원 거래소 목록 조회
    - 입금 UUID로 계정주 검증 요청
    - 입금 TxID로 계정주 검증 요청
- 서비스 정보(Service)
  - 입출금 서비스 상태 조회
  - API Key 목록 조회

## Websocket

- 현재가 (Ticker)
- 체결 (Trade)
- 호가 (Orderbook)
- 캔들 (Candle)
- 내 주문 및 체결 (MyOrder)
- 내 자산 (MyAsset)
- 구독 중인 스트림 목록 조회

## DEPRECATED

- 호가 모아보기 단위 조회

# 인증

REST API 및 WebSocket 사용을 위한 인증 가이드입니다.

거래 및 자산 관리(Exchange) REST API를 호출하거나 WebSocket 데이터를 수신하려면 API Key 기반의 인증이 반드시 필요합니다. 본 가이드를 통해 인증 방식을 확인하고 언어별 구현 예시를 참고 할 수 있습니다.

## API Key

### API Key 발급 및 구조 안내

- API Key 발급 가이드를 참고해 API Key를 발급
- 호출지 IP를 허용 목록에 등록 (최대 10개)
- API Key는 Access Key / Secret Key 쌍으로 구성
- Secret Key는 발급 시에만 확인 가능, 외부 노출 금지

### API Key의 권한 그룹

API 호출 시 권한 오류가 발생했다면 필요한 권한이 포함되어 있는지 확인합니다.

#### Exchange REST API 및 WebSocket 타입 별 필요 API Key 권한 그룹

| 권한 그룹 | 허용 REST API | 허용 WebSocket 타입 |
| --- | --- | --- |
| - | 서비스 - 통화별 입출금 서비스 상태 조회, 서비스 - API Key 목록 조회 | - |
| 자산조회 | 자산 - 계정 잔고 조회 | 내 자산(MyAsset) |
| 주문하기 | 주문 생성, 주문 생성 테스트, 단일 주문 취소, 지정 주문 목록 취소, 주문 일괄 취소, 취소 후 재주문 | - |
| 주문조회 | 주문 가능정보 조회, 단일 주문 조회, 주문 목록 조회, 체결 대기 주문 조회, 종료 주문 조회 | 내 주문 및 체결(MyOrder) |
| 출금하기 | 디지털 자산 출금, 원화 출금, 디지털 자산 출금 취소 | - |
| 출금조회 | 출금 가능 정보 조회, 출금 허용 주소 목록 조회, 단일 출금 조회, 출금 목록 조회 | - |
| 입금하기 | 원화 입금, 입금 UUID로 트래블룰 검증 요청, 입금 TXID로 트래블룰 검증 요청 | - |
| 입금 조회 | 입금 주소 생성, 입금 가능 통화 조회, 단일 입금 주소 조회, 입금 주소 목록 조회, 단일 입금 조회, 입금 목록 조회, 트래블룰 지원 거래소 목록 조회 | - |

## 인증 토큰

- JWT 토큰 구조
- JWT 생성 가이드 - 페이로드의 query_hash 값 생성 안내
- 인증 토큰 전송 방식
- JWT 토큰 생성 가이드 - 코드 예시

### WebSocket 연결 요청 예시 (요약)

Python/Java/Node 예시 모두 JWT 토큰 생성 후 헤더에 `Authorization: Bearer {jwt}` 추가.

## Notice

- English 버전은 자동 번역본이며 한국어 버전이 우선.

## License / Terms

- Upbit 이용약관 및 OPEN API 이용약관에 따라 허용된 방법 이외의 사용/복제/배포 금지.

