import test from 'node:test';
import assert from 'node:assert/strict';
import { refreshJobs } from './jobs.js';

function scenario(responses) {
  const calls = [];
  const api = async (...args) => {
    calls.push(args);
    const value = responses.shift();
    if (value instanceof Error) throw value;
    return value;
  };
  return {api, calls};
}

test('automatically checks a recorded transaction and reloads completed state', async () => {
  const {api,calls} = scenario([[{id:'first',state:'confirming'}], {}, [{id:'first',state:'complete'}]]);
  assert.equal((await refreshJobs(api))[0].state,'complete');
  assert.deepEqual(calls,[['/jobs'],['/jobs/first/confirm','POST'],['/jobs']]);
});

test('waiting for wallet approval never triggers confirmation or signing', async () => {
  const {api,calls} = scenario([[{id:'first',state:'awaiting_approval'}]]);
  assert.equal((await refreshJobs(api))[0].state,'awaiting_approval');
  assert.deepEqual(calls,[['/jobs']]);
});

test('unmined transaction stays pending without a resend', async () => {
  const pending=[{id:'first',state:'confirming'}];
  const {api,calls} = scenario([pending, {}, pending]);
  assert.equal((await refreshJobs(api))[0].state,'confirming');
  assert.equal(calls.some(([path])=>/submit|resend|broadcast/.test(path)),false);
});

test('a simultaneous confirmation is refreshed without a false error', async () => {
  const conflict=Object.assign(new Error('already advanced'),{status:409});
  const {api} = scenario([[{id:'first',state:'confirming'}],conflict,[{id:'first',state:'complete'}]]);
  assert.equal((await refreshJobs(api))[0].state,'complete');
});

test('connection errors remain visible and do not cause resubmission', async () => {
  const error=Object.assign(new Error('Tunnel unavailable'),{status:502});
  const {api,calls} = scenario([[{id:'first',state:'confirming'}],error]);
  await assert.rejects(refreshJobs(api),/Tunnel unavailable/);
  assert.equal(calls.length,2);
});

test('leaving the page does not start another confirmation request', async () => {
  const {api,calls} = scenario([[{id:'first',state:'confirming'}]]);
  await refreshJobs(api,()=>false);
  assert.deepEqual(calls,[['/jobs']]);
});
