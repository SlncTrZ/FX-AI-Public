import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';

const controls = readFileSync(new URL('../src/StrategyControls.tsx', import.meta.url), 'utf8');
const types = readFileSync(new URL('../src/types.ts', import.meta.url), 'utf8');

test('Steward operator surface is SHADOW-only and offers no ACTIVE switch', () => {
  assert.match(controls, /aria-label="Steward mode" value="SHADOW" disabled/);
  assert.match(controls, /<option value="SHADOW">SHADOW \(fail-safe\)<\/option>/);
  assert.doesNotMatch(controls, /<option value="ACTIVE"/);
  assert.doesNotMatch(controls, /setMode/);
  assert.match(controls, /const mode="SHADOW" as const/);
  assert.match(controls, /SHADOW-only surface; ACTIVE is not available here\./);
  assert.match(controls, /preview:true,mode,revision:projection\.revision/);
  assert.match(controls, /preview:false,mode,revision:projection\.revision/);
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
