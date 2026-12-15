// --- FONCTIONS COMMUNES ---

let selectedRouteFilters = new Map(); // routeName -> 'all' | dirKey ('0' | '1' | ...)
let routeDirectionsMap = new Map();   // routeName -> [{ dir_key, label }, ...]
let currentFilteredStopId = null;
let currentFilteredStopName = '';
const INITIAL_SCHEDULES_LIMIT = 8;
const MAX_VISIBLE_SCHEDULES = 25;
const MAX_FAVORITES = 6;
let visibleSchedulesLimit = INITIAL_SCHEDULES_LIMIT;
const STORAGE_KEY = 'tisseo_nano_state_v1';

function prefersReducedMotion() {
    return typeof window !== 'undefined' &&
        window.matchMedia &&
        window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

function getSavedState() {
    try {
        const raw = localStorage.getItem(STORAGE_KEY);
        if (!raw) return {};
        const parsed = JSON.parse(raw);
        return (parsed && typeof parsed === 'object') ? parsed : {};
    } catch (e) {
        return {};
    }
}

function updateSavedState(patch) {
    try {
        const current = getSavedState();
        const next = { ...current, ...patch };
        localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
    } catch (e) {
        // Navigation privée ou stockage indisponible
    }
}

function getLastStopFromState() {
    const saved = getSavedState();
    if (saved.last_stop && saved.last_stop.stop_id) {
        return saved.last_stop;
    }
    if (saved.stop_id) {
        return {
            stop_id: saved.stop_id,
            stop_name: saved.stop_name || `Arrêt ${saved.stop_id}`,
            lines: saved.lines || null
        };
    }
    return null;
}

function getFavoritesFromState() {
    const saved = getSavedState();
    return Array.isArray(saved.favorites) ? saved.favorites : [];
}

function getRecentsFromState() {
    const saved = getSavedState();
    const list = Array.isArray(saved.recent_stops) ? saved.recent_stops.slice() : [];
    const last = getLastStopFromState();
    const clearedAt = saved.recents_cleared_at || 0;
    const lastTs = (last && last.updated_at) || 0;
    const allowLegacyLast = !clearedAt || (lastTs > clearedAt);
    if (last && last.stop_id && (list.length > 0 || allowLegacyLast)) {
        const prevMatching = list.find(item => item && item.stop_id === last.stop_id);
        const lastQuai = (last.quai === 'q0' || last.quai === 'q1')
            ? last.quai
            : ((prevMatching && (prevMatching.quai === 'q0' || prevMatching.quai === 'q1')) ? prevMatching.quai : null);
        const lastLines = last.lines || (prevMatching ? prevMatching.lines : null) || null;
        const lastId = makePresetId(last.stop_id, lastLines, lastQuai);
        const lastEntry = {
            id: lastId,
            stop_id: last.stop_id,
            stop_name: last.stop_name || (prevMatching ? prevMatching.stop_name : '') || `Arrêt ${last.stop_id}`,
            commune: last.commune || (prevMatching ? prevMatching.commune : '') || ((saved.stop_commune_cache && saved.stop_commune_cache[last.stop_id]) || ''),
            lines: lastLines,
            quai: lastQuai,
            updated_at: last.updated_at || Date.now()
        };
        const rest = list.filter(item => item && item.stop_id && item.stop_id !== last.stop_id);
        return [lastEntry, ...rest].slice(0, 2);
    }
    return list.slice(0, 2);
}

function recordRecentStopConfig(stopId, stopName, linesParam = null, quaiParam = null) {
    if (!stopId) return;
    const saved = getSavedState();
    const effQuai = (quaiParam === 'q0' || quaiParam === 'q1') ? quaiParam : null;
    const effLines = linesParam || null;
    const id = makePresetId(stopId, effLines, effQuai);
    const cachedCommune = (saved.stop_commune_cache && saved.stop_commune_cache[stopId]) || '';
    const subText = (stopId === currentFilteredStopId)
        ? (document.getElementById('selected-stop-subtitle')?.textContent || '').trim()
        : '';
    const communeVal = subText || cachedCommune || (saved.last_stop && saved.last_stop.stop_id === stopId ? (saved.last_stop.commune || '') : '');
    const titleVal = stopName || (saved.last_stop && saved.last_stop.stop_id === stopId ? saved.last_stop.stop_name : '') || `Arrêt ${stopId}`;

    const entry = {
        id,
        stop_id: stopId,
        stop_name: titleVal,
        commune: communeVal,
        lines: effLines,
        quai: effQuai,
        updated_at: Date.now()
    };

    const existing = Array.isArray(saved.recent_stops) ? saved.recent_stops : [];
    const filtered = existing.filter(item => item && item.stop_id && item.stop_id !== stopId);
    const nextRecents = [entry, ...filtered].slice(0, 2);
    updateSavedState({ recent_stops: nextRecents });
}

function makePresetId(stopId, linesParam, quaiParam = null) {
    const qPart = (quaiParam && quaiParam !== 'all') ? `::${quaiParam}` : '';
    return `${stopId}::${linesParam || ''}${qPart}`;
}

function isExactFavoriteConfig(stopId, linesParam, quaiParam = null) {
    const effQuai = (quaiParam === 'q0' || quaiParam === 'q1') ? quaiParam : null;
    const effLines = linesParam || '';
    return getFavoritesFromState().some(f => {
        if (!f || !f.stop_id) return false;
        const fQuai = (f.quai === 'q0' || f.quai === 'q1') ? f.quai : null;
        return f.stop_id === stopId && (f.lines || '') === effLines && fQuai === effQuai;
    });
}

function isPresetFavorite(stopId, linesParam, quaiParam = null) {
    const effQuai = (quaiParam === 'q0' || quaiParam === 'q1') ? quaiParam : null;
    const targetId = makePresetId(stopId, linesParam, effQuai);
    return getFavoritesFromState().some(f => {
        if (!f || !f.stop_id) return false;
        const fQuai = (f.quai === 'q0' || f.quai === 'q1') ? f.quai : null;
        if (f.id === targetId) return true;
        return f.stop_id === stopId && (f.lines || '') === (linesParam || '') && fQuai === effQuai;
    });
}

function cacheRoutesMetadata(routes) {
    if (!Array.isArray(routes) || routes.length === 0) return;
    const saved = getSavedState();
    const meta = { ...(saved.routes_meta || {}) };
    routes.forEach(r => {
        const name = r.route_short_name || '';
        if (!name) return;
        const dirs = {};
        if (Array.isArray(r.directions)) {
            r.directions.forEach(d => {
                if (d && d.dir_key !== undefined && d.label) {
                    dirs[String(d.dir_key)] = d.label;
                }
            });
        }
        meta[name] = {
            color: r.route_color || 'e36c0a',
            text_color: r.route_text_color || 'ffffff',
            dirs
        };
    });
    updateSavedState({ routes_meta: meta });
}

function syncRouteDirections(routes, schedules = []) {
    if (Array.isArray(routes)) {
        routes.forEach(r => {
            const label = r.route_short_name || '';
            if (!label) return;
            const dirs = Array.isArray(r.directions)
                ? r.directions.filter(d => d && d.dir_key !== undefined && d.label)
                : [];
            routeDirectionsMap.set(label, dirs.slice(0, 2));
        });
        cacheRoutesMetadata(routes);
    }

    if (Array.isArray(schedules) && schedules.length > 0) {
        const liveByRoute = new Map();
        schedules.forEach(s => {
            const rName = s.route_name || '';
            if (!rName) return;
            const existing = routeDirectionsMap.get(rName) || [];
            if (existing.length >= 2) return;

            const dirKey = (s.direction_id !== undefined && s.direction_id !== null && String(s.direction_id).trim() !== '')
                ? String(s.direction_id).trim()
                : (s.last_stop_name || '').trim();
            const dirLabel = (s.last_stop_name || '').trim();
            if (!dirKey || !dirLabel) return;

            if (!liveByRoute.has(rName)) liveByRoute.set(rName, new Map());
            const rMap = liveByRoute.get(rName);
            if (!rMap.has(dirKey)) {
                rMap.set(dirKey, dirLabel);
            }
        });

        liveByRoute.forEach((dMap, rName) => {
            const existing = routeDirectionsMap.get(rName) || [];
            if (existing.length < 2 && dMap.size > existing.length) {
                const merged = [...existing];
                dMap.forEach((lbl, k) => {
                    if (!merged.some(m => m.dir_key === k) && merged.length < 2) {
                        merged.push({ dir_key: k, label: lbl });
                    }
                });
                routeDirectionsMap.set(rName, merged);
            }
        });
    }
}

function serializeRouteFilters() {
    if (selectedRouteFilters.size === 0) return null;
    const parts = [];
    selectedRouteFilters.forEach((mode, route) => {
        if (!route) return;
        parts.push(mode && mode !== 'all' ? `${route}:${mode}` : route);
    });
    return parts.length > 0 ? parts.join(',') : null;
}

function parseLinesToMap(linesParam) {
    const map = new Map();
    if (!linesParam) return map;
    linesParam.split(',').forEach(raw => {
        const token = raw.trim();
        if (!token) return;
        const sepIdx = token.indexOf(':');
        if (sepIdx > 0) {
            const route = token.slice(0, sepIdx).trim();
            const dir = token.slice(sepIdx + 1).trim();
            if (route) map.set(route, dir || 'all');
        } else {
            map.set(token, 'all');
        }
    });
    return map;
}

function parseRouteFiltersParam(linesParam) {
    selectedRouteFilters = parseLinesToMap(linesParam);
}

function renderStopBadges(routes, interactive = false) {
    if (!Array.isArray(routes) || routes.length === 0) return '';
    return `<span class="stop-badges">` +
        routes.map((r, i) => {
            const label = r.route_short_name || '';
            const bg = r.route_color ? `#${r.route_color}` : '#e36c0a';
            const fg = r.route_text_color ? `#${r.route_text_color}` : '#ffffff';
            if (interactive) {
                const safeLabel = label.replace(/'/g, "\\'");
                return `<span class="badge filter-badge" style="--stagger-idx:${i}; background-color: ${bg}; color: ${fg};" data-route="${label}" onclick="toggleRouteFilter('${safeLabel}')" title="Filtrer la ligne ${label}">${label}</span>`;
            }
            return `<span class="badge" style="--stagger-idx:${i}; background-color: ${bg}; color: ${fg};">${label}</span>`;
        }).join('') +
        `</span>`;
}

function renderPresetFilterPills(stopId, linesParam) {
    const saved = getSavedState();
    const meta = saved.routes_meta || {};
    const filterMap = parseLinesToMap(linesParam);

    if (filterMap.size > 0) {
        const pills = [];
        filterMap.forEach((mode, route) => {
            const info = meta[route] || { color: 'e36c0a', text_color: 'ffffff', dirs: {} };
            const bg = `#${info.color}`;
            const fg = `#${info.text_color}`;
            if (mode && mode !== 'all') {
                const dirLabel = (info.dirs && info.dirs[mode]) ? info.dirs[mode] : mode;
                pills.push(`<span class="badge" style="background-color: ${bg}; color: ${fg};">${route}<span class="badge-dir">→ ${dirLabel}</span></span>`);
            } else {
                pills.push(`<span class="badge" style="background-color: ${bg}; color: ${fg};">${route}</span>`);
            }
        });
        return pills.join('');
    }

    const stopRoutesCache = (saved.stop_routes_cache && saved.stop_routes_cache[stopId]) || [];
    if (stopRoutesCache.length > 0) {
        return stopRoutesCache.map(r => {
            const bg = `#${r.route_color || 'e36c0a'}`;
            const fg = `#${r.route_text_color || 'ffffff'}`;
            return `<span class="badge" style="background-color: ${bg}; color: ${fg};">${r.route_short_name}</span>`;
        }).join('');
    }

    return '<span class="badge" style="background-color: rgba(255,255,255,0.12); color: #d6d3ec;">Toutes les lignes</span>';
}

function updateFavoriteHeaderButton() {
    const favBtn = document.getElementById('btn-header-fav');
    if (!favBtn || !currentFilteredStopId) return;
    const linesParam = serializeRouteFilters();
    const quaiParam = getCurrentActiveQuaiParam();
    const active = isPresetFavorite(currentFilteredStopId, linesParam, quaiParam);
    favBtn.classList.toggle('is-favorite', active);
    favBtn.title = active ? 'Retirer ce réglage des favoris' : 'Ajouter ce réglage aux favoris';
    favBtn.setAttribute('aria-label', favBtn.title);
}

function getCurrentActiveQuaiParam() {
    if (Array.isArray(currentStopQuais) && currentStopQuais.length === 2 && (selectedQuaiMode === 'q0' || selectedQuaiMode === 'q1')) {
        return selectedQuaiMode;
    }
    return null;
}

window.toggleCurrentStopFavorite = function() {
    if (!currentFilteredStopId) return;
    const linesParam = serializeRouteFilters();
    const quaiParam = getCurrentActiveQuaiParam();
    window.toggleFavoritePreset(currentFilteredStopId, currentFilteredStopName, linesParam, null, quaiParam);
    updateFavoriteHeaderButton();
};

window.toggleFavoritePreset = function(stopId, stopName, linesParam, event, quaiParam = null) {
    if (event) {
        event.stopPropagation();
        event.preventDefault();
    }
    const effectiveQuai = (quaiParam === 'q0' || quaiParam === 'q1') ? quaiParam : null;
    const id = makePresetId(stopId, linesParam, effectiveQuai);
    let favs = getFavoritesFromState();
    const idx = favs.findIndex(f => {
        if (!f || !f.stop_id) return false;
        const fQuai = (f.quai === 'q0' || f.quai === 'q1') ? f.quai : null;
        if (f.id === id) return true;
        return f.stop_id === stopId && (f.lines || '') === (linesParam || '') && fQuai === effectiveQuai;
    });
    const isRemoving = idx !== -1;

    if (isRemoving) {
        favs.splice(idx, 1);
    } else {
        const subText = (document.getElementById('selected-stop-subtitle')?.textContent || '').trim();
        const saved = getSavedState();
        const cachedCommune = (saved.stop_commune_cache && saved.stop_commune_cache[stopId]) || '';
        const communeVal = (stopId === currentFilteredStopId && subText) ? subText : cachedCommune;
        favs.unshift({
            id,
            stop_id: stopId,
            stop_name: stopName || `Arrêt ${stopId}`,
            commune: communeVal || '',
            lines: linesParam || null,
            quai: effectiveQuai
        });
        if (favs.length > MAX_FAVORITES) {
            favs = favs.slice(0, MAX_FAVORITES);
        }
    }

    updateSavedState({ favorites: favs });

    if (currentFilteredStopId) {
        updateFavoriteHeaderButton();
        return;
    }

    const clickedCard = event && event.currentTarget ? event.currentTarget.closest('.home-stop-card') : null;
    if (clickedCard) {
        const sectionBlock = clickedCard.closest('.home-section-block');
        animateRemoveElement(clickedCard, () => {
            clickedCard.remove();
            if (sectionBlock && sectionBlock.querySelectorAll('.home-stop-card').length === 0) {
                animateRemoveElement(sectionBlock, () => {
                    sectionBlock.remove();
                    renderHomeScreen();
                });
            } else {
                renderHomeScreen();
            }
        });
        return;
    }

    renderHomeScreen();
};

window.toggleRouteFilter = function(routeName) {
    const dirs = routeDirectionsMap.get(routeName) || [];
    const current = selectedRouteFilters.get(routeName);

    if (!current) {
        selectedRouteFilters.set(routeName, 'all');
    } else if (current === 'all' && dirs.length >= 2) {
        selectedRouteFilters.set(routeName, dirs[0].dir_key);
    } else if (dirs.length >= 2 && current === dirs[0].dir_key) {
        selectedRouteFilters.set(routeName, dirs[1].dir_key);
    } else {
        selectedRouteFilters.delete(routeName);
    }

    visibleSchedulesLimit = INITIAL_SCHEDULES_LIMIT;
    applyRouteFilter();
};

window.showMoreSchedules = function() {
    visibleSchedulesLimit = Math.min(MAX_VISIBLE_SCHEDULES, visibleSchedulesLimit + 10);
    applyRouteFilter();
};

function scheduleMatchesFilterMap(s, filterMap) {
    if (!filterMap || filterMap.size === 0) return true;
    const route = s.route_name || '';
    const mode = filterMap.get(route);
    if (!mode) return false;
    if (mode === 'all') return true;

    const rowDir = (s.direction_id !== undefined && s.direction_id !== null) ? String(s.direction_id).trim() : '';
    const rowDest = (s.last_stop_name || '').toLowerCase();
    const saved = getSavedState();
    const dirs = (saved.routes_meta && saved.routes_meta[route] && saved.routes_meta[route].dirs) || {};
    const targetLabel = (dirs[mode] || mode).toLowerCase();

    if (rowDir !== '') {
        return (rowDir === mode) || (dirs[mode] && rowDest === targetLabel);
    }
    return rowDest.includes(targetLabel);
}

let currentStopQuais = []; // liste de 2 stop_id si l'arrêt a exactement 2 quais
let selectedQuaiMode = 'all'; // 'all' (<->), 'q0' (->), 'q1' (<-)

function getQuaiSymbol(mode = selectedQuaiMode) {
    if (mode === 'q0') return '->';
    if (mode === 'q1') return '<-';
    return '<->';
}

function getActiveQuaiStopId() {
    if (!Array.isArray(currentStopQuais) || currentStopQuais.length !== 2) return null;
    if (selectedQuaiMode === 'q0') return currentStopQuais[0];
    if (selectedQuaiMode === 'q1') return currentStopQuais[1];
    return null;
}

function syncStopQuaisFromHeader(res) {
    const rawQuais = res && res.headers ? res.headers.get('X-Stop-Quais') : null;
    if (rawQuais) {
        try {
            const parsed = JSON.parse(decodeURIComponent(rawQuais));
            if (Array.isArray(parsed) && parsed.length === 2) {
                currentStopQuais = parsed;
                return;
            }
        } catch (e) {
            // Ignore malformed header
        }
    }
    currentStopQuais = [];
    if (selectedQuaiMode !== 'all') {
        selectedQuaiMode = 'all';
    }
}

function cycleQuaiFilter() {
    if (!Array.isArray(currentStopQuais) || currentStopQuais.length !== 2) return;
    if (selectedQuaiMode === 'all') {
        selectedQuaiMode = 'q0';
    } else if (selectedQuaiMode === 'q0') {
        selectedQuaiMode = 'q1';
    } else {
        selectedQuaiMode = 'all';
    }

    const qParam = selectedQuaiMode === 'all' ? null : selectedQuaiMode;
    updateURLParam('quai', qParam);

    const saved = getSavedState();
    if (saved.last_stop) {
        updateSavedState({
            last_stop: {
                ...saved.last_stop,
                quai: qParam
            }
        });
    }
    if (typeof updateFavoriteHeaderButton === 'function') {
        updateFavoriteHeaderButton();
    }

    updateQuaiButtonsUI();
    applyRouteFilter();
    updateDisplayLinksWithQuai();
}

function updateQuaiButtonsUI() {
    const hasTwo = Array.isArray(currentStopQuais) && currentStopQuais.length === 2;
    const sym = getQuaiSymbol(selectedQuaiMode);
    const titleText = selectedQuaiMode === 'all'
        ? 'Tous les quais (<->) — cliquer pour filtrer un sens'
        : (selectedQuaiMode === 'q0'
            ? 'Quai 1 (->) — cliquer pour passer à l\'autre quai'
            : 'Quai 2 (<-) — cliquer pour revenir à tous les quais');

    document.querySelectorAll('.btn-quai-cycle').forEach(btn => {
        if (!hasTwo) {
            btn.style.display = 'none';
            return;
        }
        btn.style.display = '';
        btn.innerHTML = renderQuaiIconSvg(selectedQuaiMode);
        btn.title = titleText;
        btn.setAttribute('aria-label', titleText);
        btn.dataset.quaiMode = selectedQuaiMode;
        btn.classList.toggle('is-active', selectedQuaiMode !== 'all');
        const svg = btn.querySelector('svg');
        if (svg && !prefersReducedMotion()) {
            svg.style.transform = selectedQuaiMode === 'q0'
                ? 'translateX(1px)'
                : (selectedQuaiMode === 'q1' ? 'translateX(-1px)' : 'scale(1)');
        }
    });
}

function updateDisplayLinksWithQuai() {
    const qParam = selectedQuaiMode === 'all' ? null : selectedQuaiMode;
    document.querySelectorAll('a.btn-display-icon').forEach(a => {
        try {
            const url = new URL(a.href, window.location.origin);
            if (qParam) {
                url.searchParams.set('quai', qParam);
            } else {
                url.searchParams.delete('quai');
            }
            a.href = url.pathname + url.search;
        } catch (e) {
            // Ignore URL parse error
        }
    });
}

function renderQuaiIconSvg(mode = selectedQuaiMode) {
    if (mode === 'q0') {
        return `<svg viewBox="0 0 20 14" width="20" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 7h15"/><path d="M12 2.5 17 7l-5 4.5"/></svg>`;
    }
    if (mode === 'q1') {
        return `<svg viewBox="0 0 20 14" width="20" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 7H3"/><path d="M8 2.5 3 7l5 4.5"/></svg>`;
    }
    return `<svg viewBox="0 0 20 14" width="20" height="14" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 4.5h14"/><path d="M13.5 1.5 17 4.5l-3.5 3"/><path d="M17 9.5H3"/><path d="M6.5 6.5 3 9.5l3.5 3"/></svg>`;
}

function renderQuaiCycleButtonHtml() {
    const hasTwo = Array.isArray(currentStopQuais) && currentStopQuais.length === 2;
    const sym = getQuaiSymbol(selectedQuaiMode);
    const activeCls = selectedQuaiMode !== 'all' ? ' is-active' : '';
    const displayStyle = hasTwo ? '' : ' style="display: none;"';
    return `<button type="button" class="btn-quai-cycle${activeCls}" data-quai-mode="${selectedQuaiMode}"${displayStyle} onclick="cycleQuaiFilter()" title="Filtrer par quai (${sym})" aria-label="Filtrer par quai">${renderQuaiIconSvg(selectedQuaiMode)}</button>`;
}

function applyRouteFilter() {
    const hasFilter = selectedRouteFilters.size > 0;
    const isDisplay = document.body.dataset.page === 'display';
    const limit = isDisplay ? MAX_VISIBLE_SCHEDULES : visibleSchedulesLimit;

    document.querySelectorAll('#stop-schedule-container .badge.filter-badge, #display-stop-badges .badge.filter-badge').forEach(badge => {
        const route = badge.dataset.route;
        const dirs = routeDirectionsMap.get(route) || [];
        const mode = selectedRouteFilters.get(route);

        if (!mode || mode === 'all') {
            badge.textContent = route;
        } else {
            const dirObj = dirs.find(d => d.dir_key === mode);
            const dirLabel = dirObj ? dirObj.label : mode;
            badge.innerHTML = `${route}<span class="badge-dir">→ ${dirLabel}</span>`;
        }

        if (!hasFilter) {
            badge.classList.remove('is-selected', 'is-dimmed');
            badge.title = `Filtrer la ligne ${route}`;
        } else if (mode) {
            badge.classList.add('is-selected');
            badge.classList.remove('is-dimmed');
            if (mode === 'all' && dirs.length >= 2) {
                badge.title = `Ligne ${route} (2 sens) — cliquer pour filtrer vers ${dirs[0].label}`;
            } else if (dirs.length >= 2 && mode === dirs[0].dir_key) {
                badge.title = `Direction ${dirs[0].label} — cliquer pour filtrer vers ${dirs[1].label}`;
            } else {
                badge.title = `Cliquer pour réinitialiser le filtre ${route}`;
            }
        } else {
            badge.classList.remove('is-selected');
            badge.classList.add('is-dimmed');
            badge.title = `Ajouter la ligne ${route} au filtre`;
        }
    });

    const listContainer = document.querySelector('#stop-schedule-container .departures-cards-list, #schedules-body');
    if (listContainer) {
        const cards = listContainer.querySelectorAll('[data-route]');
        if (cards.length > 0) {
            let totalMatching = 0;
            let visibleCount = 0;
            const activeQuaiId = getActiveQuaiStopId();
            cards.forEach(card => {
                const route = card.dataset.route;
                const cardStopId = (card.dataset.stopId || '').trim();
                const filterMode = selectedRouteFilters.get(route);
                let match = false;

                if (activeQuaiId && cardStopId !== activeQuaiId) {
                    card.style.display = 'none';
                    return;
                }

                if (!hasFilter) {
                    match = true;
                } else if (filterMode) {
                    if (filterMode === 'all') {
                        match = true;
                    } else {
                        const rowDir = (card.dataset.dir || '').trim();
                        const rowDest = (card.dataset.dest || '').toLowerCase();
                        const dirs = routeDirectionsMap.get(route) || [];
                        const dirObj = dirs.find(d => d.dir_key === filterMode);

                        if (rowDir !== '') {
                            match = (rowDir === filterMode) || (dirObj && rowDest === dirObj.label.toLowerCase());
                        } else {
                            const targetLabel = (dirObj ? dirObj.label : filterMode).toLowerCase();
                            match = rowDest.includes(targetLabel);
                        }
                    }
                }

                if (match && totalMatching < MAX_VISIBLE_SCHEDULES) {
                    totalMatching++;
                    if (visibleCount < limit) {
                        const wasHidden = card.style.display === 'none';
                        card.style.display = '';
                        card.style.setProperty('--stagger-idx', String(Math.min(visibleCount, 10)));
                        if (wasHidden && !prefersReducedMotion()) {
                            card.style.animation = 'none';
                            void card.offsetHeight;
                            card.style.animation = '';
                        }
                        visibleCount++;
                    } else {
                        card.style.display = 'none';
                    }
                } else {
                    card.style.display = 'none';
                }
            });

            let emptyMsg = listContainer.querySelector('.filter-empty-card');
            if (visibleCount === 0) {
                if (!emptyMsg) {
                    emptyMsg = document.createElement('div');
                    emptyMsg.className = 'filter-empty-card';
                    emptyMsg.style.cssText = 'text-align: center; color: var(--text-muted); padding: 28px 16px; background: rgba(255,255,255,0.04); border-radius: 16px; animation: fadeIn 0.2s ease-out;';
                    emptyMsg.textContent = 'Aucun passage prévu pour cette sélection.';
                    listContainer.appendChild(emptyMsg);
                }
            } else if (emptyMsg) {
                emptyMsg.remove();
            }

            const moreContainer = document.getElementById('schedules-more-container');
            if (moreContainer) {
                const remaining = totalMatching - visibleCount;
                moreContainer.innerHTML = (!isDisplay && remaining > 0)
                    ? `<button type="button" class="btn-load-more" onclick="showMoreSchedules()">Voir plus (${remaining})</button>`
                    : '';
            }
        }
    }

    const linesParam = serializeRouteFilters();
    updateURLParam('lines', linesParam);

    if (isDisplay) {
        const stopId = document.body.dataset.stopId;
        if (stopId) {
            const saved = getSavedState();
            const displayLines = { ...(saved.display_lines || {}) };
            if (linesParam) displayLines[stopId] = linesParam;
            else delete displayLines[stopId];
            updateSavedState({ display_lines: displayLines });

            const backLink = document.getElementById('display-back-link');
            if (backLink) {
                const stopName = document.body.dataset.stopName || '';
                const url = new URL('/', window.location.origin);
                url.searchParams.set('stop_id', stopId);
                if (stopName) url.searchParams.set('stop_name', stopName);
                if (linesParam) url.searchParams.set('lines', linesParam);
                backLink.href = url.pathname + url.search;
            }
        }
    } else {
        if (currentFilteredStopId) {
            const prevLast = getLastStopFromState();
            const keepQuai = (prevLast && prevLast.stop_id === currentFilteredStopId && (prevLast.quai === 'q0' || prevLast.quai === 'q1'))
                ? prevLast.quai
                : getCurrentActiveQuaiParam();
            const nextLast = {
                stop_id: currentFilteredStopId,
                stop_name: currentFilteredStopName,
                lines: linesParam || null,
                quai: keepQuai || null,
                updated_at: Date.now()
            };
            updateSavedState({ last_stop: nextLast });
            recordRecentStopConfig(currentFilteredStopId, currentFilteredStopName, linesParam || null, keepQuai || null);
            updateFavoriteHeaderButton();
        }
        const displayBtn = document.querySelector('.btn-display-icon');
        if (displayBtn && currentFilteredStopId) {
            const baseHref = `/display/${currentFilteredStopId}`;
            displayBtn.href = linesParam ? `${baseHref}?lines=${encodeURIComponent(linesParam)}` : baseHref;
        }
    }
}


function sortSchedulesByRealArrival(schedules) {
    if (!Array.isArray(schedules)) return [];
    return schedules.slice().sort((a, b) => getRealArrivalTimestamp(a) - getRealArrivalTimestamp(b));
}

function getRealArrivalTimestamp(s) {
    return (s.arrival_time || 0) + (s.delay || 0);
}

function isImminent(realTimestamp) {
    const diffSec = realTimestamp - (Date.now() / 1000);
    return diffSec >= -60 && diffSec < 120;
}

function formatWaitSubtitle(s) {
    const realTs = getRealArrivalTimestamp(s);
    const diffSec = realTs - (Date.now() / 1000);
    if (diffSec >= -60 && diffSec < 60) {
        return { text: 'Approche imminente', imminent: true };
    }
    const mins = Math.max(1, Math.round(diffSec / 60));
    if (mins <= 59) {
        return { text: `Dans ${mins} min`, imminent: false };
    }
    return {
        text: (s.delay || 0) >= 60 ? 'Retard estimé' : "À l'heure",
        imminent: false
    };
}

function formatTime(timestamp) {
    const date = new Date(timestamp * 1000);
    return date.toLocaleTimeString('fr-FR', { hour: '2-digit', minute: '2-digit' });
}

function renderDelayBadge(delaySeconds) {
    const mins = Math.round((delaySeconds || 0) / 60);
    if (mins <= 0) return '';
    let level = 'delay-low';
    if (mins >= 6) level = 'delay-high';
    else if (mins >= 3) level = 'delay-medium';
    const clockIcon = `<svg class="delay-icon" viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 16 14"></polyline></svg>`;
    return `<span class="delay-pill ${level}" title="${mins} min de retard">${clockIcon}<span>+${mins} min</span></span>`;
}

function renderSkeleton(lines = 4) {
    return `<div class="skeleton-list">${'<div class="skeleton-line"></div>'.repeat(lines)}</div>`;
}

async function fetchStopRoutes(stopId) {
    if (!stopId) return [];
    try {
        const res = await fetch(`/api/stop_routes/${encodeURIComponent(stopId)}`);
        syncServerUpdatedAt(res);
        if (!res.ok) return [];
        const data = await res.json();
        if (Array.isArray(data)) {
            const saved = getSavedState();
            const cache = { ...(saved.stop_routes_cache || {}) };
            cache[stopId] = data.map(r => ({
                route_short_name: r.route_short_name,
                route_color: r.route_color,
                route_text_color: r.route_text_color
            }));
            updateSavedState({ stop_routes_cache: cache });
            return data;
        }
        return [];
    } catch (e) {
        console.error("Erreur de chargement des lignes de l'arrêt", e);
        return [];
    }
}

function initPWA() {
    if ('serviceWorker' in navigator) {
        window.addEventListener('load', () => {
            navigator.serviceWorker.register('/sw.js')
                .then(reg => console.log('PWA Service Worker enregistré !'))
                .catch(err => console.error('Erreur PWA :', err));
        });
    }
}

let serverUpdatedAt = parseInt((document.body && document.body.dataset && document.body.dataset.serverUpdatedAt) || '0', 10) || 0;

function syncServerUpdatedAt(res) {
    if (!res || !res.headers) return;
    const raw = res.headers.get('X-Data-Updated-At');
    const ts = parseInt(raw || '0', 10);
    if (ts > 0) {
        serverUpdatedAt = ts;
    }
}

function formatServerUpdatedLabel() {
    if (!serverUpdatedAt) {
        return 'Données temps réel Tisséo';
    }
    const d = new Date(serverUpdatedAt * 1000);
    const dateStr = d.toLocaleDateString('fr-FR', { day: '2-digit', month: '2-digit', year: 'numeric' });
    const timeStr = d.toLocaleTimeString('fr-FR', { hour: '2-digit', minute: '2-digit' });
    return `Mis à jour le ${dateStr} à ${timeStr}`;
}


// ==========================================
// --- MOTEUR DE DIFF INTELLIGENT & ANIMATIONS ---
// ==========================================

const lastRenderedHashes = {
    indexSchedules: null,
    displaySchedules: null,
    alerts: null,
    timeline: null
};

function computeScheduleItemKey(s) {
    return [
        s.trip_id || '',
        s.route_name || '',
        s.stop_id || '',
        s.direction_id || '',
        s.arrival_time || 0
    ].join('|');
}

function computeScheduleItemPayload(s) {
    const mins = Math.round((s.delay || 0) / 60);
    const waitInfo = formatWaitSubtitle(s);
    return JSON.stringify({
        t: s.arrival_time || 0,
        d: mins > 0 ? mins : 0,
        dest: s.last_stop_name || '',
        sub: waitInfo.text,
        imm: !!waitInfo.imminent
    });
}

function computeSchedulesListSignature(schedules) {
    if (!Array.isArray(schedules) || schedules.length === 0) return 'empty';
    return schedules.map(s => `${computeScheduleItemKey(s)}::${computeScheduleItemPayload(s)}`).join('||');
}

function triggerElementAnimation(el, animName, durationMs = 340) {
    if (!el || prefersReducedMotion()) return;
    el.style.animation = 'none';
    void el.offsetHeight;
    el.style.animation = `${animName} ${durationMs}ms cubic-bezier(0.22, 1, 0.36, 1)`;
    setTimeout(() => {
        if (el && el.isConnected && el.style.animation && el.style.animation.includes(animName)) {
            el.style.animation = '';
        }
    }, durationMs + 60);
}

function patchDepartureCardElement(cardEl, s, isBoard = false) {
    if (!cardEl || !s) return;
    const delayHtml = renderDelayBadge(s.delay);
    const waitInfo = formatWaitSubtitle(s);
    const timeStr = formatTime(s.arrival_time);

    const prevTime = cardEl.dataset.prevTime;
    const prevDelay = cardEl.dataset.prevDelay;
    const prevImminent = cardEl.dataset.prevImminent;
    const nextDelayMins = String(Math.round((s.delay || 0) / 60) > 0 ? Math.round((s.delay || 0) / 60) : 0);
    const nextTimeStr = String(s.arrival_time || 0);
    const nextImmStr = String(!!waitInfo.imminent);

    cardEl.classList.toggle('is-imminent', !!waitInfo.imminent);
    cardEl.dataset.dir = s.direction_id || '';
    cardEl.dataset.dest = s.last_stop_name || '';
    if (!isBoard) {
        cardEl.dataset.stopId = s.stop_id || '';
    }

    const badgeEl = cardEl.querySelector(isBoard ? '.board-card-badge' : '.dep-card-badge');
    if (badgeEl) {
        badgeEl.classList.toggle('badge-imminent', !!waitInfo.imminent);
    }

    const destEl = cardEl.querySelector(isBoard ? '.board-card-dest' : '.dep-card-dest');
    if (destEl && destEl.textContent !== s.last_stop_name) {
        destEl.textContent = s.last_stop_name;
    }

    const subEl = cardEl.querySelector(isBoard ? '.board-card-sub' : '.dep-card-sub');
    if (subEl && subEl.textContent !== waitInfo.text) {
        subEl.textContent = waitInfo.text;
    }
    if (subEl) {
        subEl.classList.toggle('is-imminent', !!waitInfo.imminent);
    }

    const timeEl = cardEl.querySelector(isBoard ? '.board-card-time' : '.dep-card-time');
    if (timeEl && timeEl.textContent !== timeStr) {
        timeEl.textContent = timeStr;
        if (prevTime !== undefined && prevTime !== nextTimeStr) {
            triggerElementAnimation(timeEl, 'valueUpdatePop', 260);
        }
    }

    if (isBoard) {
        const slotEl = cardEl.querySelector('.board-status-slot');
        const statusHtml = delayHtml || `<span class="status-ontime-pill">À l'heure</span>`;
        if (slotEl) {
            const oldPill = slotEl.querySelector('.delay-pill');
            const oldHtml = slotEl.innerHTML;
            if (oldHtml !== statusHtml) {
                slotEl.innerHTML = statusHtml;
                const newPill = slotEl.querySelector('.delay-pill');
                if (newPill && (!oldPill || prevDelay !== nextDelayMins)) {
                    triggerElementAnimation(newPill, 'delayPopIn', 320);
                }
            }
        }
    } else {
        const rightEl = cardEl.querySelector('.dep-card-right');
        if (rightEl) {
            const existingPill = rightEl.querySelector('.delay-pill');
            if (!delayHtml) {
                if (existingPill) existingPill.remove();
            } else if (!existingPill) {
                rightEl.insertAdjacentHTML('beforeend', delayHtml);
                const addedPill = rightEl.querySelector('.delay-pill');
                triggerElementAnimation(addedPill, 'delayPopIn', 320);
            } else if (prevDelay !== nextDelayMins) {
                existingPill.outerHTML = delayHtml;
                const updatedPill = rightEl.querySelector('.delay-pill');
                triggerElementAnimation(updatedPill, 'delayPopIn', 320);
            }
        }
    }

    if (prevImminent !== undefined && prevImminent !== nextImmStr && waitInfo.imminent) {
        triggerElementAnimation(cardEl, 'busPassedFlash', 450);
    }

    cardEl.dataset.prevTime = nextTimeStr;
    cardEl.dataset.prevDelay = nextDelayMins;
    cardEl.dataset.prevImminent = nextImmStr;
}

function smartSyncDepartureCards(listEl, schedules, isBoard = false) {
    if (!listEl || !Array.isArray(schedules) || schedules.length === 0) return false;
    const cardSelector = isBoard ? '.board-card' : '.departure-card';
    const existingCards = Array.from(listEl.querySelectorAll(cardSelector));
    if (existingCards.length === 0) return false;

    const existingByKey = new Map();
    existingCards.forEach(el => {
        const k = el.dataset.cardKey;
        if (k) existingByKey.set(k, el);
    });

    const nextKeys = schedules.slice(0, MAX_VISIBLE_SCHEDULES).map(computeScheduleItemKey);
    const prevKeys = existingCards.map(el => el.dataset.cardKey || '');

    const departedKeys = prevKeys.filter(k => k && !nextKeys.includes(k));
    const hasDeparted = departedKeys.length > 0 && nextKeys.some(k => existingByKey.has(k));

    if (!hasDeparted) {
        let allMatched = true;
        schedules.slice(0, MAX_VISIBLE_SCHEDULES).forEach(s => {
            const k = computeScheduleItemKey(s);
            const el = existingByKey.get(k);
            if (!el) {
                allMatched = false;
                return;
            }
            patchDepartureCardElement(el, s, isBoard);
        });
        return allMatched;
    }

    departedKeys.forEach(k => {
        const goneEl = existingByKey.get(k);
        if (goneEl && !prefersReducedMotion()) {
            goneEl.classList.add('is-departing');
        }
    });

    const applyReorder = () => {
        const fragment = document.createDocumentFragment();
        const visibleSlice = schedules.slice(0, MAX_VISIBLE_SCHEDULES);
        visibleSlice.forEach((s, idx) => {
            const k = computeScheduleItemKey(s);
            let cardEl = existingByKey.get(k);
            if (cardEl) {
                cardEl.classList.remove('is-departing');
                cardEl.style.animation = 'none';
                cardEl.style.setProperty('--stagger-idx', String(Math.min(idx, 10)));
                patchDepartureCardElement(cardEl, s, isBoard);
                if (!prefersReducedMotion()) {
                    triggerElementAnimation(cardEl, 'cardShiftUp', 280);
                }
                fragment.appendChild(cardEl);
            } else {
                const temp = document.createElement('div');
                const delayHtml = renderDelayBadge(s.delay);
                const waitInfo = formatWaitSubtitle(s);
                const safeDest = s.last_stop_name.replace(/'/g, "\\'");
                const safeDir = (s.direction_id || '').replace(/"/g, '&quot;');
                const safeAttrDest = s.last_stop_name.replace(/"/g, '&quot;');
                const safeStopId = (s.stop_id || '').replace(/"/g, '&quot;');
                if (isBoard) {
                    const statusHtml = delayHtml || `<span class="status-ontime-pill">À l'heure</span>`;
                    temp.innerHTML = `
                        <div class="board-card" data-card-key="${k.replace(/"/g, '&quot;')}" style="--stagger-idx:${Math.min(idx, 12)};" data-route="${s.route_name}" data-dir="${safeDir}" data-dest="${safeAttrDest}" onclick="openTimeline('${s.trip_id}', '${s.route_name}', '${s.route_color}', '${s.route_text_color}', '${safeDest}')" title="Suivre le véhicule">
                            <div class="board-card-left">
                                <span class="badge board-card-badge${waitInfo.imminent ? ' badge-imminent' : ''}" style="background-color: #${s.route_color}; color: #${s.route_text_color};">${s.route_name}</span>
                                <div class="board-card-info">
                                    <div class="board-card-dest">${s.last_stop_name}</div>
                                    <div class="board-card-sub${waitInfo.imminent ? ' is-imminent' : ''}">${waitInfo.text}</div>
                                </div>
                            </div>
                            <div class="board-card-right">
                                <span class="board-card-time">${formatTime(s.arrival_time)}</span>
                                <div class="board-status-slot">${statusHtml}</div>
                            </div>
                        </div>
                    `;
                } else {
                    temp.innerHTML = `
                        <div class="departure-card${waitInfo.imminent ? ' is-imminent' : ''}" data-card-key="${k.replace(/"/g, '&quot;')}" style="--stagger-idx:${Math.min(idx, 10)};" data-route="${s.route_name}" data-dir="${safeDir}" data-dest="${safeAttrDest}" data-stop-id="${safeStopId}" onclick="openTimeline('${s.trip_id}', '${s.route_name}', '${s.route_color}', '${s.route_text_color}', '${safeDest}')" title="Suivre le véhicule">
                            <span class="badge dep-card-badge${waitInfo.imminent ? ' badge-imminent' : ''}" style="background-color: #${s.route_color}; color: #${s.route_text_color};">${s.route_name}</span>
                            <div class="dep-card-main">
                                <div class="dep-card-dest">${s.last_stop_name}</div>
                                <div class="dep-card-sub${waitInfo.imminent ? ' is-imminent' : ''}">${waitInfo.text}</div>
                            </div>
                            <div class="dep-card-right">
                                <span class="dep-card-time">${formatTime(s.arrival_time)}</span>
                                ${delayHtml}
                            </div>
                        </div>
                    `;
                }
                cardEl = temp.firstElementChild;
                cardEl.dataset.prevTime = String(s.arrival_time || 0);
                cardEl.dataset.prevDelay = String(Math.round((s.delay || 0) / 60) > 0 ? Math.round((s.delay || 0) / 60) : 0);
                cardEl.dataset.prevImminent = String(!!waitInfo.imminent);
                fragment.appendChild(cardEl);
            }
        });
        listEl.innerHTML = '';
        listEl.appendChild(fragment);
        applyRouteFilter();
    };

    if (prefersReducedMotion()) {
        applyReorder();
    } else {
        setTimeout(applyReorder, 210);
    }
    return true;
}

function updateAllServerFooters() {
    const label = formatServerUpdatedLabel();
    const stopFooter = document.querySelector('#stop-schedule-container .stop-panel-footer');
    if (stopFooter) {
        stopFooter.textContent = label;
    }
    const timelineFooter = document.getElementById('timeline-footer');
    if (timelineFooter) {
        timelineFooter.textContent = label;
    }
    const boardFooter = document.getElementById('board-footer');
    if (boardFooter) {
        const stopName = document.body.dataset.stopName || '';
        boardFooter.textContent = stopName ? `${label} • Prochains départs à ${stopName}` : label;
    }
}

document.addEventListener("DOMContentLoaded", () => {
    initPWA();
    injectTimelineModal();
    
    const page = document.body.dataset.page;
    if (page === "index") {
        initIndex();
    } else if (page === "display") {
        initDisplay();
    }
});


// ==========================================
// --- LOGIQUE SPECIFIQUE : INDEX & ACCUEIL ---
// ==========================================

let allAlerts = [];
let selectedAlertFilters = new Set();
let currentStopRouteNames = new Set();

function updateURLParam(key, value) {
    const url = new URL(window.location);
    if (value) url.searchParams.set(key, value);
    else url.searchParams.delete(key);
    window.history.replaceState({}, '', url);
}

function renderAlertFilterBadges() {
    const badgesContainer = document.getElementById('alert-filter-badges');
    if (!badgesContainer) return;

    if (!Array.isArray(allAlerts) || allAlerts.length === 0) {
        badgesContainer.innerHTML = '';
        return;
    }

    const routeMap = new Map();
    allAlerts.forEach(alert => {
        const name = alert.route_name || 'Global';
        if (!routeMap.has(name)) {
            routeMap.set(name, {
                route_name: name,
                route_color: alert.route_color || 'e36c0a',
                route_text_color: alert.route_text_color || 'ffffff',
                count: 0
            });
        }
        routeMap.get(name).count += 1;
    });

    const routes = Array.from(routeMap.values()).sort((a, b) => {
        if (a.route_name === 'Global') return -1;
        if (b.route_name === 'Global') return 1;
        return a.route_name.localeCompare(b.route_name, 'fr', { numeric: true });
    });

    const hasFilter = selectedAlertFilters.size > 0;
    badgesContainer.innerHTML = `<span class="stop-badges">` +
        routes.map((r, i) => {
            const safeName = r.route_name.replace(/'/g, "\\'");
            const countSuffix = r.count > 1 ? `<span class="badge-count">${r.count}</span>` : '';
            let stateClass = '';
            if (hasFilter) {
                stateClass = selectedAlertFilters.has(r.route_name) ? ' is-selected' : ' is-dimmed';
            }
            return `<span class="badge filter-badge alert-filter-badge${stateClass}" style="--stagger-idx:${i}; background-color: #${r.route_color}; color: #${r.route_text_color};" data-alert-route="${r.route_name}" onclick="toggleAlertFilter('${safeName}')" title="Filtrer les infos ${r.route_name}">${r.route_name}${countSuffix}</span>`;
        }).join('') +
        `</span>`;
}

window.toggleAlertFilter = function(routeName) {
    if (selectedAlertFilters.has(routeName)) {
        selectedAlertFilters.delete(routeName);
    } else {
        selectedAlertFilters.add(routeName);
    }
    renderAlertFilterBadges();
    window.filterAlerts();
};

function renderAlerts(alertsToRender) {
    const alertsDiv = document.getElementById('alerts-container');
    if (!alertsDiv) return;
    const alertsSig = JSON.stringify((alertsToRender || []).map(a => [a._idx, a.route_name, a.header, a.description]));
    if (lastRenderedHashes.alerts === alertsSig && alertsDiv.children.length > 0) {
        return;
    }
    lastRenderedHashes.alerts = alertsSig;
    alertsDiv.innerHTML = '';
    
    if (alertsToRender.length === 0) {
        const isFiltering = selectedAlertFilters.size > 0;
        const message = isFiltering ? "Aucune info-trafic pour cette sélection." : "Aucune alerte en cours sur le réseau.";
        alertsDiv.innerHTML = `<p style="color: var(--text-muted); animation: fadeIn 0.2s ease-out;">${message}</p>`;
        return;
    }

    alertsDiv.innerHTML = alertsToRender.map((alert, i) => {
        const bgColor = `#${alert.route_color}`;
        const textColor = `#${alert.route_text_color}`;
        const alertIdx = alert._idx !== undefined ? alert._idx : i;
        return `
            <details style="--stagger-idx:${i};" data-alert-idx="${alertIdx}">
                <summary>
                    <div>
                        <span class="badge" style="background-color: ${bgColor}; color: ${textColor};">${alert.route_name}</span>
                        <span>${alert.header}</span>
                    </div>
                </summary>
                <div class="details-content" style="font-size: 0.9em;">
                    ${alert.description}
                </div>
            </details>
        `;
    }).join('');
    alertsDiv.scrollTop = 0;
}

function getFilteredAlertsList() {
    if (selectedAlertFilters.size === 0) return allAlerts;
    return allAlerts.filter(alert => {
        const routeName = alert.route_name || 'Global';
        return selectedAlertFilters.has(routeName);
    });
}

function setFloatingAlertsVisibility(visible) {
    const floatingBtn = document.getElementById('btn-floating-alerts');
    if (!floatingBtn) return;
    if (visible) {
        floatingBtn.style.display = 'inline-flex';
        if (!prefersReducedMotion()) {
            floatingBtn.style.animation = 'none';
            void floatingBtn.offsetHeight;
            floatingBtn.style.animation = '';
        }
    } else {
        floatingBtn.style.display = 'none';
    }
}

function updateDisplayAlertsUI(filteredAlerts) {
    const tickerEl = document.getElementById('display-alerts-ticker');
    const trackEl = document.getElementById('display-alerts-ticker-track');
    const floatingBtn = document.getElementById('btn-floating-alerts');
    if (!tickerEl || !trackEl || !floatingBtn) return;

    if (filteredAlerts.length === 0) {
        tickerEl.style.display = 'none';
        trackEl.innerHTML = '';
        setFloatingAlertsVisibility(true);
        return;
    }

    setFloatingAlertsVisibility(false);
    const wasHidden = tickerEl.style.display === 'none';
    tickerEl.style.display = 'flex';
    if (wasHidden && !prefersReducedMotion()) {
        tickerEl.style.animation = 'none';
        void tickerEl.offsetHeight;
        tickerEl.style.animation = '';
    }

    const itemsHtml = filteredAlerts.map((alert, i) => {
        const alertIdx = alert._idx !== undefined ? alert._idx : i;
        const bgColor = `#${alert.route_color || 'e36c0a'}`;
        const textColor = `#${alert.route_text_color || 'ffffff'}`;
        return `
            <button type="button" class="alerts-ticker-item" onclick="openDisplayAlertItem(${alertIdx})">
                <span class="badge" style="background-color: ${bgColor}; color: ${textColor};">${alert.route_name}</span>
                <span class="alerts-ticker-text">${alert.header}</span>
            </button>
        `;
    }).join('<span class="alerts-ticker-sep" aria-hidden="true">•</span>');

    trackEl.innerHTML = `
        <div class="alerts-ticker-group">${itemsHtml}<span class="alerts-ticker-sep" aria-hidden="true">•</span></div>
        <div class="alerts-ticker-group" aria-hidden="true">${itemsHtml}<span class="alerts-ticker-sep">•</span></div>
    `;

    const totalChars = filteredAlerts.reduce((acc, a) => acc + (a.header ? a.header.length : 20) + 8, 0);
    const duration = Math.max(14, Math.round(totalChars * 0.22));
    trackEl.style.animationDuration = `${duration}s`;
}

window.openDisplayAlertItem = function(alertIdx) {
    window.openDisplayAlertsDrawer();

    const target = document.querySelector(`#alerts-container details[data-alert-idx="${alertIdx}"]`);
    if (target) {
        target.open = true;
        target.classList.remove('is-highlighted');
        void target.offsetWidth;
        target.classList.add('is-highlighted');
        setTimeout(() => {
            target.scrollIntoView({ behavior: prefersReducedMotion() ? 'auto' : 'smooth', block: 'nearest' });
        }, 80);
    }
};

window.filterAlerts = function() {
    const filtered = getFilteredAlertsList();
    renderAlerts(filtered);
    updateDisplayAlertsUI(filtered);
};

window.scrollToTrafficAlert = function(alertIdx) {
    const traficPanel = document.getElementById('panel-trafic');
    if (traficPanel) {
        traficPanel.scrollIntoView({ behavior: prefersReducedMotion() ? 'auto' : 'smooth', block: 'start' });
    }
    if (alertIdx !== undefined && alertIdx !== null) {
        const target = document.querySelector(`#alerts-container details[data-alert-idx="${alertIdx}"]`);
        if (target) {
            target.open = true;
            target.classList.remove('is-highlighted');
            void target.offsetWidth;
            target.classList.add('is-highlighted');
            target.scrollIntoView({ behavior: prefersReducedMotion() ? 'auto' : 'smooth', block: 'nearest' });
        }
    }
};

// --- RENDU DE L'ÉCRAN D'ACCUEIL (DERNIER ARRÊT + FAVORIS) ---

window.openPresetStop = function(stopId, stopName, linesParam, quaiParam = null) {
    parseRouteFiltersParam(linesParam || '');
    selectedQuaiMode = (quaiParam === 'q0' || quaiParam === 'q1') ? quaiParam : 'all';
    updateURLParam('quai', selectedQuaiMode === 'all' ? null : selectedQuaiMode);
    window.selectStop(stopId, stopName, true);
};

function renderHomeQuaiBadgeHtml(kind, idx, quaiVal, hasTwoQuais) {
    const mode = (quaiVal === 'q0' || quaiVal === 'q1') ? quaiVal : 'all';
    if (!hasTwoQuais && mode === 'all') return '';
    const activeCls = mode !== 'all' ? ' is-active' : '';
    const sym = getQuaiSymbol(mode);
    return `<span class="home-quai-pill${activeCls}" title="Sens / Quai (${sym})" aria-hidden="true">${renderQuaiIconSvg(mode)}</span>`;
}

window.clearRecentStops = function(event) {
    if (event) {
        event.stopPropagation();
        event.preventDefault();
    }
    const saved = getSavedState();
    const patch = {
        recent_stops: [],
        recents_cleared_at: Date.now()
    };
    if (saved.last_stop && saved.last_stop.stop_id && !isPresetFavorite(saved.last_stop.stop_id, saved.last_stop.lines, saved.last_stop.quai)) {
        patch.last_stop = null;
    }
    if (saved.stop_id && !isPresetFavorite(saved.stop_id, saved.lines || null, null)) {
        patch.stop_id = null;
        patch.stop_name = null;
        patch.lines = null;
    }
    updateSavedState(patch);

    if (currentFilteredStopId) return;

    const clearBtn = event && event.currentTarget ? event.currentTarget : document.querySelector('.home-clear-recents-btn');
    if (clearBtn) {
        clearBtn.classList.add('is-clearing');
    }

    const sectionBlock = clearBtn ? clearBtn.closest('.home-section-block') : null;
    if (!sectionBlock) {
        renderHomeScreen();
        return;
    }

    const cards = Array.from(sectionBlock.querySelectorAll('.home-stop-card'));
    if (cards.length === 0) {
        animateRemoveElement(sectionBlock, () => sectionBlock.remove());
        return;
    }

    cards.forEach((card, i) => {
        setTimeout(() => {
            animateRemoveElement(card, () => {
                if (!sectionBlock.querySelector('.home-stop-card:not([data-removing="1"])')) {
                    animateRemoveElement(sectionBlock, () => sectionBlock.remove());
                }
            });
        }, i * 55);
    });
};

function animateRemoveElement(el, onDone) {
    if (!el || !el.isConnected) {
        if (typeof onDone === 'function') onDone();
        return;
    }
    if (el.dataset.removing === '1') return;
    el.dataset.removing = '1';

    if (prefersReducedMotion()) {
        if (typeof onDone === 'function') onDone();
        return;
    }

    const startHeight = el.getBoundingClientRect().height;
    el.style.boxSizing = 'border-box';
    el.style.overflow = 'hidden';
    el.style.maxHeight = `${startHeight}px`;
    el.style.opacity = '1';
    el.style.transform = 'translateY(0) scale(1)';
    el.style.transition = 'opacity 200ms ease, transform 220ms ease, max-height 240ms cubic-bezier(0.22, 1, 0.36, 1), margin 240ms cubic-bezier(0.22, 1, 0.36, 1), padding 240ms cubic-bezier(0.22, 1, 0.36, 1)';

    void el.offsetHeight;

    requestAnimationFrame(() => {
        el.style.opacity = '0';
        el.style.transform = 'translateY(-6px) scale(0.97)';
        el.style.maxHeight = '0px';
        el.style.marginTop = '0px';
        el.style.marginBottom = '0px';
        el.style.paddingTop = '0px';
        el.style.paddingBottom = '0px';
    });

    let finished = false;
    const finish = () => {
        if (finished) return;
        finished = true;
        if (typeof onDone === 'function') onDone();
    };

    el.addEventListener('transitionend', (ev) => {
        if (ev.target === el && (ev.propertyName === 'max-height' || ev.propertyName === 'opacity')) {
            finish();
        }
    });
    setTimeout(finish, 280);
}

function animateCloseModal(modalEl, afterHide) {
    if (!modalEl) {
        if (typeof afterHide === 'function') afterHide();
        return;
    }
    if (modalEl.style.display === 'none' || !modalEl.style.display) {
        if (typeof afterHide === 'function') afterHide();
        return;
    }
    if (prefersReducedMotion()) {
        modalEl.style.display = 'none';
        if (typeof afterHide === 'function') afterHide();
        return;
    }
    if (modalEl.dataset.closing === '1') return;
    modalEl.dataset.closing = '1';
    modalEl.classList.add('is-closing');

    let done = false;
    const finish = () => {
        if (done) return;
        done = true;
        modalEl.classList.remove('is-closing');
        modalEl.style.display = 'none';
        delete modalEl.dataset.closing;
        if (typeof afterHide === 'function') afterHide();
    };

    modalEl.addEventListener('animationend', (ev) => {
        if (ev.target === modalEl) {
            finish();
        }
    });
    setTimeout(finish, 220);
}

function renderHomeScreen() {
    const container = document.getElementById('stop-schedule-container');
    if (!container) return;

    const favorites = getFavoritesFromState();
    const recents = getRecentsFromState();

    let html = `<div class="home-sections-wrap">`;

    if (favorites.length > 0) {
        html += `
            <div class="home-section-block">
                <div class="home-section-label">
                    <svg viewBox="0 0 24 24" width="14" height="14" fill="currentColor" stroke="none" aria-hidden="true">
                        <polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"></polygon>
                    </svg>
                    <span>Arrêts favoris</span>
                </div>
                <div class="home-cards-stack">
        `;

        const savedQuaisCache = getSavedState().stop_quais_cache || {};
        favorites.forEach((fav, idx) => {
            const safeId = fav.stop_id.replace(/'/g, "\\'");
            const safeName = (fav.stop_name || '').replace(/'/g, "\\'");
            const safeLines = (fav.lines || '').replace(/'/g, "\\'");
            const safeFavQuai = ((fav.quai === 'q0' || fav.quai === 'q1') ? fav.quai : '').replace(/'/g, "\\'");
            const hasTwoQuais = Array.isArray(savedQuaisCache[fav.stop_id]) && savedQuaisCache[fav.stop_id].length === 2;
            const previewDomId = `preview-fav-${idx}`;
            html += `
                <div class="home-stop-card" style="--stagger-idx:${idx};" onclick="openPresetStop('${safeId}', '${safeName}', '${safeLines}', '${safeFavQuai}')">
                    <div class="home-card-top">
                        <div class="home-card-heading">
                            <span class="home-card-title">${fav.stop_name}</span>
                            <span class="home-card-commune" data-commune-stop="${fav.stop_id}">${fav.commune || ''}</span>
                        </div>
                        <button type="button" class="home-card-star-btn is-active" onclick="toggleFavoritePreset('${safeId}', '${safeName}', '${safeLines}', event, '${safeFavQuai}')" title="Retirer des favoris" aria-label="Retirer des favoris">
                            <svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                                <polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"></polygon>
                            </svg>
                        </button>
                    </div>
                    <div class="home-card-badges-row">
                        ${renderHomeQuaiBadgeHtml('fav', idx, fav.quai, hasTwoQuais)}
                        ${renderPresetFilterPills(fav.stop_id, fav.lines)}
                    </div>
                    <div class="home-card-preview" id="${previewDomId}">Chargement des prochains passages…</div>
                </div>
            `;
        });

        html += `</div></div>`;
    }

    const visibleRecents = recents.filter(r => r && r.stop_id && !isExactFavoriteConfig(r.stop_id, r.lines, r.quai));
    const hasSavedStops = visibleRecents.length > 0 || favorites.length > 0;
    const nearbyBtnHtml = hasSavedStops ? '' : `
            <button type="button" onclick="openNearbyModal()" class="btn-display">
                <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                    <path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"></path>
                    <circle cx="12" cy="10" r="3"></circle>
                </svg>
                <span>Se localiser</span>
            </button>`;
    if (visibleRecents.length > 0) {
        const savedQuaisRec = getSavedState().stop_quais_cache || {};
        html += `
            <div class="home-section-block">
                <div class="home-section-label">
                    <div class="home-section-label-left">
                        <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                            <polyline points="1 4 1 10 7 10"></polyline>
                            <path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"></path>
                        </svg>
                        <span>Récents</span>
                    </div>
                    <button type="button" class="home-clear-recents-btn" onclick="clearRecentStops(event)" title="Vider les récents" aria-label="Vider les récents">Effacer</button>
                </div>
                <div class="home-cards-stack">
        `;

        visibleRecents.forEach((rec, idx) => {
            const safeId = rec.stop_id.replace(/'/g, "\\'");
            const safeName = (rec.stop_name || '').replace(/'/g, "\\'");
            const safeLines = (rec.lines || '').replace(/'/g, "\\'");
            const safeRecQuai = ((rec.quai === 'q0' || rec.quai === 'q1') ? rec.quai : '').replace(/'/g, "\\'");
            const isFav = isPresetFavorite(rec.stop_id, rec.lines, rec.quai);
            const hasTwoQuais = Array.isArray(savedQuaisRec[rec.stop_id]) && savedQuaisRec[rec.stop_id].length === 2;
            const previewDomId = `preview-rec-${idx}`;
            html += `
                <div class="home-stop-card" style="--stagger-idx:${idx};" onclick="openPresetStop('${safeId}', '${safeName}', '${safeLines}', '${safeRecQuai}')">
                    <div class="home-card-top">
                        <div class="home-card-heading">
                            <span class="home-card-title">${rec.stop_name}</span>
                            <span class="home-card-commune" data-commune-stop="${rec.stop_id}">${rec.commune || ''}</span>
                        </div>
                        <button type="button" class="home-card-star-btn${isFav ? ' is-active' : ''}" onclick="toggleFavoritePreset('${safeId}', '${safeName}', '${safeLines}', event, '${safeRecQuai}')" title="${isFav ? 'Retirer des favoris' : 'Ajouter aux favoris'}" aria-label="Favori">
                            <svg viewBox="0 0 24 24" width="16" height="16" fill="${isFav ? 'currentColor' : 'none'}" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                                <polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"></polygon>
                            </svg>
                        </button>
                    </div>
                    <div class="home-card-badges-row">
                        ${renderHomeQuaiBadgeHtml('rec', idx, rec.quai, hasTwoQuais)}
                        ${renderPresetFilterPills(rec.stop_id, rec.lines)}
                    </div>
                    <div class="home-card-preview" id="${previewDomId}">Chargement des prochains passages…</div>
                </div>
            `;
        });

        html += `</div></div>`;
    }

    html += `
        <div class="home-actions-stack">${nearbyBtnHtml}
            <button type="button" class="btn-help-home" onclick="openHelpModal()">
                <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                    <circle cx="12" cy="12" r="10"></circle>
                    <path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"></path>
                    <line x1="12" y1="17" x2="12.01" y2="17"></line>
                </svg>
                <span>Comment ça marche ?</span>
            </button>
        </div>
    </div>`;

    container.innerHTML = html;
    refreshHomePreviews();
}

function setPreviewTextSmooth(el, htmlStr) {
    if (!el) return;
    if (el.innerHTML === htmlStr) return;
    if (prefersReducedMotion()) {
        el.innerHTML = htmlStr;
        return;
    }
    el.classList.add('is-updating');
    setTimeout(() => {
        if (!el.isConnected) return;
        el.innerHTML = htmlStr;
        el.classList.remove('is-updating');
    }, 110);
}

async function refreshHomePreviews() {
    if (currentFilteredStopId) return;
    const favorites = getFavoritesFromState();
    const recents = getRecentsFromState();
    const visibleRecents = recents.filter(r => r && r.stop_id && !isExactFavoriteConfig(r.stop_id, r.lines, r.quai));

    const uniqueStopIds = new Set();
    visibleRecents.forEach(r => {
        if (r && r.stop_id) uniqueStopIds.add(r.stop_id);
    });
    favorites.forEach(f => {
        if (f && f.stop_id) uniqueStopIds.add(f.stop_id);
    });

    if (uniqueStopIds.size === 0) return;

    const schedulesByStop = new Map();
    const communesByStop = new Map();
    const quaisByStop = new Map();
    await Promise.all(Array.from(uniqueStopIds).map(async (sid) => {
        try {
            const res = await fetch(`/api/stop_schedules/${encodeURIComponent(sid)}`);
            syncServerUpdatedAt(res);
            const rawComm = res.headers.get('X-Stop-Commune');
            if (rawComm) {
                communesByStop.set(sid, decodeURIComponent(rawComm));
            }
            const rawQuais = res.headers.get('X-Stop-Quais');
            if (rawQuais) {
                try {
                    const parsedQ = JSON.parse(decodeURIComponent(rawQuais));
                    if (Array.isArray(parsedQ) && parsedQ.length === 2) {
                        quaisByStop.set(sid, parsedQ);
                    }
                } catch (e) {}
            }
            if (res.ok) {
                const data = await res.json();
                schedulesByStop.set(sid, Array.isArray(data) ? data : []);
            }
        } catch (e) {
            schedulesByStop.set(sid, []);
        }
    }));

    if (communesByStop.size > 0) {
        const curSaved = getSavedState();
        const nextCache = Object.assign({}, curSaved.stop_commune_cache || {});
        let mutated = false;
        communesByStop.forEach((cVal, sid) => {
            if (cVal && nextCache[sid] !== cVal) {
                nextCache[sid] = cVal;
                mutated = true;
            }
            document.querySelectorAll(`.home-card-commune[data-commune-stop="${CSS.escape(sid)}"]`).forEach(el => {
                if (cVal && el.textContent !== cVal) el.textContent = cVal;
            });
        });
        const favsList = Array.isArray(curSaved.favorites) ? curSaved.favorites.map(f => {
            if (f && communesByStop.get(f.stop_id) && f.commune !== communesByStop.get(f.stop_id)) {
                mutated = true;
                return Object.assign({}, f, { commune: communesByStop.get(f.stop_id) });
            }
            return f;
        }) : curSaved.favorites;
        let lastObj = curSaved.last_stop;
        if (lastObj && communesByStop.get(lastObj.stop_id) && lastObj.commune !== communesByStop.get(lastObj.stop_id)) {
            mutated = true;
            lastObj = Object.assign({}, lastObj, { commune: communesByStop.get(lastObj.stop_id) });
        }
        if (mutated) {
            updateSavedState({ stop_commune_cache: nextCache, favorites: favsList, last_stop: lastObj });
        }
    }

    if (currentFilteredStopId) return;

    if (quaisByStop.size > 0) {
        const curSavedQ = getSavedState();
        const nextQCache = Object.assign({}, curSavedQ.stop_quais_cache || {});
        let qMutated = false;
        quaisByStop.forEach((qArr, sid) => {
            if (JSON.stringify(nextQCache[sid]) !== JSON.stringify(qArr)) {
                nextQCache[sid] = qArr;
                qMutated = true;
            }
        });
        if (qMutated) {
            updateSavedState({ stop_quais_cache: nextQCache });
            if (!document.querySelector('.home-stop-card[data-removing="1"], .home-section-block[data-removing="1"]')) {
                renderHomeScreen();
                return;
            }
        }
    }

    const formatPreviewHtml = (schedules, linesParam, quaiMode = null, stopIdForQuai = null) => {
        const filterMap = parseLinesToMap(linesParam);
        const qList = stopIdForQuai ? (quaisByStop.get(stopIdForQuai) || (getSavedState().stop_quais_cache && getSavedState().stop_quais_cache[stopIdForQuai]) || []) : [];
        let activeQId = null;
        if (qList.length === 2 && (quaiMode === 'q0' || quaiMode === 'q1')) {
            activeQId = quaiMode === 'q0' ? qList[0] : qList[1];
        }
        const nowSec = Date.now() / 1000;
        const upcoming = schedules
            .filter(s => {
                if (activeQId && (s.stop_id || '').trim() !== activeQId) return false;
                return scheduleMatchesFilterMap(s, filterMap);
            })
            .map(s => Math.max(0, Math.round((getRealArrivalTimestamp(s) - nowSec) / 60)))
            .slice(0, 2);

        if (upcoming.length === 0) {
            return 'Aucun passage prévu prochainement';
        }
        const parts = upcoming.map(m => m === 0 ? '<strong>imminent</strong>' : `<strong>${m} min</strong>`);
        return `Prochains passages : ${parts.join(' • ')}`;
    };

    visibleRecents.forEach((rec, idx) => {
        const el = document.getElementById(`preview-rec-${idx}`);
        if (el) {
            setPreviewTextSmooth(el, formatPreviewHtml(schedulesByStop.get(rec.stop_id) || [], rec.lines, rec.quai, rec.stop_id));
        }
    });

    favorites.forEach((fav, idx) => {
        const el = document.getElementById(`preview-fav-${idx}`);
        if (el) {
            setPreviewTextSmooth(el, formatPreviewHtml(schedulesByStop.get(fav.stop_id) || [], fav.lines, fav.quai, fav.stop_id));
        }
    });
}

// --- GÉOLOCALISATION 100 % LOCALE & MODALES ---

let stopsGeoCatalogCache = null;
const GEO_CACHE_NAME = 'tisseo-nano-geo-v29';
const NEARBY_RESULTS_LIMIT = 8;

function haversineKm(lat1, lon1, lat2, lon2) {
    const toRad = (deg) => (deg * Math.PI) / 180;
    const r = 6371.0;
    const dLat = toRad(lat2 - lat1);
    const dLon = toRad(lon2 - lon1);
    const a = Math.sin(dLat / 2) ** 2 +
              Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLon / 2) ** 2;
    return r * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
}

function decodeStopsGeoPayload(raw) {
    if (!raw || !Array.isArray(raw.r) || !Array.isArray(raw.s)) return [];
    const routes = raw.r.map(([route_short_name, route_color, route_text_color]) => ({
        route_short_name,
        route_color,
        route_text_color
    }));
    return raw.s.map(([stop_id, stop_name, lat, lon, rIdx]) => ({
        stop_id,
        stop_name,
        lat,
        lon,
        routes: Array.isArray(rIdx) ? rIdx.map(i => routes[i]).filter(Boolean) : []
    }));
}

async function getStopsGeoCatalog() {
    if (stopsGeoCatalogCache) return stopsGeoCatalogCache;

    if ('caches' in window) {
        try {
            const cache = await caches.open(GEO_CACHE_NAME);
            const cachedResp = await cache.match('/api/stops_geo');
            if (cachedResp) {
                const raw = await cachedResp.json();
                stopsGeoCatalogCache = decodeStopsGeoPayload(raw);
                // Rafraîchissement discret en arrière-plan
                fetch('/api/stops_geo').then(fresh => {
                    if (fresh.ok) cache.put('/api/stops_geo', fresh);
                }).catch(() => {});
                return stopsGeoCatalogCache;
            }
        } catch (e) {}
    }

    const res = await fetch('/api/stops_geo');
    syncServerUpdatedAt(res);
        if (!res.ok) throw new Error('Catalogue des arrêts indisponible');
    const resClone = res.clone();
    const raw = await res.json();
    stopsGeoCatalogCache = decodeStopsGeoPayload(raw);

    if ('caches' in window) {
        caches.open(GEO_CACHE_NAME)
            .then(cache => cache.put('/api/stops_geo', resClone))
            .catch(() => {});
    }
    return stopsGeoCatalogCache;
}

function formatNearbyDistance(distanceKm) {
    const val = parseFloat(distanceKm);
    if (Number.isNaN(val)) return `${distanceKm} km`;
    if (val < 1) {
        return `${Math.max(10, Math.round(val * 1000))} m`;
    }
    return `${val.toFixed(1)} km`;
}

window.openNearbyModal = function() {
    const modal = document.getElementById('nearby-modal');
    if (!modal) return;
    modal.classList.remove('is-closing');
    delete modal.dataset.closing;
    modal.style.display = 'block';
    const resultsDiv = document.getElementById('nearby-results');
    resultsDiv.innerHTML = `
        <div class="nearby-status">
            <p>Recherche de votre position…</p>
            <small>(Veuillez accepter la demande de géolocalisation)</small>
            <small class="nearby-privacy-note">Votre position reste 100 % sur votre appareil et n'est jamais envoyée au serveur.</small>
        </div>
        ${renderSkeleton(6)}
    `;

    if (!navigator.geolocation) {
        resultsDiv.innerHTML = '<div class="nearby-status is-error">La géolocalisation n\'est pas supportée par votre navigateur.</div>';
        return;
    }

    // Téléchargement du catalogue en parallèle de l'acquisition GPS
    const catalogPromise = getStopsGeoCatalog();

    navigator.geolocation.getCurrentPosition(async (position) => {
        const lat = position.coords.latitude;
        const lon = position.coords.longitude;

        try {
            const catalog = await catalogPromise;
            const nearest = catalog
                .map(s => ({
                    stop_id: s.stop_id,
                    stop_name: s.stop_name,
                    routes: s.routes,
                    distance: haversineKm(lat, lon, s.lat, s.lon)
                }))
                .sort((a, b) => a.distance - b.distance)
                .slice(0, NEARBY_RESULTS_LIMIT);

            if (nearest.length === 0) {
                resultsDiv.innerHTML = '<div class="nearby-status">Aucun arrêt trouvé à proximité.</div>';
                return;
            }

            let html = '';
            nearest.forEach((s, i) => {
                const safeName = s.stop_name.replace(/'/g, "\'");
                const badgesHtml = Array.isArray(s.routes) && s.routes.length > 0
                    ? `<div class="nearby-routes">${renderStopBadges(s.routes)}</div>`
                    : '';
                html += `
                    <div class="nearby-item" style="--stagger-idx:${i};" onclick="selectNearbyStop('${s.stop_id}', '${safeName}')">
                        <div class="nearby-item-main">
                            <span class="nearby-name">${s.stop_name}</span>
                            ${badgesHtml}
                        </div>
                        <div class="nearby-item-right">
                            <span class="nearby-distance">${formatNearbyDistance(s.distance)}</span>
                            <svg class="nearby-chevron" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                                <polyline points="9 18 15 12 9 6"></polyline>
                            </svg>
                        </div>
                    </div>
                `;
            });
            resultsDiv.innerHTML = html;

        } catch (e) {
            resultsDiv.innerHTML = '<div class="nearby-status is-error">Erreur lors de la recherche des arrêts.</div>';
        }
    }, (error) => {
        resultsDiv.innerHTML = `<div class="nearby-status is-error">Erreur de géolocalisation : ${error.message}</div>`;
    }, { enableHighAccuracy: true, timeout: 10000, maximumAge: 30000 });
};

window.closeNearbyModal = function() {
    const modal = document.getElementById('nearby-modal');
    animateCloseModal(modal, () => {
        const input = document.getElementById('stop-search-input');
        if (input && input.value.trim() === '' && currentFilteredStopId) {
            const searchBox = document.getElementById('stop-search-box');
            if (searchBox) searchBox.style.display = 'none';
        }
    });
};

window.selectNearbyStop = function(stopId, stopName) {
    window.closeNearbyModal();
    window.selectStop(stopId, stopName);
};

window.openHelpModal = function() {
    const modal = document.getElementById('help-modal');
    if (!modal) return;
    modal.classList.remove('is-closing');
    delete modal.dataset.closing;
    modal.style.display = 'block';
    const body = modal.querySelector('.fullscreen-modal-body');
    if (body) body.scrollTop = 0;
};

window.closeHelpModal = function() {
    const modal = document.getElementById('help-modal');
    animateCloseModal(modal);
};

window.onclick = function(event) {
    const nearbyModal = document.getElementById('nearby-modal');
    const helpModal = document.getElementById('help-modal');
    const tlModal = document.getElementById('timeline-modal');
    if (event.target === nearbyModal) window.closeNearbyModal();
    if (event.target === helpModal) window.closeHelpModal();
    if (event.target === tlModal) window.closeTimelineModal();
};

document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
        window.closeDisplayAlertsDrawer();
        const helpModal = document.getElementById('help-modal');
        if (helpModal && helpModal.style.display === 'block') window.closeHelpModal();
        const nearbyModal = document.getElementById('nearby-modal');
        if (nearbyModal && nearbyModal.style.display === 'block') window.closeNearbyModal();
        const tlModal = document.getElementById('timeline-modal');
        if (tlModal && tlModal.style.display === 'block') window.closeTimelineModal();
    }
});

window.openDisplayAlertsDrawer = function() {
    if (selectedAlertFilters.size > 0 && getFilteredAlertsList().length === 0) {
        selectedAlertFilters.clear();
        renderAlertFilterBadges();
        window.filterAlerts();
    }

    const drawer = document.getElementById('display-alerts-drawer');
    const backdrop = document.getElementById('display-alerts-backdrop');
    if (!drawer || !backdrop) return;
    drawer.classList.add('is-open');
    backdrop.classList.add('is-open');
    drawer.setAttribute('aria-hidden', 'false');
};

window.closeDisplayAlertsDrawer = function() {
    const drawer = document.getElementById('display-alerts-drawer');
    const backdrop = document.getElementById('display-alerts-backdrop');
    if (!drawer || !backdrop) return;
    drawer.classList.remove('is-open');
    backdrop.classList.remove('is-open');
    drawer.setAttribute('aria-hidden', 'true');
};

function updateSearchInputActions(hasText) {
    const clearBtn = document.getElementById('clear-stop-input');
    const nearbyBtn = document.getElementById('nearby-search-btn');
    if (clearBtn) clearBtn.style.display = hasText ? 'inline-flex' : 'none';
    if (nearbyBtn) nearbyBtn.style.display = hasText ? 'none' : 'inline-flex';
}

function showStopViewHeader(stopName, commune = '') {
    const searchBox = document.getElementById('stop-search-box');
    const topHeader = document.getElementById('stop-top-header');
    const titleEl = document.getElementById('selected-stop-title');
    const subtitleEl = document.getElementById('selected-stop-subtitle');
    const panelSearch = document.getElementById('panel-search');
    const brandWrap = document.getElementById('empty-state-brand');

    if (brandWrap) brandWrap.style.display = 'none';
    updateHomeUtilityBarVisibility();
    if (searchBox) {
        searchBox.style.display = 'none';
        searchBox.classList.remove('is-reopening');
    }
    if (titleEl) titleEl.textContent = stopName;
    if (subtitleEl) subtitleEl.textContent = commune || '';
    if (topHeader) {
        topHeader.style.display = 'flex';
        if (!prefersReducedMotion()) {
            topHeader.style.animation = 'none';
            void topHeader.offsetHeight;
            topHeader.style.animation = '';
        }
    }
    if (panelSearch) {
        panelSearch.classList.remove('is-empty');
        panelSearch.classList.add('has-selected-stop');
    }
    updateFavoriteHeaderButton();
}

window.reopenStopSearch = function() {
    const searchBox = document.getElementById('stop-search-box');
    const input = document.getElementById('stop-search-input');
    const list = document.getElementById('stop-results');

    if (list) list.style.display = 'none';
    if (searchBox) {
        searchBox.style.display = 'flex';
        searchBox.classList.remove('is-reopening');
        void searchBox.offsetWidth;
        searchBox.classList.add('is-reopening');
    }
    if (input) {
        input.value = '';
        updateSearchInputActions(false);
        input.focus();
    }
};

window.clearSearchInputText = function() {
    const input = document.getElementById('stop-search-input');
    const list = document.getElementById('stop-results');

    if (input) {
        input.value = '';
        input.focus();
    }
    updateSearchInputActions(false);
    if (list) list.style.display = 'none';
};

window.handleStopSearchKeydown = function(event) {
    if (event.key !== 'Escape') return;
    const input = document.getElementById('stop-search-input');
    if (input && input.value !== '') {
        window.clearSearchInputText();
    } else if (currentFilteredStopId) {
        const searchBox = document.getElementById('stop-search-box');
        if (searchBox) searchBox.style.display = 'none';
    }
};

document.addEventListener('click', (event) => {
    const searchBox = document.getElementById('stop-search-box');
    const headerSearchBtn = document.getElementById('btn-header-search');
    const nearbyModal = document.getElementById('nearby-modal');
    const helpModal = document.getElementById('help-modal');
    const input = document.getElementById('stop-search-input');
    const list = document.getElementById('stop-results');

    if (!searchBox || searchBox.style.display === 'none') return;
    if (searchBox.contains(event.target)) return;
    if (headerSearchBtn && headerSearchBtn.contains(event.target)) return;
    if (nearbyModal && nearbyModal.style.display === 'block') return;
    if (helpModal && helpModal.style.display === 'block') return;

    if (list) list.style.display = 'none';
    if (currentFilteredStopId) {
        if (input) input.value = '';
        updateSearchInputActions(false);
        searchBox.style.display = 'none';
    }
});

window.clearStopSelection = function() {
    const searchBox = document.getElementById('stop-search-box');
    const topHeader = document.getElementById('stop-top-header');
    const panelSearch = document.getElementById('panel-search');
    const brandWrap = document.getElementById('empty-state-brand');
    const input = document.getElementById('stop-search-input');
    const list = document.getElementById('stop-results');

    selectedRouteFilters.clear();
    routeDirectionsMap.clear();
    currentFilteredStopId = null;
    currentFilteredStopName = '';
    currentStopRouteNames.clear();

    if (topHeader) topHeader.style.display = 'none';
    if (panelSearch) {
        panelSearch.classList.remove('has-selected-stop');
        panelSearch.classList.add('is-empty');
    }
    if (brandWrap) {
        brandWrap.style.display = 'flex';
        updateHomeUtilityBarVisibility();
        if (!prefersReducedMotion()) {
            brandWrap.style.animation = 'none';
            void brandWrap.offsetHeight;
            brandWrap.style.animation = '';
        }
    }
    if (searchBox) searchBox.style.display = 'flex';
    if (input) input.value = '';
    updateSearchInputActions(false);
    if (list) list.style.display = 'none';

    selectedAlertFilters.clear();
    renderAlertFilterBadges();
    window.filterAlerts();

    updateURLParam('stop_id', null);
    updateURLParam('stop_name', null);
    updateURLParam('lines', null);

    renderHomeScreen();
};

window.searchStops = async function() {
    const query = document.getElementById('stop-search-input').value;
    const list = document.getElementById('stop-results');

    updateSearchInputActions(query.length > 0);

    if (!query || query.trim().length === 0) { list.style.display = 'none'; return; }

    try {
        const res = await fetch(`/api/search_stops?q=${encodeURIComponent(query)}`);
        syncServerUpdatedAt(res);
        const stops = await res.json();

        if (stops.length === 0) {
            list.style.display = 'none';
            return;
        }

        list.innerHTML = '';
        stops.forEach((s, i) => {
            const li = document.createElement('li');
            li.className = 'stop-result-item';
            li.style.setProperty('--stagger-idx', String(Math.min(i, 8)));
            const communeHtml = s.commune ? `<span class="stop-result-commune">${s.commune}</span>` : '';
            li.innerHTML = `
                <div class="stop-result-main">
                    <span class="stop-result-name">${s.stop_name}</span>
                    ${communeHtml}
                </div>
                ${renderStopBadges(s.routes)}
            `;
            li.onclick = () => window.selectStop(s.stop_id, s.stop_name, false, s.commune || '');
            list.appendChild(li);
        });
        list.style.display = 'block';
    } catch (e) { console.error(e); }
};

function renderIndexDepartureCards(schedules) {
    let html = `<div class="departures-cards-list">`;
    schedules.forEach((s, i) => {
        const delayHtml = renderDelayBadge(s.delay);
        const waitInfo = formatWaitSubtitle(s);
        const safeDest = s.last_stop_name.replace(/'/g, "\\'");
        const safeDir = (s.direction_id || '').replace(/"/g, '&quot;');
        const safeAttrDest = s.last_stop_name.replace(/"/g, '&quot;');

        const cardKey = `${s.trip_id || ''}|${s.route_name || ''}|${s.stop_id || ''}|${s.direction_id || ''}|${s.arrival_time || 0}`;
        const delayMinsAttr = Math.round((s.delay || 0) / 60) > 0 ? Math.round((s.delay || 0) / 60) : 0;
        html += `
            <div class="departure-card${waitInfo.imminent ? ' is-imminent' : ''}" data-card-key="${cardKey.replace(/"/g, '&quot;')}" data-prev-time="${s.arrival_time || 0}" data-prev-delay="${delayMinsAttr}" data-prev-imminent="${!!waitInfo.imminent}" style="--stagger-idx:${Math.min(i, 10)};" data-route="${s.route_name}" data-dir="${safeDir}" data-dest="${safeAttrDest}" data-stop-id="${(s.stop_id || '').replace(/"/g, '&quot;')}" onclick="openTimeline('${s.trip_id}', '${s.route_name}', '${s.route_color}', '${s.route_text_color}', '${safeDest}')" title="Suivre le véhicule">
                <span class="badge dep-card-badge${waitInfo.imminent ? ' badge-imminent' : ''}" style="background-color: #${s.route_color}; color: #${s.route_text_color};">${s.route_name}</span>
                <div class="dep-card-main">
                    <div class="dep-card-dest">${s.last_stop_name}</div>
                    <div class="dep-card-sub${waitInfo.imminent ? ' is-imminent' : ''}">${waitInfo.text}</div>
                </div>
                <div class="dep-card-right">
                    <span class="dep-card-time">${formatTime(s.arrival_time)}</span>
                    ${delayHtml}
                </div>
            </div>
        `;
    });
    html += `</div><div id="schedules-more-container"></div>`;
    return html;
}

function renderStopAlertPreviewCard() {
    const relevant = allAlerts.filter(a => currentStopRouteNames.has(a.route_name));
    if (relevant.length === 0) return '';
    const first = relevant[0];
    const extraCount = relevant.length > 1 ? ` (+${relevant.length - 1})` : '';
    return '';
}

window.selectStop = async function(stopId, stopName, preserveFilters = false, stopCommune = '') {
    const isNewStop = currentFilteredStopId !== stopId;
    if (!preserveFilters) {
        selectedRouteFilters.clear();
        selectedQuaiMode = 'all';
        updateURLParam('lines', null);
        updateURLParam('quai', null);
    } else if (isNewStop) {
        selectedRouteFilters.clear();
        updateURLParam('lines', null);
    }
    if (isNewStop) {
        routeDirectionsMap.clear();
    }
    currentFilteredStopId = stopId;
    currentFilteredStopName = stopName;
    visibleSchedulesLimit = INITIAL_SCHEDULES_LIMIT;

    document.getElementById('stop-results').style.display = 'none';
    document.getElementById('stop-search-input').value = '';
    updateSearchInputActions(false);

    showStopViewHeader(stopName, stopCommune);

    const initialLinesParam = serializeRouteFilters();
    updateURLParam('stop_id', stopId);
    updateURLParam('stop_name', stopName);
    updateSavedState({
        last_stop: {
            stop_id: stopId,
            stop_name: stopName,
            lines: initialLinesParam || null,
            updated_at: Date.now()
        }
    });

    const container = document.getElementById('stop-schedule-container');
    container.innerHTML = renderSkeleton(4);

    try {
        const [res, stopRoutes] = await Promise.all([
            fetch(`/api/stop_schedules/${stopId}`),
            fetchStopRoutes(stopId)
        ]);
        syncStopQuaisFromHeader(res);
        const rawCommune = res.headers.get('X-Stop-Commune');
        if (rawCommune) {
            const subtitleEl = document.getElementById('selected-stop-subtitle');
            if (subtitleEl) subtitleEl.textContent = decodeURIComponent(rawCommune);
        }
        const schedules = sortSchedulesByRealArrival(await res.json());
        syncRouteDirections(stopRoutes, schedules);

        currentStopRouteNames = new Set(
            stopRoutes
                .map(r => r.route_short_name)
                .filter(name => name && name !== 'Global')
        );
        if (isNewStop) {
            selectedAlertFilters = new Set(currentStopRouteNames);
            renderAlertFilterBadges();
            window.filterAlerts();
        }

        const displayHref = initialLinesParam
            ? `/display/${stopId}?lines=${encodeURIComponent(initialLinesParam)}`
            : `/display/${stopId}`;

        const stopHeaderHtml = `
            <div class="selected-stop-bar">
                ${renderQuaiCycleButtonHtml()}
                <div class="selected-stop-routes">
                    ${renderStopBadges(stopRoutes, true)}
                </div>
                <a href="${displayHref}" class="btn-display-icon" title="Mode Panneau pour ${stopName}" aria-label="Mode Panneau">
                    <svg class="tisseo-board-svg" viewBox="0 0 32 24" width="32" height="24" aria-hidden="true">
                        <rect x="1.5" y="1.5" width="29" height="21" fill="#f7c815" stroke="#1b264f" stroke-width="1.3"></rect>
                        <line x1="3.8" y1="6.8" x2="14.2" y2="6.8" stroke="#1b264f" stroke-width="1.75" stroke-linecap="square"></line>
                        <path d="M23.0 1.5 A4.2 4.2 0 1 0 30.2 6.8" fill="none" stroke="#1b264f" stroke-width="1.0" stroke-linecap="square"></path>
                        <text x="26.4" y="5.5" transform="translate(26.4, 5.5) scale(0.85, 1.25) translate(-26.4, -5.5)" text-anchor="middle" font-size="2.7" font-weight="800" font-family="system-ui, -apple-system, sans-serif" fill="#1b264f">BUS</text>
                        <rect x="3.2" y="11.6" width="25.6" height="7.8" fill="#14131c"></rect>
                        <g opacity="0.62">
                            <line x1="5.2" y1="13.6" x2="7.4" y2="13.6" stroke="#d97706" stroke-width="1.5" stroke-linecap="square"></line>
                            <line x1="9.2" y1="13.6" x2="19.2" y2="13.6" stroke="#eab308" stroke-width="1.5" stroke-linecap="square"></line>
                            <line x1="23.8" y1="13.6" x2="26.8" y2="13.6" stroke="#d97706" stroke-width="1.5" stroke-linecap="square"></line>
                            <line x1="5.2" y1="15.6" x2="7.4" y2="15.6" stroke="#d97706" stroke-width="1.5" stroke-linecap="square"></line>
                            <line x1="9.2" y1="15.6" x2="17.6" y2="15.6" stroke="#eab308" stroke-width="1.5" stroke-linecap="square"></line>
                            <line x1="24.4" y1="15.6" x2="26.8" y2="15.6" stroke="#d97706" stroke-width="1.5" stroke-linecap="square"></line>
                            <line x1="5.2" y1="17.6" x2="7.4" y2="17.6" stroke="#d97706" stroke-width="1.5" stroke-linecap="square"></line>
                            <line x1="9.2" y1="17.6" x2="16.2" y2="17.6" stroke="#eab308" stroke-width="1.5" stroke-linecap="square"></line>
                            <line x1="23.2" y1="17.6" x2="26.8" y2="17.6" stroke="#d97706" stroke-width="1.5" stroke-linecap="square"></line>
                        </g>
                        
                    </svg>
                </a>
            </div>
        `;

        const footerHtml = `<div class="stop-panel-footer">${formatServerUpdatedLabel()}</div>`;

        if (schedules.length === 0) {
            container.innerHTML = `
                ${stopHeaderHtml}
                <p style="color: var(--text-muted); text-align: center; padding: 24px 0;">Aucun bus prévu à cet arrêt dans les prochaines heures.</p>
                ${footerHtml}
            `;
            applyRouteFilter();
            return;
        }

        container.innerHTML = stopHeaderHtml + renderIndexDepartureCards(schedules) + footerHtml;
        updateQuaiButtonsUI();
        applyRouteFilter();
        recordRecentStopConfig(stopId, stopName, serializeRouteFilters() || null, getCurrentActiveQuaiParam());
    } catch (e) {
        container.innerHTML = '<p style="color: #ff8fa3; text-align: center;">Erreur de chargement des horaires.</p>';
    }
};

async function refreshActiveIndexSchedules() {
    if (!currentFilteredStopId) {
        refreshHomePreviews();
        return;
    }
    try {
        const res = await fetch(`/api/stop_schedules/${currentFilteredStopId}`);
        syncServerUpdatedAt(res);
        syncStopQuaisFromHeader(res);
        const schedules = sortSchedulesByRealArrival(await res.json());
        syncRouteDirections(null, schedules);

        const listEl = document.querySelector('#stop-schedule-container .departures-cards-list');
        if (!listEl || schedules.length === 0) return;

        const sig = `${currentFilteredStopId}::${computeSchedulesListSignature(schedules)}`;
        if (lastRenderedHashes.indexSchedules === sig) {
            updateAllServerFooters();
            return;
        }

        const handled = smartSyncDepartureCards(listEl, schedules, false);
        if (!handled) {
            const wrapper = document.createElement('div');
            wrapper.innerHTML = renderIndexDepartureCards(schedules);
            const newList = wrapper.querySelector('.departures-cards-list');
            if (newList) {
                listEl.replaceWith(newList);
                applyRouteFilter();
            }
        }
        lastRenderedHashes.indexSchedules = sig;
        updateAllServerFooters();
    } catch (e) {
        // Silencieux en arrière-plan
    }
}

async function initDashboard() {
    syncEmptySavedStopsLayout();
    setTimeout(syncEmptySavedStopsLayout, 150);
    const params = new URLSearchParams(window.location.search);
    const stopParam = params.get('stop_id');
    const stopNameParam = params.get('stop_name');
    const linesParam = params.get('lines');
    const quaiParam = params.get('quai');
    if (quaiParam === 'q0' || quaiParam === 'q1' || quaiParam === 'all') {
        selectedQuaiMode = quaiParam;
    } else {
        const savedLast = getLastStopFromState();
        if (savedLast && savedLast.stop_id === stopParam && (savedLast.quai === 'q0' || savedLast.quai === 'q1')) {
            selectedQuaiMode = savedLast.quai;
        } else {
            selectedQuaiMode = 'all';
        }
    }

    try {
        const alertsRes = await fetch('/api/alerts');
        allAlerts = await alertsRes.json();
        allAlerts.forEach((a, idx) => { a._idx = idx; });
        renderAlertFilterBadges();
        window.filterAlerts();
    } catch (e) {
        const alertsDiv = document.getElementById('alerts-container');
        if (alertsDiv) alertsDiv.innerHTML = "Erreur de chargement des alertes.";
    }

    if (stopParam) {
        parseRouteFiltersParam(linesParam || '');
        window.selectStop(stopParam, stopNameParam || `Arrêt ${stopParam}`, true);
    } else if (!currentFilteredStopId) {
        renderHomeScreen();
        updateHomeUtilityBarVisibility();
    }
}


// ==========================================
// --- PARTAGE NATIF & GOTIFY (ACCUEIL UNIQUEMENT) ---
// ==========================================

function isGotifyConfigured() {
    if (!document.body || !document.body.dataset) return false;
    return document.body.dataset.gotifyEnabled === '1';
}

function updateHomeUtilityBarVisibility() {
    const bar = document.getElementById('home-top-utility-bar');
    if (!bar) return;
    const isHome = !currentFilteredStopId && document.body.dataset.page === 'index';
    bar.style.display = isHome ? 'flex' : 'none';

    const gotifyBtn = document.getElementById('btn-home-gotify');
    if (gotifyBtn) {
        gotifyBtn.style.display = (isHome && isGotifyConfigured()) ? 'inline-flex' : 'none';
    }
}

window.shareAppNative = async function() {
    const shareData = {
        title: 'Tisséo Nano — Horaires en Temps Réel',
        text: 'Consulte les horaires et l’info-trafic Tisséo en temps réel.',
        url: window.location.origin + '/'
    };
    if (navigator.share) {
        try {
            await navigator.share(shareData);
            return;
        } catch (err) {
            if (err && err.name === 'AbortError') return;
        }
    }
    try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(shareData.url);
        }
    } catch (e) {}
};

window.openGotifyModal = function() {
    if (!isGotifyConfigured()) return;
    const modal = document.getElementById('gotify-modal');
    if (!modal) return;
    modal.classList.remove('is-closing');
    delete modal.dataset.closing;
    modal.style.display = 'block';
    const statusEl = document.getElementById('gotify-status-msg');
    if (statusEl) {
        statusEl.textContent = '';
        statusEl.className = 'gotify-status-msg';
    }
    const msgEl = document.getElementById('gotify-message-input');
    if (msgEl) msgEl.focus();
};

window.closeGotifyModal = function() {
    const modal = document.getElementById('gotify-modal');
    animateCloseModal(modal);
};

window.submitGotifyFeedback = async function(event) {
    if (event) event.preventDefault();
    if (!isGotifyConfigured()) return;

    const msgEl = document.getElementById('gotify-message-input');
    const contactEl = document.getElementById('gotify-contact-input');
    const statusEl = document.getElementById('gotify-status-msg');
    const submitBtn = document.getElementById('gotify-submit-btn');

    const message = (msgEl ? msgEl.value : '').trim();
    const contact = (contactEl ? contactEl.value : '').trim();
    if (!message) return;

    if (submitBtn) submitBtn.disabled = true;
    if (statusEl) {
        statusEl.textContent = 'Envoi en cours…';
        statusEl.className = 'gotify-status-msg';
    }

    try {
        const res = await fetch('/api/feedback', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ message, contact })
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.ok) {
            if (msgEl) msgEl.value = '';
            if (contactEl) contactEl.value = '';
            if (statusEl) {
                statusEl.textContent = 'Message envoyé (aucune info perso enregistrée).';
                statusEl.className = 'gotify-status-msg is-ok';
            }
            setTimeout(() => { window.closeGotifyModal(); }, 950);
        } else {
            if (statusEl) {
                statusEl.textContent = data.error || "Impossible d'envoyer le message.";
                statusEl.className = 'gotify-status-msg is-error';
            }
        }
    } catch (e) {
        if (statusEl) {
            statusEl.textContent = "Erreur réseau lors de l'envoi.";
            statusEl.className = 'gotify-status-msg is-error';
        }
    } finally {
        if (submitBtn) submitBtn.disabled = false;
    }
};



function initIndex() {
    initDashboard();
    setInterval(refreshActiveIndexSchedules, 30000);
    setInterval(initDashboard, 600000);
}


// ==========================================
// --- LOGIQUE SPECIFIQUE : DISPLAY ---
// ==========================================

function updateClock() {
    const now = new Date();
    const clockEl = document.getElementById('live-clock');
    if (clockEl) {
        clockEl.textContent = now.toLocaleTimeString('fr-FR');
    }
}

async function fetchSchedulesDisplay() {
    const stopId = document.body.dataset.stopId;
    if (!stopId) return;

    try {
        const res = await fetch(`/api/stop_schedules/${stopId}`);
        syncServerUpdatedAt(res);
        syncStopQuaisFromHeader(res);
        const schedules = sortSchedulesByRealArrival(await res.json());
        syncRouteDirections(null, schedules);
        updateAllServerFooters();
        const container = document.getElementById('schedules-body');
        if (!container) return;

        if (schedules.length === 0) {
            container.innerHTML = '<div style="text-align: center; color: var(--text-muted); padding: 50px 20px; background: rgba(255,255,255,0.04); border-radius: 16px;">Aucun passage prévu pour le moment.</div>';
            return;
        }

        const headerRight = document.querySelector('.display-header-right');
        if (headerRight && !headerRight.querySelector('.btn-quai-cycle')) {
            headerRight.insertAdjacentHTML('afterbegin', renderQuaiCycleButtonHtml());
        }
        updateQuaiButtonsUI();

        const activeQuaiId = getActiveQuaiStopId();
        const visibleSchedules = activeQuaiId
            ? schedules.filter(s => (s.stop_id || '').trim() === activeQuaiId)
            : schedules;

        const dispSig = `${stopId}::${activeQuaiId || 'all'}::${computeSchedulesListSignature(visibleSchedules)}`;
        if (lastRenderedHashes.displaySchedules === dispSig && container.querySelector('.board-card')) {
            applyRouteFilter();
        } else if (container.querySelector('.board-card') && smartSyncDepartureCards(container, visibleSchedules, true)) {
            lastRenderedHashes.displaySchedules = dispSig;
            applyRouteFilter();
        } else {
            container.innerHTML = '';
            visibleSchedules.forEach((s, i) => {
                const delayHtml = renderDelayBadge(s.delay);
                const waitInfo = formatWaitSubtitle(s);
                const safeDest = s.last_stop_name.replace(/'/g, "\\'");
                const safeDir = (s.direction_id || '').replace(/"/g, '&quot;');
                const safeAttrDest = s.last_stop_name.replace(/"/g, '&quot;');
                const statusHtml = delayHtml || `<span class="status-ontime-pill">À l'heure</span>`;
                const cardKey = `${s.trip_id || ''}|${s.route_name || ''}|${s.stop_id || ''}|${s.direction_id || ''}|${s.arrival_time || 0}`;
                const delayMinsAttr = Math.round((s.delay || 0) / 60) > 0 ? Math.round((s.delay || 0) / 60) : 0;

                container.innerHTML += `
                    <div class="board-card" data-card-key="${cardKey.replace(/"/g, '&quot;')}" data-prev-time="${s.arrival_time || 0}" data-prev-delay="${delayMinsAttr}" data-prev-imminent="${!!waitInfo.imminent}" style="--stagger-idx:${Math.min(i, 12)};" data-route="${s.route_name}" data-dir="${safeDir}" data-dest="${safeAttrDest}" data-stop-id="${(s.stop_id || '').replace(/"/g, '&quot;')}" onclick="openTimeline('${s.trip_id}', '${s.route_name}', '${s.route_color}', '${s.route_text_color}', '${safeDest}')" title="Suivre le véhicule">
                        <div class="board-card-left">
                            <span class="badge board-card-badge${waitInfo.imminent ? ' badge-imminent' : ''}" style="background-color: #${s.route_color}; color: #${s.route_text_color};">${s.route_name}</span>
                            <div class="board-card-info">
                                <div class="board-card-dest">${s.last_stop_name}</div>
                                <div class="board-card-sub${waitInfo.imminent ? ' is-imminent' : ''}">${waitInfo.text}</div>
                            </div>
                        </div>
                        <div class="board-card-right">
                            <span class="board-card-time">${formatTime(s.arrival_time)}</span>
                            <div class="board-status-slot">${statusHtml}</div>
                        </div>
                    </div>
                `;
            });
            lastRenderedHashes.displaySchedules = dispSig;
            applyRouteFilter();
        }
    } catch (e) { console.error("Erreur de rafraîchissement panneau", e); }
}

let displayAlertsInitialized = false;

async function fetchDisplayAlerts() {
    try {
        const res = await fetch('/api/alerts');
        syncServerUpdatedAt(res);
        allAlerts = await res.json();
        allAlerts.forEach((a, idx) => { a._idx = idx; });
        if (!displayAlertsInitialized && currentStopRouteNames.size > 0) {
            selectedAlertFilters = new Set(currentStopRouteNames);
            displayAlertsInitialized = true;
        }
        renderAlertFilterBadges();
        window.filterAlerts();
    } catch (e) {
        const alertsDiv = document.getElementById('alerts-container');
        if (alertsDiv) alertsDiv.innerHTML = "Erreur de chargement des alertes.";
    }
}

async function loadDisplayStopBadges() {
    const stopId = document.body.dataset.stopId;
    const container = document.getElementById('display-stop-badges');
    if (!stopId || !container) return;
    const routes = await fetchStopRoutes(stopId);
    syncRouteDirections(routes);
    container.innerHTML = renderStopBadges(routes, true);
    applyRouteFilter();

    currentStopRouteNames = new Set(
        routes
            .map(r => r.route_short_name)
            .filter(name => name && name !== 'Global')
    );
    if (!displayAlertsInitialized) {
        selectedAlertFilters = new Set(currentStopRouteNames);
        if (allAlerts.length > 0) {
            displayAlertsInitialized = true;
        }
        renderAlertFilterBadges();
        window.filterAlerts();
    }
}

function initDisplay() {
    const params = new URLSearchParams(window.location.search);
    const stopId = document.body.dataset.stopId;
    let linesParam = params.get('lines');

    if (!linesParam && stopId) {
        const saved = getSavedState();
        const displayLines = saved.display_lines || {};
        if (displayLines[stopId]) {
            linesParam = displayLines[stopId];
        } else {
            const lastStop = getLastStopFromState();
            if (lastStop && lastStop.stop_id === stopId && lastStop.lines) {
                linesParam = lastStop.lines;
            }
        }
    }

    const quaiParam = params.get('quai');
    if (quaiParam === 'q0' || quaiParam === 'q1' || quaiParam === 'all') {
        selectedQuaiMode = quaiParam;
    } else {
        const savedLast = getLastStopFromState();
        if (savedLast && savedLast.stop_id === stopId && (savedLast.quai === 'q0' || savedLast.quai === 'q1')) {
            selectedQuaiMode = savedLast.quai;
        } else {
            selectedQuaiMode = 'all';
        }
    }
    parseRouteFiltersParam(linesParam);

    setInterval(updateClock, 1000);
    updateClock();

    loadDisplayStopBadges();
    fetchSchedulesDisplay();
    fetchDisplayAlerts();
    setInterval(fetchSchedulesDisplay, 30000);
    setInterval(fetchDisplayAlerts, 600000);
}

// ==========================================
// --- TIMELINE ---
// ==========================================
let timelineInterval = null;
let timelineSyncInterval = null;
let currentTripId = null;
let busIsCentered = true;

// --- ICONE SVG DU BUS HEULIEZ GX 317 GNV TISSÉO (VUE DE DESSUS, ORIENTÉ VERS LE BAS) ---
const BUS_SVG_TOPDOWN = `
<svg viewBox="0 0 56 136" width="100%" height="100%" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
    <defs>
        <filter id="tisseo-bus-shadow" x="-30%" y="-15%" width="160%" height="135%">
            <feDropShadow dx="0" dy="4" stdDeviation="3.2" flood-color="#09071a" flood-opacity="0.65"/>
        </filter>
        <linearGradient id="tisseo-roof-grad" x1="0%" y1="0%" x2="100%" y2="0%">
            <stop offset="0%" stop-color="#dcdbe6"/>
            <stop offset="14%" stop-color="#ffffff"/>
            <stop offset="86%" stop-color="#ffffff"/>
            <stop offset="100%" stop-color="#d5d4e0"/>
        </linearGradient>
        <linearGradient id="tisseo-gnv-grad" x1="0%" y1="0%" x2="100%" y2="0%">
            <stop offset="0%" stop-color="#e3e2ec"/>
            <stop offset="25%" stop-color="#ffffff"/>
            <stop offset="75%" stop-color="#ffffff"/>
            <stop offset="100%" stop-color="#d4d3df"/>
        </linearGradient>
        <linearGradient id="tisseo-windshield-grad" x1="0%" y1="0%" x2="100%" y2="100%">
            <stop offset="0%" stop-color="#353b4a"/>
            <stop offset="45%" stop-color="#191d26"/>
            <stop offset="100%" stop-color="#0f1218"/>
        </linearGradient>
    </defs>

    <g filter="url(#tisseo-bus-shadow)">
        <path d="M 6 112 L 1.5 114.5 L 1.5 118.5 L 6 117 Z" fill="#1c202b" stroke="#474d5e" stroke-width="0.5"/>
        <path d="M 50 112 L 54.5 114.5 L 54.5 118.5 L 50 117 Z" fill="#1c202b" stroke="#474d5e" stroke-width="0.5"/>
        <rect x="5" y="3" width="46" height="128" rx="6.5" fill="#1b3275"/>
        <rect x="6.5" y="4.5" width="43" height="124" rx="5.5" fill="url(#tisseo-roof-grad)"/>

        <path d="M 6.5,24 C 9.5,32 9,44 6.5,52 L 6.5,64 C 10,54 10,38 6.5,24 Z" fill="#f1b412"/>
        <path d="M 49.5,26 C 46.5,34 47,46 49.5,54 L 49.5,66 C 46,56 46,40 49.5,26 Z" fill="#f1b412"/>
        <path d="M 6.5,72 C 9.5,80 9,92 6.5,100 L 6.5,107 C 9.5,98 9.5,84 6.5,72 Z" fill="#f1b412"/>
        <path d="M 49.5,74 C 46.5,82 47,94 49.5,102 L 49.5,109 C 46.5,100 46.5,86 49.5,74 Z" fill="#f1b412"/>
        <line x1="7.5" y1="18" x2="7.5" y2="108" stroke="#1b3275" stroke-width="0.7" opacity="0.75"/>
        <line x1="48.5" y1="18" x2="48.5" y2="108" stroke="#1b3275" stroke-width="0.7" opacity="0.75"/>

        <rect x="11" y="7" width="34" height="12" rx="2" fill="#e5e4ee" stroke="#c8c7d4" stroke-width="0.6"/>
        <rect x="14" y="9.5" width="12" height="7" rx="1" fill="#c7c6d4"/>
        <rect x="30" y="9.5" width="12" height="7" rx="1" fill="#c7c6d4"/>
        <line x1="15" y1="11.2" x2="25" y2="11.2" stroke="#5c6070" stroke-width="0.7"/>
        <line x1="15" y1="13" x2="25" y2="13" stroke="#5c6070" stroke-width="0.7"/>
        <line x1="15" y1="14.8" x2="25" y2="14.8" stroke="#5c6070" stroke-width="0.7"/>
        <line x1="31" y1="11.2" x2="41" y2="11.2" stroke="#5c6070" stroke-width="0.7"/>
        <line x1="31" y1="13" x2="41" y2="13" stroke="#5c6070" stroke-width="0.7"/>
        <line x1="31" y1="14.8" x2="41" y2="14.8" stroke="#5c6070" stroke-width="0.7"/>

        <rect x="20" y="22" width="16" height="10" rx="2" fill="#d5d4e0" stroke="#b5b4c2" stroke-width="0.6"/>
        <rect x="22" y="24" width="12" height="6" rx="1.2" fill="#3a3f4d"/>

        <rect x="11" y="36" width="34" height="51" rx="4" fill="url(#tisseo-gnv-grad)" stroke="#c7c6d4" stroke-width="0.8"/>
        <line x1="28" y1="37" x2="28" y2="86" stroke="#d5d4e0" stroke-width="0.8"/>
        <rect x="13" y="39" width="2.4" height="45" rx="1" fill="#1b3275"/>
        <rect x="40.6" y="39" width="2.4" height="45" rx="1" fill="#1b3275"/>
        <rect x="16.2" y="42" width="1.2" height="39" fill="#f1b412"/>
        <rect x="38.6" y="42" width="1.2" height="39" fill="#f1b412"/>
        <text x="19.5" y="46" font-family="sans-serif" font-size="2.3" font-weight="bold" fill="#1b3275" transform="rotate(90 19.5 46)">Ce bus roule au gaz naturel</text>
        <text x="36.5" y="77" font-family="sans-serif" font-size="2.3" font-weight="bold" fill="#1b3275" transform="rotate(-90 36.5 77)">Ce bus roule au gaz naturel</text>

        <rect x="20" y="91" width="16" height="10" rx="2" fill="#d5d4e0" stroke="#b5b4c2" stroke-width="0.6"/>
        <rect x="22" y="93" width="12" height="6" rx="1.2" fill="#3a3f4d"/>

        <path d="M 8 106 Q 28 108.5 48 106 L 49 114 Q 28 116.5 7 114 Z" fill="#ffffff" stroke="#d0cfdc" stroke-width="0.7"/>
        <path d="M 11 108.5 Q 28 110.5 45 108.5" stroke="#1b3275" stroke-width="0.9" fill="none"/>

        <path d="M 7.5 114 Q 28 116.5 48.5 114 L 46.5 124.5 Q 28 126.5 9.5 124.5 Z" fill="url(#tisseo-windshield-grad)"/>
        <path d="M 12 116 L 23 116.8 L 19 123.5 L 10.5 123 Z" fill="#ffffff" opacity="0.12"/>
        <line x1="16" y1="124" x2="26" y2="122" stroke="#111" stroke-width="0.9" stroke-linecap="round"/>
        <line x1="40" y1="124" x2="30" y2="122" stroke="#111" stroke-width="0.9" stroke-linecap="round"/>

        <path d="M 8 124.5 Q 28 126.8 48 124.5 L 47 130.5 Q 28 132.5 9 130.5 Z" fill="#1b3275"/>
        <rect x="10.5" y="128.2" width="4.5" height="1.6" rx="0.6" fill="#fff7d6"/>
        <rect x="41" y="128.2" width="4.5" height="1.6" rx="0.6" fill="#fff7d6"/>
        <rect x="23" y="128.5" width="10" height="1.5" rx="0.5" fill="#ffffff" opacity="0.85"/>
    </g>
</svg>
`;

function injectTimelineModal() {
    if (document.getElementById('timeline-modal')) return;
    const div = document.createElement('div');
    div.innerHTML = `
        <div id="timeline-modal" class="modal" role="dialog" aria-modal="true" aria-labelledby="timeline-title">
            <div class="modal-content fullscreen-modal-content timeline-modal-shell">
                <div class="fullscreen-modal-header">
                    <div id="timeline-line-badge-wrap" class="timeline-header-badge"></div>
                    <div class="timeline-header-info">
                        <h3 id="timeline-title">Ligne</h3>
                        <div id="timeline-subtitle" class="timeline-subtitle">Suivi temps réel</div>
                    </div>
                    <button type="button" class="fullscreen-modal-close" onclick="closeTimelineModal()" aria-label="Fermer">
                        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                            <line x1="18" y1="6" x2="6" y2="18"></line>
                            <line x1="6" y1="6" x2="18" y2="18"></line>
                        </svg>
                    </button>
                </div>

                <div id="timeline-scroll-area" class="fullscreen-modal-body timeline-scroll-body">
                    <div id="timeline-container" class="timeline-stage">
                        <div id="timeline-content" class="timeline-stops-col"></div>
                        <div id="timeline-road" class="timeline-road-lane" aria-hidden="true">
                            <div class="road-chevrons road-chevrons-top" style="display: none;">
                                <span></span><span></span>
                            </div>
                            <div id="timeline-bus" style="display: none;">
                                <div class="bus-halo"></div>
                                ${BUS_SVG_TOPDOWN}
                            </div>
                            <div class="road-chevrons road-chevrons-bottom" style="display: none;">
                                <span></span><span></span>
                            </div>
                        </div>
                    </div>
                </div>

                <button type="button" id="btn-recenter" onclick="centerBus()" title="Recentrer sur le bus" aria-label="Recentrer sur le bus">
                    <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                        <circle cx="12" cy="12" r="8"></circle>
                        <line x1="12" y1="2" x2="12" y2="5"></line>
                        <line x1="12" y1="19" x2="12" y2="22"></line>
                        <line x1="2" y1="12" x2="5" y2="12"></line>
                        <line x1="19" y1="12" x2="22" y2="12"></line>
                        <circle cx="12" cy="12" r="2.5" fill="currentColor" stroke="none"></circle>
                    </svg>
                    <span>Recentrer sur le bus</span>
                </button>

                <div id="timeline-footer" class="timeline-modal-footer">
                    ${formatServerUpdatedLabel()}
                </div>
            </div>
        </div>
    `;
    document.body.appendChild(div.firstElementChild);
}

window.openTimeline = async function(tripId, route, color, text, dest) {
    currentTripId = tripId;
    const modal = document.getElementById('timeline-modal');
    if (modal) {
        modal.classList.remove('is-closing');
        delete modal.dataset.closing;
        modal.style.display = 'block';
    }

    const badgeWrap = document.getElementById('timeline-line-badge-wrap');
    if (badgeWrap) {
        badgeWrap.innerHTML = `<span class="badge timeline-route-badge" style="background-color: #${color}; color: #${text};">${route}</span>`;
    }
    const linePrefix = /^ligne\b/i.test(route) ? route : `Ligne ${route}`;
    document.getElementById('timeline-title').textContent = `${linePrefix} — ${dest}`;
    const subEl = document.getElementById('timeline-subtitle');
    if (subEl) subEl.textContent = 'Localisation du véhicule en cours…';

    document.getElementById('timeline-content').innerHTML = '<p class="timeline-loading">Localisation du bus…</p>';
    document.getElementById('timeline-bus').style.display = 'none';
    document.querySelectorAll('#timeline-road .road-chevrons').forEach(el => { el.style.display = 'none'; });

    await renderTimelineData();

    clearInterval(timelineInterval);
    clearInterval(timelineSyncInterval);
    timelineInterval = setInterval(updateBusPosition, 1000);
    timelineSyncInterval = setInterval(renderTimelineData, 30000);

    busIsCentered = true;
    document.getElementById('btn-recenter').style.display = 'none';

    const scrollArea = document.getElementById('timeline-scroll-area');
    scrollArea.style.scrollBehavior = 'auto';
    scrollArea.onscroll = () => {
        if (busIsCentered) {
            busIsCentered = false;
            document.getElementById('btn-recenter').style.display = 'inline-flex';
        }
    };
};

window.closeTimelineModal = function() {
    const modal = document.getElementById('timeline-modal');
    clearInterval(timelineInterval);
    clearInterval(timelineSyncInterval);
    currentTripId = null;
    animateCloseModal(modal);
};

function renderTimelineDelayPill(delaySeconds) {
    const mins = Math.round((delaySeconds || 0) / 60);
    if (mins <= 0) return '';
    let level = 'tl-delay-low';
    if (mins >= 6) level = 'tl-delay-high';
    else if (mins >= 3) level = 'tl-delay-medium';
    return `<span class="tl-delay-pill ${level}">+${mins} min</span>`;
}

async function renderTimelineData() {
    if (!currentTripId) return;
    try {
        const res = await fetch(`/api/trip/${currentTripId}`);
        syncServerUpdatedAt(res);
        const stops = await res.json();
        if (stops.length === 0) return;

        const container = document.getElementById('timeline-content');
        const scrollArea = document.getElementById('timeline-scroll-area');

        let anchorIndex = -1;
        let anchorOffset = 0;
        if (container.children.length > 0 && document.querySelectorAll('.tl-stop').length === stops.length) {
            const scrollTop = scrollArea.scrollTop;
            let minDist = Infinity;
            Array.from(document.querySelectorAll('.tl-stop')).forEach((el, idx) => {
                const dist = Math.abs(el.offsetTop - scrollTop);
                if (dist < minDist) {
                    minDist = dist;
                    anchorIndex = idx;
                    anchorOffset = el.offsetTop - scrollTop;
                }
            });
        }

        const isRebuild = document.querySelectorAll('.tl-stop').length !== stops.length;
        if (isRebuild) {
            let html = '';
            for (let i = 0; i < stops.length; i++) {
                const s = stops[i];
                const realTime = s.arrival_time + (s.delay || 0);
                const isLast = i === stops.length - 1;
                html += `
                    <div class="tl-stop${isLast ? ' is-terminus' : ''}" style="--stagger-idx:${Math.min(i, 12)};" id="tl-stop-${i}" data-time="${realTime}" data-raw-time="${s.arrival_time}" data-delay="${s.delay || 0}">
                        <div class="tl-info">
                            <div class="tl-name">${s.stop_name}</div>
                            <div class="tl-time" id="tl-time-${i}"></div>
                            ${isLast ? '<div class="tl-terminus-tag">Terminus</div>' : ''}
                        </div>
                        <div class="tl-track-col">
                            <div class="tl-dot"></div>
                            <span class="tl-check" aria-hidden="true">✓</span>
                        </div>
                    </div>
                `;
                if (i < stops.length - 1) {
                    html += `
                        <div class="tl-segment" id="tl-seg-${i}">
                            <div class="tl-seg-left"><span class="tl-duration" id="tl-dur-${i}"></span></div>
                            <div class="tl-track-col"><div class="tl-line"></div></div>
                        </div>
                    `;
                }
            }
            container.innerHTML = html;
        } else {
            stops.forEach((s, i) => {
                const realTime = s.arrival_time + (s.delay || 0);
                const stopEl = document.getElementById(`tl-stop-${i}`);
                stopEl.dataset.time = realTime;
                stopEl.dataset.rawTime = s.arrival_time;
                stopEl.dataset.delay = s.delay || 0;
            });
        }

        const now = Date.now() / 1000;
        let nextStopIdx = -1;

        for (let i = 0; i < stops.length; i++) {
            const stopEl = document.getElementById(`tl-stop-${i}`);
            const timeEl = document.getElementById(`tl-time-${i}`);
            const tCurrent = stops[i].arrival_time + (stops[i].delay || 0);
            const isPassed = tCurrent < now - 15;

            if (isPassed) {
                stopEl.classList.add('tl-passed');
                timeEl.innerHTML = `<span class="tl-passed-label">${formatTime(stops[i].arrival_time)} • Passé</span>`;
            } else {
                stopEl.classList.remove('tl-passed');
                if (nextStopIdx === -1) nextStopIdx = i;
                timeEl.innerHTML = `<span class="tl-upcoming-meta"><span>${formatTime(stops[i].arrival_time)}</span>${renderTimelineDelayPill(stops[i].delay)}</span>`;
            }

            if (i < stops.length - 1) {
                const tNext = stops[i + 1].arrival_time + (stops[i + 1].delay || 0);
                const dt = tNext - tCurrent;
                const segEl = document.getElementById(`tl-seg-${i}`);
                const durEl = document.getElementById(`tl-dur-${i}`);

                const height = Math.max(46, Math.min(165, (dt / 60) * 28));
                segEl.style.height = `${height}px`;

                const mins = Math.round(dt / 60);
                if (height >= 54 && mins >= 1) {
                    durEl.innerText = `${mins} min`;
                    durEl.style.display = 'inline-block';
                } else {
                    durEl.style.display = 'none';
                }

                const segPassed = tNext < now - 15;
                segEl.classList.toggle('tl-passed', segPassed);
                stopEl.classList.toggle('tl-out-passed', segPassed);
            }
        }

        const subEl = document.getElementById('timeline-subtitle');
        if (subEl) {
            if (nextStopIdx !== -1) {
                const ns = stops[nextStopIdx];
                const eta = formatTime(ns.arrival_time + (ns.delay || 0));
                subEl.textContent = `Prochain arrêt : ${ns.stop_name} • ${eta}`;
            } else {
                subEl.textContent = 'Arrivé au terminus';
            }
        }

        updateAllServerFooters();

        if (!isRebuild && anchorIndex !== -1) {
            const anchorEl = document.getElementById(`tl-stop-${anchorIndex}`);
            if (anchorEl) scrollArea.scrollTop = anchorEl.offsetTop - anchorOffset;
        }
        updateBusPosition();

    } catch (e) { console.error("Erreur Timeline", e); }
}

function updateBusPosition() {
    if (!currentTripId) return;
    const stops = Array.from(document.querySelectorAll('.tl-stop'));
    if (stops.length === 0) return;

    const now = Date.now() / 1000;
    let busY = 0;
    let found = false;
    const busEl = document.getElementById('timeline-bus');
    const roadEl = document.getElementById('timeline-road');

    for (let i = 0; i < stops.length - 1; i++) {
        const t1 = parseFloat(stops[i].dataset.time);
        const t2 = parseFloat(stops[i + 1].dataset.time);

        if (now >= t1 && now < t2) {
            const progress = (now - t1) / (t2 - t1);
            const y1 = stops[i].offsetTop + 9;
            const y2 = stops[i + 1].offsetTop + 9;
            busY = y1 + (progress * (y2 - y1));
            found = true;
            break;
        }
    }

    if (!found && now < parseFloat(stops[0].dataset.time)) {
        busY = stops[0].offsetTop + 9;
        found = true;
    }

    if (!found && now >= parseFloat(stops[stops.length - 1].dataset.time)) {
        busY = stops[stops.length - 1].offsetTop + 9;
        found = true;
    }

    if (found) {
        const busHeight = 92;
        const isInitial = busEl.style.display === 'none';
        const topChev = roadEl ? roadEl.querySelector('.road-chevrons-top') : null;
        const botChev = roadEl ? roadEl.querySelector('.road-chevrons-bottom') : null;

        if (isInitial) {
            busEl.style.transition = 'none';
            if (topChev) topChev.style.transition = 'none';
            if (botChev) botChev.style.transition = 'none';
        }

        busEl.style.display = 'flex';
        busEl.style.top = `${busY - (busHeight / 2)}px`;

        if (topChev) {
            topChev.style.display = 'flex';
            topChev.style.top = `${Math.max(8, busY - (busHeight / 2) - 42)}px`;
        }
        if (botChev) {
            botChev.style.display = 'flex';
            botChev.style.top = `${busY + (busHeight / 2) + 14}px`;
        }

        if (isInitial) {
            void busEl.offsetHeight;
            busEl.style.transition = '';
            if (topChev) topChev.style.transition = '';
            if (botChev) botChev.style.transition = '';
        }

        if (busIsCentered) {
            const scrollArea = document.getElementById('timeline-scroll-area');
            const targetScroll = busY - (scrollArea.offsetHeight / 2);
            scrollArea.onscroll = null;
            scrollArea.style.scrollBehavior = prefersReducedMotion() ? 'auto' : 'smooth';
            scrollArea.scrollTop = Math.max(0, targetScroll);

            setTimeout(() => {
                scrollArea.style.scrollBehavior = 'auto';
                scrollArea.onscroll = () => {
                    if (busIsCentered) {
                        busIsCentered = false;
                        document.getElementById('btn-recenter').style.display = 'inline-flex';
                    }
                };
            }, 400);
        }
    }
}

window.centerBus = function() {
    busIsCentered = true;
    document.getElementById('btn-recenter').style.display = 'none';
    updateBusPosition();
};

function syncEmptySavedStopsLayout() {
    const hasFavs = Array.isArray(window.FAVORITES) ? window.FAVORITES.length > 0 : false;
    const hasRecents = Array.isArray(window.RECENTS) ? window.RECENTS.length > 0 : false;
    const favCount = document.querySelectorAll('#favorites-list .stop-item, #favorites-section .stop-item, .favorites-list .stop-item').length;
    const recCount = document.querySelectorAll('#recents-list .stop-item, #recents-section .stop-item, .recents-list .stop-item').length;
    const isEmpty = !(hasFavs || hasRecents || favCount > 0 || recCount > 0);
    document.body.classList.toggle('no-saved-stops', isEmpty);
}

// --- DEBOUNCE RECHERCHE SANS MINIMUM ---
(() => {
  if (window.__tisseoSearchDebounceInstalled) return;
  window.__tisseoSearchDebounceInstalled = true;

  const DEBOUNCE_MS = 180;
  let timerId = null;

  const origSearchStops = typeof window.searchStops === "function" ? window.searchStops : null;
  if (!origSearchStops) return;

  async function runImmediateSearch() {
    const input = document.getElementById("stop-search-input");
    const list = document.getElementById("stop-results");
    if (!input || !list) return;

    const query = input.value;
    if (typeof updateSearchInputActions === "function") {
      updateSearchInputActions(query.length > 0);
    }

    if (!query || query.trim().length === 0) {
      list.style.display = "none";
      return;
    }

    try {
      const res = await fetch(`/api/search_stops?q=${encodeURIComponent(query)}`);
      if (typeof syncServerUpdatedAt === "function") syncServerUpdatedAt(res);
      const stops = await res.json();
      if (!Array.isArray(stops) || stops.length === 0) {
        list.style.display = "none";
        return;
      }
      list.innerHTML = "";
      stops.forEach((s, i) => {
        const li = document.createElement("li");
        li.className = "stop-result-item";
        li.style.setProperty("--stagger-idx", String(Math.min(i, 8)));
        const communeHtml = s.commune ? `<span class="stop-result-commune">${s.commune}</span>` : "";
        li.innerHTML = `
          <div class="stop-result-main">
            <span class="stop-result-name">${s.stop_name}</span>
            ${communeHtml}
          </div>
          ${typeof renderStopBadges === "function" ? renderStopBadges(s.routes) : ""}
        `;
        li.onclick = () => window.selectStop(s.stop_id, s.stop_name, false, s.commune || "");
        list.appendChild(li);
      });
      list.style.display = "block";
    } catch (e) {
      console.error(e);
    }
  }

  window.searchStops = function() {
    if (timerId !== null) clearTimeout(timerId);
    timerId = setTimeout(() => {
      timerId = null;
      runImmediateSearch();
    }, DEBOUNCE_MS);
  };


})();

// --- LIMITE & COMPTEUR DE CARACTÈRES SUGGESTION ---
(() => {
  if (window.__tisseoGotifyCounterInstalled) return;
  window.__tisseoGotifyCounterInstalled = true;

  const LIMIT_MSG = 500;
  const LIMIT_CONTACT = 60;

  function bindCounter(inputId, counterId, limit) {
    const el = document.getElementById(inputId);
    if (!el) return;

    el.maxLength = limit;
    el.setAttribute("maxlength", String(limit));
    if ((el.value || "").length > limit) {
      el.value = el.value.slice(0, limit);
    }

    let counter = document.getElementById(counterId);
    if (!counter) {
      counter = document.createElement("div");
      counter.id = counterId;
      counter.className = "suggestion-char-counter";
      counter.setAttribute("aria-live", "polite");
      el.insertAdjacentElement("afterend", counter);
    }

    const len = (el.value || "").length;
    counter.textContent = `${len} / ${limit}`;
    counter.classList.toggle("is-near-limit", len >= Math.floor(limit * 0.9) && len < limit);
    counter.classList.toggle("is-full", len >= limit);
  }

  function updateGotifyCounters() {
    bindCounter("gotify-message-input", "gotify-char-counter", LIMIT_MSG);
    bindCounter("gotify-contact-input", "gotify-contact-char-counter", LIMIT_CONTACT);
  }

  document.addEventListener("input", (event) => {
    const id = event.target?.id;
    if (id === "gotify-message-input" || id === "gotify-contact-input") {
      updateGotifyCounters();
    }
  }, true);

  document.addEventListener("click", (event) => {
    if (event.target.closest("#btn-home-gotify, #gotify-submit-btn, [onclick*='Gotify']")) {
      setTimeout(updateGotifyCounters, 30);
    }
  }, true);

  if (document.readyState !== "loading") {
    updateGotifyCounters();
  } else {
    document.addEventListener("DOMContentLoaded", updateGotifyCounters);
  }

  window.updateGotifyCounters = updateGotifyCounters;
})();

// --- LOGIQUE BADGES INFO-TRAFIC MODE ARRÊT ---
(() => {
  if (window.__tisseoStopAlertBadgesInstalled) return;
  window.__tisseoStopAlertBadgesInstalled = true;

  let forceShowAllInactive = false;
  let lastStopLabel = "";
  let applyingFilter = false;

  function inStopView() {
    const header = document.getElementById("stop-top-header");
    const panelSearch = document.getElementById("panel-search");
    const titleEl = document.getElementById("selected-stop-title");
    const visibleHeader = header && getComputedStyle(header).display !== "none";
    const titleText = (titleEl?.textContent || "").trim();
    const hasStop = Boolean(titleText && titleText.toLowerCase() !== "arrêt");
    const activePanel = Boolean(panelSearch && !panelSearch.classList.contains("is-empty"));
    return Boolean(visibleHeader || (activePanel && hasStop));
  }

  function normCode(val) {
    return (val || "").replace(/\s+/g, " ").trim().split(" ")[0].toUpperCase();
  }

  function isGlobal(badge) {
    const code = normCode(badge.dataset.alertRoute || badge.getAttribute("data-alert-route") || badge.textContent);
    return code === "GLOBAL" || code.startsWith("GLOBAL");
  }

  function isSelected(badge) {
    const cls = badge.className || "";
    return (
      badge.classList.contains("is-selected") ||
      badge.classList.contains("active") ||
      badge.classList.contains("selected") ||
      badge.getAttribute("aria-pressed") === "true" ||
      /\bis-selected\b|\bactive\b|\bselected\b/.test(cls)
    );
  }

  function getServedRoutes() {
    const served = new Set();
    const root = document.getElementById("stop-schedule-container") || document.getElementById("panel-search");
    if (!root) return served;
    root.querySelectorAll("[data-route], .badge").forEach((el) => {
      if (el.closest("#alert-filter-badges")) return;
      const code = normCode(el.dataset.route || el.getAttribute("data-route") || el.textContent);
      if (code && code !== "GLOBAL" && !code.startsWith("GLOBAL") && code !== "TOUTES") {
        served.add(code);
      }
    });
    return served;
  }

  function getAlertBadges() {
    const box = document.getElementById("alert-filter-badges");
    if (!box) return [];
    return Array.from(box.querySelectorAll(".alert-filter-badge, .badge.filter-badge, [data-alert-route]"));
  }

  function setHidden(badge, hidden) {
    if (badge.classList.contains("trafic-hidden-by-stop") !== hidden) {
      badge.classList.toggle("trafic-hidden-by-stop", hidden);
    }
  }

  function showOnlyGlobalPlusServed(badges, served) {
    badges.forEach((b) => {
      const code = normCode(b.dataset.alertRoute || b.getAttribute("data-alert-route") || b.textContent);
      const keep = isGlobal(b) || served.has(code) || isSelected(b);
      setHidden(b, !keep);
    });
  }

  function showAll(badges) {
    badges.forEach((b) => setHidden(b, false));
  }

  function refreshStopAlertBadges() {
    if (applyingFilter) return;
    applyingFilter = true;
    try {
      const badges = getAlertBadges();
      if (!badges.length) return;

      if (!inStopView()) {
        forceShowAllInactive = false;
        lastStopLabel = "";
        showAll(badges);
        return;
      }

      const stopLabel = `${(document.getElementById("selected-stop-title")?.textContent || "").trim()}::${(document.getElementById("selected-stop-subtitle")?.textContent || "").trim()}`;
      if (stopLabel !== lastStopLabel) {
        lastStopLabel = stopLabel;
        forceShowAllInactive = false;
      }

      const served = getServedRoutes();
      if (forceShowAllInactive) {
        showAll(badges);
      } else {
        showOnlyGlobalPlusServed(badges, served);
      }
    } finally {
      applyingFilter = false;
    }
  }

  document.addEventListener("click", (event) => {
    if (!inStopView()) return;
    const badge = event.target.closest("#alert-filter-badges .alert-filter-badge, #alert-filter-badges .badge.filter-badge, #alert-filter-badges [data-alert-route]");
    if (!badge) return;

    const badges = getAlertBadges();
    const hadSelectedBefore = badges.some((b) => isSelected(b));
    const clickedCode = normCode(badge.dataset.alertRoute || badge.getAttribute("data-alert-route") || badge.textContent);
    const served = getServedRoutes();
    const clickedIsServed = served.has(clickedCode);

    setTimeout(() => {
      const currentBadges = getAlertBadges();
      const anySelectedAfter = currentBadges.some((b) => isSelected(b));

      if (!anySelectedAfter && hadSelectedBefore) {
        forceShowAllInactive = true;
        showAll(currentBadges);
        return;
      }

      if (forceShowAllInactive) {
        if (clickedIsServed) {
          forceShowAllInactive = false;
          showOnlyGlobalPlusServed(currentBadges, served);
        } else {
          showAll(currentBadges);
        }
        return;
      }

      showOnlyGlobalPlusServed(currentBadges, served);
    }, 20);
  }, true);

  const targetBox = document.getElementById("alert-filter-badges") || document.getElementById("panel-trafic") || document.body;
  const observer = new MutationObserver(() => {
    if (!applyingFilter) {
      refreshStopAlertBadges();
    }
  });
  observer.observe(targetBox, { childList: true, subtree: true });

  if (document.readyState !== "loading") {
    refreshStopAlertBadges();
  } else {
    document.addEventListener("DOMContentLoaded", refreshStopAlertBadges);
  }
})();
