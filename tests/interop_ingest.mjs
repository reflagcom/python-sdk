// Optional: run with tsx against an available Reflag ingest checkout.
// tsx tests/interop_ingest.mjs /path/to/ingest/src/schemas /tmp/events.json
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const schemas = process.argv[2];
const bulkModule = await import(pathToFileURL(join(schemas, "bulkSchema.ts")).href);
const featureModule = await import(pathToFileURL(join(schemas, "featureFlagEventSchema.ts")).href);
const bulk = bulkModule.bulkSchema ?? bulkModule.default.bulkSchema;
const feature = featureModule.default.parse ? featureModule.default : featureModule.default.default;
const events = JSON.parse(readFileSync(process.argv[3], "utf8"));
bulk.parse(events);
const checks = events.filter(event => event.type === "feature-flag-event");
assert.ok(checks.length > 0);
for (const { type, ...check } of checks) feature.parse(check);
assert.ok(checks.some(check => check.evalResult === "selected"));
assert.ok(checks.some(check => !("evalResult" in check)));
console.log(`Ingest schema accepted ${events.length} events (${checks.length} strict checks)`);
