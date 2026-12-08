import { gcj02ToWgs84 } from './amapAPI';

const ID = 'itinerary-day';
const layers = [
  { id: ID + '-path', type: 'line', filter: ['==', ['get', 'kind'], 'route'],
    layout: { 'line-cap': 'round', 'line-join': 'round' }, paint: { 'line-color': '#057a64', 'line-width': 5 } },
  { id: ID + '-estimate', type: 'line', filter: ['==', ['get', 'kind'], 'estimate'],
    paint: { 'line-color': '#527971', 'line-width': 3, 'line-dasharray': [2, 2] } },
  { id: ID + '-points', type: 'circle', filter: ['==', ['get', 'kind'], 'stop'],
    paint: { 'circle-radius': 11, 'circle-color': '#075948', 'circle-stroke-width': 2, 'circle-stroke-color': '#fff' } },
  { id: ID + '-numbers', type: 'symbol', filter: ['==', ['get', 'kind'], 'stop'],
    layout: { 'text-field': ['get', 'order'], 'text-size': 12, 'text-allow-overlap': true },
    paint: { 'text-color': '#fff' } },
];

export function itineraryGeoJSON(day) {
  const stops = day?.stops || [];
  const features = stops.map((stop, index) => ({
    type: 'Feature', geometry: { type: 'Point', coordinates: gcj02ToWgs84(...stop.gcj) },
    properties: { kind: 'stop', order: String(index + 1), name: stop.name },
  }));
  if (day?.departure && stops.length) {
    features.push({ type: 'Feature', geometry: { type: 'Point', coordinates: gcj02ToWgs84(...day.departure.gcj) },
      properties: { kind: 'stop', order: '起', name: day.departure.name } });
    features.push({ type: 'Feature', properties: { kind: day.departureLeg?.source === '高德路线' ? 'route' : 'estimate' },
      geometry: { type: 'LineString', coordinates: (day.departureLeg?.line || [day.departure.gcj, stops[0].gcj])
        .map(point => gcj02ToWgs84(...point)) } });
  }
  for (let index = 1; index < stops.length; index += 1) {
    const leg = day.legs[index - 1];
    features.push({
      type: 'Feature',
      properties: { kind: leg?.source === '高德路线' ? 'route' : 'estimate' },
      geometry: { type: 'LineString', coordinates: (leg?.line || [stops[index - 1].gcj, stops[index].gcj])
        .map(point => gcj02ToWgs84(...point)) },
    });
  }
  return { type: 'FeatureCollection', features };
}

export function setItineraryLayers(map, data) {
  if (!map) return;
  if (map.getSource(ID)) {
    if (data) map.getSource(ID).setData(data);
    return;
  }
  if (!data?.features.length || !map.isStyleLoaded()) return;
  map.addSource(ID, { type: 'geojson', data });
  const slot = map.getSlots?.().includes('top') ? { slot: 'top' } : {};
  for (const layer of layers) map.addLayer({ ...layer, ...slot, source: ID });
}
