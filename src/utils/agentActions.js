const itineraryWrites = new Set(['plan_itinerary', 'confirm_itinerary', 'replace_itinerary_stop', 'delay_itinerary']);
const routeWrites = new Set(['plan_trip', 'navigate', 'clear_route']);

function canonicalJSON(value) {
  if (Array.isArray(value)) return '[' + value.map(canonicalJSON).join(',') + ']';
  if (!value || typeof value !== 'object') return JSON.stringify(value);
  return '{' + Object.keys(value).sort().map(key => JSON.stringify(key) + ':' + canonicalJSON(value[key])).join(',') + '}';
}

export function agentActionKey(action) {
  const args = { ...action.args };
  // A new revision only affects whether the write is current, not whether it repeats a completed operation.
  if (itineraryWrites.has(action.type)) delete args.revision;
  return action.type + ':' + canonicalJSON(args);
}

export function selectAgentActions(actions, completed) {
  const seen = new Set(completed);
  const available = actions.filter(action => {
    if (!action?.type) return false;
    const key = agentActionKey(action);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });

  // Writes to a shared itinerary need the current revision. Send the result back before the next write.
  const itinerary = available.find(action => itineraryWrites.has(action.type));
  const route = available.find(action => action.type === 'navigate' && action.args?.waypoints?.length) ||
    available.find(action => action.type === 'plan_trip' || action.type === 'navigate') ||
    available.find(action => action.type === 'clear_route');
  return available.filter(action => {
    if (itineraryWrites.has(action.type)) return action === itinerary;
    if (routeWrites.has(action.type)) return !itinerary && action === route;
    return true;
  });
}
