import test from 'node:test';
import assert from 'node:assert/strict';
import {formatOperatorLog} from '../src/log-reasons.ts';

test('formats observer SYMBOL_MAPPING_UNRESOLVED:XAUUSD clearly in Vietnamese', () => {
 const out = formatOperatorLog({
  time: '2026-12-04T16:50:27Z',
  level: 'WARN',
  component: 'observer',
  event: 'sync_not_ready',
  symbol: 'XAUUSD',
  details: { reason: 'SYMBOL_MAPPING_UNRESOLVED:XAUUSD', blocking_reasons: [] },
 });
 assert.equal(out.summary, 'Chưa chọn được mã vàng của broker; bỏ qua lượt xử lý này.');
 assert.deepEqual(out.rawReasons, ['SYMBOL_MAPPING_UNRESOLVED:XAUUSD']);
});

test('formats STALE_TICK without inventing offset cause unless evidence exists', () => {
 const withoutEvidence = formatOperatorLog({
  time: '2026-12-04T16:00:00Z',
  level: 'WARN',
  component: 'market_intelligence',
  event: 'observation_skipped',
  symbol: 'BTCUSDm',
  details: { reason_code: 'STALE_TICK', tick_age_seconds: 7200 },
 });
 assert.match(withoutEvidence.summary, /Tick bị tính cũ/);
 assert.doesNotMatch(withoutEvidence.summary, /offset|múi giờ/i);

 const withEvidence = formatOperatorLog({
  time: '2026-12-04T16:00:00Z',
  level: 'WARN',
  component: 'market_intelligence',
  event: 'observation_skipped',
  symbol: 'BTCUSDm',
  details: { reason_code: 'STALE_TICK', tick_age_seconds: 7200, broker_utc_delta_seconds: 7200 },
 });
 assert.match(withEvidence.summary, /chênh lệch mốc giờ broker\/UTC/);
});

test('formats Pass 1 DAILY_LOSS_LIMIT, PASS1_NO_DIRECTION, missing reason, and strips secrets', () => {
 const riskBlocked = formatOperatorLog({
  time: '2026-12-04T13:32:23Z',
  level: 'INFO',
  component: 'candidate',
  event: 'MACRO_FLOW_STAGE_CHANGED',
  symbol: 'XAUUSD',
  details: { stage: 'RISK_BLOCKED', stage_reason: 'DAILY_LOSS_LIMIT', pass1_passed: true, bot_token: 'SECRET123' },
 });
 assert.equal(riskBlocked.summary, 'Đã qua Pass 1; bị chặn ở bước rủi ro: chạm giới hạn lỗ ngày.');
 assert.equal('bot_token' in (riskBlocked.safeDetails ?? {}), false);

 const pass1NoDir = formatOperatorLog({
  time: '2026-12-04T14:00:00Z',
  level: 'INFO',
  component: 'macro_pass1',
  event: 'MACRO_PASS1_DECISION',
  symbol: 'XAUUSD',
  details: { reason: 'PASS1_NO_DIRECTION' },
 });
 assert.equal(pass1NoDir.summary, 'Bị loại ở Pass 1: tin không cho hướng rõ ràng.');

 const missingReason = formatOperatorLog({
  time: '2026-12-04T14:01:00Z',
  level: 'WARN',
  component: 'observer',
  event: 'sync_not_ready',
  details: {},
 });
 assert.equal(missingReason.summary, 'Chưa có lý do từ worker.');
});
