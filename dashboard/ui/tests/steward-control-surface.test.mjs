import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';

const controls = readFileSync(new URL('../src/StrategyControls.tsx', import.meta.url), 'utf8');
const types = readFileSync(new URL('../src/types.ts', import.meta.url), 'utf8');
const setup = readFileSync(new URL('../src/SetupConsole.tsx', import.meta.url), 'utf8');

test('First Run & Settings owns the only Steward control panel', () => {
  assert.match(setup, /<StewardPanel owner=\{owner\}/);
  assert.doesNotMatch(controls, /<StewardPanel owner=/);
  assert.doesNotMatch(controls, /STEWARD \?|ch\?a kh\?p|tr\?\?c|L\? do|Ph\?m vi|\uFFFD/);
});

test('Steward operator surface supports SHADOW and gated ACTIVE preview/apply', () => {
  assert.match(controls, /useState<"SHADOW"\|"ACTIVE">\("SHADOW"\)/);
  assert.match(controls, /aria-label="Steward mode" value=\{mode\}/);
  assert.match(controls, /<option value="SHADOW">SHADOW \(fail-safe\)<\/option>/);
  assert.match(controls, /<option value="ACTIVE">ACTIVE \(rank\/demote only\)<\/option>/);
  assert.match(controls, /FOREX_AI_STEWARD_MODE=RANKING_ACTIVE ceiling/);
  assert.match(controls, /authenticated Owner preview\/CAS\/apply/);
  assert.match(controls, /exact revision scanner ACK/);
  assert.match(controls, /valid scoped real outcome evidence/);
  assert.doesNotMatch(controls, /SHADOW-only surface; ACTIVE is not available here\./);
  assert.match(controls, /preview:true,mode,revision:projection\.revision/);
  assert.match(controls, /preview:false,mode,revision:projection\.revision/);
  assert.match(controls, /preview\.blockers/);
});

test('stale SHADOW scope inventory is visible read-only without position actions', () => {
  assert.match(types, /export interface StaleShadowInventory/);
  assert.match(types, /stale_shadow_inventory\?: StaleShadowInventory/);
  assert.match(types, /read_only: boolean/);
  assert.match(types, /policy: string/);
  assert.match(controls, /state\.stale_shadow_inventory/);
  assert.match(controls, /STALE SHADOW SCOPES - INVENTORY ONLY/);
  assert.match(controls, /OPEN rows from a replaced pin\/config stay OPEN; read-only inventory, no close\/reassign, no PnL or slot effect\./);
  assert.match(controls, /item\.status\?\?"OPEN"/);
  assert.doesNotMatch(controls, /StaleShadowInventory[\s\S]{0,200}(close_position|reassign_position|CLOSED_PIN_CHANGED)/);
});
