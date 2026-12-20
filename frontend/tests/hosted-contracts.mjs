import assert from "node:assert/strict";
import test from "node:test";
import { parsePortfolioFile, validatePortfolio } from "../src/hosted/portfolio-input.ts";
import { DeviceVault } from "../src/hosted/vault.ts";

const csv = "market,symbol,currency,as_of,value_krw,account\r\nNASDAQ,FAMALPHA,USD,2025-02-01,100000,\"private, fixture\"\r\n";

test("CSV and legacy snapshot project only whitelisted values", () => {
  const result = parsePortfolioFile(csv, "fixture.csv");
  assert.deepEqual(result, {basis: "value", as_of: "2025-02-01", positions: [
    {symbol: "FAMALPHA", market: "NASDAQ", currency: "USD", asset_type: "auto", value_krw: "100000"},
  ]});
  const legacy = parsePortfolioFile(JSON.stringify({snapshot: {as_of: "2025-02-01T09:00:00+09:00",
    fx: {midRate: 1400}, positions: [{symbol: "FAMALPHA", market: "NASDAQ", currency: "USD", quantity: 2, price: 12,
      private: "original transaction reference"}]}}), "legacy.json");
  assert.equal(legacy.fx, "1400");
  assert.equal(legacy.basis, "priced");
  assert.doesNotMatch(JSON.stringify(legacy), /private|transaction/);
  assert.throws(() => parsePortfolioFile(csv.replace("USD", "KRW"), "fixture.csv"), /일치/);
  assert.throws(() => parsePortfolioFile(csv.replace("2025-02-01", "2025-02-30"), "fixture.csv"), /기준일/);
  assert.throws(() => validatePortfolio({...result, basis: "weight", positions: [{...result.positions[0], weight_pct: "75"}]}), /100%/);
});

test("vault keeps ciphertext per account and locks after inactivity", async () => {
  const values = new Map();
  const storage = {getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value), removeItem: key => values.delete(key)};
  const alice = new DeviceVault("account-a", storage, () => {}, 25);
  const bob = new DeviceVault("account-b", storage);
  const phrase = "synthetic phrase only";
  const fake = "mock-fred-fixturePrivate";
  await alice.save(fake, phrase);
  assert.equal(alice.checkFixture(), true);
  assert.doesNotMatch(values.get(alice.slot), /fixturePrivate|synthetic phrase|mock-fred/);
  assert.equal(bob.exists, false);
  alice.lock();
  assert.throws(() => alice.checkFixture(), /해제/);
  values.set(bob.slot, values.get(alice.slot));
  await assert.rejects(bob.unlock(phrase), /암호 문구/);
  await assert.rejects(alice.unlock("a different phrase"), /암호 문구/);
  await alice.unlock(phrase);
  assert.equal(alice.unlocked, true);
  await new Promise(resolve => setTimeout(resolve, 50));
  assert.equal(alice.unlocked, false);
  alice.remove();
  assert.equal(alice.exists, false);
});
