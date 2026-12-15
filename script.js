// --- FONCTIONS COMMUNES ---

let selectedRouteFilters = new Map(); // routeName -> 'all' | dirKey ('0' | '1' | ...)
let routeDirectionsMap = new Map();   // routeName -> [{ dir_key, label }, ...]
let currentFilteredStopId = null;
const INITIAL_SCHEDULES_LIMIT = 8;
const MAX_VISIBLE_SCHEDULES = 25;
let visibleSchedulesLimit = INITIAL_SCHEDULES_LIMIT;
const STORAGE_KEY = 'tisseo_nano_state_v1';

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

function parseRouteFiltersParam(linesParam) {
    selectedRouteFilters.clear();
    if (!linesParam) return;
    linesParam.split(',').forEach(raw => {
        const token = raw.trim();
        if (!token) return;
        const sepIdx = token.indexOf(':');
        if (sepIdx > 0) {
            const route = token.slice(0, sepIdx).trim();
            const dir = token.slice(sepIdx + 1).trim();
            if (route) {
                selectedRouteFilters.set(route, dir || 'all');
            }
        } else {
            selectedRouteFilters.set(token, 'all');
        }
    });
}

function renderStopBadges(routes, interactive = false) {
    if (!Array.isArray(routes) || routes.length === 0) return '';
    return `<span class="stop-badges">` +
        routes.map(r => {
            const label = r.route_short_name || '';
            const bg = r.route_color ? `#${r.route_color}` : '#e36c0a';
            const fg = r.route_text_color ? `#${r.route_text_color}` : '#ffffff';
            if (interactive) {
                const safeLabel = label.replace(/'/g, "\\'");
                return `<span class="badge filter-badge" data-route="${label}" onclick="toggleRouteFilter('${safeLabel}')" style="background-color: ${bg}; color: ${fg};" title="Filtrer la ligne ${label}">${label}</span>`;
            }
            return `<span class="badge" style="background-color: ${bg}; color: ${fg};">${label}</span>`;
        }).join('') +
        `</span>`;
}

window.toggleRouteFilter = function(routeName) {
    const dirs = routeDirectionsMap.get(routeName) || [];
    const current = selectedRouteFilters.get(routeName);

    if (!current) {
        // 1x : filtrer sur la ligne (les 2 sens)
        selectedRouteFilters.set(routeName, 'all');
    } else if (current === 'all' && dirs.length >= 2) {
        // 2x : direction 1
        selectedRouteFilters.set(routeName, dirs[0].dir_key);
    } else if (dirs.length >= 2 && current === dirs[0].dir_key) {
        // 3x : direction 2
        selectedRouteFilters.set(routeName, dirs[1].dir_key);
    } else {
        // 4x (ou 2x si un seul sens) : désactiver le filtre
        selectedRouteFilters.delete(routeName);
    }

    visibleSchedulesLimit = INITIAL_SCHEDULES_LIMIT;
    applyRouteFilter();
};

window.showMoreSchedules = function() {
    visibleSchedulesLimit = Math.min(MAX_VISIBLE_SCHEDULES, visibleSchedulesLimit + 10);
    applyRouteFilter();
};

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

    const tbody = document.querySelector('#stop-schedule-container .arrival-table tbody, #schedules-body');
    if (!tbody) return;

    const rows = tbody.querySelectorAll('tr[data-route]');
    if (rows.length === 0) return;

    let totalMatching = 0;
    let visibleCount = 0;
    rows.forEach(row => {
        const route = row.dataset.route;
        const filterMode = selectedRouteFilters.get(route);
        let match = false;

        if (!hasFilter) {
            match = true;
        } else if (filterMode) {
            if (filterMode === 'all') {
                match = true;
            } else {
                const rowDir = (row.dataset.dir || '').trim();
                const rowDest = (row.dataset.dest || '').toLowerCase();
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
                row.style.display = '';
                visibleCount++;
            } else {
                row.style.display = 'none';
            }
        } else {
            row.style.display = 'none';
        }
    });

    let emptyRow = tbody.querySelector('.filter-empty-row');
    if (visibleCount === 0) {
        if (!emptyRow) {
            emptyRow = document.createElement('tr');
            emptyRow.className = 'filter-empty-row';
            emptyRow.innerHTML = '<td colspan="3" style="text-align: center; color: var(--text-muted); padding: 24px;">Aucun passage prévu pour cette sélection.</td>';
            tbody.appendChild(emptyRow);
        }
    } else if (emptyRow) {
        emptyRow.remove();
    }

    const moreContainer = document.getElementById('schedules-more-container');
    if (moreContainer) {
        const remaining = totalMatching - visibleCount;
        moreContainer.innerHTML = (!isDisplay && remaining > 0)
            ? `<button type="button" class="btn-load-more" onclick="showMoreSchedules()">Voir plus (${remaining})</button>`
            : '';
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
        }
    } else {
        if (currentFilteredStopId) {
            updateSavedState({ lines: linesParam || null });
        }
        const displayBtn = document.querySelector('.btn-display-icon');
        if (displayBtn && currentFilteredStopId) {
            const baseHref = `/display/${currentFilteredStopId}`;
            displayBtn.href = linesParam ? `${baseHref}?lines=${encodeURIComponent(linesParam)}` : baseHref;
        }
    }
}

function isImminent(arrivalTime) {
    const diffSec = arrivalTime - (Date.now() / 1000);
    return diffSec >= -60 && diffSec < 120;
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
    return `<span class="delay-pill ${level}" title="${mins} min de retard">${clockIcon}<span>+${mins}</span></span>`;
}

function renderSkeleton(lines = 4) {
    return `<div class="skeleton-list">${'<div class="skeleton-line"></div>'.repeat(lines)}</div>`;
}

async function fetchStopRoutes(stopId) {
    if (!stopId) return [];
    try {
        const res = await fetch(`/api/stop_routes/${encodeURIComponent(stopId)}`);
        if (!res.ok) return [];
        const data = await res.json();
        return Array.isArray(data) ? data : [];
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

// Point d'entrée principal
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
// --- LOGIQUE SPECIFIQUE : INDEX ---
// ==========================================

let allAlerts = [];
let selectedAlertFilters = new Set();
let currentStopRouteNames = new Set();
const INITIAL_ALERTS_LIMIT = 6;
let visibleAlertsLimit = INITIAL_ALERTS_LIMIT;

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
        routes.map(r => {
            const safeName = r.route_name.replace(/'/g, "\\'");
            const countSuffix = r.count > 1 ? `<span class="badge-count">${r.count}</span>` : '';
            let stateClass = '';
            if (hasFilter) {
                stateClass = selectedAlertFilters.has(r.route_name) ? ' is-selected' : ' is-dimmed';
            }
            return `<span class="badge filter-badge alert-filter-badge${stateClass}" data-alert-route="${r.route_name}" onclick="toggleAlertFilter('${safeName}')" style="background-color: #${r.route_color}; color: #${r.route_text_color};" title="Filtrer les infos ${r.route_name}">${r.route_name}${countSuffix}</span>`;
        }).join('') +
        `</span>`;
}

window.toggleAlertFilter = function(routeName) {
    if (selectedAlertFilters.has(routeName)) {
        selectedAlertFilters.delete(routeName);
    } else {
        selectedAlertFilters.add(routeName);
    }
    visibleAlertsLimit = INITIAL_ALERTS_LIMIT;
    renderAlertFilterBadges();
    window.filterAlerts();
};

window.showMoreAlerts = function() {
    visibleAlertsLimit += 10;
    window.filterAlerts();
};

function renderAlerts(alertsToRender) {
    const alertsDiv = document.getElementById('alerts-container');
    alertsDiv.innerHTML = '';
    
    if (alertsToRender.length === 0) {
        const isFiltering = selectedAlertFilters.size > 0;
        const message = isFiltering ? "Aucune info-trafic pour cette sélection." : "Aucune alerte en cours sur le réseau.";
        alertsDiv.innerHTML = `<p style="color: var(--text-muted);">${message}</p>`;
        return;
    }

    const slice = alertsToRender.slice(0, visibleAlertsLimit);
    slice.forEach((alert, i) => {
        const bgColor = `#${alert.route_color}`;
        const textColor = `#${alert.route_text_color}`;
        const alertIdx = alert._idx !== undefined ? alert._idx : i;
        alertsDiv.innerHTML += `
            <details data-alert-idx="${alertIdx}">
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
    });

    const remaining = alertsToRender.length - slice.length;
    if (remaining > 0) {
        alertsDiv.innerHTML += `
            <button type="button" class="btn-load-more" onclick="showMoreAlerts()">
                Voir plus (${remaining})
            </button>
        `;
    }
}

function getFilteredAlertsList() {
    if (selectedAlertFilters.size === 0) return allAlerts;
    return allAlerts.filter(alert => {
        const routeName = alert.route_name || 'Global';
        return selectedAlertFilters.has(routeName);
    });
}

function updateDisplayAlertsUI(filteredAlerts) {
    const tickerEl = document.getElementById('display-alerts-ticker');
    const trackEl = document.getElementById('display-alerts-ticker-track');
    const floatingBtn = document.getElementById('btn-floating-alerts');
    if (!tickerEl || !trackEl || !floatingBtn) return;

    if (filteredAlerts.length === 0) {
        tickerEl.style.display = 'none';
        trackEl.innerHTML = '';
        floatingBtn.style.display = 'inline-flex';
        return;
    }

    floatingBtn.style.display = 'none';
    tickerEl.style.display = 'flex';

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
    const filtered = getFilteredAlertsList();
    const pos = filtered.findIndex(a => a._idx === alertIdx);
    if (pos !== -1 && pos >= visibleAlertsLimit) {
        visibleAlertsLimit = pos + 1;
        renderAlerts(filtered);
    }

    window.openDisplayAlertsDrawer();

    const target = document.querySelector(`#alerts-container details[data-alert-idx="${alertIdx}"]`);
    if (target) {
        target.open = true;
        target.classList.remove('is-highlighted');
        void target.offsetWidth;
        target.classList.add('is-highlighted');
        setTimeout(() => {
            target.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        }, 80);
    }
};

window.filterAlerts = function() {
    const filtered = getFilteredAlertsList();
    renderAlerts(filtered);
    updateDisplayAlertsUI(filtered);
};

// --- GÉOLOCALISATION & MODALES ---

function formatNearbyDistance(distanceKm) {
    const val = parseFloat(distanceKm);
    if (Number.isNaN(val)) return `${distanceKm} km`;
    if (val < 1) {
        return `${Math.max(10, Math.round(val * 1000))} m`;
    }
    return `${val.toFixed(1)} km`;
}

window.openNearbyModal = function() {
    document.getElementById('nearby-modal').style.display = 'block';
    const resultsDiv = document.getElementById('nearby-results');
    resultsDiv.innerHTML = `
        <div class="nearby-status">
            <p>Recherche de votre position…</p>
            <small>(Veuillez accepter la demande de géolocalisation)</small>
            <small class="nearby-privacy-note">Aucune donnée n'est collectée ni conservée.</small>
        </div>
        ${renderSkeleton(6)}
    `;

    if (!navigator.geolocation) {
        resultsDiv.innerHTML = '<div class="nearby-status is-error">La géolocalisation n\'est pas supportée par votre navigateur.</div>';
        return;
    }

    navigator.geolocation.getCurrentPosition(async (position) => {
        const lat = position.coords.latitude;
        const lon = position.coords.longitude;

        try {
            const res = await fetch(`/api/nearby_stops?lat=${lat}&lon=${lon}&limit=20`);
            const stops = await res.json();

            if (!Array.isArray(stops) || stops.length === 0) {
                resultsDiv.innerHTML = '<div class="nearby-status">Aucun arrêt trouvé à proximité.</div>';
                return;
            }

            let html = '';
            stops.forEach(s => {
                const safeName = s.stop_name.replace(/'/g, "\\'");
                const badgesHtml = Array.isArray(s.routes) && s.routes.length > 0
                    ? `<div class="nearby-routes">${renderStopBadges(s.routes)}</div>`
                    : '';
                html += `
                    <div class="nearby-item" onclick="selectNearbyStop('${s.stop_id}', '${safeName}')">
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
    }, { timeout: 10000 });
};

window.closeNearbyModal = function() {
    const modal = document.getElementById('nearby-modal');
    if (modal) modal.style.display = 'none';
    const input = document.getElementById('stop-search-input');
    const titleEl = document.getElementById('selected-stop-title');
    if (input && input.value.trim() === '' && currentFilteredStopId && titleEl && titleEl.textContent) {
        showStopTitleHeader(titleEl.textContent);
    }
};

window.selectNearbyStop = function(stopId, stopName) {
    window.closeNearbyModal();
    window.selectStop(stopId, stopName);
};

window.openHelpModal = function() {
    const modal = document.getElementById('help-modal');
    if (!modal) return;
    modal.style.display = 'block';
    const body = modal.querySelector('.fullscreen-modal-body');
    if (body) body.scrollTop = 0;
};

window.closeHelpModal = function() {
    const modal = document.getElementById('help-modal');
    if (modal) modal.style.display = 'none';
};

// Fermer les modales si on clique à l'extérieur ou avec Échap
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
        if (helpModal && helpModal.style.display === 'block') {
            window.closeHelpModal();
        }
        const nearbyModal = document.getElementById('nearby-modal');
        if (nearbyModal && nearbyModal.style.display === 'block') {
            window.closeNearbyModal();
        }
        const tlModal = document.getElementById('timeline-modal');
        if (tlModal && tlModal.style.display === 'block') {
            window.closeTimelineModal();
        }
    }
});

window.openDisplayAlertsDrawer = function() {
    if (selectedAlertFilters.size > 0 && getFilteredAlertsList().length === 0) {
        selectedAlertFilters.clear();
        visibleAlertsLimit = INITIAL_ALERTS_LIMIT;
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

window.toggleDisplayAlertsDrawer = function() {
    const drawer = document.getElementById('display-alerts-drawer');
    if (!drawer) return;
    if (drawer.classList.contains('is-open')) {
        window.closeDisplayAlertsDrawer();
    } else {
        window.openDisplayAlertsDrawer();
    }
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
    if (nearbyBtn) nearbyBtn.style.display = (!hasText && currentFilteredStopId) ? 'inline-flex' : 'none';
}

function showStopTitleHeader(stopName) {
    const searchBox = document.getElementById('stop-search-box');
    const header = document.getElementById('selected-stop-header');
    const titleEl = document.getElementById('selected-stop-title');
    const headerHelpBtn = document.getElementById('btn-header-help');
    const headerSearchBtn = document.getElementById('btn-header-search');
    const panelSearch = document.querySelector('.panel-search');
    const logoWrap = document.getElementById('empty-state-logo-wrap');
    if (!header || !titleEl) return;

    if (logoWrap) logoWrap.style.display = 'none';
    if (searchBox) {
        searchBox.style.display = 'none';
        searchBox.classList.remove('is-reopening');
    }
    titleEl.textContent = stopName;
    header.style.display = 'flex';
    header.classList.remove('is-appearing');
    void header.offsetWidth;
    header.classList.add('is-appearing');

    if (headerHelpBtn) headerHelpBtn.style.display = 'inline-flex';
    if (headerSearchBtn) headerSearchBtn.style.display = 'inline-flex';
    if (panelSearch) {
        panelSearch.classList.remove('is-empty');
        panelSearch.classList.add('has-selected-stop');
    }
}

window.reopenStopSearch = function() {
    const searchBox = document.getElementById('stop-search-box');
    const header = document.getElementById('selected-stop-header');
    const headerHelpBtn = document.getElementById('btn-header-help');
    const headerSearchBtn = document.getElementById('btn-header-search');
    const panelSearch = document.querySelector('.panel-search');
    const input = document.getElementById('stop-search-input');
    const list = document.getElementById('stop-results');

    if (header) header.style.display = 'none';
    if (headerHelpBtn) headerHelpBtn.style.display = 'none';
    if (headerSearchBtn) headerSearchBtn.style.display = 'none';
    if (panelSearch) panelSearch.classList.remove('has-selected-stop');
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

    if (!currentFilteredStopId) {
        window.clearStopSelection();
    }
};

window.handleStopSearchKeydown = function(event) {
    if (event.key !== 'Escape') return;
    const input = document.getElementById('stop-search-input');
    const titleEl = document.getElementById('selected-stop-title');
    if (input && input.value !== '') {
        window.clearSearchInputText();
    } else if (currentFilteredStopId && titleEl && titleEl.textContent) {
        showStopTitleHeader(titleEl.textContent);
    }
};

// Clic ailleurs que dans la recherche -> retour automatique à l'arrêt sélectionné
document.addEventListener('click', (event) => {
    const searchBox = document.getElementById('stop-search-box');
    const headerHelpBtn = document.getElementById('btn-header-help');
    const headerSearchBtn = document.getElementById('btn-header-search');
    const nearbyModal = document.getElementById('nearby-modal');
    const helpModal = document.getElementById('help-modal');
    const titleEl = document.getElementById('selected-stop-title');
    const input = document.getElementById('stop-search-input');
    const list = document.getElementById('stop-results');

    if (!searchBox || searchBox.style.display === 'none') return;
    if (!currentFilteredStopId || !titleEl || !titleEl.textContent) return;
    if (searchBox.contains(event.target)) return;
    if (headerHelpBtn && headerHelpBtn.contains(event.target)) return;
    if (headerSearchBtn && headerSearchBtn.contains(event.target)) return;
    if (nearbyModal && nearbyModal.style.display === 'block') return;
    if (helpModal && helpModal.style.display === 'block') return;

    if (list) list.style.display = 'none';
    if (input) input.value = '';
    updateSearchInputActions(false);
    showStopTitleHeader(titleEl.textContent);
});

window.clearStopSelection = function() {
    const searchBox = document.getElementById('stop-search-box');
    const header = document.getElementById('selected-stop-header');
    const headerHelpBtn = document.getElementById('btn-header-help');
    const headerSearchBtn = document.getElementById('btn-header-search');
    const panelSearch = document.querySelector('.panel-search');
    const logoWrap = document.getElementById('empty-state-logo-wrap');
    const input = document.getElementById('stop-search-input');
    const list = document.getElementById('stop-results');
    const container = document.getElementById('stop-schedule-container');

    selectedRouteFilters.clear();
    routeDirectionsMap.clear();
    currentFilteredStopId = null;
    currentStopRouteNames.clear();

    if (header) header.style.display = 'none';
    if (headerHelpBtn) headerHelpBtn.style.display = 'none';
    if (headerSearchBtn) headerSearchBtn.style.display = 'none';
    if (panelSearch) {
        panelSearch.classList.remove('has-selected-stop');
        panelSearch.classList.add('is-empty');
    }
    if (logoWrap) logoWrap.style.display = 'flex';
    if (searchBox) searchBox.style.display = 'flex';
    if (input) input.value = '';
    updateSearchInputActions(false);
    if (list) list.style.display = 'none';

    selectedAlertFilters.clear();
    visibleAlertsLimit = INITIAL_ALERTS_LIMIT;
    renderAlertFilterBadges();
    window.filterAlerts();

    updateURLParam('stop_id', null);
    updateURLParam('stop_name', null);
    updateURLParam('lines', null);
    updateSavedState({
        stop_id: null,
        stop_name: null,
        lines: null
    });

    if (container) {
        container.innerHTML = `
            <div id="initial-search-prompt" class="initial-search-prompt">
                <button onclick="openNearbyModal()" class="btn-display">
                    <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                        <path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"></path>
                        <circle cx="12" cy="10" r="3"></circle>
                    </svg>
                    <span>Se localiser</span>
                </button>
                <p class="empty-state-hint">Sélectionnez un arrêt pour voir les bus à venir</p>
                <button type="button" class="btn-help-home" onclick="openHelpModal()">
                    <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                        <circle cx="12" cy="12" r="10"></circle>
                        <path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"></path>
                        <line x1="12" y1="17" x2="12.01" y2="17"></line>
                    </svg>
                    <span>Comment ça marche ?</span>
                </button>
            </div>
        `;
    }
};

window.searchStops = async function() {
    const query = document.getElementById('stop-search-input').value;
    const list = document.getElementById('stop-results');

    updateSearchInputActions(query.length > 0);

    if (query.length < 2) {
        list.style.display = 'none';
        if (query.length === 0 && !currentFilteredStopId) {
            window.clearStopSelection();
        }
        return;
    }

    try {
        const res = await fetch(`/api/search_stops?q=${encodeURIComponent(query)}`);
        const stops = await res.json();

        if (stops.length === 0) {
            list.style.display = 'none';
            return;
        }

        list.innerHTML = '';
        stops.forEach(s => {
            const li = document.createElement('li');
            li.className = 'stop-result-item';
            li.innerHTML = `
                <span class="stop-result-name">${s.stop_name}</span>
                ${renderStopBadges(s.routes)}
            `;
            li.onclick = () => window.selectStop(s.stop_id, s.stop_name);
            list.appendChild(li);
        });
        list.style.display = 'block';
    } catch (e) { console.error(e); }
};

window.selectStop = async function(stopId, stopName) {
    const isNewStop = currentFilteredStopId !== stopId;
    const hadPreviousStop = currentFilteredStopId !== null;
    if (isNewStop) {
        if (hadPreviousStop) {
            selectedRouteFilters.clear();
            updateURLParam('lines', null);
        }
        routeDirectionsMap.clear();
        currentFilteredStopId = stopId;
    }
    visibleSchedulesLimit = INITIAL_SCHEDULES_LIMIT;

    document.getElementById('stop-results').style.display = 'none';
    document.getElementById('stop-search-input').value = '';
    updateSearchInputActions(false);

    showStopTitleHeader(stopName);

    updateURLParam('stop_id', stopId);
    updateURLParam('stop_name', stopName);
    updateSavedState({
        stop_id: stopId,
        stop_name: stopName,
        lines: serializeRouteFilters() || null
    });

    const container = document.getElementById('stop-schedule-container');
    container.innerHTML = renderSkeleton(4);

    try {
        const [res, stopRoutes] = await Promise.all([
            fetch(`/api/stop_schedules/${stopId}`),
            fetchStopRoutes(stopId)
        ]);
        const schedules = await res.json();
        syncRouteDirections(stopRoutes, schedules);

        currentStopRouteNames = new Set(
            stopRoutes
                .map(r => r.route_short_name)
                .filter(name => name && name !== 'Global')
        );
        if (isNewStop) {
            selectedAlertFilters = new Set(currentStopRouteNames);
            visibleAlertsLimit = INITIAL_ALERTS_LIMIT;
            renderAlertFilterBadges();
            window.filterAlerts();
        }

        const initialLinesParam = serializeRouteFilters();
        const displayHref = initialLinesParam
            ? `/display/${stopId}?lines=${encodeURIComponent(initialLinesParam)}`
            : `/display/${stopId}`;

        const stopHeaderHtml = `
            <div class="selected-stop-bar">
                <div class="selected-stop-routes">
                    ${renderStopBadges(stopRoutes, true)}
                </div>
                <a href="${displayHref}" class="btn-display-icon" title="Mode Panneau pour ${stopName}" aria-label="Mode Panneau">
                    <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                        <rect x="3" y="4" width="18" height="16" rx="2.5"></rect>
                        <line x1="7" y1="8.5" x2="8.5" y2="8.5"></line>
                        <line x1="11.5" y1="8.5" x2="17" y2="8.5"></line>
                        <line x1="7" y1="12" x2="8.5" y2="12"></line>
                        <line x1="11.5" y1="12" x2="17" y2="12"></line>
                        <line x1="7" y1="15.5" x2="8.5" y2="15.5"></line>
                        <line x1="11.5" y1="15.5" x2="17" y2="15.5"></line>
                    </svg>
                </a>
            </div>
        `;

        if (schedules.length === 0) {
            container.innerHTML = `
                ${stopHeaderHtml}
                <p style="color: var(--text-muted); text-align: center;">Aucun bus prévu à cet arrêt dans les prochaines heures.</p>
            `;
            applyRouteFilter();
            return;
        }

        let html = `
            ${stopHeaderHtml}
            <div class="table-wrapper">
                <table class="arrival-table">
                    <thead>
                        <tr>
                            <th>Ligne</th>
                            <th>Direction</th>
                            <th style="text-align: right;">Passage</th>
                        </tr>
                    </thead>
                    <tbody>
        `;

        schedules.forEach(s => {
            const delayHtml = renderDelayBadge(s.delay);
            const imminent = isImminent(s.arrival_time);
            const safeDest = s.last_stop_name.replace(/'/g, "\\'");
            const safeDir = (s.direction_id || '').replace(/"/g, '&quot;');
            const safeAttrDest = s.last_stop_name.replace(/"/g, '&quot;');
            html += `
                <tr data-route="${s.route_name}" data-dir="${safeDir}" data-dest="${safeAttrDest}" onclick="openTimeline('${s.trip_id}', '${s.route_name}', '${s.route_color}', '${s.route_text_color}', '${safeDest}')" style="cursor: pointer;" title="Suivre le bus en direct">
                    <td><span class="badge${imminent ? ' badge-imminent' : ''}" style="background-color: #${s.route_color}; color: #${s.route_text_color};">${s.route_name}</span></td>
                    <td${imminent ? ' class="dest-imminent"' : ''}>${s.last_stop_name}</td>
                    <td style="text-align: right;"><span class="time-wrap">${delayHtml}<strong>${formatTime(s.arrival_time)}</strong></span></td>
                </tr>
            `;
        });

        html += '</tbody></table></div><div id="schedules-more-container"></div>';
        container.innerHTML = html;
        applyRouteFilter();
    } catch (e) { container.innerHTML = '<p style="color: red;">Erreur de chargement des horaires.</p>'; }
};

async function initDashboard() {
    const params = new URLSearchParams(window.location.search);
    const saved = getSavedState();

    let stopParam = params.get('stop_id');
    let stopNameParam = params.get('stop_name');
    let linesParam = params.get('lines');

    if (!stopParam && currentFilteredStopId === null && saved.stop_id) {
        stopParam = saved.stop_id;
        stopNameParam = saved.stop_name || `Arrêt ${stopParam}`;
        if (!linesParam && saved.lines) {
            linesParam = saved.lines;
        }
    }

    if (linesParam && currentFilteredStopId === null) {
        parseRouteFiltersParam(linesParam);
    }

    try {
        const alertsRes = await fetch('/api/alerts');
        allAlerts = await alertsRes.json();
        allAlerts.forEach((a, idx) => { a._idx = idx; });
        renderAlertFilterBadges();
        window.filterAlerts(); 
    } catch (e) { 
        document.getElementById('alerts-container').innerHTML = "Erreur de chargement des alertes."; 
    }

    if (stopParam) {
        window.selectStop(stopParam, stopNameParam || `Arrêt ${stopParam}`);
    }
}

function initIndex() {
    const headerLink = document.querySelector('.panel-header-link');
    if (headerLink) {
        headerLink.addEventListener('click', (event) => {
            event.preventDefault();
            window.clearStopSelection();
        });
    }

    initDashboard();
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
        const schedules = await res.json();
        syncRouteDirections(null, schedules);
        const tbody = document.getElementById('schedules-body');
        
        if (!tbody) return;

        if (schedules.length === 0) {
            tbody.innerHTML = '<tr><td colspan="3" style="text-align: center; color: #777; padding: 50px;">Aucun passage prévu pour le moment.</td></tr>';
            return;
        }

        tbody.innerHTML = '';
        schedules.forEach(s => {
            const delayHtml = renderDelayBadge(s.delay);
            const imminent = isImminent(s.arrival_time);
            const safeDest = s.last_stop_name.replace(/'/g, "\\'");
            const safeDir = (s.direction_id || '').replace(/"/g, '&quot;');
            const safeAttrDest = s.last_stop_name.replace(/"/g, '&quot;');
            tbody.innerHTML += `
                <tr data-route="${s.route_name}" data-dir="${safeDir}" data-dest="${safeAttrDest}" onclick="openTimeline('${s.trip_id}', '${s.route_name}', '${s.route_color}', '${s.route_text_color}', '${safeDest}')" style="cursor: pointer;" title="Suivre le bus en direct">
                    <td><span class="badge${imminent ? ' badge-imminent' : ''}" style="background-color: #${s.route_color}; color: #${s.route_text_color};">${s.route_name}</span></td>
                    <td${imminent ? ' class="dest-imminent"' : ''}>${s.last_stop_name}</td>
                    <td style="text-align: right;" class="time-col"><span class="time-wrap">${delayHtml}<span>${formatTime(s.arrival_time)}</span></span></td>
                </tr>
            `;
        });
        applyRouteFilter();
    } catch (e) { console.error("Erreur de rafraîchissement panneau", e); }
}

let displayAlertsInitialized = false;

async function fetchDisplayAlerts() {
    try {
        const res = await fetch('/api/alerts');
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
        } else if (saved.stop_id === stopId && saved.lines) {
            linesParam = saved.lines;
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
// --- TIMELINE EN DIRECT ---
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
        <!-- Rétroviseurs extérieurs (avant = bas) -->
        <path d="M 6 112 L 1.5 114.5 L 1.5 118.5 L 6 117 Z" fill="#1c202b" stroke="#474d5e" stroke-width="0.5"/>
        <path d="M 50 112 L 54.5 114.5 L 54.5 118.5 L 50 117 Z" fill="#1c202b" stroke="#474d5e" stroke-width="0.5"/>

        <!-- Jupe extérieure bleu Tisséo -->
        <rect x="5" y="3" width="46" height="128" rx="6.5" fill="#1b3275"/>

        <!-- Carrosserie & toit blanc principal -->
        <rect x="6.5" y="4.5" width="43" height="124" rx="5.5" fill="url(#tisseo-roof-grad)"/>

        <!-- Livrée Tisséo latérale (vagues jaunes & filets bleus visibles sur les bordures) -->
        <path d="M 6.5,24 C 9.5,32 9,44 6.5,52 L 6.5,64 C 10,54 10,38 6.5,24 Z" fill="#f1b412"/>
        <path d="M 49.5,26 C 46.5,34 47,46 49.5,54 L 49.5,66 C 46,56 46,40 49.5,26 Z" fill="#f1b412"/>
        <path d="M 6.5,72 C 9.5,80 9,92 6.5,100 L 6.5,107 C 9.5,98 9.5,84 6.5,72 Z" fill="#f1b412"/>
        <path d="M 49.5,74 C 46.5,82 47,94 49.5,102 L 49.5,109 C 46.5,100 46.5,86 49.5,74 Z" fill="#f1b412"/>
        <line x1="7.5" y1="18" x2="7.5" y2="108" stroke="#1b3275" stroke-width="0.7" opacity="0.75"/>
        <line x1="48.5" y1="18" x2="48.5" y2="108" stroke="#1b3275" stroke-width="0.7" opacity="0.75"/>

        <!-- Grilles d'aération moteur arrière (haut) -->
        <rect x="11" y="7" width="34" height="12" rx="2" fill="#e5e4ee" stroke="#c8c7d4" stroke-width="0.6"/>
        <rect x="14" y="9.5" width="12" height="7" rx="1" fill="#c7c6d4"/>
        <rect x="30" y="9.5" width="12" height="7" rx="1" fill="#c7c6d4"/>
        <line x1="15" y1="11.2" x2="25" y2="11.2" stroke="#5c6070" stroke-width="0.7"/>
        <line x1="15" y1="13" x2="25" y2="13" stroke="#5c6070" stroke-width="0.7"/>
        <line x1="15" y1="14.8" x2="25" y2="14.8" stroke="#5c6070" stroke-width="0.7"/>
        <line x1="31" y1="11.2" x2="41" y2="11.2" stroke="#5c6070" stroke-width="0.7"/>
        <line x1="31" y1="13" x2="41" y2="13" stroke="#5c6070" stroke-width="0.7"/>
        <line x1="31" y1="14.8" x2="41" y2="14.8" stroke="#5c6070" stroke-width="0.7"/>

        <!-- Lanterneau arrière -->
        <rect x="20" y="22" width="16" height="10" rx="2" fill="#d5d4e0" stroke="#b5b4c2" stroke-width="0.6"/>
        <rect x="22" y="24" width="12" height="6" rx="1.2" fill="#3a3f4d"/>

        <!-- Carénage central GNV (réservoirs gaz naturel) -->
        <rect x="11" y="36" width="34" height="51" rx="4" fill="url(#tisseo-gnv-grad)" stroke="#c7c6d4" stroke-width="0.8"/>
        <line x1="28" y1="37" x2="28" y2="86" stroke="#d5d4e0" stroke-width="0.8"/>
        <!-- Bandes bleues et marquages latéraux GNV -->
        <rect x="13" y="39" width="2.4" height="45" rx="1" fill="#1b3275"/>
        <rect x="40.6" y="39" width="2.4" height="45" rx="1" fill="#1b3275"/>
        <rect x="16.2" y="42" width="1.2" height="39" fill="#f1b412"/>
        <rect x="38.6" y="42" width="1.2" height="39" fill="#f1b412"/>
        <text x="19.5" y="46" font-family="sans-serif" font-size="2.3" font-weight="bold" fill="#1b3275" transform="rotate(90 19.5 46)">Ce bus roule au gaz naturel</text>
        <text x="36.5" y="77" font-family="sans-serif" font-size="2.3" font-weight="bold" fill="#1b3275" transform="rotate(-90 36.5 77)">Ce bus roule au gaz naturel</text>

        <!-- Lanterneau avant -->
        <rect x="20" y="91" width="16" height="10" rx="2" fill="#d5d4e0" stroke="#b5b4c2" stroke-width="0.6"/>
        <rect x="22" y="93" width="12" height="6" rx="1.2" fill="#3a3f4d"/>

        <!-- Casquette aérodynamique avant (Heuliez GX 317 GNV) -->
        <path d="M 8 106 Q 28 108.5 48 106 L 49 114 Q 28 116.5 7 114 Z" fill="#ffffff" stroke="#d0cfdc" stroke-width="0.7"/>
        <path d="M 11 108.5 Q 28 110.5 45 108.5" stroke="#1b3275" stroke-width="0.9" fill="none"/>

        <!-- Pare-brise panoramique avant -->
        <path d="M 7.5 114 Q 28 116.5 48.5 114 L 46.5 124.5 Q 28 126.5 9.5 124.5 Z" fill="url(#tisseo-windshield-grad)"/>
        <!-- Reflet pare-brise & essuie-glaces -->
        <path d="M 12 116 L 23 116.8 L 19 123.5 L 10.5 123 Z" fill="#ffffff" opacity="0.12"/>
        <line x1="16" y1="124" x2="26" y2="122" stroke="#111" stroke-width="0.9" stroke-linecap="round"/>
        <line x1="40" y1="124" x2="30" y2="122" stroke="#111" stroke-width="0.9" stroke-linecap="round"/>

        <!-- Calandre & pare-chocs avant bleu Tisséo + phares -->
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
                            <div class="road-chevrons road-chevrons-top">
                                <span></span><span></span>
                            </div>
                            <div id="timeline-bus" style="display: none;">
                                <div class="bus-halo"></div>
                                ${BUS_SVG_TOPDOWN}
                            </div>
                            <div class="road-chevrons road-chevrons-bottom">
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
                    Mis à jour à l'instant • Données temps réel Tisséo
                </div>
            </div>
        </div>
    `;
    document.body.appendChild(div.firstElementChild);
}

window.openTimeline = async function(tripId, route, color, text, dest) {
    currentTripId = tripId;
    document.getElementById('timeline-modal').style.display = 'block';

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
    if (modal) modal.style.display = 'none';
    clearInterval(timelineInterval);
    clearInterval(timelineSyncInterval);
    currentTripId = null;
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
                    <div class="tl-stop${isLast ? ' is-terminus' : ''}" id="tl-stop-${i}" data-time="${realTime}" data-raw-time="${s.arrival_time}" data-delay="${s.delay || 0}">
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

        const footerEl = document.getElementById('timeline-footer');
        if (footerEl) {
            const nowStr = new Date().toLocaleTimeString('fr-FR', { hour: '2-digit', minute: '2-digit' });
            footerEl.textContent = `Mis à jour à ${nowStr} • Données temps réel Tisséo`;
        }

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
        busEl.style.display = 'flex';
        busEl.style.top = `${busY - (busHeight / 2)}px`;

        if (roadEl) {
            const topChev = roadEl.querySelector('.road-chevrons-top');
            const botChev = roadEl.querySelector('.road-chevrons-bottom');
            if (topChev) topChev.style.top = `${Math.max(8, busY - (busHeight / 2) - 42)}px`;
            if (botChev) botChev.style.top = `${busY + (busHeight / 2) + 14}px`;
        }

        if (busIsCentered) {
            const scrollArea = document.getElementById('timeline-scroll-area');
            const targetScroll = busY - (scrollArea.offsetHeight / 2);
            scrollArea.onscroll = null;
            scrollArea.style.scrollBehavior = 'smooth';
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
