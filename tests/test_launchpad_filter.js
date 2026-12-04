// Launchpad tab: the `launchpad` field written by the worker (from the launchpad's own creation event) decides; the old
// heuristic applies only to records without the field. Run with: node tests/test_launchpad_filter.js
const assert = require('assert');
const { isLaunchpadDrop, isLaunchpadDropHeuristic, launchpadBadgeHtml } = require('../app.js');

// labelled: the label is the answer, whatever the heuristic would say
assert.strictEqual(isLaunchpadDrop({ launchpad: 'four.meme' }), true);
assert.strictEqual(isLaunchpadDrop({ launchpad: 'flap', is_proxy_clone: false }), true);
assert.strictEqual(isLaunchpadDrop({ launchpad: 'Flap' }), true);
// a launchpad added on the worker side later counts and is badged without any change here
assert.strictEqual(isLaunchpadDrop({ launchpad: 'newpad' }), true);
assert.ok(launchpadBadgeHtml({ launchpad: 'four.meme' }).includes('Four.meme'));
assert.ok(launchpadBadgeHtml({ launchpad: 'flap' }).includes('>Flap<'));
assert.ok(launchpadBadgeHtml({ launchpad: 'newpad' }).includes('>newpad<'));
assert.strictEqual(launchpadBadgeHtml({}), '');
assert.strictEqual(launchpadBadgeHtml({ launchpad: '<img>' }).includes('<img>'), false);

// unlabelled: the fallback heuristic, unchanged
const clone = { is_proxy_clone: true, proxy_type: 'EIP-1167 Clone' };
assert.strictEqual(isLaunchpadDrop(clone), true);
assert.strictEqual(isLaunchpadDrop(clone), isLaunchpadDropHeuristic(clone));
assert.strictEqual(isLaunchpadDrop({ signals: ['Listed on Flap bonding curve'] }), true);
assert.strictEqual(isLaunchpadDrop({ standard: 'ERC-721 (NFT Collection)', signals: [] }), false);
assert.strictEqual(isLaunchpadDrop(null), false);
assert.strictEqual(isLaunchpadDrop({ launchpad: '', is_proxy_clone: true }), true);
console.log('launchpad filter ok');

// sub-filter: one launchpad at a time, '' = all
{
  const { matchesLaunchpadSub, setLaunchpadSub } = require('../app.js');
  setLaunchpadSub('flap');
  assert.strictEqual(matchesLaunchpadSub({ launchpad: 'flap' }), true);
  assert.strictEqual(matchesLaunchpadSub({ launchpad: 'four.meme' }), false);
  assert.strictEqual(matchesLaunchpadSub({}), false);
  setLaunchpadSub('');
  assert.strictEqual(matchesLaunchpadSub({ launchpad: 'four.meme' }), true);
  assert.strictEqual(matchesLaunchpadSub({}), true);
}

// AGENT ID view: gated drops (Agent ID / whitelist) come before launchpad tokens, newest first inside each group
{
  const app = require('../app.js');
  const gated = (n, g, block) => ({ contract: '0x' + n.toString(16).padStart(40, '0'), name: 'G' + n, block, mint_terms: { gate: g } });
  const lp = (n, block) => ({ contract: '0x' + n.toString(16).padStart(40, '0'), name: 'L' + n, block, launchpad: 'four.meme' });
  assert.strictEqual(app.agentIdGateRank(gated(1, 'agent_id', 1)), 0);
  assert.strictEqual(app.agentIdGateRank(gated(1, 'whitelist', 1)), 0);
  assert.strictEqual(app.agentIdGateRank(lp(1, 1)), 1);
  app.setAllDrops([lp(1, 900), gated(2, 'agent_id', 100), lp(3, 800), gated(4, 'whitelist', 300), gated(5, 'open', 950)]);
  app.setActiveFilter('AGENT_ID');
  const names = app.getFilteredDrops().map(d => d.name);
  assert.deepStrictEqual(names, ['G4', 'G2', 'L1', 'L3'], 'gated first (newest first), then launchpad; open mints are out');
  app.setActiveFilter('ALL');
  console.log('agent id gated-first sort ok');
}

// A tab switch resets the pill filter: the Radar goes back to its default view (AGENT_ID), every other tab to ALL.
// (AGENT_ID kept on Secondary hid most of its list.)
{
  const app = require('../app.js');
  app.setActiveTab('SECONDARY'); app.setActiveFilter('AGENT_ID'); app.resetActiveFilterToAll();
  assert.strictEqual(app.getActiveFilter(), 'ALL');
  app.setActiveTab('RADAR'); app.setActiveFilter('FREE'); app.resetActiveFilterToAll();
  assert.strictEqual(app.getActiveFilter(), 'AGENT_ID');
  app.setActiveTab('RADAR'); app.setActiveFilter('ALL');
  console.log('tab-switch filter reset ok');
}
