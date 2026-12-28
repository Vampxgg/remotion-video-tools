// Compare only the saved binding. Never create a space or claim a user tab.
const spaces = await listTaskSpaces();
if (!Array.isArray(spaces) || !spaces.length ||
    spaces.some(s => (s.id ?? s.spaceId) == null || typeof s.name !== 'string'))
    throw Error('Invalid space inventory');
const matching = spaces.filter(s => s.name === cfg.space.name);
const same = matching.find(s => (s.id ?? s.spaceId) === cfg.space.id);
const result = {other_ids: spaces.filter(s => s !== same).map(s => s.id ?? s.spaceId)};
if (!matching.length) {
    result.status = spaces.some(s => (s.id ?? s.spaceId) === cfg.space.id) ? 'conflict' : 'missing';
} else if (!same || matching.length !== 1) {
    result.status = 'conflict';
} else if (same.ownership === 'agentDelegatedToUser') {
    result.status = 'handoff';
} else if (same.ownership !== 'agent') {
    result.status = 'user';
} else if (cfg.args.inventoryOnly) {
    result.status = 'present';
} else {
    const task = await useTaskSpace(cfg.space.name);
    const tab = (await task.tabs()).find(t => t.label === 'p1');
    if (task.spaceId !== cfg.space.id) result.status = 'conflict';
    else if (!tab || tab.openedBy !== 'agent' || tab.targetId !== cfg.space.target)
        result.status = 'replaced';
    else {
        result.status = 'matched';
        result.on_boss = /^https:\/\/(www\.)?zhipin\.com\//.test(tab.url);
    }
}
console.log('BOSSv1:' + JSON.stringify(result));
