import test from 'node:test';
import assert from 'node:assert/strict';
import {canonicalSymbol} from '../src/symbol-contract.mjs';
for (const broker of ['XAUUSD', 'XAUUSDm', 'XAUUSDc']) {
 test(`canonical label for ${broker}`,()=>assert.equal(canonicalSymbol(broker),'XAUUSD'));
}
for (const broker of ['EURUSD', 'EURUSDm', 'EURUSDc']) {
 test(`canonical label for ${broker}`,()=>assert.equal(canonicalSymbol(broker),'EURUSD'));
}
for (const broker of ['BTCUSD', 'BTCUSDm', 'BTCUSDc']) {
 test(`canonical label for ${broker}`,()=>assert.equal(canonicalSymbol(broker),'BTCUSD'));
}
test('does not trim an unrelated contract',()=>assert.equal(canonicalSymbol('XAUUSD247m'),'XAUUSD247m'));
