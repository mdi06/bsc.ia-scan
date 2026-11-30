// Launchpad tab: the `launchpad` field written by the worker (from the launchpad's own creation event) decides; the old
// heuristic applies only to records without the field. Run with: node tests/test_launchpad_filter.js
const assert = require('assert');
const { isLaunchpadDrop, isLaunchpadDropHeuristic } = require('../app.js');

// labelled: the label is the answer, whatever the heuristic would say
assert.strictEqual(isLaunchpadDrop({ launchpad: 'four.meme' }), true);
assert.strictEqual(isLaunchpadDrop({ launchpad: 'flap', is_proxy_clone: false }), true);
assert.strictEqual(isLaunchpadDrop({ launchpad: 'Flap' }), true);
assert.strictEqual(isLaunchpadDrop({ launchpad: 'somewhere-else', is_proxy_clone: true, signals: ['four.meme'] }), false);

// unlabelled: the fallback heuristic, unchanged
const clone = { is_proxy_clone: true, proxy_type: 'EIP-1167 Clone' };
assert.strictEqual(isLaunchpadDrop(clone), true);
assert.strictEqual(isLaunchpadDrop(clone), isLaunchpadDropHeuristic(clone));
assert.strictEqual(isLaunchpadDrop({ signals: ['Listed on Flap bonding curve'] }), true);
assert.strictEqual(isLaunchpadDrop({ standard: 'ERC-721 (NFT Collection)', signals: [] }), false);
assert.strictEqual(isLaunchpadDrop(null), false);
assert.strictEqual(isLaunchpadDrop({ launchpad: '', is_proxy_clone: true }), true);
console.log('launchpad filter ok');
