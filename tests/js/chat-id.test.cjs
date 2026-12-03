const {test} = require('node:test');
const assert = require('node:assert/strict');
const {webcrypto} = require('node:crypto');
const createId = require('../../static/js/chat-id.js');

test('ordinary HTTP fallback generates valid random version 4 UUIDs', () => {
  const crypto = {getRandomValues: webcrypto.getRandomValues.bind(webcrypto)};
  const ids = new Set(Array.from({length: 1000}, () => createId(crypto)));
  assert.equal(ids.size, 1000);
  for (const id of ids) assert.match(id, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
});
test('uses native UUID when available', () => {
  assert.equal(createId({randomUUID: () => 'native'}), 'native');
});
test('missing or failed secure random source raises an explicit error', () => {
  assert.throws(() => createId(undefined), /无法生成消息标识/);
  assert.throws(() => createId({}), /无法生成消息标识/);
  assert.throws(() => createId({getRandomValues: () => {throw new Error('random unavailable');}}), /random unavailable/);
});
