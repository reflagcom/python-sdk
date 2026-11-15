// Optional: consume a Python-generated bootstrap with a real built v2 browser SDK.
// node tests/interop_browser.mjs /path/to/reflag-browser-sdk.mjs /tmp/bootstrap.json
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const { ReflagClient } = await import(pathToFileURL(process.argv[2]).href);
const bootstrap = JSON.parse(readFileSync(process.argv[3], "utf8"));
globalThis.fetch = () => { throw new Error("Interop test must not use the network"); };
const logger = { debug() {}, info() {}, warn() {}, error() {} };
const client = new ReflagClient({
  publishableKey: "synthetic-publishable-key", offline: true, enableTracking: false,
  enableLiveFlagUpdates: false, toolbar: false,
  feedback: { enableAutoFeedback: false }, bootstrappedState: bootstrap, logger,
});
try {
  await client.initialize();
  assert.equal(client.getFlag("boolean"), true);
  assert.equal(client.getFlag("false"), false);
  assert.equal(client.getFlag("zero", 10), 0);
  assert.equal(client.getFlag("empty-string", "default"), "");
  assert.deepEqual(client.getFlag("empty-list", ["default"]), []);
  assert.deepEqual(client.getFlag("empty-object", { fallback: true }), {});
  assert.equal(client.getFlag("null", null), null);
  assert.deepEqual(client.getFlag("model", {}), { name: "large", tokens: 8000 });
  assert.deepEqual(client.getFlag("override", {}), { local: true });
  assert.equal(client.getFlag("missing"), false);
  const roundtrip = client.getFlagsForBootstrap();
  assert.equal(roundtrip.protocolVersion, 2);
  assert.equal(roundtrip.flagStateVersion, 17);
  // The browser normalizes an omitted `other` context to an empty object.
  assert.deepEqual(roundtrip.context, { other: {}, ...bootstrap.context });
  console.log("Python bootstrap consumed by real v2 browser SDK: 13 assertions passed");
} finally {
  await client.stop();
}
