import assert from "node:assert/strict";
import test from "node:test";
import { isCrawler, nextWakeState, wakeDue, WAKE_GAP_MS, WAKE_GIVE_UP_MS } from "../app/lib/server-wake.ts";

test("a healthy answer is ready at once, however long the wait was", () => {
  assert.equal(nextWakeState(true, 0), "ready");
  assert.equal(nextWakeState(true, WAKE_GIVE_UP_MS + 1), "ready");
});

test("a quick miss stays quiet, a longer one shows the banner, and a very long one gives up", () => {
  assert.equal(nextWakeState(false, 500), "checking");
  assert.equal(nextWakeState(false, 5_000), "waking");
  assert.equal(nextWakeState(false, WAKE_GIVE_UP_MS), "stuck");
});

test("crawlers and link previews do not wake the API, browsers do", () => {
  for (const agent of [null, "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)", "facebookexternalhit/1.1", "curl/8.7.1"]) assert.equal(isCrawler(agent), true);
  for (const agent of ["Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0 Safari/537.36", "Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X) AppleWebKit/605.1.15 Version/26.0 Mobile/15E148 Safari/604.1"]) assert.equal(isCrawler(agent), false);
});

test("page requests send one wake request per gap", () => {
  assert.equal(wakeDue(1_000_000, 0), true);
  assert.equal(wakeDue(1_000_000, 1_000_000 - WAKE_GAP_MS + 1), false);
  assert.equal(wakeDue(1_000_000, 1_000_000 - WAKE_GAP_MS), true);
});
