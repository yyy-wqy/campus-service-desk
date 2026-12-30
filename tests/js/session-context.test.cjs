const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../../static/js/session-context.js'), 'utf8');

test('recovery preserves its server scope and the existing tab login context', () => {
  const fail = () => assert.fail('Recovery must not replace the URL or claim a login scope');
  for (const prefix of ['', '/session/' + 'a'.repeat(32)]) {
    for (const resetPath of ['/accounts/reset/MQ/set-password/', '/accounts/reset/complete/']) {
      vm.runInNewContext(source, {
        location: {pathname: prefix + resetPath, replace: fail},
        sessionStorage: {getItem: fail, setItem: fail, removeItem: fail},
        BroadcastChannel: fail,
      });
    }
  }
});
