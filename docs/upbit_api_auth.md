# Upbit API Auth (Snapshot)

Source: https://docs.upbit.com/kr/reference/auth

This file is a curated snapshot of the Upbit Developer Center "Auth" page
content to support local development and offline reference.

## Upbit API Usage Overview

- REST API and WebSocket access require API Key based authentication.
- Access Key and Secret Key are issued as a pair.
- Secret Key is shown only once at issuance and must be stored securely.
- Each API Key can register up to 10 allowed IP addresses.
- Permission groups must include the required scope for each API endpoint.

## API Key Permission Groups (Summary)

- Asset read: account balance, MyAsset websocket
- Order create: place/cancel orders
- Order read: order info, open/closed orders, MyOrder websocket
- Withdrawal: withdrawal requests and queries
- Deposit: deposit requests and queries
- Service info: service status, API key list

## JWT Token Basics

- JWT payload includes at least access_key and nonce.
- For signed REST requests with query parameters, a query_hash is required.
- Authorization header format: "Bearer {JWT}".

## REST + WebSocket Examples (High-Level)

- REST requests authenticate with Authorization header.
- Private WebSocket uses "wss://api.upbit.com/websocket/v1/private"
  with Authorization header.
- Public WebSocket uses "wss://api.upbit.com/websocket/v1"
  without auth for public market data.

## Notes

- The Korean documentation is the source of truth.
- Refer to the official docs for endpoint details and full permission list.

