// Explicit supported broker aliases, not arbitrary suffix trimming.
export function canonicalSymbol(symbol) {
 return ({XAUUSDm:'XAUUSD',XAUUSDc:'XAUUSD',BTCUSDm:'BTCUSD',BTCUSDc:'BTCUSD',EURUSDm:'EURUSD',EURUSDc:'EURUSD'})[symbol] ?? symbol;
}
