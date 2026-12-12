// Shared map chrome for the Leaflet pages: the base layers and the data
// credits their usage terms ask for. Include after leaflet.js and nav.js.
//
// The default base layer is OpenTopoMap, with OpenStreetMap's standard tiles
// as a toggleable alternative. A server that sets MILES_TILE_URL (exposed by
// /api/config) replaces the default layer with its own.

const OPENTOPOMAP = {
  name: 'OpenTopoMap',
  url: 'https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png',
  options: {
    subdomains: 'abc',
    maxZoom: 17,
    attribution:
      'Map data: &copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors, ' +
      '<a href="http://viewfinderpanoramas.org">SRTM</a> | ' +
      'Map style: &copy; <a href="https://opentopomap.org">OpenTopoMap</a> ' +
      '(<a href="https://creativecommons.org/licenses/by-sa/3.0/">CC-BY-SA</a>)',
  },
};

const OSM_STANDARD = {
  name: 'OpenStreetMap',
  url: 'https://tile.openstreetmap.org/{z}/{x}/{y}.png',
  options: {
    maxZoom: 19,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
  },
};

const TERRAIN_DATA_CREDIT =
  'Terrain data: <a href="https://registry.opendata.aws/terrain-tiles/">Terrain Tiles</a> ' +
  '(Mapzen/Tilezen Joerd), via the AWS Open Data Registry; ' +
  '<a href="https://github.com/tilezen/joerd/blob/master/docs/attribution.md">source attributions</a>';

let mapConfigPromise = null;
function loadMapConfig() {
  mapConfigPromise ??= fetch('/api/config')
    .then(r => (r.ok ? r.json() : {}))
    .catch(() => ({}));
  return mapConfigPromise;
}

function defaultBaseLayer(config) {
  if (!config || !config.tile_url) return OPENTOPOMAP;
  const options = {};
  if (config.tile_attribution) options.attribution = config.tile_attribution;
  if (config.tile_max_zoom) options.maxZoom = config.tile_max_zoom;
  return { name: 'Map', url: config.tile_url, options };
}

// OpenTopoMap is a volunteer-run server that can be slow or unreachable. When
// the default layer racks up this many failed tiles (more than it has loaded),
// or loads nothing within the timeout, the map switches once to OpenStreetMap
// and says so. It never switches back by itself.
const FALLBACK_TILE_ERRORS = 6;
const FALLBACK_TIMEOUT_MS = 8000;
const DEFAULT_MAX_ZOOM = OPENTOPOMAP.options.maxZoom;

function watchDefaultLayer(map, primary, fallback, isRemoved) {
  let errors = 0;
  let loaded = 0;
  let switched = false;
  const failOver = () => {
    if (switched || isRemoved() || !map.hasLayer(primary)) return;
    switched = true;
    map.removeLayer(primary);
    fallback.addTo(map);
    map.setMaxZoom(fallback.options.maxZoom);
    const note = L.control({ position: 'bottomleft' });
    note.onAdd = () => {
      const div = L.DomUtil.create('div', 'leaflet-control-attribution');
      div.textContent = 'OpenTopoMap is not responding; showing OpenStreetMap.';
      return div;
    };
    note.addTo(map);
  };
  primary.on('tileload', () => { loaded += 1; });
  primary.on('tileerror', () => {
    errors += 1;
    if (errors >= FALLBACK_TILE_ERRORS && errors > loaded) failOver();
  });
  setTimeout(() => { if (loaded === 0) failOver(); }, FALLBACK_TIMEOUT_MS);
}

// Adds the base layers and a control to switch between them once the server's
// tile settings are known. withTerrainData adds the terrain-tile credit to the
// map's attribution control, for maps showing elevation-derived data. The
// map's maximum zoom is set at once (so a fitBounds right after this call
// cannot zoom past the tiles) and follows the configured layer when known.
function addBaseLayer(map, { withTerrainData = false } = {}) {
  if (withTerrainData) map.attributionControl.addAttribution(TERRAIN_DATA_CREDIT);
  map.setMaxZoom(DEFAULT_MAX_ZOOM);
  let removed = false;
  map.on('unload', () => { removed = true; });
  loadMapConfig().then(config => {
    if (removed) return;
    const primary = defaultBaseLayer(config);
    const layers = {};
    for (const def of [primary, OSM_STANDARD]) {
      layers[def.name] = L.tileLayer(def.url, def.options);
    }
    layers[primary.name].addTo(map);
    map.setMaxZoom(primary.options.maxZoom ?? OSM_STANDARD.options.maxZoom);
    L.control.layers(layers, null, { position: 'topright' }).addTo(map);
    if (primary === OPENTOPOMAP) {
      watchDefaultLayer(map, layers[primary.name], layers[OSM_STANDARD.name], () => removed);
    }
  });
}

// One polyline segment per class run, repeating each boundary point at the
// start of the next segment so the drawn line stays continuous across a class
// change.
function groupByClass(runs) {
  return runs
    .map((run, i) => {
      const bridge = i ? [runs[i - 1].points[runs[i - 1].points.length - 1]] : [];
      return { cls: run.cls, latlngs: [...bridge, ...run.points].map(p => [p.lat, p.lng]) };
    })
    .filter(g => g.latlngs.length > 1);
}

// Direction arrows: a fixed pixel spacing at every zoom, and a minimum gap so
// an out-and-back's two directions do not cover each other.
const ARROW_SPACING_PX = 90;
const ARROW_GAP_PX = 18;
const ARROW_HEADING_PX = 6;

// Where to draw arrows along a pixel path ([{x, y}]), as {x, y, deg} with deg
// clockwise from east. An arrow too close to an earlier one (or to either end
// marker) slides forward along the route, and is dropped if it finds no room
// before the next arrow's place.
function arrowPlacements(path) {
  const cum = [0];
  for (let i = 1; i < path.length; i++) {
    cum.push(cum[i - 1] + Math.hypot(path[i].x - path[i - 1].x, path[i].y - path[i - 1].y));
  }
  const total = cum[cum.length - 1];
  if (!(total > 2 * ARROW_GAP_PX)) return [];

  const at = (d) => {
    let lo = 0;
    let hi = cum.length - 1;
    while (hi - lo > 1) {
      const mid = (lo + hi) >> 1;
      if (cum[mid] <= d) lo = mid;
      else hi = mid;
    }
    const t = (d - cum[lo]) / (cum[hi] - cum[lo] || 1);
    return { x: path[lo].x + t * (path[hi].x - path[lo].x), y: path[lo].y + t * (path[hi].y - path[lo].y) };
  };

  const taken = [path[0], path[path.length - 1]];
  const arrows = [];
  for (let d = Math.min(ARROW_SPACING_PX, total) / 2; d < total; d += ARROW_SPACING_PX) {
    for (let s = d; s < Math.min(d + ARROW_SPACING_PX, total); s += ARROW_GAP_PX / 2) {
      const pos = at(s);
      if (taken.some(q => Math.hypot(q.x - pos.x, q.y - pos.y) < ARROW_GAP_PX)) continue;
      const from = at(Math.max(0, s - ARROW_HEADING_PX));
      const to = at(Math.min(total, s + ARROW_HEADING_PX));
      // No heading at the tip of a turnaround.
      if (Math.hypot(to.x - from.x, to.y - from.y) < ARROW_HEADING_PX) continue;
      taken.push(pos);
      arrows.push({ ...pos, deg: Math.atan2(to.y - from.y, to.x - from.x) * 180 / Math.PI });
      break;
    }
  }
  return arrows;
}

// Adds arrows along latlngs in the direction of travel: placed again when the
// zoom changes, and drawn only in and around the visible area.
function addDirectionArrows(layer, latlngs) {
  const Arrows = L.LayerGroup.extend({
    onAdd(map) {
      this._placedZoom = null;
      this._redraw(map);
    },
    getEvents() {
      return { moveend: (e) => this._redraw(e.target) };
    },
    _redraw(map) {
      const zoom = map.getZoom();
      if (zoom !== this._placedZoom) {
        this._placements = arrowPlacements(latlngs.map(ll => map.project(ll, zoom)));
        this._placedZoom = zoom;
      }
      this.clearLayers();
      const view = map.getPixelBounds();
      const pad = view.getSize().divideBy(2);
      const visible = L.bounds(view.min.subtract(pad), view.max.add(pad));
      for (const a of this._placements) {
        if (!visible.contains([a.x, a.y])) continue;
        const icon = L.divIcon({
          className: '',
          html: `<svg width="14" height="14" viewBox="0 0 14 14" style="display:block;transform:rotate(${a.deg.toFixed(1)}deg)"><path d="M3 2 L12 7 L3 12 L5 7 Z" fill="#111" stroke="white" stroke-width="1.5" stroke-linejoin="round" paint-order="stroke"/></svg>`,
          iconSize: [14, 14],
          iconAnchor: [7, 7],
        });
        this.addLayer(L.marker(map.unproject([a.x, a.y], zoom), { icon, interactive: false, keyboard: false }));
      }
    },
  });
  new Arrows().addTo(layer);
}

// Draws points ({lat, lng, cls}) into `layer` as a class-colored line over a
// white casing, with direction arrows, a green start and a dark end marker.
// Returns the line's [lat, lng] pairs.
function drawClassedRoute(layer, points, theme) {
  const groups = groupByClass(classRuns(points));
  const allLatLngs = groups.flatMap(g => g.latlngs);
  if (!allLatLngs.length) return allLatLngs;

  // Casings first, so a neighboring segment never covers another's color.
  for (const g of groups) L.polyline(g.latlngs, { color: '#ffffff', weight: 7, opacity: 0.9, lineCap: 'round' }).addTo(layer);
  for (const g of groups) L.polyline(g.latlngs, { color: classColor(theme, g.cls), weight: 4, opacity: 1, lineCap: 'round' }).addTo(layer);

  addDirectionArrows(layer, allLatLngs);

  const dotIcon = (fill) => L.divIcon({
    className: '',
    html: `<svg width="16" height="16" viewBox="0 0 16 16"><circle cx="8" cy="8" r="6" fill="${fill}" stroke="white" stroke-width="2"/></svg>`,
    iconSize: [16, 16],
    iconAnchor: [8, 8],
  });
  L.marker(allLatLngs[0], { icon: dotIcon('#22c55e'), zIndexOffset: 1000 }).addTo(layer);
  L.marker(allLatLngs[allLatLngs.length - 1], { icon: dotIcon('#111'), zIndexOffset: 1000 }).addTo(layer);
  return allLatLngs;
}

// Shows a cased dot on `getMap()` at the route point matching the elevation
// chart's pointer (mouse hover or touch), and hides it when the pointer
// leaves. The getters let callers redraw the map or points between events.
function linkChartToMap(chart, getMap, getPoints) {
  const marker = L.circleMarker([0, 0], {
    radius: 6, color: '#ffffff', weight: 3, fillColor: '#2563eb', fillOpacity: 1, interactive: false,
  });
  chart.on('updateAxisPointer', (e) => {
    const map = getMap();
    const mi = e.axesInfo?.[0]?.value;
    if (!map || mi == null) return;
    const target = mi * MILE_METERS;
    let nearest = null;
    for (const p of getPoints()) {
      if (nearest === null || Math.abs(p.dist_m - target) < Math.abs(nearest.dist_m - target)) nearest = p;
    }
    if (nearest) marker.setLatLng([nearest.lat, nearest.lng]).addTo(map);
  });
  chart.getZr().on('globalout', () => marker.remove());
}
